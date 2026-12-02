"""gridclear-bugfix-15 失败测乙：操作审计页不得把「关闭」的审计开关显示成「开启」。

开关假通（mirage）与关闸落账是两类独立缺陷，本分文件只盯真态显示链路：

1. API 真态：POST 切换响应、随后 GET、全新客户端 GET、以及第三方直连改库后
   的 GET，都必须反映持久化的关闭态 —— 禁止任何内存默认值/缓存假通；
2. 审计留痕：操作审计页的数据源 ``/api/audit/logs`` 必须含「审计开关切换」
   动作与 from/to 明细；
3. 页面契约：``frontend/js/views/audit_view.js`` 必须绑定接口真态渲染
   「开启/关闭」，``api.js`` / ``app.js`` 必须走真实开关接口并在服务端确认后
   刷新，禁止硬编码开启、禁止前端乐观假亮（含旧的 ledgerRows 缓存升正雷）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
GATE_KEY = "开关落账卡位"


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b15_mirage.db")
    init_db()
    yield


def _client() -> TestClient:
    return TestClient(app)


def _auth(c: TestClient, username: str = "dispatcher", password: str = "grid123") -> dict:
    r = c.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def _read(rel: str) -> str:
    return (FRONTEND / rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# API 真态：关闭必须一路读到关闭
# ---------------------------------------------------------------------------


def test_b15_mirage_01_post_off_response_already_reports_closed():
    c = _client()
    h = _auth(c)
    r = c.post("/api/audit/switch", headers=h, json={"enabled": False})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is False
    assert body["label"] == "关闭"
    assert body["state"] == "off"
    assert body["gate_key"] == GATE_KEY


def test_b15_mirage_02_get_after_off_is_off_via_new_client():
    c = _client()
    h = _auth(c)
    assert c.post("/api/audit/switch", headers=h, json={"enabled": False}).status_code == 200

    assert c.get("/api/audit/switch", headers=h).json()["enabled"] is False

    c2 = _client()
    h2 = _auth(c2)
    got = c2.get("/api/audit/switch", headers=h2)
    assert got.status_code == 200
    assert got.json()["enabled"] is False
    assert got.json()["label"] == "关闭"


def test_b15_mirage_03_external_db_flip_is_visible_no_cache_mirage():
    """模拟另一会话/运维直接改库：读接口不得返回缓存的「开启」假象。"""
    c = _client()
    h = _auth(c)
    assert c.get("/api/audit/switch", headers=h).json()["enabled"] is True

    with connect() as conn:
        conn.execute("UPDATE audit_switch SET enabled=0 WHERE id=1")
        conn.commit()

    got = c.get("/api/audit/switch", headers=h)
    assert got.status_code == 200, got.text
    assert got.json()["enabled"] is False
    assert got.json()["label"] == "关闭"


def test_b15_mirage_04_switch_change_appears_in_audit_feed():
    c = _client()
    h = _auth(c)
    r = c.post(
        "/api/audit/switch",
        headers=h,
        json={"enabled": False, "remark": "监察页核对关闸"},
    )
    assert r.status_code == 200

    logs = c.get("/api/audit/logs", headers=h, params={"action": "审计开关切换"}).json()
    items = logs["items"]
    assert items, "操作审计页数据源必须包含开关切换记录"
    top = items[0]
    assert top["action"] == "审计开关切换"
    assert top["target"] == "audit_switch:1"
    detail = json.loads(top["detail_json"])
    assert detail["from"] == 1
    assert detail["to"] == 0
    assert detail["gate_key"] == GATE_KEY


def test_b15_mirage_05_switch_state_endpoint_is_data_source_for_audit_page():
    """审计页同时消费开关真态与审计流；两个数据源都要鉴权可用。"""
    c = _client()
    h = _auth(c)
    sw = c.get("/api/audit/switch", headers=h)
    feed = c.get("/api/audit/logs", headers=h)
    assert sw.status_code == 200
    assert feed.status_code == 200
    assert isinstance(feed.json()["items"], list)


# ---------------------------------------------------------------------------
# 页面契约：操作审计页必须渲染真态，而不是把关闭画成开启
# ---------------------------------------------------------------------------


def test_b15_mirage_06_audit_view_asset_served_with_switch_panel():
    c = _client()
    r = c.get("/static/js/views/audit_view.js")
    assert r.status_code == 200, r.text[:200]
    text = r.text
    assert "audit-switch-state" in text
    assert "审计总开关" in text
    assert GATE_KEY in text or "日终" in text


def test_b15_mirage_07_audit_view_binds_enabled_truth_not_hardcoded_on():
    """页面状态徽标必须由 auditSwitch.enabled 三元驱动（关→关闭，开→开启）。"""
    text = _read("js/views/audit_view.js")
    assert 'data-testid="audit-switch-state"' in text
    # 关键渲染表达式：真态驱动文案
    assert "auditSwitch.enabled ? '开启' : '关闭'" in text
    # 切换动作必须接到 setup 暴露的方法
    assert "toggleAuditSwitch" in text
    # 关闭态必须有醒目的 off 样式钩子，禁止无条件 on 样式
    assert "audit-switch-panel" in text
    assert ":class" in text and "off" in text


def test_b15_mirage_08_api_client_exposes_switch_and_eod_contract():
    text = _read("js/api.js")
    assert '"/api/audit/switch"' in text
    assert "auditSwitch" in text
    assert "setAuditSwitch" in text
    # POST 切换必须带 enabled 体
    assert "method: \"POST\"" in text and "/api/audit/switch" in text
    assert "eodBatches" in text
    assert "runEod" in text
    assert "/api/settlements/eod/batches" in text
    assert "/api/settlements/eod/run" in text


def test_b15_mirage_09_app_wires_switch_loader_toggle_from_server_truth():
    text = _read("js/app.js")
    # 真态 ref 初始为 null（未加载不得显示开启）
    assert "const auditSwitch = ref(null)" in text
    assert "async function loadAuditSwitch()" in text
    assert "async function toggleAuditSwitch(next)" in text
    # 切换必须先请求服务端，再以服务端真态刷新
    toggle_start = text.index("async function toggleAuditSwitch")
    toggle_body = text[toggle_start : toggle_start + 1200]
    assert "await api.setAuditSwitch(next" in toggle_body
    assert "await loadAuditSwitch()" in toggle_body
    # 切换结果必须以服务端返回真态落 ref，禁止本地先翻转
    assert "auditSwitch.value = data" in toggle_body
    # 旧埋雷：前端虚构 ledgerRows 乐观升正必须移除
    assert "ledgerRows" not in text
    # refreshAll 必须装载开关与批次
    refresh_start = text.index("async function refreshAll()")
    refresh_body = text[refresh_start : refresh_start + 1200]
    assert "loadAuditSwitch()" in refresh_body
    assert "loadEodBatches()" in refresh_body


def test_b15_mirage_10_settlement_calendar_board_pages_consume_switch_or_batches():
    """五页联动契约：结算流水/交易日历消费日终批次与开关，看板展示总闸。"""
    ledger = _read("js/views/settlement_ledger.js")
    assert "eodBatches" in ledger
    assert "doRunEod" in ledger
    assert "auditSwitch" in ledger
    assert 'data-testid="eod-batch-panel"' in ledger

    calendar = _read("js/views/calendar_view.js")
    assert "eodBatches" in calendar

    board = _read("js/views/clearing_board.js")
    assert "tab===0" in board  # 出清看板视图本体仍在
    app_js = _read("js/app.js")
    assert "审计总闸" in app_js  # boardKpis 中携带开关真态


def test_b15_mirage_11_spa_shell_served():
    c = _client()
    r = c.get("/")
    assert r.status_code == 200
    assert 'id="app"' in r.text
    assert "/static/js/app.js" in r.text
