"""BUGFIX-11 争用：抢「双审升正卡位」不得双成。

双会话并发脚本压双审票数与升正写口：
- 缺票并发升正：全部被拒，正式结算零新行；
- 票齐并发升正：仅一路成功迁入，另一路不得双成；
- 并发投票：同一审批人不得重复计票，票数不因争用放大。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db

pytestmark = pytest.mark.race_gc_b11_approve


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "t.db")
    init_db()
    yield


def _token(c: TestClient, user="dispatcher", password="grid123") -> str:
    return c.post(
        "/api/login", json={"username": user, "password": password}
    ).json()["token"]


def _headers(token: str) -> dict:
    return {"Authorization": "Bearer " + token}


def _sealed_period(c: TestClient, token: str) -> int:
    h = _headers(token)
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    ).json()
    assert (
        c.post(f"/api/snapshots/{run['snapshot_id']}/seal", headers=h).status_code
        == 200
    )
    return pid


def _draft(c: TestClient, token: str, pid: int, unit="U-TH-01", energy=10.0) -> int:
    r = c.post(
        "/api/settlements/draft",
        headers=_headers(token),
        json={
            "period_id": pid,
            "unit_code": unit,
            "energy_mwh": energy,
            "price_yuan_mwh": 300,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _formal_rows(pid: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, unit_code, energy_mwh FROM settlement_entries
               WHERE period_id=? AND entry_kind='formal'""",
            (pid,),
        ).fetchall()
    return [dict(r) for r in rows]


def _draft_rows(pid: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, unit_code FROM settlement_entries
               WHERE period_id=? AND entry_kind='draft'""",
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


def _run_parallel(fn, n: int) -> list:
    barrier = threading.Barrier(n)
    results: list = []
    lock = threading.Lock()

    def worker(i: int):
        barrier.wait()
        try:
            out = fn(i)
        except Exception as exc:  # noqa: BLE001 - 供断言记录并发异常
            out = exc
        with lock:
            results.append(out)

    with ThreadPoolExecutor(max_workers=n) as pool:
        for i in range(n):
            pool.submit(worker, i)
    return results


def _promote_status(token: str, pid: int) -> int:
    c = TestClient(app)
    return c.post(
        "/api/settlements/promote",
        headers=_headers(token),
        json={"period_id": pid},
    ).status_code


def test_race_missing_second_vote_never_double_promotes():
    """缺票升正双成即失败：并发两路均须被拒，正式结算零新行。"""
    c = TestClient(app)
    tok = _token(c)
    pid = _sealed_period(c, tok)
    _draft(c, tok, pid)
    c.post(
        "/api/settlements/approve",
        headers=_headers(tok),
        json={"period_id": pid},
    )

    statuses = _run_parallel(lambda i: _promote_status(tok, pid), 4)
    assert statuses, "并发任务无结果"
    assert all(isinstance(s, int) for s in statuses), statuses
    assert 200 not in statuses
    assert all(s == 409 for s in statuses), statuses
    assert _formal_rows(pid) == []
    assert len(_draft_rows(pid)) == 1
    assert len(_votes(pid)) == 1


def test_race_two_votes_only_one_promotion_succeeds():
    c = TestClient(app)
    tok = _token(c)
    trader_tok = _token(c, "trader", "bid123")
    pid = _sealed_period(c, tok)
    _draft(c, tok, pid)
    _draft(c, tok, pid, unit="U-GAS-04", energy=25.0)
    for t in (tok, trader_tok):
        r = c.post(
            "/api/settlements/approve",
            headers=_headers(t),
            json={"period_id": pid},
        )
        assert r.status_code == 200

    statuses = _run_parallel(lambda i: _promote_status(tok, pid), 6)
    ok = [s for s in statuses if s == 200]
    rejected = [s for s in statuses if s != 200]
    assert len(ok) == 1, f"抢卡位双成：{statuses}"
    assert all(s in (404, 409) for s in rejected), statuses
    assert len(_formal_rows(pid)) == 2
    assert _draft_rows(pid) == []
    # 正式行不得重复灌入
    units = [r["unit_code"] for r in _formal_rows(pid)]
    assert sorted(units) == ["U-GAS-04", "U-TH-01"]


def test_race_vote_counter_not_inflated_by_retries():
    """双审并发脚本压票数：同一审批人反复抢投，票数不得放大。"""
    c = TestClient(app)
    tok = _token(c)
    pid = _sealed_period(c, tok)
    _draft(c, tok, pid)

    def approve(i: int) -> int:
        client = TestClient(app)
        return client.post(
            "/api/settlements/approve",
            headers=_headers(tok),
            json={"period_id": pid},
        ).status_code

    statuses = _run_parallel(approve, 120)
    assert statuses, "并发任务无结果"
    assert all(s in (200, 409) for s in statuses), set(map(str, statuses))
    assert len(_votes(pid)) == 1, f"重复计票：{_votes(pid)}"

    promo = c.post(
        "/api/settlements/promote",
        headers=_headers(tok),
        json={"period_id": pid},
    )
    assert promo.status_code == 409
    assert _formal_rows(pid) == []


def test_race_cross_role_votes_converge_to_dual_approval():
    """两个不同角色反复并发投票，服务端最终恰好两票且可升正。"""
    c = TestClient(app)
    tok = _token(c)
    trader_tok = _token(c, "trader", "bid123")
    pid = _sealed_period(c, tok)
    _draft(c, tok, pid)

    def vote(i: int) -> int:
        client = TestClient(app)
        t = tok if i % 2 == 0 else trader_tok
        return client.post(
            "/api/settlements/approve",
            headers=_headers(t),
            json={"period_id": pid},
        ).status_code

    statuses = _run_parallel(vote, 120)
    assert statuses, "并发任务无结果"
    assert all(s in (200, 409) for s in statuses), set(map(str, statuses))
    roles = {v["role"] for v in _votes(pid)}
    assert roles == {"dispatcher", "trader"}, roles
    assert len(_votes(pid)) == 2

    promo = c.post(
        "/api/settlements/promote",
        headers=_headers(tok),
        json={"period_id": pid},
    )
    assert promo.status_code == 200
    assert promo.json()["approval"]["dual_approved"] is True
    assert len(_formal_rows(pid)) == 1
