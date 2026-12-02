"""出清台审计：按动作分组检索、时段留痕与审计总开关（日终总闸）。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher, require_user
from db import (
    AUDIT_GATE_KEY,
    connect,
    get_audit_switch,
    now_iso,
    write_audit,
    write_history,
)

router = APIRouter(tags=["audit"])

_CLEARING_ACTIONS = frozenset(
    {
        "关申报闸",
        "跑出清",
        "封存出清快照",
        "正式结算入账",
        "草案升正",
        "阻塞锁定",
        "正式偏差考核",
        "审计开关切换",
        "日终结算批",
        "日终落账拒止",
    }
)

SWITCH_ACTION = "审计开关切换"
EOD_BATCH_ACTION = "日终结算批"
EOD_REJECT_ACTION = "日终落账拒止"


class AuditSwitchClosed(Exception):
    """审计总开关处于关闭态时尝试日终/正式落账。

    调用方必须在持有写事务的同一连接内抛出/捕获；端点据此回滚整个事务，
    保证正式日终账与批次表都没有新行。
    """


class AuditSwitchIn(BaseModel):
    enabled: bool
    remark: str = ""


def switch_to_dict(row) -> dict:
    """把 audit_switch 单行转成前端/测试消费的真态结构（无任何内存缓存）。"""
    enabled = bool(row is None or row["enabled"] == 1)
    return {
        "enabled": enabled,
        "state": "on" if enabled else "off",
        "label": "开启" if enabled else "关闭",
        "gate_key": AUDIT_GATE_KEY,
        "updated_by": (row["updated_by"] if row is not None else None),
        "updated_at": (row["updated_at"] if row is not None else None),
        "remark": (row["remark"] if row is not None else ""),
    }


def require_audit_switch_open(conn) -> None:
    """开关核验卡位：必须与日终落账共用同一事务连接。

    关闭即抛 ``AuditSwitchClosed``；由写口端点回滚事务。这里只做同事务读，
    配合 ``BEGIN IMMEDIATE`` 写锁，使「切换开关」与「日终落账」串行、
    不存在 check-then-act 窗口（抢卡位双成的根因）。
    """
    row = conn.execute("SELECT enabled FROM audit_switch WHERE id=1").fetchone()
    if row is not None and int(row["enabled"]) == 0:
        raise AuditSwitchClosed(
            f"审计总开关已关闭：{AUDIT_GATE_KEY} 拒绝日终正式账落库"
        )


@router.get("/api/audit/switch")
def get_audit_switch_api(authorization: AuthHeader = None):
    """审计总开关真态（操作审计页开关徽标的唯一数据源）。"""
    require_user(authorization)
    with connect() as conn:
        row = get_audit_switch(conn)
        if row is None:
            # 防御：未播种时按开启兜底并补种子，避免页面读到不存在的状态
            conn.execute(
                "INSERT INTO audit_switch(id,enabled,updated_by,updated_at,remark) "
                "VALUES (1,1,'system',?, '自愈种子')",
                (now_iso(),),
            )
            conn.commit()
            row = get_audit_switch(conn)
    return switch_to_dict(row)


@router.post("/api/audit/switch")
def set_audit_switch(body: AuditSwitchIn, authorization: AuthHeader = None):
    """切换审计总开关；状态变更、change_history 与审计留痕同一事务原子提交。"""
    user = require_dispatcher(authorization)
    conn = connect()
    try:
        # 立即取写锁：与日终落账事务串行，保证切换瞬间的互斥语义
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT enabled FROM audit_switch WHERE id=1").fetchone()
        old_enabled = int(row["enabled"]) if row is not None else 1
        new_enabled = 1 if body.enabled else 0
        conn.execute(
            """INSERT INTO audit_switch(id,enabled,updated_by,updated_at,remark)
               VALUES (1,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 enabled=excluded.enabled,
                 updated_by=excluded.updated_by,
                 updated_at=excluded.updated_at,
                 remark=excluded.remark""",
            (new_enabled, user, now_iso(), body.remark or ""),
        )
        write_history(
            conn, "audit_switch", 1, "enabled", old_enabled, new_enabled, user
        )
        write_audit(
            conn,
            user,
            SWITCH_ACTION,
            "audit_switch:1",
            {
                "from": old_enabled,
                "to": new_enabled,
                "label": "开启" if new_enabled == 1 else "关闭",
                "gate_key": AUDIT_GATE_KEY,
                "remark": body.remark or "",
            },
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    # 回读持久真态返回，杜绝响应与库不一致的「假通」
    with connect() as conn:
        row = get_audit_switch(conn)
    result = switch_to_dict(row)
    result.update({"changed": old_enabled != new_enabled, "from_enabled": bool(old_enabled)})
    return result


def _rows_to_items(rows) -> list[dict]:
    out = []
    for r in rows:
        item = dict(r)
        if item.get("detail_json"):
            # 保持 JSON 字符串，由前端按需解析
            pass
        out.append(item)
    return out


@router.get("/api/audit/logs")
def audit_logs(
    authorization: AuthHeader,
    limit: int = Query(80, ge=1, le=300),
    action: str | None = None,
    actor: str | None = None,
):
    require_user(authorization)
    clauses = ["1=1"]
    params: list = []
    if action:
        clauses.append("action=?")
        params.append(action)
    if actor:
        clauses.append("actor=?")
        params.append(actor)
    sql = (
        "SELECT * FROM audit_logs WHERE "
        + " AND ".join(clauses)
        + " ORDER BY id DESC LIMIT ?"
    )
    params.append(limit)
    with connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"items": _rows_to_items(rows), "filter": {"action": action, "actor": actor}}


@router.get("/api/audit/history")
def change_history(authorization: AuthHeader, table: str | None = None, limit: int = 80):
    require_user(authorization)
    limit = max(1, min(limit, 300))
    with connect() as conn:
        if table:
            rows = conn.execute(
                """SELECT * FROM change_history WHERE table_name=?
                   ORDER BY id DESC LIMIT ?""",
                (table, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM change_history ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return {"items": _rows_to_items(rows), "table": table}


@router.get("/api/audit/clearing_summary")
def clearing_action_summary(authorization: AuthHeader, trade_date: str | None = None):
    """按出清相关动作聚合，供监察页快速浏览。"""
    require_user(authorization)
    with connect() as conn:
        if trade_date:
            periods = conn.execute(
                """SELECT dp.id FROM delivery_periods dp
                   JOIN market_days md ON md.id=dp.market_day_id
                   WHERE md.trade_date=?""",
                (trade_date,),
            ).fetchall()
            if not periods:
                raise HTTPException(404, "交易日无时段")
            period_ids = tuple(p["id"] for p in periods)
            placeholders = ",".join("?" * len(period_ids))
            rows = conn.execute(
                f"""SELECT action, COUNT(*) cnt FROM audit_logs
                    WHERE action IN ({",".join("?"*len(_CLEARING_ACTIONS))})
                    AND (target LIKE 'period:%' AND CAST(substr(target,8) AS INTEGER) IN ({placeholders}))
                    GROUP BY action ORDER BY cnt DESC""",
                (*_CLEARING_ACTIONS, *period_ids),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""SELECT action, COUNT(*) cnt FROM audit_logs
                    WHERE action IN ({",".join("?"*len(_CLEARING_ACTIONS))})
                    GROUP BY action ORDER BY cnt DESC""",
                tuple(_CLEARING_ACTIONS),
            ).fetchall()
    return {"items": [dict(r) for r in rows], "trade_date": trade_date}