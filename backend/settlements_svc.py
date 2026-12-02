"""结算流水：正式须已封存快照；支持草案与升正；gridclear-bugfix-15 日终批次。

b15 落库写法（甲）：审计总开关核验与日终落账在同一事务、同一连接内完成，
事务以 ``BEGIN IMMEDIATE`` 取写锁卡位（键「开关落账卡位」）。开关关闭时
``require_audit_switch_open`` 抛 ``AuditSwitchClosed``，端点回滚整笔事务 ——
正式日终账无新行、eod_batches 无新行；拒止仅在事务外另行留痕。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from audit_svc import (
    AUDIT_GATE_KEY,
    EOD_BATCH_ACTION,
    EOD_REJECT_ACTION,
    AuditSwitchClosed,
    require_audit_switch_open,
)
from auth import AuthHeader, require_dispatcher, require_user
from db import connect, now_iso, sealed_snapshot_for_period, write_audit

router = APIRouter(tags=["settlements"])


class FormalPostIn(BaseModel):
    period_id: int


class DraftIn(BaseModel):
    period_id: int
    unit_code: str
    energy_mwh: float
    price_yuan_mwh: float


class PromoteIn(BaseModel):
    period_id: int


class EodRunIn(BaseModel):
    trade_date: str | None = None
    period_id: int | None = None


def _amount(energy: float, price: float) -> float:
    return round(energy * price, 2)


def _record_gate_rejection(user: str, target: str, payload: dict, exc: Exception) -> None:
    """关闸拒止留痕：使用独立连接，绝不进入已回滚的落账事务。"""
    conn = connect()
    try:
        write_audit(
            conn,
            user,
            EOD_REJECT_ACTION,
            target,
            {
                "reason": "audit_switch_closed",
                "gate_key": AUDIT_GATE_KEY,
                "error": str(exc),
                **payload,
            },
        )
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        conn.close()


def _insert_snapshot_slices(
    conn,
    *,
    period_id: int,
    sealed,
    user: str,
    batch_id: int | None,
) -> tuple[int, float, float]:
    """按封存快照的出清段写入 formal 行（日终批与单时段回写共用）。

    返回 (插入行数, 电量合计, 金额合计)。调用方负责外层事务与开关卡位。
    """
    detail = json.loads(sealed["detail_json"])
    slices = detail.get("slices") or []
    inserted = 0
    energy_sum = 0.0
    amount_sum = 0.0
    for sl in slices:
        energy = float(sl["cleared_mwh"])
        price = float(sealed["marginal_price"])
        amount = _amount(energy, price)
        conn.execute(
            """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
               amount_yuan,entry_kind,snapshot_id,eod_batch_id,created_at,created_by)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                period_id,
                sl["unit_code"],
                energy,
                price,
                amount,
                "formal",
                sealed["id"],
                batch_id,
                now_iso(),
                user,
            ),
        )
        inserted += 1
        energy_sum += energy
        amount_sum += amount
    return inserted, round(energy_sum, 4), round(amount_sum, 2)


@router.get("/api/settlements/ledger")
def ledger(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT se.*, dp.period_code, md.trade_date
               FROM settlement_entries se
               JOIN delivery_periods dp ON dp.id=se.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY se.id DESC LIMIT 200"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/settlements/draft")
def draft_settlement(body: DraftIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    amt = _amount(body.energy_mwh, body.price_yuan_mwh)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (body.period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        cur = conn.execute(
            """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
               amount_yuan,entry_kind,snapshot_id,created_at,created_by)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                body.period_id,
                body.unit_code,
                body.energy_mwh,
                body.price_yuan_mwh,
                amt,
                "draft",
                None,
                now_iso(),
                user,
            ),
        )
        write_audit(conn, user, "结算草案", f"period:{body.period_id}", {"id": cur.lastrowid})
        conn.commit()
    return {"id": cur.lastrowid, "entry_kind": "draft", "amount_yuan": amt}


@router.post("/api/settlements/promote")
def promote_drafts(body: PromoteIn, authorization: AuthHeader):
    """草案升正：同事务核验审计总闸 + 封存快照，并真正把 draft 行改写为 formal。"""
    user = require_dispatcher(authorization)
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            require_audit_switch_open(conn)
        except AuditSwitchClosed as exc:
            conn.rollback()
            _record_gate_rejection(
                user, f"period:{body.period_id}", {"mouth": "settlements/promote"}, exc
            )
            raise HTTPException(409, str(exc)) from exc

        sealed = sealed_snapshot_for_period(conn, body.period_id)
        if not sealed:
            raise HTTPException(409, "无已封存出清快照，不可升正")
        drafts = conn.execute(
            """SELECT id, unit_code, energy_mwh, price_yuan_mwh, amount_yuan
               FROM settlement_entries WHERE period_id=? AND entry_kind='draft'""",
            (body.period_id,),
        ).fetchall()
        if not drafts:
            raise HTTPException(404, "无可升正草案")

        promoted = 0
        for d in drafts:
            cur = conn.execute(
                """UPDATE settlement_entries
                   SET entry_kind='formal', snapshot_id=?
                   WHERE id=? AND entry_kind='draft'""",
                (sealed["id"], d["id"]),
            )
            promoted += cur.rowcount

        write_audit(
            conn,
            user,
            "草案升正",
            f"period:{body.period_id}",
            {"count": promoted, "snapshot_id": sealed["id"], "backend_wrote": True},
        )
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "promoted": promoted,
        "snapshot_id": sealed["id"],
        "backend_wrote": True,
    }


@router.post("/api/settlements/post_formal")
def post_formal(body: FormalPostIn, authorization: AuthHeader):
    """单时段正式结算回写：审计总闸同事务卡位 + 封存快照前置。"""
    user = require_dispatcher(authorization)
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            require_audit_switch_open(conn)
        except AuditSwitchClosed as exc:
            conn.rollback()
            _record_gate_rejection(
                user, f"period:{body.period_id}", {"mouth": "settlements/post_formal"}, exc
            )
            raise HTTPException(409, str(exc)) from exc

        sealed = sealed_snapshot_for_period(conn, body.period_id)
        if not sealed:
            raise HTTPException(409, "未封存边际出清快照，禁止正式结算回写")

        before = conn.execute(
            """SELECT COUNT(*) c, COALESCE(SUM(energy_mwh),0) e
               FROM settlement_entries WHERE period_id=? AND entry_kind='formal'""",
            (body.period_id,),
        ).fetchone()

        detail = json.loads(sealed["detail_json"])
        slices = detail.get("slices") or []
        if not slices:
            raise HTTPException(400, "封存快照无出清段")

        inserted, _, _ = _insert_snapshot_slices(
            conn, period_id=body.period_id, sealed=sealed, user=user, batch_id=None
        )

        after = conn.execute(
            """SELECT COUNT(*) c, COALESCE(SUM(energy_mwh),0) e
               FROM settlement_entries WHERE period_id=? AND entry_kind='formal'""",
            (body.period_id,),
        ).fetchone()

        write_audit(
            conn,
            user,
            "正式结算入账",
            f"period:{body.period_id}",
            {"inserted": inserted, "snapshot_id": sealed["id"], "gate_key": AUDIT_GATE_KEY},
        )
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "inserted": inserted,
        "formal_rows_before": before["c"],
        "formal_rows_after": after["c"],
        "formal_mwh_before": before["e"],
        "formal_mwh_after": after["e"],
        "snapshot_id": sealed["id"],
    }


# ---------------------------------------------------------------------------
# gridclear-bugfix-15：日终结算批 + 开关落账卡位
# ---------------------------------------------------------------------------


@router.get("/api/settlements/eod/batches")
def list_eod_batches(
    authorization: AuthHeader = None,
    trade_date: str | None = Query(default=None),
    limit: int = Query(100, ge=1, le=300),
):
    """日终批次列表。关闸拒写走回滚，因此开关关闭且未成功落账时列表为空。"""
    require_user(authorization)
    clauses: list[str] = []
    params: list = []
    if trade_date:
        clauses.append("trade_date=?")
        params.append(trade_date)
    sql = "SELECT * FROM eod_batches"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"items": [dict(r) for r in rows], "gate_key": AUDIT_GATE_KEY}


@router.post("/api/settlements/eod/run")
def run_eod_batch(body: EodRunIn, authorization: AuthHeader = None):
    """执行日终结算批（写法甲）。

    开关核验、批次登记、正式账写入与审计留痕在同一 ``BEGIN IMMEDIATE`` 事务；
    开关关闭 → AuditSwitchClosed → 整笔回滚 + 409，正式日终账与批次表零新行。
    """
    user = require_dispatcher(authorization)
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")

        # ① 开关落账卡位：与落账同事务、同写锁
        try:
            require_audit_switch_open(conn)
        except AuditSwitchClosed as exc:
            conn.rollback()
            _record_gate_rejection(
                user,
                f"trade_date:{body.trade_date or ''}|period:{body.period_id or ''}",
                {"mouth": "settlements/eod/run",
                 "trade_date": body.trade_date, "period_id": body.period_id},
                exc,
            )
            raise HTTPException(409, str(exc)) from exc

        # ② 解析日终范围（辅读交易日服务/交易日历数据）
        scope = "day"
        if body.period_id is not None:
            per = conn.execute(
                """SELECT dp.id, md.trade_date
                   FROM delivery_periods dp
                   JOIN market_days md ON md.id=dp.market_day_id
                   WHERE dp.id=?""",
                (body.period_id,),
            ).fetchone()
            if not per:
                raise HTTPException(404, "交割时段不存在")
            trade_date = per["trade_date"]
            target_pids = [per["id"]]
            scope = "period"
        elif body.trade_date:
            day = conn.execute(
                "SELECT id FROM market_days WHERE trade_date=?", (body.trade_date,)
            ).fetchone()
            if not day:
                raise HTTPException(404, f"交易日 {body.trade_date} 不存在")
            trade_date = body.trade_date
            target_pids = [
                r["id"]
                for r in conn.execute(
                    """SELECT dp.id FROM delivery_periods dp
                       JOIN market_days md ON md.id=dp.market_day_id
                       WHERE md.trade_date=? ORDER BY dp.hour_start""",
                    (trade_date,),
                ).fetchall()
            ]
        else:
            day = conn.execute(
                "SELECT trade_date FROM market_days ORDER BY trade_date DESC LIMIT 1"
            ).fetchone()
            if not day:
                raise HTTPException(404, "无交易日可执行日终批次")
            trade_date = day["trade_date"]
            target_pids = [
                r["id"]
                for r in conn.execute(
                    """SELECT dp.id FROM delivery_periods dp
                       JOIN market_days md ON md.id=dp.market_day_id
                       WHERE md.trade_date=? ORDER BY dp.hour_start""",
                    (trade_date,),
                ).fetchall()
            ]

        # ③ 逐时段核对封存快照与既有正式账（快照级幂等，防并发/重跑双写）
        plan: list[dict] = []
        skipped_periods: list[dict] = []
        for pid in target_pids:
            sealed = sealed_snapshot_for_period(conn, pid)
            if not sealed:
                skipped_periods.append({"period_id": pid, "reason": "no_sealed_snapshot"})
                continue
            existing = conn.execute(
                """SELECT COUNT(*) c FROM settlement_entries
                   WHERE period_id=? AND entry_kind='formal' AND snapshot_id=?""",
                (pid, sealed["id"]),
            ).fetchone()["c"]
            plan.append({"pid": pid, "sealed": sealed, "existing": int(existing)})

        if not plan:
            raise HTTPException(
                409, f"交易日 {trade_date} 无已封存出清快照，日终批次无可落账内容"
            )

        # ④ 计算计划落账量（读快照段），登记批次卡位记录
        period_detail: list[dict] = []
        planned_rows = 0
        skipped_rows = 0
        energy_total = 0.0
        amount_total = 0.0
        for item in plan:
            sealed = item["sealed"]
            slices = json.loads(sealed["detail_json"]).get("slices") or []
            if item["existing"] > 0:
                skipped_rows += len(slices)
                period_detail.append(
                    {
                        "period_id": item["pid"],
                        "snapshot_id": sealed["id"],
                        "slices": len(slices),
                        "action": "skipped_existing_formal",
                    }
                )
                continue
            for sl in slices:
                energy = float(sl["cleared_mwh"])
                price = float(sealed["marginal_price"])
                planned_rows += 1
                energy_total += energy
                amount_total += _amount(energy, price)
            period_detail.append(
                {
                    "period_id": item["pid"],
                    "snapshot_id": sealed["id"],
                    "slices": len(slices),
                    "action": "posted",
                }
            )

        batch_no = (
            f"EOD-{trade_date.replace('-', '')}-"
            f"{datetime.now().strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        batch_cur = conn.execute(
            """INSERT INTO eod_batches(
                 batch_no,trade_date,scope,period_id,switch_enabled,gate_key,status,
                 period_count,inserted_rows,skipped_rows,total_energy_mwh,total_amount_yuan,
                 detail_json,created_by,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                batch_no,
                trade_date,
                scope,
                body.period_id,
                1,
                AUDIT_GATE_KEY,
                "posted",
                len(plan),
                planned_rows,
                skipped_rows,
                round(energy_total, 4),
                round(amount_total, 2),
                json.dumps(
                    {"periods": period_detail, "skipped_periods": skipped_periods},
                    ensure_ascii=False,
                ),
                user,
                now_iso(),
            ),
        )
        batch_id = batch_cur.lastrowid

        # ⑤ 同事务写入正式日终账（关联批次卡位）
        inserted_rows = 0
        for item in plan:
            if item["existing"] > 0:
                continue
            n, _, _ = _insert_snapshot_slices(
                conn,
                period_id=item["pid"],
                sealed=item["sealed"],
                user=user,
                batch_id=batch_id,
            )
            inserted_rows += n

        write_audit(
            conn,
            user,
            EOD_BATCH_ACTION,
            f"trade_date:{trade_date}",
            {
                "batch_id": batch_id,
                "batch_no": batch_no,
                "inserted_rows": inserted_rows,
                "skipped_rows": skipped_rows,
                "period_count": len(plan),
                "gate_key": AUDIT_GATE_KEY,
            },
        )
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "batch_id": batch_id,
        "batch_no": batch_no,
        "trade_date": trade_date,
        "scope": scope,
        "period_id": body.period_id,
        "status": "posted",
        "switch_enabled": 1,
        "gate_key": AUDIT_GATE_KEY,
        "period_count": len(plan),
        "inserted_rows": inserted_rows,
        "skipped_rows": skipped_rows,
        "total_energy_mwh": round(energy_total, 4),
        "total_amount_yuan": round(amount_total, 2),
        "processed": period_detail,
        "skipped_periods": skipped_periods,
    }
