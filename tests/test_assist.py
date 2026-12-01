"""短时协助登录（本人到场、两次人工确认、终端最终就座）的验收测试。

覆盖题目要求的两条关键验证：
1. 先后到场的两名学员同用一台终端时，终端核验到的始终是协助单绑定的那位，
   后一位的普通登录不会被挤出，也不会继承前一位的确认；
2. 工作人员先确认、随后变更/撤回授予资格时，终端按实际生效阶段拒绝或结束，
   站点可以撤回授权，之后可以重新办理。
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from lessonpass import assist
from lessonpass.kiosk import Console, Kiosk
from lessonpass.operations import Credentials

from support import (
    NEXT_PIN,
    PIN,
    SITE,
    DeskCase,
    Lab,
    LocalClient,
)


class AssistanceCase(DeskCase):
    """协助办理共享辅助；本身不含 test_ 方法。"""

    def enroll(self, member, site=SITE, reason="学员本人登记接受协助"):
        return self.review.call(
            "assist/enroll", site=site, member_id=member["member_id"], reason=reason,
        )

    def request_assist(self, terminal, member, *, badge=None, reason="值班员核对本人卡号"):
        return self.clerk.call(
            "assist/request",
            site=terminal["site"],
            terminal_id=terminal["terminal_id"],
            badge=badge or member["badge"],
            reason=reason,
        )

    def approve_assist(self, case):
        return self.review.call(
            "assist/approve", site=case["site"], assist_id=case["assist_id"],
        )

    def confirm_assist(self, device, member, *, badge=None):
        return device.call("assist/confirm", badge=badge or member["badge"])

    def seat_client(self, device, result):
        return self.api.at_terminal(device.credentials.terminal, result["member_session"])

    def activated(self, terminal, device, name, pin=PIN):
        """建名册并完成初始口令领用，得到一位持有个人口令的学员（不建立席位）。"""
        member = self.review.call("roster/create", site=terminal["site"], name=name)
        request = self.submit(member, terminal)
        voucher = self.approve(request)
        self.collect(device, member, voucher, pin=pin)
        return member

    def review_client_fresh(self):
        secret = Lab.login(self.api, "review01")
        return self.api.as_staff(secret)


class AssistanceHappyPath(AssistanceCase):
    def test_full_flow_two_manual_confirmations_seat_and_queryable_result(self):
        terminal, device = self.terminal()
        member = self.activated(terminal, device, "小禾")

        enrollment = self.enroll(member)
        self.assertTrue(enrollment["enabled"])
        self.assertEqual(1, enrollment["revision"])

        # 协助登记属于复核权限，值班员（经办员）不能登记。
        self.error(
            "outside_scope", self.clerk, "assist/enroll",
            site=SITE, member_id=member["member_id"], reason="越权登记", status=403,
        )

        case = self.request_assist(terminal, member)
        self.assertEqual("requested", case["state"])
        self.assertEqual(member["badge"], case["badge"])
        self.assertEqual("clerk01", case["requested_by"])
        self.assertIsNone(case["reviewed_by"])
        self.assertIsNone(case["seat"])

        # 第一次确认由值班员（经办员）完成；复核批准必须是另一名有权人员。
        self.error(
            "outside_scope", self.clerk, "assist/approve",
            site=SITE, assist_id=case["assist_id"], status=403,
        )
        approved = self.approve_assist(case)
        self.assertEqual("approved", approved["state"])
        self.assertEqual("review01", approved["reviewed_by"])
        self.assertGreater(approved["expires_at"], approved["updated_at"])

        result = self.confirm_assist(device, member)
        self.assertEqual(member["member_id"], result["member_id"])
        self.assertTrue(result["assisted"])
        seat = self.seat_client(device, result)
        profile = seat.call("member/profile")
        self.assertEqual(member["member_id"], profile["member_id"])
        self.assertEqual(SITE, profile["site"])
        self.assertNotIn("assist_id", profile)
        self.assertNotIn("assisted", profile)

        records = self.review.call("assist/list", site=SITE, state="confirmed")["assists"]
        current = next(item for item in records if item["assist_id"] == case["assist_id"])
        self.assertTrue(current["seat"]["occupied"])
        status = self.review.call(
            "terminals/status", site=SITE, terminal_id=terminal["terminal_id"],
        )
        self.assertTrue(status["occupied"])
        self.assertEqual(current["seat"]["receipt"], status["seat"]["receipt"])
        self.assertNotIn("display_name", status["seat"])

        events = self.review.call("audit/list", site=SITE, subject=member["member_id"])["events"]
        actions = [event["action"] for event in events]
        for action in (
            "member_registered", "permit_submitted", "permit_approved", "permit_collected",
            "assist_enrolled", "assist_requested", "assist_approved", "assist_confirmed",
            "member_session_started",
        ):
            self.assertIn(action, actions)
        confirmed_event = next(e for e in events if e["action"] == "assist_confirmed")
        self.assertEqual(case["assist_id"], confirmed_event["detail"]["assist_id"])

        # 正常签退后，这次确认不得再用于等待下一场。
        self.assertTrue(seat.call("member/logout")["signed_out"])
        self.error("identity_unavailable", seat, "member/profile", status=401)
        records = self.review.call("assist/list", site=SITE, state="confirmed")["assists"]
        current = next(item for item in records if item["assist_id"] == case["assist_id"])
        self.assertFalse(current["seat"]["occupied"])
        self.assertEqual("signed_out", current["seat"]["end_reason"])
        self.error("identity_unavailable", device, "assist/confirm", badge=member["badge"], status=401)

        # 同一学员之后可以重新办理一次全新的协助。
        second = self.approve_assist(
            self.request_assist(terminal, member, reason="下一场再次协助"),
        )
        second_result = self.confirm_assist(device, member)
        self.assertEqual(member["member_id"], second_result["member_id"])
        second_seat = self.seat_client(device, second_result)
        self.assertEqual(member["member_id"], second_seat.call("member/profile")["member_id"])
        second_seat.call("member/logout")

        workload = self.clerk.call("sites/workload", site=SITE)
        self.assertEqual(0, workload["assists"]["requested"])
        self.assertEqual(0, workload["assists"]["awaiting_confirmation"])

        # 前缀别名与记录编号别名指向同一套办理。
        aliased = self.review.call("assistance/get", site=SITE, case_id=case["assist_id"])
        self.assertEqual(case["assist_id"], aliased["assist_id"])
        alias_list = self.clerk.call("assists/list", site=SITE, state="cancelled")
        self.assertIn("assists", alias_list)

    def test_alternative_action_names_route_to_the_same_flow(self):
        terminal, device = self.terminal()
        member = self.activated(terminal, device, "别名路由")
        # assist/register 可凭卡号登记；assist/create 发起；member/assist 终端确认。
        registered = self.review.call(
            "assist/register", site=SITE, badge=member["badge"], reason="别名登记",
        )
        self.assertTrue(registered["enabled"])
        created = self.clerk.call(
            "assist/create", site=SITE, member_id=member["member_id"],
            terminal_id=terminal["terminal_id"], reason="别名发起",
        )
        self.assertEqual("requested", created["state"])
        self.review.call("assist/approve", site=SITE, assist_id=created["assist_id"])
        result = device.call("member/assist", badge=member["badge"])
        self.assertEqual(member["member_id"], result["member_id"])
        self.seat_client(device, result).call("member/logout")
        # 资源前缀别名同样可用。
        created2 = self.clerk.call(
            "assists/create", site=SITE, badge=member["badge"],
            terminal_id=terminal["terminal_id"], reason="前缀别名",
        )
        self.review.call(
            "assistance/approve", site=SITE, assist_id=created2["assist_id"],
        )
        result2 = device.call("assists/confirm", badge=member["badge"])
        self.assertEqual(member["member_id"], result2["member_id"])
        self.seat_client(device, result2).call("member/logout")

    def test_credential_schemes_are_strict_and_no_seat_can_be_borrowed(self):
        terminal, device = self.terminal()
        member = self.activated(terminal, device, "凭据边界")
        terminal_secret = device.credentials.terminal
        staff_secret = self.clerk.credentials.staff

        staff_and_terminal = LocalClient(
            self.lab.service, Credentials(staff=staff_secret, terminal=terminal_secret),
        )
        # 工作人员操作不接受设备凭据，不能借终端身份代办。
        self.error("invalid_request", staff_and_terminal, "assist/list", site=SITE)

        terminal_and_seat = LocalClient(
            self.lab.service, Credentials(terminal=terminal_secret, member="A" * 43),
        )
        # 终端确认通道不接受席位凭据。
        self.error(
            "invalid_request", terminal_and_seat, "assist/confirm", badge=member["badge"],
        )

        staff_and_terminal_confirm = LocalClient(
            self.lab.service, Credentials(staff=staff_secret, terminal=terminal_secret),
        )
        # 终端确认通道也不接受工作人员凭据。
        self.error(
            "invalid_request", staff_and_terminal_confirm, "assist/confirm",
            badge=member["badge"],
        )


class TwoLearnersSameTerminal(AssistanceCase):
    def test_next_learner_normal_login_does_not_inherit_pending_confirmation(self):
        terminal, device = self.terminal()
        first = self.activated(terminal, device, "阿甲")
        second = self.activated(terminal, device, "阿乙", PIN)
        self.enroll(first)
        pending = self.approve_assist(self.request_assist(terminal, first))

        # 另一位学员的卡号无法触发前一位的协助确认：终端只核验协助单绑定的人。
        self.error("identity_unavailable", device, "assist/confirm", badge=second["badge"], status=401)

        # 后一位先完成自己的普通口令登录并就座。
        second_seat, login = self.login(device, second)
        self.assertEqual(second["member_id"], login["member_id"])
        self.assertEqual(
            second["member_id"], second_seat.call("member/profile")["member_id"],
        )

        # 前一位此时在同一终端完成确认：终端已被后一位占用，确认必须安全失败，
        # 后一位的席位不被挤出，前一位的待确认资格仍然保留。
        self.error(
            "terminal_occupied", device, "assist/confirm", badge=first["badge"], status=409,
        )
        self.assertEqual(
            second["member_id"], second_seat.call("member/profile")["member_id"],
            "后一位学员的席位被前一位的确认挤出",
        )
        queued = self.clerk.call("assist/list", site=SITE, state="approved")["assists"]
        self.assertEqual(pending["assist_id"], queued[0]["assist_id"])
        self.assertEqual("approved", queued[0]["state"])

        # 后一位正常签退后，前一位的同一次确认才在指定终端完成，核验到的是阿甲。
        second_seat.call("member/logout")
        result = self.confirm_assist(device, first)
        self.assertEqual(first["member_id"], result["member_id"])
        first_seat = self.seat_client(device, result)
        profile = first_seat.call("member/profile")
        self.assertEqual("阿甲", profile["display_name"])
        self.assertEqual(first["member_id"], profile["member_id"])

        # 这次确认一次性 consumed，不能再用于下一场。
        first_seat.call("member/logout")
        self.error("identity_unavailable", device, "assist/confirm", badge=first["badge"], status=401)

    def test_assist_confirmation_first_blocks_later_normal_login_without_swap(self):
        terminal, device = self.terminal()
        first = self.activated(terminal, device, "阿丙")
        second = self.activated(terminal, device, "阿丁", PIN)
        self.enroll(first)
        self.approve_assist(self.request_assist(terminal, first))
        result = self.confirm_assist(device, first)
        first_seat = self.seat_client(device, result)
        self.assertEqual(first["member_id"], first_seat.call("member/profile")["member_id"])

        # 后一位随后开始普通登录：member/begin 就发现终端席位占用，不能挤掉先到者。
        self.error("terminal_occupied", device, "member/begin", status=409)
        self.assertEqual(
            first["member_id"], first_seat.call("member/profile")["member_id"],
        )

        first_seat.call("member/logout")
        second_seat, _ = self.login(device, second)
        self.assertEqual(
            second["member_id"], second_seat.call("member/profile")["member_id"],
        )
        second_seat.call("member/logout")

    def test_confirmation_is_bound_to_the_designated_terminal(self):
        target, target_device = self.terminal()
        other, other_device = self.terminal()
        member = self.activated(target, target_device, "阿戊")
        self.enroll(member)
        case = self.approve_assist(self.request_assist(target, member))

        # 同一学员在另一台终端上不能确认绑定到 target 的协助单。
        self.error(
            "identity_unavailable", other_device, "assist/confirm",
            badge=member["badge"], status=401,
        )
        # 指定终端上可以完成，且核验到的就是该学员。
        result = self.confirm_assist(target_device, member)
        self.assertEqual(case["assist_id"], result["assist_id"])
        seat = self.seat_client(target_device, result)
        self.assertEqual(member["member_id"], seat.call("member/profile")["member_id"])
        seat.call("member/logout")


class EligibilityGates(AssistanceCase):
    def test_unenrolled_suspended_and_held_people_cannot_be_helped_by_staff_consent(self):
        terminal, device = self.terminal()
        learner = self.activated(terminal, device, "未登记")

        # 未登记接受协助：值班员的提交直接被拒，工作人员同意也不能绕过。
        self.error(
            "assist_not_enrolled", self.clerk, "assist/request",
            site=SITE, terminal_id=terminal["terminal_id"], badge=learner["badge"], reason="x",
        )

        self.enroll(learner)
        case = self.request_assist(terminal, learner)
        # 复核前本站停用其名册资格：待确认单按实际阶段收回。
        self.review.call(
            "roster/availability", site=SITE, member_id=learner["member_id"], enabled=False,
        )
        self.error(
            "assist_not_requested", self.review, "assist/approve",
            site=SITE, assist_id=case["assist_id"],
        )
        self.error(
            "identity_unavailable", device, "assist/confirm",
            badge=learner["badge"], status=401,
        )
        state = self.clerk.call("assist/get", site=SITE, assist_id=case["assist_id"])
        self.assertEqual("cancelled", state["state"])

        # 名册恢复后可以重新办理并就座——暂停不是永久拉黑。
        self.review.call(
            "roster/availability", site=SITE, member_id=learner["member_id"], enabled=True,
        )
        retry = self.approve_assist(
            self.request_assist(terminal, learner, reason="资格恢复后"),
        )
        result = self.confirm_assist(device, learner)
        self.assertEqual(retry["assist_id"], result["assist_id"])
        seat = self.seat_client(device, result)
        self.assertEqual(learner["member_id"], seat.call("member/profile")["member_id"])
        seat.call("member/logout")

        # 挂失标识：批准后的协助单在 hold 时立即收回，终端确认与旧口令都失败；
        # 经补发解除挂失后，协助可以重新办理。
        held_learner = self.activated(terminal, device, "挂失学员", PIN)
        self.enroll(held_learner)
        held_case = self.approve_assist(self.request_assist(terminal, held_learner))
        self.review.call(
            "roster/hold", site=SITE, member_id=held_learner["member_id"], reason="报告卡片遗失",
        )
        held_view = self.clerk.call("assist/get", site=SITE, assist_id=held_case["assist_id"])
        self.assertEqual("cancelled", held_view["state"])
        self.error(
            "identity_unavailable", device, "assist/confirm",
            badge=held_learner["badge"], status=401,
        )
        challenge = device.call("member/begin")["challenge"]
        self.error(
            "identity_unavailable", device, "member/login",
            challenge=challenge, badge=held_learner["badge"], pin=PIN,
        )

        recovery = self.submit(held_learner, terminal, kind="recovery")
        voucher = self.approve(recovery)
        self.collect(device, held_learner, voucher, pin=NEXT_PIN)
        re_assist = self.approve_assist(
            self.request_assist(terminal, held_learner, reason="补卡后协助"),
        )
        result = self.confirm_assist(device, held_learner)
        self.assertEqual(held_learner["member_id"], result["member_id"])
        seat = self.seat_client(device, result)
        self.assertEqual(held_learner["member_id"], seat.call("member/profile")["member_id"])
        seat.call("member/logout")

    def test_site_can_revoke_approved_grant_and_enrollment_then_reprocess(self):
        terminal, device = self.terminal()
        learner = self.activated(terminal, device, "可撤回")
        self.enroll(learner)
        case = self.approve_assist(self.request_assist(terminal, learner))

        # 站点显式撤回已批准、尚待终端确认的授权。
        cancelled = self.review.call(
            "assist/cancel", site=SITE, assist_id=case["assist_id"],
        )
        self.assertEqual("cancelled", cancelled["state"])
        self.error(
            "identity_unavailable", device, "assist/confirm",
            badge=learner["badge"], status=401,
        )
        again = self.approve_assist(
            self.request_assist(terminal, learner, reason="重新到场"),
        )
        result = self.confirm_assist(device, learner)
        self.assertEqual(again["assist_id"], result["assist_id"])
        self.seat_client(device, result).call("member/logout")

        # 停用协助登记同样收回待确认单；重新登记后可再办。
        second = self.approve_assist(self.request_assist(terminal, learner))
        self.review.call(
            "assist/availability", site=SITE, member_id=learner["member_id"], enabled=False,
        )
        self.assertEqual(
            "cancelled",
            self.clerk.call("assist/get", site=SITE, assist_id=second["assist_id"])["state"],
        )
        self.error(
            "identity_unavailable", device, "assist/confirm",
            badge=learner["badge"], status=401,
        )
        re_enrolled = self.enroll(learner, reason="再次登记接受协助")
        self.assertTrue(re_enrolled["enabled"])
        self.assertEqual(3, re_enrolled["revision"])
        third = self.approve_assist(self.request_assist(terminal, learner))
        result = self.confirm_assist(device, learner)
        self.assertEqual(third["assist_id"], result["assist_id"])
        self.seat_client(device, result).call("member/logout")

    def test_reviewer_authorization_revocation_reclaims_pending_and_ends_seat(self):
        terminal, device = self.terminal()
        seated = self.activated(terminal, device, "复核员批准者")
        pending = self.activated(terminal, device, "待确认者", PIN)
        self.enroll(seated)
        self.enroll(pending)
        seated_case = self.approve_assist(self.request_assist(terminal, seated))
        seated_result = self.confirm_assist(device, seated)
        seated_seat = self.seat_client(device, seated_result)

        pending_case = self.approve_assist(self.request_assist(terminal, pending))

        # 现场复核员在本站的授权被提前撤销：待确认资格收回，已建协助席位结束，
        # 且只结束这张协助单凭回执对接的那个席位。
        self.owner.call("staff/unassign", site=SITE, username="review01")
        self.error("identity_unavailable", seated_seat, "member/profile", status=401)
        self.error(
            "identity_unavailable", device, "assist/confirm",
            badge=pending["badge"], status=401,
        )
        pending_view = self.clerk.call(
            "assist/get", site=SITE, assist_id=pending_case["assist_id"],
        )
        self.assertEqual("cancelled", pending_view["state"])
        events = self.owner.call(
            "audit/list", site=SITE, subject=seated["member_id"],
        )["events"]
        end_event = next(
            e for e in events
            if e["action"] == "member_session_ended"
            and e["detail"].get("reason") == "reviewer_authorization_revoked"
        )
        self.assertEqual(terminal["terminal_id"], end_event["detail"]["terminal_id"])
        self.error("outside_scope", self.review, "assist/list", site=SITE, status=403)

        # 授权恢复后，新登录的复核员可以重新办理。
        self.owner.call("staff/assign", site=SITE, username="review01", role="reviewer")
        restored_review = self.review_client_fresh()
        retry_case = self.clerk.call(
            "assist/request", site=SITE, terminal_id=terminal["terminal_id"],
            badge=pending["badge"], reason="复核授权恢复后重新办理",
        )
        restored_review.call("assist/approve", site=SITE, assist_id=retry_case["assist_id"])
        result = self.confirm_assist(device, pending)
        self.assertEqual(pending["member_id"], result["member_id"])
        self.seat_client(device, result).call("member/logout")

        # 已结束的旧协助席位不会因授权恢复而复活。
        self.error("identity_unavailable", seated_seat, "member/profile", status=401)

    def test_terminal_replacement_reclaims_pending_assist_and_new_secret_reprocesses(self):
        terminal, device = self.terminal()
        learner = self.activated(terminal, device, "终端更换")
        self.enroll(learner)
        case = self.approve_assist(self.request_assist(terminal, learner))

        rotated = self.owner.call("terminals/rotate", terminal_id=terminal["terminal_id"])
        self.assertEqual(terminal["revision"] + 1, rotated["revision"])
        self.error("identity_unavailable", device, "assist/confirm", badge=learner["badge"], status=401)

        new_device = self.api.at_terminal(rotated["terminal_secret"])
        self.error(
            "identity_unavailable", new_device, "assist/confirm",
            badge=learner["badge"], status=401,
        )
        self.assertEqual(
            "cancelled",
            self.clerk.call("assist/get", site=SITE, assist_id=case["assist_id"])["state"],
        )

        retry = self.approve_assist(self.request_assist(terminal, learner, reason="更换终端后"))
        result = self.confirm_assist(new_device, learner)
        self.assertEqual(learner["member_id"], result["member_id"])
        self.seat_client(new_device, result).call("member/logout")

    def test_deadline_expiry_at_each_stage_blocks_confirmation(self):
        terminal, device = self.terminal()
        learner = self.activated(terminal, device, "期限")
        self.enroll(learner)

        requested = self.request_assist(terminal, learner)
        self.lab.clock.advance(assist.REQUEST_AGE)
        self.error(
            "assist_expired", self.review, "assist/approve",
            site=SITE, assist_id=requested["assist_id"], status=410,
        )
        self.assertEqual(
            "expired",
            self.clerk.call("assist/get", site=SITE, assist_id=requested["assist_id"])["state"],
        )

        fresh = self.approve_assist(self.request_assist(terminal, learner))
        self.lab.clock.advance(assist.CONFIRM_AGE)
        self.error(
            "identity_unavailable", device, "assist/confirm",
            badge=learner["badge"], status=401,
        )
        self.assertEqual(
            "expired",
            self.clerk.call("assist/get", site=SITE, assist_id=fresh["assist_id"])["state"],
        )

        # 到期收回后仍可重新办理。
        next_case = self.approve_assist(self.request_assist(terminal, learner))
        result = self.confirm_assist(device, learner)
        self.assertEqual(next_case["assist_id"], result["assist_id"])
        self.seat_client(device, result).call("member/logout")

    def test_roster_disable_mid_reading_ends_the_assisted_seat(self):
        terminal, device = self.terminal()
        learner = self.activated(terminal, device, "读到一半名册停用")
        self.enroll(learner)
        result = self.confirm_assist(
            device, self.approve_assist(self.request_assist(terminal, learner)),
        )
        seat = self.seat_client(device, result)
        self.assertEqual(
            learner["member_id"], seat.call("member/profile")["member_id"],
        )

        # 读到一半收到名册停用：已建协助席位按名册停用结束，待确认单也收回。
        self.review.call(
            "roster/availability", site=SITE, member_id=learner["member_id"], enabled=False,
        )
        self.error("identity_unavailable", seat, "member/profile", status=401)
        self.error(
            "identity_unavailable", device, "assist/confirm",
            badge=learner["badge"], status=401,
        )
        events = self.owner.call(
            "audit/list", site=SITE, subject=learner["member_id"],
        )["events"]
        self.assertTrue(any(
            e["action"] == "member_session_ended"
            and e["detail"].get("reason") == "registration_disabled"
            for e in events
        ))

    def test_approve_time_drift_cancellation_is_persisted(self):
        terminal, device = self.terminal()
        learner = self.activated(terminal, device, "批准时漂移")
        self.enroll(learner)
        case = self.request_assist(terminal, learner)
        # 绕过联动接口直接变更协助登记（模拟权威侧在提交后、复核前变更）。
        with self.lab.store.transaction() as tx:
            tx.execute(
                "UPDATE assist_enrollment SET enabled=0, revision=revision+1 "
                "WHERE member_id=? AND site=?",
                (learner["member_id"], SITE),
            )
        self.error(
            "assist_eligibility_changed", self.review, "assist/approve",
            site=SITE, assist_id=case["assist_id"], status=410,
        )
        view = self.clerk.call("assist/get", site=SITE, assist_id=case["assist_id"])
        self.assertEqual("cancelled", view["state"])
        self.error(
            "identity_unavailable", device, "assist/confirm",
            badge=learner["badge"], status=401,
        )

    def test_terminal_rotation_mid_reading_ends_the_assisted_seat(self):
        terminal, device = self.terminal()
        learner = self.activated(terminal, device, "读到一半终端更换")
        self.enroll(learner)
        result = self.confirm_assist(
            device, self.approve_assist(self.request_assist(terminal, learner)),
        )
        seat = self.seat_client(device, result)
        self.assertEqual(
            learner["member_id"], seat.call("member/profile")["member_id"],
        )

        rotated = self.owner.call(
            "terminals/rotate", terminal_id=terminal["terminal_id"],
        )
        # 旧设备凭据立即失效。
        self.error("identity_unavailable", seat, "member/profile", status=401)
        # 即便换用新设备密钥携带旧席位凭据，席位也已随终端更换结束，不能复活。
        new_device = self.api.at_terminal(
            rotated["terminal_secret"], seat.credentials.member,
        )
        self.error("identity_unavailable", new_device, "member/profile", status=401)
        events = self.owner.call(
            "audit/list", site=SITE, subject=learner["member_id"],
        )["events"]
        self.assertTrue(any(
            e["action"] == "member_session_ended"
            and e["detail"].get("reason") == "terminal_key_changed"
            for e in events
        ))

    def test_sweep_materializes_assist_expiry(self):
        terminal, device = self.terminal()
        learner = self.activated(terminal, device, "清扫")
        self.enroll(learner)
        case = self.request_assist(terminal, learner)
        self.lab.clock.advance(assist.REQUEST_AGE)
        swept = self.owner.call("maintenance/sweep", batch=10)
        self.assertEqual(1, swept["assist_cases"])
        expired_items = self.clerk.call("assist/list", site=SITE, state="expired")["assists"]
        self.assertEqual(case["assist_id"], expired_items[0]["assist_id"])
        self.assertEqual("expired", expired_items[0]["state"])
        self.error(
            "assist_expired", self.review, "assist/approve",
            site=SITE, assist_id=case["assist_id"], status=410,
        )


class ConcurrentConfirmation(AssistanceCase):
    def test_concurrent_confirmation_issues_exactly_one_seat(self):
        terminal, device = self.terminal()
        learner = self.activated(terminal, device, "并发")
        self.enroll(learner)
        case = self.approve_assist(self.request_assist(terminal, learner))
        start = Barrier(2)

        def confirm():
            start.wait(timeout=3)
            try:
                return self.confirm_assist(device, learner)
            except Exception as error:  # 竞争失败返回业务错误码
                return getattr(error, "code", type(error).__name__)

        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(confirm)
            second = pool.submit(confirm)
            outcomes = [first.result(timeout=10), second.result(timeout=10)]
        successes = [item for item in outcomes if isinstance(item, dict)]
        denials = [item for item in outcomes if isinstance(item, str)]
        # 两个并发确认只有一个能开出席位；另一个要么在席位占用闸门被拒，
        # 要么看到协助单已确认而按身份不可确认拒绝，均不得产生第二个席位。
        self.assertEqual(1, len(successes), outcomes)
        self.assertEqual(1, len(denials), outcomes)
        self.assertIn(denials[0], {"terminal_occupied", "identity_unavailable"}, outcomes)
        with self.lab.store.transaction() as tx:
            live = tx.one(
                "SELECT count(*) AS n FROM member_session WHERE terminal_id=? AND ended_at IS NULL",
                (terminal["terminal_id"],),
            )
            confirmed = tx.one(
                "SELECT state FROM assist_case WHERE assist_id=?", (case["assist_id"],),
            )
        self.assertEqual(1, live["n"])
        self.assertEqual("confirmed", confirmed["state"])
        events = self.review.call("audit/list", site=SITE, subject=learner["member_id"])["events"]
        self.assertEqual(1, [e["action"] for e in events].count("assist_confirmed"))
        self.seat_client(device, successes[0]).call("member/logout")


class KioskAssistanceConsole(DeskCase):
    wire = True

    def test_kiosk_offers_assist_confirmation_and_shows_only_the_person(self):
        terminal, device = self.terminal()
        member = self.activate(terminal, device)
        self.review.call(
            "assist/enroll", site=SITE, member_id=member["member_id"], reason="终端协助",
        )
        case = self.clerk.call(
            "assist/request", site=SITE, terminal_id=terminal["terminal_id"],
            badge=member["badge"], reason="终端协助",
        )
        self.review.call("assist/approve", site=SITE, assist_id=case["assist_id"])

        prompts = iter(["3", member["badge"], "1", "2", "0"])
        output: list[str] = []
        kiosk = Kiosk(
            device,
            Console(
                ask=lambda _prompt: next(prompts),
                hidden=lambda _prompt: "000000",
                show=output.append,
            ),
        )
        kiosk.run()
        transcript = "\n".join(output)
        self.assertIn("协助确认完成，已登录：小禾", transcript)
        self.assertIn("当前身份：小禾", transcript)
        self.assertIn("席位已退出", transcript)
        self.assertNotIn(PIN, transcript)
        status = self.review.call(
            "terminals/status", site=SITE, terminal_id=terminal["terminal_id"],
        )
        self.assertFalse(status["occupied"])
