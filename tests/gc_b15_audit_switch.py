"""gridclear-bugfix-15 失败测甲：审计开关关闭时，日终结算批不得落正式账。

编号：gridclear-bugfix-15
键：开关落账卡位（gate_key = ``开关落账卡位``）
夹具：``审计开关关闭却日终落账``（已封存出清快照的交易日 + 审计总开关关闭）

落库写法择「甲」：审计开关核验与日终落账在同一事务内完成，开关关闭则事务失败
回滚 —— 正式日终账（settlement_entries.entry_kind='formal'）无新行，
日终批次表（eod_batches）无新行，``GET /api/settlements/eod/batches`` 为空。

契约：
- GET  /api/audit/switch            审计总开关真实持久态
- POST /api/audit/switch            dispatcher 切换（同事务留痕）
- GET  /api/settlements/eod/batches 日终批次列表
- POST /api/settlements/eod/run     日终批次（同事务卡位）
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db

ROOT = Path(__file__).resolve().parents[1]
TRADE_DATE = "2026-11-30"
GATE_KEY = "开关落账卡位"

SWITCH_ACTION = "审计开关切换"
EOD_ACTION = "日终结算批"
REJECT_ACTION = "日终落账拒止"


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """每个用例独立 SQLite 文件，绝不碰 data/gridclear.db。"""
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b15_audit.db")
    init_db()
    yield


def _client() -> TestClient:
    return TestClient(app)


def _auth(c: TestClient, username: str = "dispatcher", password: str = "grid123") -> dict:
    r = c.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def _periods(c: TestClient, h: dict) -> list[dict]:
    r = c.get("/api/market/periods", headers=h)
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _seal_period(c: TestClient, h: dict, pid: int) -> int:
    """关申报闸 → 正式出清 → 封存快照，返回 snapshot_id。"""
    r = c.post(f"/api/gates/{pid}/close", headers=h)
    assert r.status_code == 200, r.text
    r = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert r.status_code == 200, r.text
    snap_id = r.json()["snapshot_id"]
    r = c.post(f"/api/snapshots/{snap_id}/seal", headers=h)
    assert r.status_code == 200, r.text
    return snap_id


def _seal_trade_day(c: TestClient, h: dict, trade_date: str = TRADE_DATE):
    pids = [p["id"] for p in _periods(c, h) if p["trade_date"] == trade_date]
    assert pids, f"前置数据缺失：交易日 {trade_date} 无交割时段"
    snaps = {pid: _seal_period(c, h, pid) for pid in pids}
    return pids, snaps


def _db_scalar(sql: str, params: tuple = ()):
    with connect() as conn:
        return conn.execute(sql, params).fetchone()[0]


def _formal_count(pids: list[int]) -> int:
    if not pids:
        return 0
    ph = ",".join("?" * len(pids))
    return int(
        _db_scalar(
            f"SELECT COUNT(*) FROM settlement_entries "
            f"WHERE entry_kind='formal' AND period_id IN ({ph})",
            tuple(pids),
        )
    )


def _batch_count() -> int:
    try:
        return int(_db_scalar("SELECT COUNT(*) FROM eod_batches"))
    except Exception:
        return -1  # 表尚未实现时用 -1 暴露红


def _action_count(action: str) -> int:
    return int(_db_scalar("SELECT COUNT(*) FROM audit_logs WHERE action=?", (action,)))


@pytest.fixture
def 审计开关关闭却日终落账():
    """标准失败夹具：交易日已封存，审计总开关被 dispatcher 关闭。"""
    c = _client()
    h = _auth(c)
    pids, snaps = _seal_trade_day(c, h)
    off = c.post(
        "/api/audit/switch",
        headers=h,
        json={"enabled": False, "remark": "b15 夹具：审计开关关闭却日终落账"},
    )
    assert off.status_code == 200, off.text
    assert off.json()["enabled"] is False
    return {
        "client": c,
        "headers": h,
        "pids": pids,
        "snaps": snaps,
        "trade_date": TRADE_DATE,
    }


# ---------------------------------------------------------------------------
# 开关本体：默认开启、鉴权、持久化与留痕
# ---------------------------------------------------------------------------


def test_b15_audit_01_switch_defaults_open_with_gate_key():
    c = _client()
    h = _auth(c)
    r = c.get("/api/audit/switch", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is True
    assert body["label"] == "开启"
    assert body["state"] == "on"
    assert body["gate_key"] == GATE_KEY


def test_b15_audit_02_switch_endpoints_require_login():
    c = _client()
    assert c.get("/api/audit/switch").status_code == 401
    assert c.post("/api/audit/switch", json={"enabled": False}).status_code == 401


def test_b15_audit_03_viewer_cannot_toggle_switch():
    c = _client()
    vh = _auth(c, "viewer", "view123")
    r = c.post("/api/audit/switch", headers=vh, json={"enabled": False})
    assert r.status_code == 403
    h = _auth(c)
    assert c.get("/api/audit/switch", headers=h).json()["enabled"] is True


def test_b15_audit_04_toggle_off_persists_with_history_and_audit():
    c = _client()
    h = _auth(c)
    r = c.post(
        "/api/audit/switch",
        headers=h,
        json={"enabled": False, "remark": "合规演练关闸"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is False
    assert body["label"] == "关闭"
    assert body["state"] == "off"
    assert body["changed"] is True
    assert body["from_enabled"] is True

    # 同进程再次读取：无内存缓存假通
    assert c.get("/api/audit/switch", headers=h).json()["enabled"] is False
    # 全新客户端读取：持久态
    c2 = _client()
    h2 = _auth(c2)
    assert c2.get("/api/audit/switch", headers=h2).json()["enabled"] is False

    row = _db_scalar("SELECT enabled FROM audit_switch WHERE id=1")
    assert int(row) == 0
    hist = _db_scalar(
        "SELECT COUNT(*) FROM change_history WHERE table_name='audit_switch' "
        "AND field_name='enabled' AND old_value='1' AND new_value='0'"
    )
    assert int(hist) == 1
    logs = c.get(f"/api/audit/logs?action={SWITCH_ACTION}", headers=h).json()["items"]
    assert logs, "审计日志必须记录开关切换"
    import json as _json

    detail = _json.loads(logs[0]["detail_json"])
    assert detail["from"] == 1
    assert detail["to"] == 0
    assert detail["gate_key"] == GATE_KEY


# ---------------------------------------------------------------------------
# 失败测甲核心：关闸态日终落账必须被同事务拒绝
# ---------------------------------------------------------------------------


def test_b15_audit_05_closed_switch_eod_rejected_no_formal_rows(审计开关关闭却日终落账):
    """失败测甲：开关关闭时正式日终账不得出现新行。"""
    fx = 审计开关关闭却日终落账
    c, h, pids = fx["client"], fx["headers"], fx["pids"]

    assert _formal_count(pids) == 0
    assert _batch_count() == 0

    r = c.post(
        "/api/settlements/eod/run", headers=h, json={"trade_date": fx["trade_date"]}
    )
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert "审计" in detail
    assert GATE_KEY in detail

    # 同事务回滚：正式日终账零新行、批次表零新行
    assert _formal_count(pids) == 0
    assert _batch_count() == 0
    assert _action_count(EOD_ACTION) == 0, "被拒事务内的成功审计必须随事务回滚"
    assert _action_count(REJECT_ACTION) >= 1, "拒止应另行留痕"


def test_b15_audit_06_closed_switch_eod_batch_list_must_be_empty(审计开关关闭却日终落账):
    """补强核对一五：审计总开关关闭时日终批次列表应为空。"""
    fx = 审计开关关闭却日终落账
    c, h, pids = fx["client"], fx["headers"], fx["pids"]

    # 多种入口反复尝试：整日批次、单时段批次
    r1 = c.post(
        "/api/settlements/eod/run", headers=h, json={"trade_date": fx["trade_date"]}
    )
    assert r1.status_code == 409
    for pid in pids:
        r = c.post("/api/settlements/eod/run", headers=h, json={"period_id": pid})
        assert r.status_code == 409, r.text

    listing = c.get("/api/settlements/eod/batches", headers=h)
    assert listing.status_code == 200, listing.text
    assert listing.json()["items"] == []
    assert listing.json()["gate_key"] == GATE_KEY
    assert _batch_count() == 0


def test_b15_audit_07_closed_switch_blocks_direct_formal_post(审计开关关闭却日终落账):
    """结算流水页的单时段正式回写同属正式账写口，关闸同样拒绝。"""
    fx = 审计开关关闭却日终落账
    c, h = fx["client"], fx["headers"]
    pid = fx["pids"][0]

    r = c.post("/api/settlements/post_formal", headers=h, json={"period_id": pid})
    assert r.status_code == 409, r.text
    assert GATE_KEY in r.json()["detail"]
    assert _formal_count([pid]) == 0


def test_b15_audit_08_closed_switch_blocks_promote_to_formal(审计开关关闭却日终落账):
    """草案升正也是 formal 写口：关闸态不得把草案升成正式账。"""
    fx = 审计开关关闭却日终落账
    c, h = fx["client"], fx["headers"]
    pid = fx["pids"][0]
    draft = c.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": "U-TH-01",
            "energy_mwh": 12.0,
            "price_yuan_mwh": 300.0,
        },
    )
    assert draft.status_code == 200, draft.text
    r = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})
    assert r.status_code == 409, r.text
    ledger = c.get("/api/settlements/ledger", headers=h).json()["items"]
    row = next(x for x in ledger if x["id"] == draft.json()["id"])
    assert row["entry_kind"] == "draft"


# ---------------------------------------------------------------------------
# 开闸态：日终批次正常原子落账、可查、幂等
# ---------------------------------------------------------------------------


def test_b15_audit_09_open_switch_eod_batch_posts_formal_and_records():
    c = _client()
    h = _auth(c)
    pids, snaps = _seal_trade_day(c, h)

    r = c.post(
        "/api/settlements/eod/run", headers=h, json={"trade_date": TRADE_DATE}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "posted"
    assert body["switch_enabled"] == 1
    assert body["gate_key"] == GATE_KEY
    assert body["batch_id"] > 0
    assert body["inserted_rows"] >= 1
    assert body["period_count"] == len(pids)

    assert _formal_count(pids) == body["inserted_rows"]
    assert _batch_count() == 1

    listing = c.get("/api/settlements/eod/batches", headers=h).json()
    assert len(listing["items"]) == 1
    batch = listing["items"][0]
    assert batch["batch_no"] == body["batch_no"]
    assert batch["trade_date"] == TRADE_DATE
    assert batch["switch_enabled"] == 1
    assert batch["gate_key"] == GATE_KEY
    assert batch["inserted_rows"] == body["inserted_rows"]

    linked = _db_scalar(
        "SELECT COUNT(*) FROM settlement_entries WHERE eod_batch_id=?",
        (body["batch_id"],),
    )
    assert int(linked) == body["inserted_rows"]
    assert _action_count(EOD_ACTION) >= 1


def test_b15_audit_10_eod_rerun_is_idempotent_no_duplicate_formal():
    c = _client()
    h = _auth(c)
    pids, _ = _seal_trade_day(c, h)

    first = c.post(
        "/api/settlements/eod/run", headers=h, json={"trade_date": TRADE_DATE}
    ).json()
    formal_after_first = _formal_count(pids)
    assert formal_after_first == first["inserted_rows"]

    second = c.post(
        "/api/settlements/eod/run", headers=h, json={"trade_date": TRADE_DATE}
    )
    assert second.status_code == 200, second.text
    assert second.json()["inserted_rows"] == 0
    assert _formal_count(pids) == formal_after_first
    assert _batch_count() == 2


def test_b15_audit_11_eod_run_by_period_id():
    c = _client()
    h = _auth(c)
    pids, _ = _seal_trade_day(c, h)
    pid = pids[0]

    r = c.post("/api/settlements/eod/run", headers=h, json={"period_id": pid})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scope"] == "period"
    assert body["trade_date"] == TRADE_DATE
    assert body["period_count"] == 1
    assert body["inserted_rows"] >= 1


def test_b15_audit_12_eod_without_sealed_snapshot_rejected_no_batch():
    c = _client()
    h = _auth(c)
    periods = _periods(c, h)
    pid = periods[0]["id"]
    c.post(f"/api/gates/{pid}/close", headers=h)
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert run.status_code == 200
    # 刻意不封存
    r = c.post("/api/settlements/eod/run", headers=h, json={"period_id": pid})
    assert r.status_code == 409, r.text
    assert _batch_count() == 0
    assert _formal_count([pid]) == 0


def test_b15_audit_13_switch_off_then_on_restores_eod_posting():
    c = _client()
    h = _auth(c)
    pids, _ = _seal_trade_day(c, h)

    assert c.post(
        "/api/audit/switch", headers=h, json={"enabled": False}
    ).status_code == 200
    blocked = c.post(
        "/api/settlements/eod/run", headers=h, json={"trade_date": TRADE_DATE}
    )
    assert blocked.status_code == 409
    assert _formal_count(pids) == 0

    assert c.post(
        "/api/audit/switch", headers=h, json={"enabled": True}
    ).status_code == 200
    ok = c.post(
        "/api/settlements/eod/run", headers=h, json={"trade_date": TRADE_DATE}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["inserted_rows"] >= 1
    assert _formal_count(pids) > 0


def test_b15_audit_14_promote_endpoint_must_actually_write_formal():
    """种子埋雷回归：/settlements/promote 不得只声称升正而不改库。"""
    c = _client()
    h = _auth(c)
    pids, snaps = _seal_trade_day(c, h)
    pid = pids[0]
    draft = c.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": "U-TH-01",
            "energy_mwh": 10.0,
            "price_yuan_mwh": 300.0,
        },
    ).json()
    promo = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})
    assert promo.status_code == 200, promo.text
    assert promo.json().get("backend_wrote") is not False

    ledger = c.get("/api/settlements/ledger", headers=h).json()["items"]
    row = next(x for x in ledger if x["id"] == draft["id"])
    assert row["entry_kind"] == "formal"
    assert row["snapshot_id"] == snaps[pid]
