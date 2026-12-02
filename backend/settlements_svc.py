"""结算流水：正式须已封存快照；草案升正须双审两票齐备。

BUGFIX-11「双审升正卡位」：
- 单票只进影子待审匣（draft 不动、正式零新行）；
- 升正口自行核票，票数计数与升正写正式同事务（BEGIN IMMEDIATE），
  缺票或仅单票则事务整体失败，正式结算表不得出现新行。
"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher, require_user, require_user_role
from db import (
    approval_status,
    begin_immediate,
    connect,
    now_iso,
    sealed_snapshot_for_period,
    write_audit,
)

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


class ApproveIn(BaseModel):
    period_id: int
    note: str = ""


class MissingApproval(HTTPException):
    """双审缺票拒升正：专门标记，供审计只对该因留痕。"""

    def __init__(self, detail: str) -> None:
        super().__init__(409, detail)


def _amount(energy: float, price: float) -> float:
    return round(energy * price, 2)


def _require_approver(authorization: AuthHeader) -> tuple[str, str]:
    """双审投票须写角色，且只读账号不得投票。"""
    user = require_user(authorization)
    role = require_user_role(user)
    if role not in ("dispatcher", "trader"):
        raise HTTPException(403, "只读账号不得参与双审投票")
    return user, role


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
        statuses = {
            pid: approval_status(conn, pid)
            for pid in {r["period_id"] for r in rows}
        }
    items = []
    for r in rows:
        item = dict(r)
        # 页面票数投影来自服务端计票，单票不得刷成已双审
        item["approval"] = statuses[item["period_id"]]
        items.append(item)
    return {"items": items}


@router.get("/api/settlements/pending_review")
def pending_review(authorization: AuthHeader):
    """影子待审匣：单票草案停留在正式结算之外，票齐后才原子迁入。"""
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT se.id AS entry_id, se.period_id, se.unit_code, se.energy_mwh,
                      se.price_yuan_mwh, se.amount_yuan, se.entry_kind,
                      se.created_at, dp.period_code, md.trade_date
               FROM settlement_entries se
               JOIN delivery_periods dp ON dp.id=se.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               WHERE se.entry_kind='draft'
               ORDER BY se.id DESC LIMIT 200"""
        ).fetchall()
        statuses = {
            pid: approval_status(conn, pid)
            for pid in {r["period_id"] for r in rows}
        }
    items = []
    for r in rows:
        item = dict(r)
        item["approval"] = statuses[item["period_id"]]
        items.append(item)
    return {"items": items}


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


@router.post("/api/settlements/approve")
def approve_settlement(body: ApproveIn, authorization: AuthHeader):
    """双审投票：同一审批人限一票；单票仅登记入匣，不触发任何正式写。"""
    user, role = _require_approver(authorization)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (body.period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        existing = conn.execute(
            "SELECT approver FROM settlement_approvals WHERE period_id=? AND approver=?",
            (body.period_id, user),
        ).fetchone()
        if existing:
            raise HTTPException(409, "该审批人已投过此双审，不得重复计票")
        cur = conn.execute(
            """INSERT INTO settlement_approvals(period_id,approver,role,decision,note,created_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(period_id,approver) DO NOTHING""",
            (body.period_id, user, role, "approve", body.note, now_iso()),
        )
        if cur.rowcount == 0:
            conn.rollback()
            raise HTTPException(409, "该审批人已投过此双审，不得重复计票")
        status = approval_status(conn, body.period_id)
        write_audit(
            conn,
            user,
            "双审投票",
            f"period:{body.period_id}",
            {
                "role": role,
                "approved_count": status["approved_count"],
                "dual_approved": status["dual_approved"],
            },
        )
        conn.commit()
    return {
        "period_id": body.period_id,
        "approver": user,
        "role": role,
        "approval": status,
    }


def _promote_locked(conn, period_id: int, user: str) -> dict:
    """票数核验与升正写正式共用同一写事务；缺票则整体失败。"""
    sealed = sealed_snapshot_for_period(conn, period_id)
    if not sealed:
        raise HTTPException(409, "无已封存出清快照，不可升正")

    status = approval_status(conn, period_id)
    if status["approved_count"] < 2:
        raise MissingApproval(
            f"双审未齐（{status['approved_count']}/2 票），禁止升正正式结算草案"
        )
    if not status["dual_approved"]:
        raise MissingApproval("双审两票须跨角色复核通过，当前角色未覆盖")

    drafts = conn.execute(
        """SELECT id, unit_code, energy_mwh, price_yuan_mwh, amount_yuan
           FROM settlement_entries WHERE period_id=? AND entry_kind='draft'""",
        (period_id,),
    ).fetchall()
    if not drafts:
        raise HTTPException(404, "无可升正草案")

    promoted = 0
    for d in drafts:
        conn.execute(
            """UPDATE settlement_entries SET entry_kind='formal', snapshot_id=?, created_by=?
               WHERE id=?""",
            (sealed["id"], user, d["id"]),
        )
        promoted += 1
    write_audit(
        conn,
        user,
        "草案升正",
        f"period:{period_id}",
        {
            "count": promoted,
            "snapshot_id": sealed["id"],
            "approved_count": status["approved_count"],
            "roles": status["roles"],
        },
    )
    return {
        "promoted": promoted,
        "snapshot_id": sealed["id"],
        "approval": status,
    }


@router.post("/api/settlements/promote")
def promote_drafts(body: PromoteIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        begin_immediate(conn)
        try:
            result = _promote_locked(conn, body.period_id, user)
        except HTTPException as exc:
            conn.rollback()
            if isinstance(exc, MissingApproval):
                write_audit(
                    conn,
                    user,
                    "双审缺票拒升正",
                    f"period:{body.period_id}",
                    {"detail": exc.detail},
                )
                conn.commit()
            raise
        conn.commit()
    return result


@router.post("/api/settlements/post_formal")
def post_formal(body: FormalPostIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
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

        inserted = 0
        for sl in slices:
            energy = float(sl["cleared_mwh"])
            price = float(sealed["marginal_price"])
            conn.execute(
                """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
                   amount_yuan,entry_kind,snapshot_id,created_at,created_by)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    body.period_id,
                    sl["unit_code"],
                    energy,
                    price,
                    _amount(energy, price),
                    "formal",
                    sealed["id"],
                    now_iso(),
                    user,
                ),
            )
            inserted += 1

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
            {"inserted": inserted, "snapshot_id": sealed["id"]},
        )
        conn.commit()

    return {
        "inserted": inserted,
        "formal_rows_before": before["c"],
        "formal_rows_after": after["c"],
        "formal_mwh_before": before["e"],
        "formal_mwh_after": after["e"],
        "snapshot_id": sealed["id"],
    }