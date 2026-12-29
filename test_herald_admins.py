import asyncio
import contextlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import herald

OWNER, ADMIN, OTHER = 10, 20, 30
GROUP = -1000
DRAFT = "سلام، برای چه دستگاهی می‌خوای؟"


class LimitedAdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        env = patch.dict("os.environ", {"HERALD_VPN_CATALOG": "", "LEAD_AI_BASE_URL": "", "LEAD_AI_CONTEXT": ""})
        env.start()
        self.addCleanup(env.stop)
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        await self.store.add_account("admin-test")
        cfg = herald.Config()
        cfg.admin_ids, cfg.control_chat_id, cfg.lead_chat_id = [OWNER], OWNER, OWNER
        settings = herald.Settings(self.store, cfg)
        await settings.load()
        await settings.set("lead_ai", 1)
        await settings.set("lead_ai_auto", 1)
        self.next_id = 500
        self.blocked = set()
        self.bot = AsyncMock()
        self.bot.username = "herald_test_bot"
        self.bot.send_message.side_effect = self.fake_send
        self.mgr = herald.Accounts(self.store, cfg, settings)
        self.mgr.send_reply = AsyncMock(return_value=None)
        self.control = herald.Control(self.bot, self.store, cfg, self.mgr)
        self.control.lead_ai.suggest = AsyncMock(return_value=("test-model", DRAFT))

    async def fake_send(self, chat_id, text, **kw):
        if chat_id in self.blocked:
            raise RuntimeError("blocked by user")
        self.next_id += 1
        return SimpleNamespace(message_id=self.next_id, chat_id=chat_id)

    # -- helpers -------------------------------------------------------

    def message(self, user, text, reply_to=None, chat=None):
        self.next_id += 1
        return herald.Message(self.bot, self.next_id, herald.TgChat.of(chat or user),
                              herald.TgUser(user, f"user{user}"), text, reply_to=reply_to)

    async def press(self, user, data, message_id):
        cq = SimpleNamespace(data=data, from_user=herald.TgUser(user, f"user{user}"), answer=AsyncMock(),
                             message=herald.Message(self.bot, message_id, herald.TgChat(user)))
        await self.control.feed_callback(cq)
        return cq

    async def join(self, user, *perms):
        token = await self.store.create_admin_invite()
        await self.control.feed_message(self.message(user, f"/start adm_{token}"))
        if perms:
            await self.store.set_admin_perms(user, perms)

    async def lead(self, msg_id=1, sender=200, body="یه سرویس خوب معرفی کنید"):
        await self.store.queue_lead_v2(
            group_id=GROUP, msg_id=msg_id, account_id=1, sender_id=sender, sender_name="مشتری",
            sender_username=None, group_title="گروه", msg_link="https://t.me/example/1", body=body,
            category="purchase", score=90,
        )
        await self.store.update_lead(GROUP, msg_id, report_msg_id=100 + msg_id)
        await self.store.mark_lead_reported(GROUP, msg_id, queue_ai=True)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=? AND kind='lead'", (msg_id,))
        await self.control.make_queued_ai_review(row)
        return await self.review(row["id"])

    async def review(self, review_id):
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (review_id,))
        return row

    async def card(self, review_id, user):
        rows = await self.store.q("SELECT msg_id FROM ai_review_cards WHERE review_id=? AND chat_id=?", (review_id, user))
        return rows[0]["msg_id"] if rows else None

    def edits(self, chat):
        return [c for c in self.bot.edit_message_text.await_args_list if c.args[1:2] == (chat,)]

    def sent_to(self, chat):
        return [c.args[1] for c in self.bot.send_message.await_args_list if c.args[0] == chat]

    @staticmethod
    def buttons(kb):
        return [b.callback_data for row in kb.inline_keyboard for b in row] if kb else []

    async def own_answer(self, user, row, text):
        await self.press(user, f"ar:manual:{row['id']}", await self.card(row["id"], user))
        prompt = self.next_id
        await self.control.feed_message(self.message(user, text, reply_to=prompt))

    # -- access --------------------------------------------------------

    async def test_invite_works_once_and_strangers_get_nothing(self):
        token = await self.store.create_admin_invite()
        await self.control.feed_message(self.message(ADMIN, "/start"))
        await self.control.feed_message(self.message(ADMIN, "/start adm_wrong"))
        self.bot.send_message.assert_not_awaited()
        await self.control.feed_message(self.message(ADMIN, f"/start adm_{token}"))
        self.assertEqual(self.store.panel_admins, {ADMIN: frozenset({"leads"})})
        self.assertTrue(self.sent_to(ADMIN))
        self.assertTrue(self.sent_to(OWNER))
        await self.control.feed_message(self.message(OTHER, f"/start adm_{token}"))
        self.assertNotIn(OTHER, self.store.panel_admins)
        self.assertEqual(self.sent_to(OTHER), [])

    async def test_expired_invite_is_refused(self):
        token = await self.store.create_admin_invite()
        await self.store.ex("UPDATE panel_admin_invites SET expires_at='2020-01-01T00:00:00+00:00'")
        await self.control.feed_message(self.message(ADMIN, f"/start adm_{token}"))
        self.assertEqual(self.store.panel_admins, {})

    async def test_owner_opening_the_link_does_not_use_it_up(self):
        token = await self.store.create_admin_invite()
        await self.control.feed_message(self.message(OWNER, f"/start adm_{token}"))
        await self.control.feed_message(self.message(ADMIN, f"/start adm_{token}"))
        self.assertIn(ADMIN, self.store.panel_admins)

    async def test_telegram_events_reach_only_admins_and_invites(self):
        self.control.feed_message = AsyncMock()

        def event(user, text):
            message = SimpleNamespace(id=1, message=text, chat_id=user, sender_id=user, reply_to_msg_id=None,
                                      voice=None, audio=None, entities=None)
            return SimpleNamespace(out=False, is_private=True, sender_id=user, chat_id=user, message=message,
                                   get_sender=AsyncMock(return_value=None))
        await self.control.on_tg_message(event(ADMIN, "/start"))
        self.control.feed_message.assert_not_awaited()
        await self.control.on_tg_message(event(ADMIN, "/start adm_x"))
        self.control.feed_message.assert_awaited_once()

    async def test_leads_admin_cannot_open_anything_else(self):
        await self.join(ADMIN)
        routes = [r for r in self.control.panel._routes if r not in ("home", "noop", "hint")]
        self.bot.edit_message_text.reset_mock()
        paused = self.mgr.paused
        for route in routes:
            with self.subTest(route=route):
                await self.press(ADMIN, f"h:{route}:1", 1)
        for data in ("h:in:accountapi:1", "h:in:text", "h:in:leadfacts", "h:cancel:acc_code", "ld:r:-1000:1", "vf:-1000:1:seller"):
            await self.press(ADMIN, data, 1)
        self.bot.edit_message_text.assert_not_awaited()
        self.assertEqual(self.mgr.paused, paused)
        await self.control.feed_message(self.message(ADMIN, "/pause"))
        await self.control.feed_message(self.message(ADMIN, "/addtext x"))
        await self.control.feed_message(self.message(ADMIN, "https://t.me/some_group"))
        self.assertEqual(await self.store.texts(), [])
        self.assertEqual(await self.store.pending_joins(), 0)

    async def test_granted_permission_opens_its_screens_without_forbidden_buttons(self):
        await self.join(ADMIN, "texts", "power", "groups", "stats")
        tid = await self.store.add_text("متن تبلیغ https://t.me/x")
        await self.press(ADMIN, f"h:text:{tid}:0", 1)
        data = self.buttons(self.edits(ADMIN)[-1].kwargs["reply_markup"])
        self.assertIn(f"h:in:tedl:{tid}", data)
        self.assertNotIn(f"h:in:adfacts:{tid}", data)
        await self.press(ADMIN, "h:in:text", 1)
        await self.control.feed_message(self.message(ADMIN, "متن دوم"))
        self.assertEqual(len(await self.store.texts()), 2)
        before = self.mgr.paused
        await self.press(ADMIN, "h:toggle", 1)
        self.assertNotEqual(self.mgr.paused, before)
        data = self.buttons(self.edits(ADMIN)[-1].kwargs["reply_markup"])
        self.assertNotIn("h:accs", data)
        self.assertNotIn("h:set", data)
        for route in ("h:groups:0", "h:queue", "h:stats", "h:peak", "h:prune"):
            await self.press(ADMIN, route, 1)
            for b in self.buttons(self.edits(ADMIN)[-1].kwargs["reply_markup"]):
                self.assertTrue(herald.limited_allows(b, self.store.panel_admins[ADMIN]), b)

    async def test_open_input_stops_working_when_permission_is_removed(self):
        await self.join(ADMIN, "texts")
        await self.press(ADMIN, "h:in:text", 1)
        await self.store.set_admin_perms(ADMIN, ["leads"])
        await self.control.feed_message(self.message(ADMIN, "متن"))
        self.assertEqual(await self.store.texts(), [])

    async def test_only_owner_manages_admins(self):
        self.control.cfg.admin_ids = [OWNER, OTHER]
        await self.join(ADMIN)
        cq = await self.press(OTHER, f"h:admdel!:{ADMIN}", 1)
        self.assertTrue(cq.answer.await_args.kwargs["show_alert"])
        self.assertIn(ADMIN, self.store.panel_admins)
        await self.press(OWNER, f"h:admp:{ADMIN}:stats", 1)
        self.assertEqual(self.store.panel_admins[ADMIN], {"leads", "stats"})
        await self.press(OWNER, f"h:admdel!:{ADMIN}", 1)
        self.assertNotIn(ADMIN, self.store.panel_admins)

    # -- leads ---------------------------------------------------------

    async def test_admin_gets_the_lead_with_the_suggestion_and_no_reject(self):
        await self.join(ADMIN)
        row = await self.lead()
        self.assertTrue(any(DRAFT in t for t in self.sent_to(ADMIN)))
        kb = [c for c in self.bot.send_message.await_args_list if c.args[0] == ADMIN][-1].kwargs["reply_markup"]
        self.assertEqual(self.buttons(kb), [f"ar:send:{row['id']}", f"ar:private:{row['id']}", f"ar:manual:{row['id']}"])
        await self.press(ADMIN, f"ar:reject:{row['id']}", await self.card(row["id"], ADMIN))
        self.assertEqual((await self.review(row["id"]))["state"], "ready")

    async def test_approving_the_suggestion_sends_once_and_edits_the_owner_card(self):
        await self.join(ADMIN)
        await self.join(OTHER)
        row = await self.lead()
        await self.press(ADMIN, f"ar:send:{row['id']}", await self.card(row["id"], ADMIN))
        await self.press(OTHER, f"ar:send:{row['id']}", await self.card(row["id"], OTHER))
        await self.press(OWNER, f"ar:send:{row['id']}", row["admin_msg_id"])
        self.mgr.send_reply.assert_awaited_once()
        self.assertEqual(self.mgr.send_reply.await_args.args[1:3], (DRAFT, "g"))
        owner = self.edits(OWNER)[-1]
        self.assertEqual(owner.args[2], row["admin_msg_id"])
        self.assertIn(f"user{ADMIN}", owner.args[0])
        self.assertFalse([b for b in self.buttons(owner.kwargs["reply_markup"]) if b.startswith("aa:")])
        self.assertIn(f"user{ADMIN}", self.edits(OTHER)[-1].args[0])
        self.assertEqual(await self.store.q("SELECT * FROM ai_reply_examples"), [])

    async def test_answer_moved_to_the_other_destination_is_recorded_where_it_went(self):
        async def moved(lead, text, mode, *, used_mode, **kwargs):
            used_mode.append("p" if mode == "g" else "g")

        self.mgr.send_reply = AsyncMock(side_effect=moved)
        await self.join(ADMIN)
        for number, (action, went) in enumerate((("send", "p"), ("private", "g")), 1):
            with self.subTest(action):
                row = await self.lead(number, 200 + number)
                await self.press(ADMIN, f"ar:{action}:{row['id']}", await self.card(row["id"], ADMIN))
                answer, = await self.store.q("SELECT * FROM admin_answers WHERE review_id=?", (row["id"],))
                self.assertEqual((answer["ok"], answer["mode"]), (1, went))

    async def test_closed_group_sends_the_admins_answer_in_private(self):
        await self.join(ADMIN)
        row = await self.lead()
        with patch.object(self.control, "_approved_group_reply_mode", AsyncMock(return_value="p")):
            await self.own_answer(ADMIN, row, "جواب سارا")
        self.assertEqual(self.mgr.send_reply.await_args.args[1:3], ("جواب سارا", "p"))
        answer, = await self.store.q("SELECT * FROM admin_answers")
        self.assertEqual((answer["own"], answer["mode"]), (1, "p"))

    async def test_both_destinations_closed_leaves_the_lead_open_for_the_admin(self):
        self.mgr.send_reply.return_value = herald.PRIVATE_REPLY_PERMISSION_REQUIRED
        await self.join(ADMIN)
        row = await self.lead()
        await self.press(ADMIN, f"ar:send:{row['id']}", await self.card(row["id"], ADMIN))
        self.assertEqual((await self.review(row["id"]))["state"], "ready")
        self.assertTrue(any(herald.PRIVATE_REPLY_PERMISSION_REQUIRED in t for t in self.sent_to(ADMIN)))
        self.assertEqual(await self.store.q("SELECT * FROM admin_answers"), [])

    async def test_two_admins_pressing_together_send_one_reply(self):
        await self.join(ADMIN)
        await self.join(OTHER)
        row = await self.lead()

        async def slow(*args, **kwargs):
            await asyncio.sleep(0.02)
        self.mgr.send_reply.side_effect = slow
        await asyncio.gather(*[
            self.press(user, f"ar:send:{row['id']}", await self.card(row["id"], user)) for user in (ADMIN, OTHER)
        ])
        self.mgr.send_reply.assert_awaited_once()
        self.assertEqual(len(await self.store.q("SELECT * FROM admin_answers")), 1)

    async def test_own_answer_is_sent_at_once_and_learned_only_after_owner_says_so(self):
        await self.join(ADMIN)
        row = await self.lead()
        body = "سلام رفیق، بگو برای چه کاری می‌خوای."
        self.control.vpn_desk = SimpleNamespace(allowed_links=lambda text: text)  # exact replay needs a sales catalog
        await self.own_answer(ADMIN, row, body)
        self.assertEqual(self.mgr.send_reply.await_args.args[1], body)
        saved = await self.review(row["id"])
        self.assertEqual((saved["state"], saved["feedback"], saved["sent_body"]), ("sent", "manual", body))
        self.assertEqual(await self.store.q("SELECT * FROM ai_reply_examples"), [])
        owner = self.edits(OWNER)[-1]
        self.assertIn(body, owner.args[0])
        self.assertIn(DRAFT, owner.args[0])
        answer, = await self.store.q("SELECT * FROM admin_answers")
        self.assertEqual(self.buttons(owner.kwargs["reply_markup"]),
                         [f"aa:{a}:{answer['id']}" for a in ("tone", "exact", "no")])
        await self.press(ADMIN, f"aa:tone:{answer['id']}", 1)
        self.assertEqual(await self.store.q("SELECT * FROM ai_reply_examples"), [])
        await self.press(OWNER, f"aa:exact:{answer['id']}", row["admin_msg_id"])
        await self.press(OWNER, f"aa:tone:{answer['id']}", row["admin_msg_id"])
        example, = await self.store.q("SELECT body,mode FROM ai_reply_examples")
        self.assertEqual(tuple(example), (body, "exact"))

    async def test_declined_answer_is_never_stored(self):
        await self.join(ADMIN)
        row = await self.lead()
        await self.own_answer(ADMIN, row, "سلام، در خدمتم.")
        answer, = await self.store.q("SELECT id FROM admin_answers")
        await self.press(OWNER, f"aa:no:{answer['id']}", row["admin_msg_id"])
        await self.press(OWNER, f"aa:tone:{answer['id']}", row["admin_msg_id"])
        self.assertEqual(await self.store.q("SELECT * FROM ai_reply_examples"), [])

    async def test_unapproved_answer_does_not_reach_other_customers_prompts(self):
        await self.join(ADMIN)
        row = await self.lead()
        await self.own_answer(ADMIN, row, "جواب خاص ادمین")
        await self.lead(2, sender=201)
        self.assertNotIn("جواب خاص ادمین", str(self.control.lead_ai.suggest.await_args))

    async def test_group_answer_with_a_link_is_refused_and_can_be_retyped(self):
        await self.join(ADMIN)
        row = await self.lead()
        await self.press(ADMIN, f"ar:manual:{row['id']}", await self.card(row["id"], ADMIN))
        prompt = self.next_id
        await self.control.feed_message(self.message(ADMIN, "بیا t.me/abcdef", reply_to=prompt))
        self.mgr.send_reply.assert_not_awaited()
        await self.control.feed_message(self.message(ADMIN, "سلام، بگو چی لازم داری.", reply_to=prompt))
        self.mgr.send_reply.assert_awaited_once()

    async def test_removed_admin_cannot_finish_an_open_answer(self):
        await self.join(ADMIN)
        row = await self.lead()
        card = await self.card(row["id"], ADMIN)
        await self.press(ADMIN, f"ar:manual:{row['id']}", card)
        prompt = self.next_id
        await self.store.remove_admin(ADMIN)
        await self.control.feed_message(self.message(ADMIN, "سلام", reply_to=prompt))
        await self.press(ADMIN, f"ar:send:{row['id']}", card)
        self.mgr.send_reply.assert_not_awaited()

    async def test_admin_can_send_while_owner_has_an_unsent_draft(self):
        await self.join(ADMIN)
        row = await self.lead()
        await self.store.ex("UPDATE ai_reply_reviews SET manual_body='x',manual_by=10,manual_input_id=5 WHERE id=?", (row["id"],))
        await self.press(ADMIN, f"ar:send:{row['id']}", await self.card(row["id"], ADMIN))
        self.assertEqual(self.mgr.send_reply.await_args.args[1], DRAFT)

    async def test_card_from_another_chat_is_refused(self):
        await self.join(ADMIN)
        await self.join(OTHER, "stats")
        row = await self.lead()
        self.assertIsNone(await self.card(row["id"], OTHER))
        await self.press(OTHER, f"ar:send:{row['id']}", await self.card(row["id"], ADMIN))
        await self.press(ADMIN, f"ar:send:{row['id']}", row["admin_msg_id"])
        self.mgr.send_reply.assert_not_awaited()

    async def test_blocked_admin_does_not_stop_the_others(self):
        await self.join(ADMIN)
        await self.join(OTHER)
        self.blocked.add(ADMIN)
        row = await self.lead()
        self.assertEqual(row["state"], "ready")
        self.assertIsNotNone(await self.card(row["id"], OTHER))

    async def test_uncertain_answer_is_not_reported_as_undelivered(self):
        await self.join(ADMIN, "leads")
        await self.join(OTHER, "leads")
        row = await self.lead()
        self.mgr.send_reply.side_effect = TimeoutError
        await self.own_answer(ADMIN, row, "سلام، راهنماییت می‌کنم.")
        self.mgr.send_reply.assert_awaited_once()
        self.assertEqual((await self.review(row["id"]))["state"], "uncertain")
        self.assertIn(herald.SEND_UNCERTAIN, self.sent_to(ADMIN)[-1])
        answer, = await self.store.q("SELECT * FROM admin_answers")
        self.assertEqual((answer["ok"], answer["error"], answer["learning"]), (0, herald.SEND_UNCERTAIN, "none"))
        closed = self.edits(OTHER)[-1].args[0]
        self.assertIn("مشخص نیست", closed)
        self.assertNotIn("نرسید", closed)
        await self.press(OTHER, f"ar:send:{row['id']}", await self.card(row["id"], OTHER))
        self.mgr.send_reply.assert_awaited_once()

    async def test_failed_delivery_is_shown_without_learning_buttons(self):
        await self.join(ADMIN)
        row = await self.lead()
        self.mgr.send_reply.return_value = "پیام حذف شده"
        await self.own_answer(ADMIN, row, "سلام، در خدمتم.")
        owner = self.edits(OWNER)[-1]
        self.assertIn("پیام حذف شده", owner.args[0])
        self.assertFalse([b for b in self.buttons(owner.kwargs["reply_markup"]) if b.startswith("aa:")])
        answer, = await self.store.q("SELECT ok,learning FROM admin_answers")
        self.assertEqual(tuple(answer), (0, "none"))

    async def test_owner_answer_closes_the_admin_card(self):
        await self.join(ADMIN)
        row = await self.lead()
        await self.press(OWNER, f"ar:send:{row['id']}", row["admin_msg_id"])
        edit = self.edits(ADMIN)[-1]
        self.assertEqual(self.buttons(edit.kwargs["reply_markup"]), [])
        self.assertEqual(await self.store.q("SELECT * FROM admin_answers"), [])

    async def test_admin_still_gets_a_lead_the_model_could_not_draft(self):
        await self.join(ADMIN)
        self.control.lead_ai.suggest.side_effect = herald.LeadAIError("down")
        with self.assertRaises(herald.LeadAIError):
            await self.lead()
        row, = await self.store.q("SELECT * FROM ai_reply_reviews")
        self.assertTrue(await self.control.show_undrafted_lead(row))
        row = await self.review(row["id"])
        await self.press(ADMIN, f"ar:send:{row['id']}", await self.card(row["id"], ADMIN))
        self.mgr.send_reply.assert_not_awaited()
        await self.own_answer(ADMIN, row, "سلام، در خدمتم.")
        self.mgr.send_reply.assert_awaited_once()

    # -- private messages ----------------------------------------------

    async def incoming_dm(self, sender_id, msg_id, text="قیمتش چنده؟"):
        sender = herald.User(id=sender_id, first_name="مشتری", bot=False)
        event = SimpleNamespace(get_sender=AsyncMock(return_value=sender),
                                message=SimpleNamespace(id=msg_id, message=text))
        await self.control.on_dm(event, 1)

    def online(self):
        client = AsyncMock()
        client.send_message.return_value = SimpleNamespace(id=900)
        client.get_input_entity.side_effect = lambda user: herald.tl_types.InputPeerUser(user, 1)
        poster = SimpleNamespace(client=client, online=True, label="اکانت", enabled=True,
                                 reply_guard=lambda: None, advertise_guard=lambda: None,
                                 sending=contextlib.nullcontext,
                                 _account_send_error=AsyncMock(return_value=False))
        self.mgr.posters[1] = poster
        return poster

    async def test_followup_goes_only_to_the_admin_who_answered(self):
        self.online()
        await self.join(ADMIN)
        await self.join(OTHER)
        row = await self.lead()
        await self.press(ADMIN, f"ar:send:{row['id']}", await self.card(row["id"], ADMIN))
        self.bot.send_message.reset_mock()
        await self.incoming_dm(200, 50)
        await self.incoming_dm(999, 51, "سلام غریبه")
        self.assertEqual(len(self.sent_to(ADMIN)), 1)
        self.assertEqual(self.sent_to(OTHER), [])
        self.assertEqual(len(self.sent_to(OWNER)), 2)

    async def test_dm_reply_reaches_customer_and_owner_with_learning_choice(self):
        poster = self.online()
        await self.join(ADMIN, "dms")
        await self.incoming_dm(200, 50)
        mapped, = await self.store.q("SELECT control_msg_id FROM dm_map WHERE chat_id=?", (ADMIN,))
        await self.control.feed_message(self.message(ADMIN, "سلام، بستگی به حجم داره.", reply_to=mapped[0]))
        poster.client.send_message.assert_awaited_once_with(
            herald.tl_types.InputPeerUser(200, 1), "سلام، بستگی به حجم داره.")
        answer, = await self.store.q("SELECT * FROM admin_answers")
        self.assertEqual((answer["sender_id"], answer["mode"], answer["learning"]), (200, "dm", "pending"))
        self.assertTrue(any("سلام، بستگی به حجم داره." in t for t in self.sent_to(OWNER)))
        await self.press(OWNER, f"aa:tone:{answer['id']}", 1)
        example, = await self.store.q("SELECT body,mode,kind FROM ai_reply_examples")
        self.assertEqual(tuple(example), ("سلام، بستگی به حجم داره.", "tone", "dm"))
        await self.store.set_admin_perms(ADMIN, ["stats"])
        await self.control.feed_message(self.message(ADMIN, "دوباره", reply_to=mapped[0]))
        poster.client.send_message.assert_awaited_once()

    async def test_dm_reply_to_a_person_not_found_is_told_and_recorded(self):
        self.online()
        await self.join(ADMIN, "dms")
        await self.incoming_dm(200, 50)
        mapped, = await self.store.q("SELECT control_msg_id FROM dm_map WHERE chat_id=?", (ADMIN,))
        with patch.object(self.mgr, "_resolve_sender", AsyncMock(side_effect=LookupError())):
            await self.control.feed_message(self.message(ADMIN, "سلام", reply_to=mapped[0]))
        self.assertTrue(any(herald.DM_PEER_NOT_FOUND in t for t in self.sent_to(ADMIN)))
        answer, = await self.store.q("SELECT * FROM admin_answers")
        self.assertEqual(answer["ok"], 0)

    async def test_limited_admin_cannot_open_photos_or_proxies(self):
        perms = frozenset(herald.ADMIN_PERMS)
        for route in ("photos:0", "photo:1", "proxy", "proxycfg", "in:photo:1", "in:proxycfg"):
            with self.subTest(route):
                self.assertFalse(herald.limited_allows(f"h:{route}", perms))

    async def test_admin_log_keeps_the_chosen_admin_on_every_page(self):
        for n in range(6):
            await self.store.add_admin_answer(
                review_id=None, admin_id=ADMIN, admin_name="سارا", account_id=1, kind="dm", sender_id=n, sender_name=None,
                topic="manual", incoming="سلام", draft="", body="جواب", own=1, mode="dm", ok=1, error=None)
        await self.press(OWNER, f"h:admlog:0:{ADMIN}", 1)
        self.assertIn(f"h:admlog:1:{ADMIN}", self.buttons(self.edits(OWNER)[-1].kwargs["reply_markup"]))

    async def test_admin_cannot_reply_through_the_owners_message(self):
        poster = self.online()
        await self.incoming_dm(200, 50)
        await self.join(ADMIN, "dms")
        mapped, = await self.store.q("SELECT control_msg_id FROM dm_map")
        await self.control.feed_message(self.message(ADMIN, "سلام", reply_to=mapped[0]))
        poster.client.send_message.assert_not_awaited()

    # -- management group ----------------------------------------------

    TEAM = -1005

    def group_posts(self):
        return [c for c in self.bot.send_message.await_args_list if c.args[0] == self.TEAM]

    def use_group(self, topic=77):
        self.control.cfg.lead_chat_id = self.TEAM
        self.bot.create_forum_topic = AsyncMock(return_value=topic)

    async def test_answers_are_announced_in_one_topic_with_the_admin_name(self):
        self.use_group()
        await self.join(ADMIN)
        for n in (1, 2):
            row = await self.lead(n, sender=200 + n)
            await self.own_answer(ADMIN, row, f"سلام، جواب شماره {n}")
        self.bot.create_forum_topic.assert_awaited_once()
        posts = self.group_posts()
        self.assertEqual([p.kwargs["reply_to"] for p in posts], [77, 77])
        self.assertIn(f"user{ADMIN}", posts[0].args[1])
        self.assertIn("جواب شماره 1", posts[0].args[1])
        # the lead report in the group says it was answered
        self.assertTrue(any(c.kwargs.get("chat_id") == self.TEAM and c.kwargs.get("message_id") == 101
                            for c in self.bot.edit_message_text.await_args_list))

    async def test_group_without_topics_still_gets_the_answer(self):
        self.use_group()
        self.bot.create_forum_topic.side_effect = RuntimeError("CHANNEL_FORUM_MISSING")
        await self.join(ADMIN)
        row = await self.lead()
        await self.press(ADMIN, f"ar:send:{row['id']}", await self.card(row["id"], ADMIN))
        post, = self.group_posts()
        self.assertIsNone(post.kwargs["reply_to"])

    async def test_deleted_topic_is_made_again(self):
        self.use_group()
        await self.store.set("admin_answers_topic", f"{self.TEAM}:55")
        real = self.fake_send

        async def send(chat_id, text, **kw):
            if kw.get("reply_to") == 55:
                raise herald.RPCError(None, "TOPIC_DELETED", 400)
            return await real(chat_id, text, **kw)
        self.bot.send_message.side_effect = send
        await self.join(ADMIN)
        row = await self.lead()
        await self.press(ADMIN, f"ar:send:{row['id']}", await self.card(row["id"], ADMIN))
        self.assertEqual([p.kwargs["reply_to"] for p in self.group_posts()], [55, 77])

    async def test_other_send_errors_do_not_create_topics(self):
        self.use_group()
        await self.store.set("admin_answers_topic", f"{self.TEAM}:55")
        answer = await self.store.add_admin_answer(
            review_id=None, admin_id=ADMIN, admin_name="x", account_id=1, kind="lead", sender_id=1, sender_name="y",
            topic="manual", incoming="", draft="", body="b", own=1, mode="g", ok=1, error=None)
        self.bot.send_message.side_effect = herald.RPCError(None, "CHAT_WRITE_FORBIDDEN", 403)
        self.assertIsNone(await self.control.announce_admin_answer(answer))
        self.bot.create_forum_topic.assert_not_awaited()

    async def test_learning_can_be_decided_in_the_group_by_the_owner_only(self):
        self.use_group()
        await self.join(ADMIN)
        row = await self.lead()
        await self.own_answer(ADMIN, row, "سلام، در خدمتم.")
        answer, = await self.store.q("SELECT * FROM admin_answers")
        self.assertIsNotNone(answer["group_msg_id"])

        async def press(user):
            cq = SimpleNamespace(data=f"aa:tone:{answer['id']}", from_user=herald.TgUser(user, "x"), answer=AsyncMock(),
                                 message=herald.Message(self.bot, answer["group_msg_id"], herald.TgChat.of(self.TEAM)))
            await self.control.feed_callback(cq)
        await press(ADMIN)
        self.assertEqual(await self.store.q("SELECT * FROM ai_reply_examples"), [])
        self.bot.edit_message_text.reset_mock()
        await press(OWNER)
        self.assertEqual(len(await self.store.q("SELECT * FROM ai_reply_examples")), 1)
        self.assertEqual({c.args[1:3] for c in self.bot.edit_message_text.await_args_list},
                         {(self.TEAM, answer["group_msg_id"]), (OWNER, row["admin_msg_id"])})

    async def test_answers_typed_in_the_group_are_recorded_and_close_the_cards(self):
        self.use_group()
        await self.join(ADMIN)
        row = await self.lead()
        for text in ("سلام، در خدمتم.", "راستی برای چه دستگاهی؟"):
            self.control._custom[(self.TEAM, 101, OTHER)] = (GROUP, 1, "g", herald.time.monotonic() + 100)
            await self.control.feed_message(self.message(OTHER, text, reply_to=101, chat=self.TEAM))
        self.assertEqual(self.mgr.send_reply.await_count, 2)
        rows = await self.store.q("SELECT admin_id,own,ok,review_id FROM admin_answers")
        self.assertEqual([tuple(r) for r in rows], [(OTHER, 1, 1, row["id"])] * 2)
        self.assertEqual((await self.review(row["id"]))["state"], "sent")
        self.assertIn(f"user{OTHER}", self.edits(ADMIN)[-1].args[0])
        for answer in await self.store.q("SELECT id FROM admin_answers"):
            self.assertTrue(await self.store.decide_admin_answer(answer["id"], "tone"))
        self.assertEqual(len(await self.store.q("SELECT * FROM ai_reply_examples")), 2)

    async def test_owner_answers_in_the_group_are_not_admin_answers(self):
        self.use_group()
        await self.lead()
        self.control._custom[(self.TEAM, 101, OWNER)] = (GROUP, 1, "g", herald.time.monotonic() + 100)
        await self.control.feed_message(self.message(OWNER, "سلام", reply_to=101, chat=self.TEAM))
        self.mgr.send_reply.assert_awaited_once()
        self.assertEqual(await self.store.q("SELECT * FROM admin_answers"), [])

    async def test_topic_id_is_read_from_the_telegram_answer(self):
        types = herald.tl_types
        message = SimpleNamespace(id=42, action=types.MessageActionTopicCreate(title="x", icon_color=1))
        client = AsyncMock(return_value=SimpleNamespace(updates=[SimpleNamespace(), SimpleNamespace(message=message)]))
        client.get_input_entity.return_value = types.InputPeerChannel(1, 2)
        self.assertEqual(await herald.Bot(client).create_forum_topic(self.TEAM, "x"), 42)

    # -- production errors ---------------------------------------------

    async def test_message_of_an_uncached_sender_is_not_lost(self):
        user = herald.User(id=5, first_name="x")
        client = AsyncMock()
        client.get_entity.side_effect = [ValueError("no entity"), user]
        self.assertIs(await herald.Accounts._dm_sender(client, 5), user)
        client.get_dialogs.assert_awaited_once()
        client.get_entity.side_effect = ValueError("no entity")
        sender = await herald.Accounts._dm_sender(client, 5)
        await self.control.on_dm(SimpleNamespace(get_sender=AsyncMock(return_value=sender),
                                                 message=SimpleNamespace(id=1, message="سلام")), 1)
        self.assertTrue(any("سلام" in t for t in self.sent_to(OWNER)))

    # -- results -------------------------------------------------------

    async def sale(self, review_id, payment, days=1):
        paid = herald.datetime.now(herald.timezone.utc) + herald.timedelta(days=days)
        await self.store.ex("INSERT INTO ai_vpn_purchases VALUES(?,?,?)", (review_id, payment, paid.isoformat()))

    async def test_purchase_counts_for_the_last_admin_who_answered(self):
        await self.join(ADMIN)
        await self.join(OTHER)
        first = await self.lead(1, sender=200)
        await self.press(ADMIN, f"ar:send:{first['id']}", await self.card(first["id"], ADMIN))
        again = await self.lead(2, sender=200, body="هنوز سرویس می‌خوام")
        await self.press(OTHER, f"ar:send:{again['id']}", await self.card(again["id"], OTHER))
        third = await self.lead(3, sender=201)
        await self.press(ADMIN, f"ar:send:{third['id']}", await self.card(third["id"], ADMIN))
        await self.sale(first["id"], 1)
        rows = {r["admin_id"]: r for r in await self.store.admin_performance()}
        self.assertEqual((rows[ADMIN]["customers"], rows[ADMIN]["buyers"]), (2, 0))
        self.assertEqual((rows[OTHER]["customers"], rows[OTHER]["buyers"]), (1, 1))
        sale, = await self.store.admin_sales(OTHER)
        self.assertEqual(sale["sender_id"], 200)
        self.assertEqual(await self.store.admin_sales(ADMIN), [])

    async def test_purchase_long_after_the_answer_does_not_count(self):
        await self.join(ADMIN)
        row = await self.lead()
        await self.press(ADMIN, f"ar:send:{row['id']}", await self.card(row["id"], ADMIN))
        await self.sale(row["id"], 1, days=9)
        self.assertEqual(await self.store.admin_sales(ADMIN), [])

    async def test_owner_screens_open(self):
        await self.join(ADMIN)
        row = await self.lead()
        await self.own_answer(ADMIN, row, "سلام، در خدمتم.")
        await self.sale(row["id"], 1)
        answer, = await self.store.q("SELECT id FROM admin_answers")
        for data, expected in (("h:admins", f"user{ADMIN}"), (f"h:adm:{ADMIN}", "لیدها"), ("h:admnew", "https://t.me/herald_test_bot?start=adm_"),
                               ("h:admlog:0:0", "در خدمتم"), (f"h:admans:{answer['id']}", DRAFT), ("h:admtop:0", f"user{ADMIN}"),
                               (f"h:admsales:{ADMIN}:0", "مشتری"), (f"h:admdel:{ADMIN}", f"user{ADMIN}")):
            with self.subTest(data=data):
                await self.press(OWNER, data, 1)
                self.assertIn(expected, self.edits(OWNER)[-1].args[0])


if __name__ == "__main__":
    unittest.main()
