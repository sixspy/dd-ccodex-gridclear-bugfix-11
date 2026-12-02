"""BUGFIX-11 乙写法：单票只进影子待审匣，票齐后服务端原子迁入正式。

失败测乙：结算流水页不得把单票刷成「已双审」。本文件只读页面投影
（/api/settlements/ledger 的 approval 投影），并以结算表兜底核对——
页面「已双审」与正式行必须同源，单票不能假通。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "t.db")
    init_db()
    yield


def _auth(c: TestClient, user="dispatcher", password="grid123") -> dict:
    tok = c.post(
        "/api/login", json={"username": user, "password": password}
    ).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _sealed_period(c: TestClient, h: dict) -> int:
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    ).json()
    assert c.post(f"/api/snapshots/{run['snapshot_id']}/seal", headers=h).status_code == 200
    return pid


def _draft(c: TestClient, h: dict, pid: int, unit="U-TH-01", energy=10.0) -> int:
    r = c.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": unit,
            "energy_mwh": energy,
            "price_yuan_mwh": 300,
        },
    )
    assert r.status_code == 200
    return r.json()["id"]


def _approve(c: TestClient, h: dict, pid: int):
    return c.post("/api/settlements/approve", headers=h, json={"period_id": pid})


def _promote(c: TestClient, h: dict, pid: int):
    return c.post("/api/settlements/promote", headers=h, json={"period_id": pid})


def _ledger_item(c: TestClient, h: dict, pid: int) -> dict:
    """结算流水页拿到的一条行投影（逐行带 approval 投影）。"""
    items = c.get("/api/settlements/ledger", headers=h).json()["items"]
    return next(i for i in items if i["period_id"] == pid)


def _formal_rows(pid: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, unit_code, entry_kind FROM settlement_entries
               WHERE period_id=? AND entry_kind='formal'""",
            (pid,),
        ).fetchall()
    return [dict(r) for r in rows]


def _votes(pid: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT approver, role FROM settlement_approvals WHERE period_id=?",
            (pid,),
        ).fetchall()
    return [dict(r) for r in rows]


def test_single_vote_not_shown_as_dual_approved():
    """失败测乙主断言：单票不得被流水页刷成已双审。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _sealed_period(c, h)
    _draft(c, h, pid)

    before = _ledger_item(c, h, pid)
    assert before["approval"]["approved_count"] == 0
    assert before["approval"]["dual_approved"] is False

    assert _approve(c, h, pid).status_code == 200
    after = _ledger_item(c, h, pid)
    assert after["approval"]["approved_count"] == 1
    assert after["approval"]["dual_approved"] is False
    assert after["approval"]["pending_review"] is True
    # 影子匣：正式行仍为零
    assert _formal_rows(pid) == []


def test_pending_review_box_holds_drafts_until_second_vote():
    c = TestClient(app)
    h = _auth(c)
    pid = _sealed_period(c, h)
    ids = [_draft(c, h, pid), _draft(c, h, pid, unit="U-GAS-04", energy=25.0)]

    assert _approve(c, h, pid).status_code == 200

    box = c.get("/api/settlements/pending_review", headers=h).json()["items"]
    mine = [b for b in box if b["period_id"] == pid]
    assert len(mine) == len(ids)
    assert {b["entry_id"] for b in mine} == set(ids)
    assert all(b["approval"]["dual_approved"] is False for b in mine)
    assert all(b["approval"]["approved_count"] == 1 for b in mine)
    assert _formal_rows(pid) == []


def test_second_vote_atomically_moves_shadow_into_formal():
    c = TestClient(app)
    h = _auth(c)
    th = _auth(c, "trader", "bid123")
    pid = _sealed_period(c, h)
    ids = [_draft(c, h, pid), _draft(c, h, pid, unit="U-GAS-04", energy=25.0)]

    assert _approve(c, h, pid).status_code == 200
    assert _approve(c, th, pid).status_code == 200

    promo = _promote(c, h, pid)
    assert promo.status_code == 200
    assert promo.json()["promoted"] == len(ids)
    assert {r["unit_code"] for r in _formal_rows(pid)} == {"U-TH-01", "U-GAS-04"}
    # 迁入后影子匣清空
    box = c.get("/api/settlements/pending_review", headers=h).json()["items"]
    assert [b for b in box if b["period_id"] == pid] == []

    item = _ledger_item(c, h, pid)
    assert item["entry_kind"] == "formal"
    assert item["approval"]["dual_approved"] is True


def test_page_projection_matches_table_truth():
    """页面「已双审」与结算表同源：单票时表内无正式行，页内亦不得标双审。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _sealed_period(c, h)
    _draft(c, h, pid)
    assert _approve(c, h, pid).status_code == 200

    item = _ledger_item(c, h, pid)
    assert item["entry_kind"] == "draft"
    assert item["approval"]["dual_approved"] is False
    assert len(_votes(pid)) == 1
    assert _formal_rows(pid) == []


def test_shadow_box_does_not_leak_formal_flag():
    c = TestClient(app)
    h = _auth(c)
    pid = _sealed_period(c, h)
    _draft(c, h, pid)
    assert _approve(c, h, pid).status_code == 200

    box = c.get("/api/settlements/pending_review", headers=h).json()["items"]
    for b in box:
        if b["period_id"] == pid:
            assert b["entry_kind"] == "draft"
            assert b["approval"]["dual_approved"] is False
