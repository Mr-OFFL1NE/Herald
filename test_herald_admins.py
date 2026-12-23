import asyncio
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
        return [c for c in self.bot.edit_message_text.await_args_list if c.args[1] == chat]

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
        poster = SimpleNamespace(client=client, online=True, label="اکانت", enabled=True,
                                 reply_send_guard=lambda: None, account_send_guard=lambda: None,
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
        poster.client.send_message.assert_awaited_once_with(200, "سلام، بستگی به حجم داره.")
        answer, = await self.store.q("SELECT * FROM admin_answers")
        self.assertEqual((answer["sender_id"], answer["mode"], answer["learning"]), (200, "dm", "pending"))
        self.assertTrue(any("سلام، بستگی به حجم داره." in t for t in self.sent_to(OWNER)))
        await self.press(OWNER, f"aa:tone:{answer['id']}", 1)
        example, = await self.store.q("SELECT body,mode,kind FROM ai_reply_examples")
        self.assertEqual(tuple(example), ("سلام، بستگی به حجم داره.", "tone", "dm"))
        await self.store.set_admin_perms(ADMIN, ["stats"])
        await self.control.feed_message(self.message(ADMIN, "دوباره", reply_to=mapped[0]))
        poster.client.send_message.assert_awaited_once()

    async def test_admin_cannot_reply_through_the_owners_message(self):
        poster = self.online()
        await self.incoming_dm(200, 50)
        await self.join(ADMIN, "dms")
        mapped, = await self.store.q("SELECT control_msg_id FROM dm_map")
        await self.control.feed_message(self.message(ADMIN, "سلام", reply_to=mapped[0]))
        poster.client.send_message.assert_not_awaited()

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
