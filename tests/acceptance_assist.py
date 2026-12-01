#!/usr/bin/env python3
"""短时协助登录端到端验收：启动真实本地服务，走完整 HTTP 接口。

重点验证题目要求的两组情形：
1. 先后到场的两个人同用一台终端：终端在协助确认时核验到的始终是协助单绑定的
   学员；后一位的普通登录先就座时，前一位的确认被安全拒绝且后一位不被挤出，
   后一位签退后前一位仍能完成本人就座；确认一次性，签退后不可复用。
2. 工作人员先确认、随后变更授予资格（名册停用 / 站点撤回 / 复核授权撤销）：
   终端按实际生效阶段拒绝，协助单被收回，站点可以撤回授权，之后可以重新办理。

运行：
    PYTHONPATH=. python3 -B tests/acceptance_assist.py
夹具均为虚构。
"""

from __future__ import annotations

import json
import selectors
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from lessonpass.client import Client
from lessonpass.protocol import Problem

from acceptance import prepare
from support import FIXTURE, PASSWORDS, PIN, SITE


def check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def expect_error(client: Client, code: str, action: str, **payload) -> Problem:
    try:
        client.call(action, **payload)
    except Problem as error:
        check(error.code == code, f"{action} 期望 {code}，实际 {error.code}")
        return error
    raise RuntimeError(f"{action} 应当被 {code} 拒绝，但请求成功")


def activate(device: Client, clerk: Client, reviewer: Client, terminal: dict, member: dict, pin: str) -> None:
    request = clerk.call(
        "permits/create", site=terminal["site"], member_id=member["member_id"],
        terminal_id=terminal["terminal_id"], kind="initial", reason="验收建档",
    )
    voucher = reviewer.call(
        "permits/approve", site=terminal["site"], permit_id=request["permit_id"],
    )
    device.call(
        "member/collect", code=voucher["pickup_code"], badge=member["badge"], next_pin=pin,
    )


def normal_login(device: Client, member: dict, pin: str) -> Client:
    challenge = device.call("member/begin")["challenge"]
    result = device.call(
        "member/login", challenge=challenge, badge=member["badge"], pin=pin,
    )
    return device.at_terminal(device.credentials.terminal, result["member_session"])


def assist_cycle(clerk: Client, reviewer: Client, device: Client, terminal: dict,
                 member: dict, *, reason: str = "本人到场协助") -> dict:
    case = clerk.call(
        "assist/request", site=terminal["site"], terminal_id=terminal["terminal_id"],
        badge=member["badge"], reason=reason,
    )
    approved = reviewer.call("assist/approve", site=terminal["site"], assist_id=case["assist_id"])
    check(approved["state"] == "approved", "协助单复核后未进入 approved")
    confirmed = device.call("assist/confirm", badge=member["badge"])
    check(confirmed["member_id"] == member["member_id"], "终端确认核验到错误的学员")
    return {"case": approved, "confirmed": confirmed}


def exercise(api: Client, fixture: dict) -> dict:
    owner, clerk, reviewer = prepare(api, fixture)
    terminal = owner.call("terminals/provision", site=SITE, label=fixture["terminal_label"])
    device = api.at_terminal(terminal["terminal_secret"])

    enrollment = reviewer.call("intake/import", site=SITE, entries=fixture["learners"])
    first, second = [item["member"] for item in enrollment["entries"]]
    # 两位学员都是持有个人口令的本站学员；建档领用期间终端没有席位。
    activate(device, clerk, reviewer, terminal, first, PIN)
    activate(device, clerk, reviewer, terminal, second, "271946")
    reviewer.call(
        "assist/enroll", site=SITE, member_id=first["member_id"],
        reason="难以独立输入六位口令，登记接受协助",
    )

    report: dict = {}

    # ---------- 场景一：两人先后到场、同用一台终端 ----------
    case_a = clerk.call(
        "assist/request", site=SITE, terminal_id=terminal["terminal_id"],
        badge=first["badge"], reason="阿甲本人到场",
    )
    reviewer.call("assist/approve", site=SITE, assist_id=case_a["assist_id"])

    # 后一位阿乙先用自己的卡号和口令正常登录。
    seat_b = normal_login(device, second, "271946")
    profile_b = seat_b.call("member/profile")
    check(profile_b["member_id"] == second["member_id"], "后一位普通登录身份错误")

    # 阿甲在同一终端完成协助确认：终端被阿乙占用，必须安全拒绝。
    expect_error(device, "terminal_occupied", "assist/confirm", badge=first["badge"])
    check(
        seat_b.call("member/profile")["member_id"] == second["member_id"],
        "后一位学员被前一位的协助确认挤出",
    )
    pending = clerk.call("assist/list", site=SITE, state="approved")["assists"]
    check(any(item["assist_id"] == case_a["assist_id"] for item in pending),
          "前一位的待确认资格被失败的确认消耗或继承")

    # 阿乙正常签退，终端空出；阿甲的同一次确认现在完成，终端核验到阿甲。
    seat_b.call("member/logout")
    confirmed_a = device.call("assist/confirm", badge=first["badge"])
    check(confirmed_a["member_id"] == first["member_id"], "终端真正核验到的不是阿甲")
    seat_a = device.at_terminal(device.credentials.terminal, confirmed_a["member_session"])
    profile_a = seat_a.call("member/profile")
    check(profile_a["member_id"] == first["member_id"] and profile_a["display_name"] == first["display_name"],
          "协助席位的学员身份与协助单绑定不一致")

    # 正常签退后，这次确认不能再等待下一场。
    seat_a.call("member/logout")
    expect_error(device, "identity_unavailable", "assist/confirm", badge=first["badge"])
    report["scenario_same_terminal_two_people"] = {
        "first_badge": first["badge"],
        "second_badge": second["badge"],
        "terminal_authenticated_member": profile_a["member_id"],
        "terminal_authenticated_name": profile_a["display_name"],
        "second_kept_seat_while_first_waited": True,
        "failed_confirm_did_not_consume_pending": True,
        "confirmation_one_time_after_signout": True,
        "second_normal_login_still_available": True,
    }

    # 阿乙的普通登录方式与正常席位时间不受协助功能影响。
    seat_b2 = normal_login(device, second, "271946")
    check(seat_b2.call("member/profile")["member_id"] == second["member_id"],
          "持有个人口令的学员原有登录方式受损")
    seat_b2.call("member/logout")

    # ---------- 场景二：先确认，后变更授予资格 ----------
    third = reviewer.call(
        "intake/import", site=SITE, entries=[{"reference": "sheet-03", "name": "小禾"}],
    )["entries"][0]["member"]
    activate(device, clerk, reviewer, terminal, third, "384726")
    reviewer.call(
        "assist/enroll", site=SITE, member_id=third["member_id"], reason="资格变更验证",
    )
    case_c = clerk.call(
        "assist/request", site=SITE, terminal_id=terminal["terminal_id"],
        badge=third["badge"], reason="工作人员先确认",
    )
    reviewer.call("assist/approve", site=SITE, assist_id=case_c["assist_id"])

    # 2a. 读到一半之前名册被停用（这里发生在终端确认前）：授权变更即时生效。
    reviewer.call(
        "roster/availability", site=SITE, member_id=third["member_id"], enabled=False,
    )
    expect_error(device, "identity_unavailable", "assist/confirm", badge=third["badge"])
    state_c = clerk.call("assist/get", site=SITE, assist_id=case_c["assist_id"])
    check(state_c["state"] == "cancelled",
          f"名册停用后协助单应为 cancelled，实际 {state_c['state']}")
    status = reviewer.call("terminals/status", site=SITE, terminal_id=terminal["terminal_id"])
    check(not status["occupied"], "撤回资格后终端不应残留席位")

    # 站点恢复名册资格后可以重新办理并就座。
    reviewer.call(
        "roster/availability", site=SITE, member_id=third["member_id"], enabled=True,
    )
    retry_c = assist_cycle(clerk, reviewer, device, terminal, third, reason="名册恢复后重新办理")
    retry_seat = device.at_terminal(device.credentials.terminal, retry_c["confirmed"]["member_session"])
    check(retry_seat.call("member/profile")["member_id"] == third["member_id"],
          "资格恢复后重新办理的身份错误")
    retry_seat.call("member/logout")

    # 2b. 站点用 assist/cancel 直接撤回已批准授权，之后同样可以重新办理。
    case_d = clerk.call(
        "assist/request", site=SITE, terminal_id=terminal["terminal_id"],
        badge=third["badge"], reason="站点撤回验证",
    )
    reviewer.call("assist/approve", site=SITE, assist_id=case_d["assist_id"])
    withdrawn = reviewer.call("assist/cancel", site=SITE, assist_id=case_d["assist_id"])
    check(withdrawn["state"] == "cancelled", "站点撤回未生效")
    expect_error(device, "identity_unavailable", "assist/confirm", badge=third["badge"])
    re_d = assist_cycle(clerk, reviewer, device, terminal, third, reason="撤回后重新办理")
    re_seat = device.at_terminal(device.credentials.terminal, re_d["confirmed"]["member_session"])
    re_seat.call("member/logout")

    # 2c. 现场复核员授权提前撤销：待确认单收回；恢复授权后可重新办理。
    fourth = reviewer.call(
        "intake/import", site=SITE, entries=[{"reference": "sheet-04", "name": "小禾"}],
    )["entries"][0]["member"]
    activate(device, clerk, reviewer, terminal, fourth, "495837")
    reviewer.call(
        "assist/enroll", site=SITE, member_id=fourth["member_id"], reason="复核授权验证",
    )
    case_e = clerk.call(
        "assist/request", site=SITE, terminal_id=terminal["terminal_id"],
        badge=fourth["badge"], reason="复核员将被撤销授权",
    )
    reviewer.call("assist/approve", site=SITE, assist_id=case_e["assist_id"])
    owner.call("staff/unassign", site=SITE, username="review01")
    expect_error(device, "identity_unavailable", "assist/confirm", badge=fourth["badge"])
    check(
        clerk.call("assist/get", site=SITE, assist_id=case_e["assist_id"])["state"] == "cancelled",
        "复核授权撤销后待确认协助单未收回",
    )
    owner.call("staff/assign", site=SITE, username="review01", role="reviewer")
    fresh_review_secret = Client(int(api.port)).call(
        "staff/login", username="review01", password=PASSWORDS["review01"],
    )["staff_session"]
    fresh_reviewer = api.as_staff(fresh_review_secret)
    re_e = assist_cycle(clerk, fresh_reviewer, device, terminal, fourth, reason="复核授权恢复后办理")
    re_e_seat = device.at_terminal(device.credentials.terminal, re_e["confirmed"]["member_session"])
    check(re_e_seat.call("member/profile")["member_id"] == fourth["member_id"],
          "复核授权恢复后重新办理身份错误")
    re_e_seat.call("member/logout")

    # 办理结果可查：审计中能看到完整协助轨迹且不含任何口令/密钥。
    events = owner.call("audit/list", site=SITE, subject=third["member_id"])["events"]
    actions = [event["action"] for event in events]
    for action in ("assist_enrolled", "assist_requested", "assist_approved",
                   "assist_cancelled", "assist_confirmed"):
        check(action in actions, f"审计缺少 {action}")
    audit_blob = json.dumps(events, ensure_ascii=False)
    for secret in (PIN, "271946", "384726", "495837"):
        check(secret not in audit_blob, "审计明细中出现了数字口令")

    report["scenario_revoke_and_reprocess"] = {
        "roster_disable_revokes_pending": True,
        "terminal_denied_after_change": True,
        "reprocess_after_roster_restore": True,
        "site_cancel_revokes_approved": True,
        "reprocess_after_site_cancel": True,
        "reviewer_removal_revokes_pending": True,
        "reprocess_after_reviewer_restore": True,
        "audit_trail_actions": actions,
    }
    report["all_checks_passed"] = True
    return report


def main() -> None:
    fixtures = json.loads(FIXTURE.read_text(encoding="utf-8"))
    with TemporaryDirectory() as directory:
        root = Path(directory)
        base = [
            sys.executable, "-B", "-m", "lessonpass",
            "--db", str(root / "lesson.sqlite"),
            "--key", str(root / "service.pepper"),
        ]
        subprocess.run(
            [*base, "init", "--owner", "owner", "--name", "值班运维", "--password-stdin"],
            input=PASSWORDS["owner"] + "\n", text=True, check=True, capture_output=True, timeout=10,
        )
        worker = subprocess.Popen([*base, "serve", "--port", "0"], stdout=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(worker.stdout, selectors.EVENT_READ)
                if not selector.select(8):
                    raise TimeoutError("服务未能及时启动")
                binding = worker.stdout.readline().strip()
            host, _, port = binding.partition(":")
            check(host == "127.0.0.1" and port.isdecimal(), "服务未在回环地址启动")
            print(json.dumps(exercise(Client(int(port)), fixtures), ensure_ascii=False, indent=2))
        finally:
            worker.terminate()
            try:
                worker.wait(6)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
            worker.stdout.close()


if __name__ == "__main__":
    main()
