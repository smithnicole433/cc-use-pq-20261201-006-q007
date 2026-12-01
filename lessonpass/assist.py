"""本人到场的短时协助登录。

学员持有本人卡号但难以独立输入六位数字口令时，值班员凭卡号发起第一次人工
确认，另一名有权复核员独立核验“同一个人 + 指定终端”后完成第二次确认；学员
随后只能在被绑定的终端凭本人卡号完成最终确认，系统开出属于该学员的普通限时
席位。协助单与终端、学员、名册/登记/终端修订号以及复核员授权绑定，任何资格
或授权变更都会在对应生效阶段收回待确认资格或结束协助席位。
"""

from __future__ import annotations

from sqlite3 import Row

from . import audit, crypto, sessions, throttle
from .protocol import (
    conflict, expired, forbidden, invalid, missing, throttled, unauthenticated,
)
from .sessions import StaffActor, TerminalActor
from .storage import Transaction

REQUEST_AGE = 30 * 60
CONFIRM_AGE = 10 * 60

ENROLLMENT_VIEW = (
    "member_id", "site", "enabled", "revision", "reason",
    "registered_by", "created_at", "updated_at",
)

CASE_VIEW = (
    "assist_id", "member_id", "badge", "site", "terminal_id",
    "terminal_revision", "registration_revision", "enrollment_revision",
    "member_epoch", "reason", "requested_by", "reviewed_by", "state",
    "seat_receipt", "created_at", "expires_at", "approved_at",
    "confirmed_at", "updated_at",
)

STATE_FILTER = {
    "requested": "state='requested' AND expires_at>?",
    "approved": "state='approved' AND expires_at>?",
    "expired": "(state='expired' OR (state IN ('requested','approved') AND expires_at<=?))",
    "cancelled": "state='cancelled'",
    "confirmed": "state='confirmed'",
}


def resolve_identifier(
    assist_id: str, case_id: str, request_id: str, record_id: str, action: str,
) -> str:
    for value in (assist_id, case_id, request_id, record_id):
        if value:
            return value
    raise invalid(f"缺少{action}编号")


def fetch_enrollment(tx: Transaction, site: str, member_id: str) -> Row:
    row = tx.one(
        "SELECT * FROM assist_enrollment WHERE site=? AND member_id=?",
        (site, member_id),
    )
    if row is None:
        raise missing("协助登记")
    return row


def enrollment_view(row: Row) -> dict:
    return {
        "member_id": row["member_id"],
        "site": row["site"],
        "enabled": bool(row["enabled"]),
        "revision": row["revision"],
        "reason": row["reason"],
        "registered_by": row["registered_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def fetch_case(tx: Transaction, site: str, assist_id: str) -> Row:
    row = tx.one("SELECT * FROM assist_case WHERE site=? AND assist_id=?", (site, assist_id))
    if row is None:
        raise missing("协助办理记录")
    return row


def seat_status(tx: Transaction, receipt: str | None) -> dict | None:
    if not receipt:
        return None
    row = tx.one(
        "SELECT receipt, ended_at, end_reason, expires_at FROM member_session WHERE receipt=?",
        (receipt,),
    )
    if row is None:
        return None
    return {
        "receipt": row["receipt"],
        "occupied": row["ended_at"] is None,
        "end_reason": row["end_reason"],
        "expires_at": row["expires_at"],
    }


def read_case(tx: Transaction, row: Row) -> dict:
    view = {key: row[key] for key in CASE_VIEW}
    view["seat"] = seat_status(tx, row["seat_receipt"]) if row["state"] == "confirmed" else None
    return view


def transition(tx: Transaction, row: Row, state: str, *, actor: str, cause: str) -> None:
    tx.execute(
        "UPDATE assist_case SET state=?, updated_at=? WHERE assist_id=?",
        (state, tx.now, row["assist_id"]),
    )
    audit.record(
        tx, "assist_" + state, actor=actor, subject=row["member_id"], site=row["site"],
        detail={"cause": cause, "assist_id": row["assist_id"], "terminal_id": row["terminal_id"]},
    )


def mark_expired(tx: Transaction, row: Row) -> bool:
    if row["state"] == "expired":
        return True
    if row["state"] in {"requested", "approved"} and row["expires_at"] <= tx.now:
        transition(tx, row, "expired", actor="system", cause="deadline")
        return True
    return False


def expire_pending(tx: Transaction, *, batch: int) -> int:
    rows = tx.rows(
        "SELECT * FROM assist_case WHERE state IN ('requested','approved') AND expires_at<=? "
        "ORDER BY expires_at, assist_id LIMIT ?",
        (tx.now, batch),
    )
    for row in rows:
        mark_expired(tx, row)
    return len(rows)


def cancel_open(
    tx: Transaction,
    reason: str,
    *,
    actor: str,
    site: str | None = None,
    terminal_id: str | None = None,
    member_id: str | None = None,
    staff_at_site: str | None = None,
) -> int:
    """按生效范围收回所有仍在等待确认的协助单。范围全部为空时收回全站/全库待办
    （仅备份隔离等系统场景使用）。"""
    conditions = ["state IN ('requested','approved')"]
    args: list = []
    for column, value in (("site", site), ("terminal_id", terminal_id), ("member_id", member_id)):
        if value is not None:
            conditions.append(column + "=?")
            args.append(value)
    if staff_at_site is not None:
        conditions.append("(requested_by=? OR reviewed_by=?)")
        args.extend((staff_at_site, staff_at_site))
    rows = tx.rows(
        "SELECT * FROM assist_case WHERE " + " AND ".join(conditions)
        + " ORDER BY created_at, assist_id",
        tuple(args),
    )
    cancelled = 0
    for row in rows:
        if not mark_expired(tx, row):
            transition(tx, row, "cancelled", actor=actor, cause=reason)
            cancelled += 1
    return cancelled


def end_reviewer_seats(
    tx: Transaction, reviewer: str, reason: str, *, site: str | None = None,
) -> int:
    """结束由指定复核员第二次确认、且仍在占用的协助席位。

    通过 seat_receipt 与 member_session 精确对接：只有这张协助单开出的、尚未结束
    的那个席位会被结束，绝不会按终端号误杀继任学员的普通席位。
    """
    conditions = [
        "ac.reviewed_by=?", "ac.state='confirmed'", "ms.ended_at IS NULL",
    ]
    args: list = [reviewer]
    if site is not None:
        conditions.append("ac.site=?")
        args.append(site)
    rows = tx.rows(
        "SELECT ac.assist_id, ac.member_id, ac.site, ac.terminal_id, ac.seat_receipt "
        "FROM assist_case AS ac "
        "JOIN member_session AS ms ON ms.receipt=ac.seat_receipt "
        "WHERE " + " AND ".join(conditions),
        tuple(args),
    )
    ended = 0
    for row in rows:
        ended += sessions.close_seats(tx, reason, terminal_id=row["terminal_id"])
    return ended


def get_registration(tx: Transaction, site: str, member_id: str) -> Row | None:
    return tx.one(
        "SELECT r.*, m.epoch, m.held, m.display_name, m.badge AS member_badge "
        "FROM registration AS r JOIN member AS m USING(member_id) "
        "WHERE r.site=? AND r.member_id=?",
        (site, member_id),
    )


def resolve_member(tx: Transaction, *, badge: str | None, member_id: str | None) -> Row | None:
    if badge is not None and member_id is not None:
        raise invalid("学员卡号与学员编号只能提供其一")
    if badge is None and member_id is None:
        raise invalid("缺少本人学员卡号")
    if badge is not None:
        return tx.one("SELECT * FROM member WHERE badge=?", (badge,))
    return tx.one("SELECT * FROM member WHERE member_id=?", (member_id,))


def grant_problem(tx: Transaction, case: Row) -> str | None:
    """在批准与终端确认两个时点重新核验身份保护条件。返回失效原因；None 表示仍有效。"""
    member = tx.one("SELECT * FROM member WHERE member_id=?", (case["member_id"],))
    if member is None or member["badge"] != case["badge"]:
        return "identity_changed"
    if member["held"]:
        return "credential_held"
    if member["epoch"] != case["member_epoch"]:
        return "credential_changed"
    registration = tx.one(
        "SELECT enabled, revision FROM registration WHERE member_id=? AND site=?",
        (case["member_id"], case["site"]),
    )
    if registration is None or not registration["enabled"] \
            or registration["revision"] != case["registration_revision"]:
        return "registration_changed"
    enrollment = tx.one(
        "SELECT enabled, revision FROM assist_enrollment WHERE member_id=? AND site=?",
        (case["member_id"], case["site"]),
    )
    if enrollment is None or not enrollment["enabled"] \
            or enrollment["revision"] != case["enrollment_revision"]:
        return "enrollment_changed"
    terminal = tx.one(
        "SELECT t.enabled AS terminal_enabled, t.revision AS terminal_revision, "
        "s.enabled AS site_enabled "
        "FROM terminal AS t JOIN site AS s ON s.code=t.site WHERE t.terminal_id=?",
        (case["terminal_id"],),
    )
    if terminal is None or not terminal["terminal_enabled"] or not terminal["site_enabled"] \
            or terminal["terminal_revision"] != case["terminal_revision"]:
        return "terminal_changed"
    if case["state"] == "approved" and case["reviewed_by"] is not None:
        reviewer = tx.one(
            "SELECT u.enabled AS staff_enabled, "
            "(SELECT a.role FROM staff_assignment AS a JOIN site AS s ON s.code=a.site "
            " WHERE a.username=u.username AND a.site=? AND s.enabled=1) AS role "
            "FROM staff AS u WHERE u.username=?",
            (case["site"], case["reviewed_by"]),
        )
        if reviewer is None or not reviewer["staff_enabled"] or reviewer["role"] != "reviewer":
            return "reviewer_revoked"
    return None


def enroll(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    reason: str,
    member_id: str | None = None,
    badge: str | None = None,
) -> dict:
    actor.role(tx, site, "reviewer")
    member = resolve_member(tx, badge=badge, member_id=member_id)
    if member is None:
        raise missing("学员")
    member_id = member["member_id"]
    registration = get_registration(tx, site, member_id)
    if registration is None:
        raise missing("学员")
    existing = tx.one(
        "SELECT * FROM assist_enrollment WHERE member_id=? AND site=?", (member_id, site),
    )
    if existing is None:
        tx.execute(
            "INSERT INTO assist_enrollment(member_id, site, enabled, revision, reason, "
            "registered_by, created_at, updated_at) VALUES (?, ?, 1, 1, ?, ?, ?, ?)",
            (member_id, site, reason, actor.username, tx.now, tx.now),
        )
        audit.record(
            tx, "assist_enrolled", actor=actor.username, subject=member_id, site=site,
            detail={"revision": 1},
        )
    elif not existing["enabled"]:
        revision = existing["revision"] + 1
        tx.execute(
            "UPDATE assist_enrollment SET enabled=1, revision=?, reason=?, registered_by=?, "
            "updated_at=? WHERE member_id=? AND site=?",
            (revision, reason, actor.username, tx.now, member_id, site),
        )
        audit.record(
            tx, "assist_enrollment_changed", actor=actor.username, subject=member_id, site=site,
            detail={"enabled": True, "revision": revision},
        )
    return enrollment_view(fetch_enrollment(tx, site, member_id))


def set_enrollment(
    tx: Transaction, actor: StaffActor, *, site: str, member_id: str, enabled: bool,
) -> dict:
    actor.role(tx, site, "reviewer")
    row = fetch_enrollment(tx, site, member_id)
    if bool(row["enabled"]) != enabled:
        revision = row["revision"] + 1
        tx.execute(
            "UPDATE assist_enrollment SET enabled=?, revision=?, updated_at=? "
            "WHERE member_id=? AND site=?",
            (int(enabled), revision, tx.now, member_id, site),
        )
        if not enabled:
            cancel_open(
                tx, "assist_enrollment_disabled", actor=actor.username,
                site=site, member_id=member_id,
            )
        audit.record(
            tx, "assist_enrollment_changed", actor=actor.username, subject=member_id, site=site,
            detail={"enabled": enabled, "revision": revision},
        )
    return enrollment_view(fetch_enrollment(tx, site, member_id))


def create_request(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    terminal_id: str,
    reason: str,
    badge: str | None = None,
    member_id: str | None = None,
) -> dict:
    """第一次人工确认：值班员核对学员本人卡号并指定其将使用的终端。"""
    actor.role(tx, site, "clerk")
    member = resolve_member(tx, badge=badge, member_id=member_id)
    if member is None:
        raise missing("学员卡号对应的学员")
    registration = get_registration(tx, site, member["member_id"])
    if registration is None:
        raise missing("学员在本站的名册资格")
    if not registration["enabled"]:
        raise conflict("registration_closed", "学员在本站的名册资格已停用")
    if member["held"]:
        raise conflict("credential_held", "学员持有挂失标识，请先通过补发流程解除")
    if member["epoch"] == 0 or registration["epoch"] == 0:
        raise conflict("credential_missing", "学员尚未设置个人数字口令，请先完成口令领用")
    enrollment = tx.one(
        "SELECT * FROM assist_enrollment WHERE member_id=? AND site=? AND enabled=1",
        (member["member_id"], site),
    )
    if enrollment is None:
        raise conflict("assist_not_enrolled", "该学员尚未登记接受本站协助登录")
    terminal = tx.one(
        "SELECT * FROM terminal WHERE terminal_id=? AND site=? AND enabled=1",
        (terminal_id, site),
    )
    if terminal is None:
        raise missing("可用终端")
    previous = tx.one(
        "SELECT * FROM assist_case WHERE member_id=? AND state IN ('requested','approved')",
        (member["member_id"],),
    )
    if previous and not mark_expired(tx, previous):
        raise conflict("assist_already_open", "学员已有尚未完成的协助办理")
    assist_id = crypto.random_id()
    tx.execute(
        "INSERT INTO assist_case(assist_id, member_id, badge, site, terminal_id, "
        "terminal_revision, registration_revision, enrollment_revision, member_epoch, "
        "reason, requested_by, state, created_at, expires_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'requested', ?, ?, ?)",
        (
            assist_id, member["member_id"], member["badge"], site, terminal_id,
            terminal["revision"], registration["revision"], enrollment["revision"],
            member["epoch"], reason, actor.username, tx.now, tx.now + REQUEST_AGE, tx.now,
        ),
    )
    audit.record(
        tx, "assist_requested", actor=actor.username, subject=member["member_id"], site=site,
        detail={"assist_id": assist_id, "terminal_id": terminal_id},
    )
    return read_case(tx, fetch_case(tx, site, assist_id))


def approve(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    assist_id: str = "",
    case_id: str = "",
    request_id: str = "",
    id: str = "",
) -> dict:
    """第二次人工确认：另一名复核员独立核验同一个人及其终端后批准。"""
    assist_id = resolve_identifier(assist_id, case_id, request_id, id, "协助")
    actor.role(tx, site, "reviewer")
    case = fetch_case(tx, site, assist_id)
    if mark_expired(tx, case):
        raise expired("assist_expired", "协助申请已经过期")
    if case["state"] != "requested":
        raise conflict("assist_not_requested", "协助申请已处理，无法再次复核")
    if case["requested_by"] == actor.username:
        raise conflict("separate_reviewer_required", "经办与复核必须由不同人员完成")
    problem = grant_problem(tx, case)
    if problem is not None:
        # 资格漂移的收回必须随本次拒绝一起提交（Denied 会让事务提交），
        # 避免单据停留在 requested 直到期限届满。
        transition(tx, case, "cancelled", actor=actor.username, cause=problem)
        raise expired("assist_eligibility_changed", "学员资格、协助登记或终端已变更，请重新办理")
    tx.execute(
        "UPDATE assist_case SET state='approved', reviewed_by=?, approved_at=?, "
        "expires_at=?, updated_at=? WHERE assist_id=?",
        (actor.username, tx.now, tx.now + CONFIRM_AGE, tx.now, assist_id),
    )
    audit.record(
        tx, "assist_approved", actor=actor.username, subject=case["member_id"], site=site,
        detail={"assist_id": assist_id},
    )
    return read_case(tx, fetch_case(tx, site, assist_id))


def cancel(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    assist_id: str = "",
    case_id: str = "",
    request_id: str = "",
    id: str = "",
) -> dict:
    assist_id = resolve_identifier(assist_id, case_id, request_id, id, "协助")
    role = actor.role(tx, site, "clerk", "reviewer")
    case = fetch_case(tx, site, assist_id)
    if role == "clerk" and case["requested_by"] != actor.username:
        raise forbidden()
    if mark_expired(tx, case):
        return read_case(tx, fetch_case(tx, site, assist_id))
    if case["state"] == "confirmed":
        raise conflict(
            "assist_already_confirmed",
            "协助已在终端确认就座；结束席位请用 terminals/status 核对后调用 terminals/release",
        )
    if case["state"] != "cancelled":
        transition(tx, case, "cancelled", actor=actor.username, cause="desk_cancelled")
    return read_case(tx, fetch_case(tx, site, assist_id))


def queue(
    tx: Transaction, actor: StaffActor, *, site: str, after: str, limit: int, state: str | None,
) -> dict:
    actor.role(tx, site, "clerk", "reviewer")
    query = "SELECT * FROM assist_case WHERE site=? AND assist_id>?"
    params: list = [site, after]
    if state is not None:
        query += " AND " + STATE_FILTER[state]
        if state in {"requested", "approved", "expired"}:
            params.append(tx.now)
    params.append(limit + 1)
    rows = tx.rows(query + " ORDER BY assist_id LIMIT ?", tuple(params))
    items = []
    for row in rows[:limit]:
        if mark_expired(tx, row) and row["state"] != "expired":
            row = fetch_case(tx, site, row["assist_id"])
        items.append(read_case(tx, row))
    return {"assists": items, "next_after": items[-1]["assist_id"] if len(rows) > limit else None}


def get(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    assist_id: str = "",
    case_id: str = "",
    request_id: str = "",
    id: str = "",
) -> dict:
    assist_id = resolve_identifier(assist_id, case_id, request_id, id, "协助")
    actor.role(tx, site, "clerk", "reviewer")
    case = fetch_case(tx, site, assist_id)
    if mark_expired(tx, case):
        case = fetch_case(tx, site, assist_id)
    return read_case(tx, case)


def reject_confirmation(
    tx: Transaction, terminal: TerminalActor, *, account_subject: str, assist_id: str | None,
) -> None:
    throttle.fail(tx, throttle.MEMBER_TERMINAL, terminal.terminal_id)
    throttle.fail(tx, throttle.MEMBER_ACCOUNT, account_subject)
    audit.record(
        tx, "assist_confirm_rejected", actor=terminal.terminal_id,
        subject=terminal.terminal_id, site=terminal.site, outcome="denied",
        detail={"assist_id": assist_id} if assist_id else {},
    )
    raise unauthenticated()


def confirm(tx: Transaction, terminal: TerminalActor, *, badge: str) -> dict:
    """终端最终确认：只能核验到协助单绑定的那位学员，并为其开出本人席位。"""
    sessions.require_vacant(tx, terminal)
    account_subject = tx.secrets.index("member-account", badge)
    if not throttle.allowed(tx, throttle.MEMBER_TERMINAL, terminal.terminal_id):
        raise throttled()
    if not throttle.allowed(tx, throttle.MEMBER_ACCOUNT, account_subject):
        raise throttled()
    member = tx.one("SELECT * FROM member WHERE badge=?", (badge,))
    case = None
    if member is not None:
        case = tx.one(
            "SELECT * FROM assist_case WHERE terminal_id=? AND member_id=? AND state='approved'",
            (terminal.terminal_id, member["member_id"]),
        )
    if case is None or mark_expired(tx, case):
        reject_confirmation(tx, terminal, account_subject=account_subject,
                           assist_id=case["assist_id"] if case is not None else None)
    problem = grant_problem(tx, case)
    if problem is not None:
        transition(tx, case, "cancelled", actor=terminal.terminal_id, cause=problem)
        reject_confirmation(tx, terminal, account_subject=account_subject,
                            assist_id=case["assist_id"])
    registration = tx.one(
        "SELECT * FROM registration WHERE member_id=? AND site=? AND enabled=1",
        (case["member_id"], terminal.site),
    )
    if registration is None:  # 与 grant_problem 同源的兜底
        transition(tx, case, "cancelled", actor=terminal.terminal_id, cause="registration_changed")
        reject_confirmation(tx, terminal, account_subject=account_subject,
                           assist_id=case["assist_id"])
    result = sessions.issue_member(tx, terminal, member, registration)
    tx.execute(
        "UPDATE assist_case SET state='confirmed', seat_receipt=?, confirmed_at=?, updated_at=? "
        "WHERE assist_id=?",
        (result["receipt"], tx.now, tx.now, case["assist_id"]),
    )
    audit.record(
        tx, "assist_confirmed", actor=terminal.terminal_id, subject=member["member_id"],
        site=terminal.site,
        detail={"assist_id": case["assist_id"], "terminal_id": terminal.terminal_id},
    )
    throttle.clear(tx, throttle.MEMBER_ACCOUNT, account_subject)
    return {**result, "assist_id": case["assist_id"], "assisted": True}
