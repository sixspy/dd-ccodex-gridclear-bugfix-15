#!/usr/bin/env python3
"""race_gc_b15_switch —— gridclear-bugfix-15「开关落账卡位」并发压测脚本。

场景：审计总开关关闭的瞬间/稳态下，多个日终批次请求争抢同一个落账卡位。
正确实现（落库甲）：开关核验与日终落账在同一事务、以 SQLite 写锁串行化，
关闭态事务整体回滚 —— 因此关闸压测中不允许任何一次日终落账成功，
正式日终账零新行、eod_batches 零新行（即「关闸落账双成」不得发生）。

用法：
    python scripts/race_gc_b15_switch.py                 # 默认 120 路并发（>110）
    python scripts/race_gc_b15_switch.py --requests 200 --concurrency 64
    python scripts/race_gc_b15_switch.py --base-url http://127.0.0.1:12540

退出码：不变量全部成立返回 0；发现双成/重复落账/5xx 返回 1。

本模块同时被 tests/gc_b15_race_switch.py 导入复用（RaceServer / concurrent_eod）。
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

GATE_KEY = "开关落账卡位"
TRADE_DATE = "2026-11-30"


class RaceServer:
    """在后台线程启动 uvicorn（预绑定 ephemeral 端口），供 httpx 真实并发压测。"""

    def __init__(self, app, host: str = "127.0.0.1", log_level: str = "error"):
        import uvicorn

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, 0))
        self._sock.listen(128)
        self.port = self._sock.getsockname()[1]
        config = uvicorn.Config(app, host=host, port=self.port, log_level=log_level)
        self.server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self.server.run, args=([self._sock],), name="gc-b15-uvicorn", daemon=True
        )

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "RaceServer":
        import httpx

        self._thread.start()
        deadline = time.time() + 20
        last = None
        while time.time() < deadline:
            try:
                r = httpx.get(self.base_url + "/api/health", timeout=1)
                if r.status_code == 200:
                    return self
            except Exception as exc:  # 服务尚未起来
                last = exc
                time.sleep(0.05)
        raise RuntimeError(f"race server 未就绪: {last!r}")

    def close(self) -> None:
        self.server.should_exit = True
        self._thread.join(timeout=10)
        try:
            self._sock.close()
        except OSError:
            pass

    def __exit__(self, *exc) -> None:
        self.close()


def login(base_url: str, username: str = "dispatcher", password: str = "grid123") -> str:
    import httpx

    r = httpx.post(
        base_url + "/api/login",
        json={"username": username, "password": password},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["token"]


def _h(token: str) -> dict:
    return {"Authorization": "Bearer " + token}


def prepare_sealed_day(base_url: str, token: str, trade_date: str = TRADE_DATE) -> list[int]:
    """经 API 铺好「关闸→正式出清→封存」链路，返回该交易日的 period_id 列表。"""
    import httpx

    with httpx.Client(timeout=30) as cli:
        periods = cli.get(base_url + "/api/market/periods", headers=_h(token)).json()["items"]
        pids = [p["id"] for p in periods if p["trade_date"] == trade_date]
        assert pids, f"缺少交易日 {trade_date} 的时段"
        for pid in pids:
            r = cli.post(f"{base_url}/api/gates/{pid}/close", headers=_h(token))
            assert r.status_code == 200, r.text
            r = cli.post(
                base_url + "/api/clearings/run",
                headers=_h(token),
                json={"period_id": pid, "run_mode": "formal"},
            )
            assert r.status_code == 200, r.text
            snap_id = r.json()["snapshot_id"]
            r = cli.post(f"{base_url}/api/snapshots/{snap_id}/seal", headers=_h(token))
            assert r.status_code == 200, r.text
        return pids


def set_switch(base_url: str, token: str, enabled: bool, remark: str = "race 压测切换") -> dict:
    import httpx

    r = httpx.post(
        base_url + "/api/audit/switch",
        headers=_h(token),
        json={"enabled": enabled, "remark": remark},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()


def concurrent_eod(
    base_url: str,
    token: str,
    payload: dict,
    n: int,
    *,
    timeout: float = 60.0,
) -> list[dict]:
    """n 个线程同时发起日终批次请求（栅栏齐发），逐请求记录状态与响应体。"""
    import httpx

    barrier = threading.Barrier(n)
    results: list[dict] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=30)
        except threading.BrokenBarrierError:
            pass
        try:
            with httpx.Client(timeout=timeout) as cli:
                r = cli.post(base_url + "/api/settlements/eod/run", headers=_h(token), json=payload)
            try:
                body = r.json()
            except Exception:
                body = {"raw": r.text[:300]}
            record = {"idx": idx, "status": r.status_code, "body": body}
        except Exception as exc:  # 网络/超时也算一次失败记录
            record = {"idx": idx, "status": "EXC", "body": {"error": repr(exc)}}
        with lock:
            results.append(record)

    threads = [threading.Thread(target=worker, args=(i,), name=f"b15-eod-{i}", daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=timeout + 15)
    return results


def summarize(results: list[dict]) -> dict:
    counts: dict = {}
    for r in results:
        key = str(r["status"])
        counts[key] = counts.get(key, 0) + 1
    successes = [r for r in results if isinstance(r["status"], int) and 200 <= r["status"] < 300]
    rejected = [r for r in results if r["status"] == 409]
    errors = [r for r in results if r["status"] in ("EXC", 500) or (isinstance(r["status"], int) and r["status"] >= 500)]
    return {
        "total": len(results),
        "status_counts": counts,
        "success": len(successes),
        "rejected_409": len(rejected),
        "errors": len(errors),
        "success_inserted_sum": sum(int(r["body"].get("inserted_rows", 0) or 0) for r in successes),
    }


def db_counts(db_path: Path, pids: list[int]) -> dict:
    """压测后直连库核对不变量（脚本默认临时库；也可指向 --db）。"""
    import sqlite3

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        formal = conn.execute(
            f"SELECT COUNT(*) c FROM settlement_entries "
            f"WHERE entry_kind='formal' AND period_id IN ({','.join('?' * len(pids))})",
            tuple(pids),
        ).fetchone()["c"]
        batches = conn.execute("SELECT COUNT(*) c FROM eod_batches").fetchone()["c"]
        reject_logs = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='日终落账拒止'"
        ).fetchone()["c"]
        switch = conn.execute("SELECT enabled FROM audit_switch WHERE id=1").fetchone()
        switch_enabled = int(switch["enabled"]) if switch else None
        per_snapshot = [
            dict(r)
            for r in conn.execute(
                """SELECT snapshot_id, COUNT(*) c FROM settlement_entries
                   WHERE entry_kind='formal' AND period_id IN (%s)
                   GROUP BY snapshot_id""" % ",".join("?" * len(pids)),
                tuple(pids),
            )
        ]
    finally:
        conn.close()
    return {
        "formal_rows": int(formal),
        "eod_batches": int(batches),
        "reject_audit_logs": int(reject_logs),
        "switch_enabled": switch_enabled,
        "formal_per_snapshot": per_snapshot,
    }


def run_closed_gate_stress(
    app,
    db_path: Path,
    n: int = 120,
    trade_date: str = TRADE_DATE,
) -> dict:
    """关闸稳态并发压测：返回报告（含 violations）。供 CLI 与 pytest 复用。"""
    with RaceServer(app) as srv:
        token = login(srv.base_url)
        pids = prepare_sealed_day(srv.base_url, token, trade_date)
        before = db_counts(db_path, pids)
        sw = set_switch(srv.base_url, token, False, remark=f"race-{uuid.uuid4().hex[:6]} 关闸")
        assert sw["enabled"] is False
        results = concurrent_eod(srv.base_url, token, {"trade_date": trade_date}, n=n)
        summary = summarize(results)
        after = db_counts(db_path, pids)

    violations = []
    if summary["success"] != 0:
        violations.append(f"关闸并发出现 {summary['success']} 次成功落账（双成）")
    if summary["errors"] != 0:
        violations.append(f"关闸并发出现 {summary['errors']} 个 5xx/异常")
    if after["formal_rows"] != before["formal_rows"]:
        violations.append(
            f"关闸后正式账行数变化 {before['formal_rows']} -> {after['formal_rows']}"
        )
    if after["eod_batches"] != before["eod_batches"]:
        violations.append(
            f"关闸后批次表新增 {after['eod_batches'] - before['eod_batches']} 行"
        )
    gate_missing = [
        r["idx"] for r in results
        if r["status"] == 409 and GATE_KEY not in json.dumps(r["body"], ensure_ascii=False)
    ]
    if gate_missing:
        violations.append(f"{len(gate_missing)} 个 409 响应未带卡位键 {GATE_KEY}: {gate_missing[:5]}")
    return {
        "mode": "closed_gate",
        "requests": n,
        "trade_date": trade_date,
        "summary": summary,
        "before": before,
        "after": after,
        "violations": violations,
    }


def run_open_gate_race(app, db_path: Path, n: int = 16, trade_date: str = TRADE_DATE) -> dict:
    """开闸并发：卡位串行 + 快照幂等，每个封存快照只允许一套正式行。"""
    with RaceServer(app) as srv:
        token = login(srv.base_url)
        pids = prepare_sealed_day(srv.base_url, token, trade_date)
        results = concurrent_eod(srv.base_url, token, {"trade_date": trade_date}, n=n)
        summary = summarize(results)
        after = db_counts(db_path, pids)

        import sqlite3

        conn = sqlite3.connect(str(db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        expected = 0
        per_pid = []
        for pid in pids:
            snap = conn.execute(
                "SELECT id, detail_json FROM clearing_snapshots WHERE period_id=? "
                "AND snapshot_status='sealed' ORDER BY id DESC LIMIT 1",
                (pid,),
            ).fetchone()
            slices = json.loads(snap["detail_json"]).get("slices") or []
            expected += len(slices)
            cnt = conn.execute(
                "SELECT COUNT(*) c FROM settlement_entries "
                "WHERE period_id=? AND entry_kind='formal' AND snapshot_id=?",
                (pid, snap["id"]),
            ).fetchone()["c"]
            per_pid.append({"period_id": pid, "snapshot_id": snap["id"], "slices": len(slices), "formal": int(cnt)})
        conn.close()

    violations = []
    if summary["success"] != n:
        violations.append(f"开闸并发应有 {n} 次 200，实际成功 {summary['success']}：{summary['status_counts']}")
    if summary["success_inserted_sum"] != expected:
        violations.append(
            f"各响应 inserted_rows 之和 {summary['success_inserted_sum']} != 快照段数 {expected}"
        )
    if after["formal_rows"] != expected:
        violations.append(f"正式账总行数 {after['formal_rows']} != 期望段数 {expected}（重复落账）")
    for item in per_pid:
        if item["formal"] != item["slices"]:
            violations.append(f"时段 {item['period_id']} 快照 {item['snapshot_id']} 正式行 {item['formal']} != 段数 {item['slices']}")
    return {
        "mode": "open_gate_race",
        "requests": n,
        "expected_slices": expected,
        "summary": summary,
        "after": after,
        "per_period": per_pid,
        "violations": violations,
    }


def _build_app_with_temp_db():
    import tempfile

    import db

    tmp_dir = Path(tempfile.mkdtemp(prefix="gc_b15_race_"))
    db_path = tmp_dir / "race_gc_b15.db"
    db.DB_PATH = db_path
    db.init_db()
    from app import app

    return app, db_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="gridclear-bugfix-15 开关落账卡位并发压测")
    parser.add_argument("--requests", type=int, default=120, help="关闸并发请求数（默认 120，>110）")
    parser.add_argument("--open-requests", type=int, default=16, help="开闸去重并发请求数")
    parser.add_argument("--db", type=str, default=None, help="复用指定 SQLite（默认临时库）")
    parser.add_argument("--base-url", type=str, default=None, help="压测已运行的服务（不启内联服务）")
    args = parser.parse_args(argv)

    print(f"[race_gc_b15_switch] gate_key={GATE_KEY} requests={args.requests}")

    if args.base_url:
        # 对外部已起服务做关闸压测（库核对需要 --db；此处只做 HTTP 不变量）
        token = login(args.base_url)
        pids = prepare_sealed_day(args.base_url, token)
        set_switch(args.base_url, token, False)
        results = concurrent_eod(args.base_url, token, {"trade_date": TRADE_DATE}, n=args.requests)
        report = {"mode": "closed_gate_external", "summary": summarize(results)}
        violations = []
        if report["summary"]["success"] != 0:
            violations.append("关闸并发出现成功落账（双成）")
        report["violations"] = violations
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if violations else 0

    if args.db:
        import db

        db_path = Path(args.db)
        db.DB_PATH = db_path
        db.init_db()
        from app import app
    else:
        app, db_path = _build_app_with_temp_db()

    closed = run_closed_gate_stress(app, db_path, n=args.requests)
    print("[closed-gate] " + json.dumps(closed["summary"], ensure_ascii=False))
    print("[closed-gate] before=" + json.dumps(closed["before"], ensure_ascii=False))
    print("[closed-gate] after =" + json.dumps(closed["after"], ensure_ascii=False))

    # 开闸压测使用全新库：关闸阶段已关闸/封存，重复铺链会触发「申报闸已关闭」
    if not args.db:
        import tempfile

        import db

        open_dir = Path(tempfile.mkdtemp(prefix="gc_b15_race_open_"))
        open_db_path = open_dir / "race_open.db"
        db.DB_PATH = open_db_path
        db.init_db()
    else:
        open_db_path = db_path

    opened = run_open_gate_race(app, open_db_path, n=args.open_requests)
    print("[open-gate ] " + json.dumps(opened["summary"], ensure_ascii=False))
    print("[open-gate ] per_period=" + json.dumps(opened["per_period"], ensure_ascii=False))

    all_violations = closed["violations"] + opened["violations"]
    if all_violations:
        print("[race_gc_b15_switch] FAIL：")
        for v in all_violations:
            print("  - " + v)
        return 1
    print("[race_gc_b15_switch] PASS：关闸零双成，开闸每快照一套正式账，卡位串行有效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
