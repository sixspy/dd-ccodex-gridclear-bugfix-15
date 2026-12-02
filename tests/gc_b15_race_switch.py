"""gridclear-bugfix-15 争用失败测：抢「开关落账卡位」不得关闸双成。

与 ``scripts/race_gc_b15_switch.py`` 共用同一套真实 HTTP 并发骨架
（后台 uvicorn + httpx 多线程栅栏齐发）。三个争用不变量：

1. 关闸稳态：N 路（含 120 路，>110）并发日终全部 409，正式账零新行、
   eod_batches 零新行 —— 「抢开关落账卡位双成」绝不允许；
2. 开闸并发：卡位（事务内 BEGIN IMMEDIATE + 开关核验同事务）串行化，
   叠加快照级幂等，每个已封存快照的出清段只落一套正式行；
3. 开关/批次波次交替：关闸波次全部拒写且不新增批次，开闸波次不重复落账。

本文件禁止 skip；所有用例真实起服务、真实压 SQLite。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import db as dbmod
from app import app
from db import init_db

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import race_gc_b15_switch as race  # noqa: E402

TRADE_DATE = "2026-11-30"
GATE_KEY = "开关落账卡位"


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    db_path = tmp_path / "gc_b15_race.db"
    monkeypatch.setattr(dbmod, "DB_PATH", db_path)
    init_db()
    yield db_path


def _db_scalar(sql: str, params: tuple = ()):
    with dbmod.connect() as conn:
        return conn.execute(sql, params).fetchone()[0]


def _formal_count(pids: list[int]) -> int:
    ph = ",".join("?" * len(pids))
    return int(
        _db_scalar(
            f"SELECT COUNT(*) FROM settlement_entries WHERE entry_kind='formal' "
            f"AND period_id IN ({ph})",
            tuple(pids),
        )
    )


def _batch_count() -> int:
    try:
        return int(_db_scalar("SELECT COUNT(*) FROM eod_batches"))
    except Exception:
        return -1


def _statuses(results: list[dict]) -> list:
    return [r["status"] for r in results]


# ---------------------------------------------------------------------------
# 争用失败测核心：关闸 + 高并发抢卡位 → 不得双成
# ---------------------------------------------------------------------------


def test_b15_race_01_closed_gate_32_concurrent_all_rejected_no_double_success(_isolated_db):
    db_path = _isolated_db
    with race.RaceServer(app) as server:
        token = race.login(server.base_url)
        pids = race.prepare_sealed_day(server.base_url, token, TRADE_DATE)

        assert _formal_count(pids) == 0
        assert _batch_count() == 0

        sw = race.set_switch(server.base_url, token, False, remark="race-01 关闸")
        assert sw["enabled"] is False

        results = race.concurrent_eod(
            server.base_url, token, {"trade_date": TRADE_DATE}, n=32
        )
        statuses = _statuses(results)

        # 关闸态每一次争抢都必须被同事务拒绝（旧实现 check-then-act 会出现 200 双成）
        assert all(s == 409 for s in statuses), f"关闸并发出现非 409：{statuses}"
        assert sum(1 for s in statuses if isinstance(s, int) and 200 <= s < 300) == 0

        # 响应体必须携带卡位键，便于运维定位拒止点
        for r in results:
            assert GATE_KEY in json.dumps(r["body"], ensure_ascii=False), r

        # 库内不变量：正式日终账无新行、批次列表无新行
        assert _formal_count(pids) == 0
        assert _batch_count() == 0
        assert int(_db_scalar("SELECT COUNT(*) FROM audit_logs WHERE action='日终结算批'")) == 0
        assert int(_db_scalar("SELECT COUNT(*) FROM audit_logs WHERE action='日终落账拒止'")) >= 1

    # 脚本库核对口径一致
    report = race.db_counts(db_path, pids)
    assert report["formal_rows"] == 0
    assert report["eod_batches"] == 0
    assert report["switch_enabled"] == 0


def test_b15_race_02_closed_gate_120_concurrent_requests_pressure(_isolated_db):
    """大于 110 路并发压测：120 个请求栅栏齐发抢卡位。"""
    with race.RaceServer(app) as server:
        token = race.login(server.base_url)
        pids = race.prepare_sealed_day(server.base_url, token, TRADE_DATE)
        race.set_switch(server.base_url, token, False, remark="race-02 120 路关闸")

        results = race.concurrent_eod(
            server.base_url, token, {"trade_date": TRADE_DATE}, n=120
        )
        summary = race.summarize(results)
        assert summary["total"] == 120
        assert summary["success"] == 0, summary
        assert summary["errors"] == 0, summary
        assert summary["rejected_409"] == 120, summary["status_counts"]

        assert _formal_count(pids) == 0
        assert _batch_count() == 0


def test_b15_race_03_open_gate_concurrent_eod_posts_each_snapshot_once(_isolated_db):
    """开闸并发：卡位串行 + 幂等，禁止并发双写同一快照。"""
    with race.RaceServer(app) as server:
        token = race.login(server.base_url)
        pids = race.prepare_sealed_day(server.base_url, token, TRADE_DATE)

        results = race.concurrent_eod(
            server.base_url, token, {"trade_date": TRADE_DATE}, n=16
        )
        summary = race.summarize(results)
        assert summary["success"] == 16, summary["status_counts"]

        # 期望正式行数 = 各时段最新封存快照的出清段总数（实现按段插行）
        expected_slices = 0
        for pid in pids:
            snap = _db_scalar(
                """SELECT id FROM clearing_snapshots
                   WHERE period_id=? AND snapshot_status='sealed'
                   ORDER BY id DESC LIMIT 1""",
                (pid,),
            )
            detail = _db_scalar(
                "SELECT detail_json FROM clearing_snapshots WHERE id=?", (snap,)
            )
            expected_slices += len(json.loads(detail).get("slices") or [])

        assert summary["success_inserted_sum"] == expected_slices
        assert _formal_count(pids) == expected_slices

        # 每个快照恰好一套 formal 行
        for pid in pids:
            snap_id = _db_scalar(
                """SELECT id FROM clearing_snapshots
                   WHERE period_id=? AND snapshot_status='sealed'
                   ORDER BY id DESC LIMIT 1""",
                (pid,),
            )
            slices = len(
                json.loads(
                    _db_scalar(
                        "SELECT detail_json FROM clearing_snapshots WHERE id=?", (snap_id,)
                    )
                ).get("slices")
                or []
            )
            cnt = int(
                _db_scalar(
                    "SELECT COUNT(*) FROM settlement_entries "
                    "WHERE period_id=? AND entry_kind='formal' AND snapshot_id=?",
                    (pid, snap_id),
                )
            )
            assert cnt == slices, f"period {pid} snapshot {snap_id}: {cnt} != {slices}"

        batches = _db_scalar("SELECT COUNT(*) FROM eod_batches")
        assert int(batches) == 16  # 每次请求都有批次卡位记录
        bad = int(
            _db_scalar(
                "SELECT COUNT(*) FROM eod_batches WHERE switch_enabled<>1 OR gate_key<>?",
                (GATE_KEY,),
            )
        )
        assert bad == 0


def test_b15_race_04_toggle_waves_closed_always_rejects_open_no_dup(_isolated_db):
    """开关与批次波次交替：关闸波全拒；再开闸并发只幂等跳过。"""
    with race.RaceServer(app) as server:
        token = race.login(server.base_url)
        pids = race.prepare_sealed_day(server.base_url, token, TRADE_DATE)

        # 波次 1：开闸 8 路并发 → 全部 200，落一套
        wave1 = race.concurrent_eod(server.base_url, token, {"trade_date": TRADE_DATE}, n=8)
        assert all(r["status"] == 200 for r in wave1), _statuses(wave1)
        formal_after_open = _formal_count(pids)
        assert formal_after_open > 0
        batches_after_open = _batch_count()
        assert batches_after_open == 8

        # 关闸波：16 路全部 409，批次与正式行冻结
        race.set_switch(server.base_url, token, False, remark="race-04 关闸波")
        wave2 = race.concurrent_eod(server.base_url, token, {"trade_date": TRADE_DATE}, n=16)
        assert all(r["status"] == 409 for r in wave2), _statuses(wave2)
        assert _formal_count(pids) == formal_after_open
        assert _batch_count() == batches_after_open

        # 再开闸波：8 路全部 200，但快照已落 → inserted_rows 全 0，不重复
        race.set_switch(server.base_url, token, True, remark="race-04 开闸波")
        wave3 = race.concurrent_eod(server.base_url, token, {"trade_date": TRADE_DATE}, n=8)
        assert all(r["status"] == 200 for r in wave3), _statuses(wave3)
        assert sum(int(r["body"].get("inserted_rows", 0) or 0) for r in wave3) == 0
        assert _formal_count(pids) == formal_after_open
        assert _batch_count() == batches_after_open + 8


def test_b15_race_05_script_library_closed_stress_report_clean(_isolated_db):
    """直接调用脚本库的 120 路关闸压测入口，报告不得含 violations。"""
    report = race.run_closed_gate_stress(app, _isolated_db, n=120)
    assert report["requests"] == 120
    assert report["violations"] == [], report["violations"]
    assert report["summary"]["success"] == 0
    assert report["after"]["formal_rows"] == 0
    assert report["after"]["eod_batches"] == 0
