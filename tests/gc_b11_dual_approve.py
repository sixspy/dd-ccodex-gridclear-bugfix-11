"""BUGFIX-11 甲写法：两票核验与升正写正式同事务，缺票即事务失败。

夹具「单票通过却升正结算草案」：在缺第二票时，正式结算表不得出现任何新行。
本文件只盯落账结果（settlement_entries），不靠页面改口。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db, sha_password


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


def _add_user(username: str, password: str, role: str, display: str) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO users(username,password_sha,role,display_name)
               VALUES (?,?,?,?)""",
            (username, sha_password(password), role, display),
        )
        conn.commit()


def _first_period(c: TestClient, h: dict) -> int:
    return c.get("/api/market/periods", headers=h).json()["items"][0]["id"]


def _sealed_period(c: TestClient, h: dict) -> int:
    pid = _first_period(c, h)
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    ).json()
    seal = c.post(f"/api/snapshots/{run['snapshot_id']}/seal", headers=h)
    assert seal.status_code == 200
    return pid


def _draft(c: TestClient, h: dict, pid: int) -> int:
    r = c.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": "U-TH-01",
            "energy_mwh": 10,
            "price_yuan_mwh": 300,
        },
    )
    assert r.status_code == 200
    return r.json()["id"]


def _approve(c: TestClient, h: dict, pid: int):
    return c.post("/api/settlements/approve", headers=h, json={"period_id": pid})


def _promote(c: TestClient, h: dict, pid: int, extra: dict | None = None):
    body = {"period_id": pid}
    if extra:
        body.update(extra)
    return c.post("/api/settlements/promote", headers=h, json=body)


def _rows(pid: int, kind: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, period_id, unit_code, entry_kind, snapshot_id
               FROM settlement_entries WHERE period_id=? AND entry_kind=?""",
            (pid, kind),
        ).fetchall()
    return [dict(r) for r in rows]


def _votes(pid: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT approver, role, decision FROM settlement_approvals WHERE period_id=?",
            (pid,),
        ).fetchall()
    return [dict(r) for r in rows]


def _audit(action: str, target: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_logs WHERE action=? AND target=?", (action, target)
        ).fetchall()
    return [dict(r) for r in rows]


def test_zero_vote_promotion_rejected_no_formal_rows():
    c = TestClient(app)
    h = _auth(c)
    pid = _sealed_period(c, h)
    _draft(c, h, pid)

    r = _promote(c, h, pid)
    assert r.status_code == 409
    assert _rows(pid, "formal") == []
    assert len(_rows(pid, "draft")) == 1
    assert _votes(pid) == []
    # 缺票拒升正须留痕
    assert _audit("双审缺票拒升正", f"period:{pid}")


def test_single_vote_promotion_rejected_and_no_formal_rows():
    """失败测甲：正式结算在缺第二票时出现即判红。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _sealed_period(c, h)
    _draft(c, h, pid)

    assert _approve(c, h, pid).status_code == 200
    promo = _promote(c, h, pid)
    assert promo.status_code == 409
    assert "双审" in promo.json()["detail"]
    assert _rows(pid, "formal") == []
    assert len(_rows(pid, "draft")) == 1
    assert len(_votes(pid)) == 1


def test_two_role_votes_promote_in_same_transaction():
    c = TestClient(app)
    h = _auth(c)
    th = _auth(c, "trader", "bid123")
    pid = _sealed_period(c, h)
    draft_count = 0
    for i in range(2):
        _draft(c, h, pid)
        draft_count += 1

    assert _approve(c, h, pid).status_code == 200
    assert _approve(c, th, pid).status_code == 200

    r = _promote(c, h, pid)
    assert r.status_code == 200
    body = r.json()
    assert body["promoted"] == draft_count
    assert body["approval"]["approved_count"] == 2
    assert body["approval"]["dual_approved"] is True
    assert len(_rows(pid, "formal")) == draft_count
    assert _rows(pid, "draft") == []
    assert _audit("草案升正", f"period:{pid}")


def test_same_user_cannot_cast_second_vote():
    c = TestClient(app)
    h = _auth(c)
    pid = _sealed_period(c, h)
    _draft(c, h, pid)

    assert _approve(c, h, pid).status_code == 200
    dup = _approve(c, h, pid)
    assert dup.status_code == 409
    assert len(_votes(pid)) == 1

    promo = _promote(c, h, pid)
    assert promo.status_code == 409
    assert _rows(pid, "formal") == []


def test_approval_counter_requires_cross_role():
    """两票同角色仍不得升正；补一票跨角色后才放行。"""
    _add_user("dispatcher2", "grid123", "dispatcher", "出清复核席")
    c = TestClient(app)
    h = _auth(c)
    h2 = _auth(c, "dispatcher2", "grid123")
    th = _auth(c, "trader", "bid123")
    pid = _sealed_period(c, h)
    _draft(c, h, pid)

    assert _approve(c, h, pid).status_code == 200
    assert _approve(c, h2, pid).status_code == 200

    same_role = _promote(c, h, pid)
    assert same_role.status_code == 409
    assert "角色" in same_role.json()["detail"]
    assert _rows(pid, "formal") == []

    assert _approve(c, th, pid).status_code == 200
    ok = _promote(c, h, pid)
    assert ok.status_code == 200
    assert ok.json()["approval"]["roles"] == ["dispatcher", "trader"]
    assert _rows(pid, "formal")


def test_client_claimed_approval_cannot_bypass_counter():
    """按钮/客户端自报票数不代表服务端闸门；升正口自行核票。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _sealed_period(c, h)
    _draft(c, h, pid)

    forged = _promote(
        c,
        h,
        pid,
        extra={
            "approved": True,
            "approved_count": 2,
            "dual_approved": True,
            "approvers": ["dispatcher", "trader"],
            "force": True,
        },
    )
    assert forged.status_code == 409
    assert _rows(pid, "formal") == []
    assert len(_rows(pid, "draft")) == 1


def test_votes_for_other_period_do_not_count():
    c = TestClient(app)
    h = _auth(c)
    periods = c.get("/api/market/periods", headers=h).json()["items"]
    pid = _sealed_period(c, h)
    other = next(p["id"] for p in periods if p["id"] != pid)
    _draft(c, h, pid)

    assert _approve(c, h, pid).status_code == 200
    assert _approve(c, _auth(c, "trader", "bid123"), other).status_code == 200

    promo = _promote(c, h, pid)
    assert promo.status_code == 409
    assert _rows(pid, "formal") == []
