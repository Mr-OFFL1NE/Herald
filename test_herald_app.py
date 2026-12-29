"""The panel as the Jarvis app sees it, consecutive numbers, and lead quality."""

import asyncio
import base64
import contextlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import herald
import herald_app

OWNER, ADMIN, GROUP = 10, 20, -1000
DRAFT = "سلام، برای چه دستگاهی می‌خوای؟"
TYPES = SimpleNamespace(TgUser=herald.TgUser, TgChat=herald.TgChat, Message=herald.Message,
                        CallbackQuery=herald.CallbackQuery)


class AppTests(unittest.IsolatedAsyncioTestCase):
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
        self.sent = []
        client = AsyncMock()

        async def send(chat_id, text=None, **kw):
            self.sent.append((chat_id, text))
            return SimpleNamespace(id=500 + len(self.sent), chat_id=chat_id, message=text)

        client.send_message.side_effect = send
        self.client = client
        self.bot = herald.Bot(client)
        self.mgr = herald.Accounts(self.store, cfg, settings)
        self.mgr.send_reply = AsyncMock(return_value=None)
        self.control = herald.Control(self.bot, self.store, cfg, self.mgr)
        self.control.lead_ai.suggest = AsyncMock(return_value=("test-model", DRAFT))
        self.door = herald_app.AppDoor(self.control, TYPES)

    async def press(self, data, message_id=1):
        return await self.door.handle({"op": "press", "data": data, "id": message_id})

    async def type(self, text):
        return await self.door.handle({"op": "input", "text": text})

    @staticmethod
    def text(reply):
        return "\n".join(m["text"] for m in reply["messages"])

    @staticmethod
    def data(reply):
        return [b["data"] for m in reply["messages"] for row in m["buttons"] for b in row]

    async def lead(self, msg_id=1, body="یه فیلترشکن خوب معرفی کنید"):
        await self.store.ensure_first_account("lead-test")
        await self.store.queue_lead_v2(
            group_id=GROUP, msg_id=msg_id, account_id=1, sender_id=200, sender_name="مشتری", sender_username=None,
            group_title="گروه", msg_link="https://t.me/example/1", body=body, category="purchase", score=90)
        await self.store.update_lead(GROUP, msg_id, report_msg_id=100 + msg_id)
        await self.store.mark_lead_reported(GROUP, msg_id, queue_ai=True)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=? AND kind='lead'", (msg_id,))
        await self.control.make_queued_ai_review(row)
        return row["id"]

    async def review(self, review_id):
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (review_id,))
        return row

    # -- the panel -----------------------------------------------------

    async def test_every_screen_opens_in_the_app_and_nothing_goes_to_telegram(self):
        await self.store.add_text("متن یک")
        await self.store.add_account("a")
        seen, queue = set(), ["h:home"]
        skip = ("!", "h:pause", "h:resume", "h:backup", "h:report", "h:x", "h:vplay", "h:arecon")
        while queue:
            data = queue.pop()
            if data in seen or not data.startswith("h:") or any(word in data for word in skip):
                continue
            seen.add(data)
            with self.subTest(data=data), self.assertNoLogs("herald", "ERROR"):
                reply = await self.press(data)
                self.assertTrue(reply["messages"], data)
                if len(seen) < 160:
                    queue += [d for d in self.data(reply) if d.count(":") < 4]
        self.assertGreater(len(seen), 40)
        self.assertEqual([s for s in self.sent if s[0] == herald_app.CHAT_ID], [])

    async def test_text_is_added_from_the_app(self):
        reply = await self.press("h:in:text")
        self.assertEqual((reply["input"]["mode"], reply["input"]["secret"]), ("text", False))
        reply = await self.type("متن تازهٔ من")
        self.assertIn("#۱", self.text(reply))
        self.assertEqual(len(await self.store.texts()), 1)

    async def test_leaving_a_question_closes_it(self):
        for mode in ("text", "acc_phone", "source"):
            with self.subTest(mode=mode):
                self.assertEqual((await self.press(f"h:in:{mode}"))["input"]["mode"], mode)
                self.assertIsNone((await self.press("h:home"))["input"])
        await self.press("h:in:text")
        self.assertIsNotNone((await self.press("h:in:acc_phone"))["input"])

    async def test_input_without_a_prompt_is_refused(self):
        reply = await self.type("سلام")
        self.assertTrue(reply["alert"])

    async def test_admin_can_be_invited_and_deleted_from_the_app(self):
        reply = await self.press("h:admins")
        self.assertIn("h:admnew", self.data(reply))
        token = await self.store.create_admin_invite()
        await self.store.redeem_admin_invite(token, ADMIN, "سارا", None)
        reply = await self.press("h:admins")
        self.assertIn(f"h:adm:{ADMIN}", self.data(reply))
        reply = await self.press(f"h:adm:{ADMIN}")
        self.assertIn(f"h:admdel:{ADMIN}", self.data(reply))
        reply = await self.press(f"h:admdel:{ADMIN}")
        self.assertIn(ADMIN, self.store.panel_admins)  # only asked so far
        await self.press(f"h:admdel!:{ADMIN}")
        self.assertNotIn(ADMIN, self.store.panel_admins)

    async def test_login_picture_reaches_the_app(self):
        self.door.screen.begin()
        await self.bot.send_login_qr(herald_app.CHAT_ID, io.BytesIO(b"png"), "اسکن کن", None)
        message, = self.door.state()["messages"]
        self.assertEqual(base64.b64decode(message["image"]), b"png")

    async def test_voice_upload(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(herald, "VOICES_DIR", Path(folder)):
            reply = await self.press("h:in:voice")
            self.assertTrue(reply["input"]["file"])
            await self.door.handle({"op": "input", "file": base64.b64encode(b"OggS1").decode()})
            self.assertEqual([p.read_bytes() for p in Path(folder).iterdir()], [b"OggS1"])

    async def test_socket_speaks_json_and_hides_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "app.sock")
            task = asyncio.create_task(self.door.run(path))
            while not Path(path).exists():
                await asyncio.sleep(0.01)
            self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)

            async def ask(raw):
                reader, writer = await asyncio.open_unix_connection(path, limit=2**22)
                writer.write(raw + b"\n")
                reply = json.loads(await reader.readline())
                writer.close()
                return reply

            self.assertTrue((await ask(b'{"op":"press","data":"h:home"}'))["messages"])
            for bad in (b"nope", b"[]", b'{"op":"x"}', b'{"op":"press","data":"ar:send:1"}'):
                self.assertFalse((await ask(bad))["ok"], bad)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.assertFalse(Path(path).exists())

    # -- waiting leads -------------------------------------------------

    async def test_lead_is_answered_from_the_inbox(self):
        review = await self.lead()
        reply = await self.press("h:inbox:0")
        self.assertIn(f"h:rev:{review}:0", self.data(reply))
        reply = await self.press(f"h:rev:{review}:0")
        self.assertIn(DRAFT, self.text(reply))
        reply = await self.press(f"h:revdo:send:{review}:0")
        self.mgr.send_reply.assert_awaited_once()
        self.assertEqual((await self.review(review))["state"], "sent")
        self.assertFalse(reply["alert"], reply["toast"])
        await self.press(f"h:revdo:send:{review}:0")
        self.mgr.send_reply.assert_awaited_once()

    async def test_own_answer_is_learned_only_on_request(self):
        for action, learned in (("plain", 0), ("sendtone", 1)):
            with self.subTest(action=action):
                review = await self.lead(msg_id=2 + learned)
                await self.press(f"h:in:revans:{review}")
                reply = await self.type(f"جواب خودم {'دو' if learned else 'یک'}")
                self.assertIn(f"h:revdo:{action}:{review}:0", self.data(reply))
                await self.press(f"h:revdo:{action}:{review}:0")
                row = await self.review(review)
                self.assertEqual((row["state"], row["sent_body"][:9]), ("sent", "جواب خودم"))
                examples = await self.store.q("SELECT 1 FROM ai_reply_examples WHERE review_id=?", (review,))
                self.assertEqual(len(examples), learned)

    async def test_failed_plain_send_keeps_the_typed_answer(self):
        review = await self.lead()
        await self.press(f"h:in:revans:{review}")
        await self.type("جواب خودم")
        self.control.approve_ai_review = AsyncMock(return_value=None)
        reply = await self.press(f"h:revdo:plain:{review}:0")
        self.assertTrue(reply["alert"])
        self.assertEqual((await self.review(review))["manual_body"], "جواب خودم")

    async def test_refused_plain_send_can_be_retried_but_an_uncertain_one_cannot(self):
        review = await self.lead()
        await self.press(f"h:in:revans:{review}")
        await self.type("جواب خودم")
        self.mgr.send_reply.return_value = "اکانت وصل نیست."
        reply = await self.press(f"h:revdo:plain:{review}:0")
        self.assertTrue(reply["alert"])
        row = await self.review(review)
        self.assertEqual((row["state"], row["manual_body"]), ("ready", "جواب خودم"))
        self.mgr.send_reply.side_effect = TimeoutError
        reply = await self.press(f"h:revdo:plain:{review}:0")
        self.assertIn(herald.SEND_UNCERTAIN, reply["toast"])
        self.assertEqual((await self.review(review))["state"], "uncertain")
        await self.press(f"h:revdo:plain:{review}:0")
        self.assertEqual(self.mgr.send_reply.await_count, 2)

    async def test_not_a_lead_is_remembered(self):
        review = await self.lead()
        await self.press(f"h:revdo:notlead:{review}:0")
        self.assertEqual((await self.review(review))["state"], "rejected")
        self.assertEqual(len(await self.store.q("SELECT 1 FROM vpn_lead_feedback WHERE feedback='irrelevant'")), 1)

    async def test_private_message_is_answered(self):
        account = await self.store.add_account("a")
        client = AsyncMock()
        client.get_input_entity.return_value = peer = herald.tl_types.InputPeerUser(77, 1)
        self.mgr.posters[account] = SimpleNamespace(online=True, client=client, label="اکانت ۱",
                                                    reply_guard=lambda: None, sending=contextlib.nullcontext)
        await self.store.touch_dm(77, None, "رضا")
        await self.store.map_control_msg(900, 77, account)
        await self.store.ex("UPDATE dm_map SET chat_id=?,incoming='سلام',at=? WHERE control_msg_id=900",
                            (OWNER, herald.utcnow()))
        reply = await self.press("h:dms")
        self.assertIn("رضا", self.text(reply))
        await self.press("h:in:dmans:900")
        await self.type("بفرمایید")
        client.send_message.assert_awaited_once_with(peer, "بفرمایید")

    async def test_limited_admin_cannot_open_the_inbox(self):
        token = await self.store.create_admin_invite()
        await self.store.redeem_admin_invite(token, ADMIN, "سارا", None)
        review = await self.lead()
        for data in ("h:inbox:0", f"h:rev:{review}:0", f"h:revdo:send:{review}:0", "h:dms", f"h:in:revans:{review}"):
            message = herald.Message(self.bot, 5, herald.TgChat(ADMIN))
            answer = AsyncMock()
            await self.control.feed_callback(herald.CallbackQuery(data, herald.TgUser(ADMIN, "سارا"), message, answer=answer))
        self.assertEqual((await self.review(review))["state"], "ready")
        self.assertIsNone(self.control.panel.waiting_for(ADMIN, ADMIN))

    # -- numbers -------------------------------------------------------

    async def test_text_numbers_restart_after_deleting(self):
        ids = [await self.store.add_text(f"متن {i}") for i in range(4)]
        await self.store.del_text(ids[0])
        await self.store.del_text(ids[1])
        self.assertEqual([self.store.number("text", i) for i in ids], ["(حذف‌شده)", "(حذف‌شده)", "#۱", "#۲"])
        self.assertEqual((await self.store.text_by_number(2))["id"], ids[3])
        self.assertIsNone(await self.store.text_by_number(3))
        reply = await self.press("h:texts:0")
        labels = [b["text"] for m in reply["messages"] for row in m["buttons"] for b in row if b["data"].startswith("h:text:")]
        self.assertEqual([label.split()[0] for label in labels], ["#۱", "#۲"])

    async def test_accounts_are_renumbered_but_own_names_stay(self):
        ids = [await self.store.add_account(f"s{i}") for i in range(4)]
        await self.store.update_account(ids[1], label="فروش")
        await self.store.update_account(ids[2], removed_at=herald.utcnow(), status="removed", enabled=0)
        await self.store.renumber_accounts()
        self.assertEqual([a["label"] for a in await self.store.accounts()], ["اکانت ۱", "فروش", "اکانت ۳"])
        await self.store.update_account(ids[1], removed_at=herald.utcnow(), status="removed", enabled=0)
        await self.store.renumber_accounts()
        self.assertEqual([a["label"] for a in await self.store.accounts()], ["اکانت ۱", "اکانت ۲"])

    async def test_sleeping_account_is_shown(self):
        first = await self.store.add_account("a")
        await self.store.update_account(first, status="active", enabled=1)
        await self.store.ex("UPDATE accounts SET rest_until=? WHERE id=?", (time.time() + 7200, first))
        reply = await self.press("h:home")
        self.assertIn("😴", self.text(reply))
        self.mgr.posters[first] = SimpleNamespace(
            online=True, enabled=True, account_id=first, label="اکانت ۱", rest_until=time.time() + 7200, limited_until=0,
            speed=SimpleNamespace(health=0, pct=100, warm_day=None))
        self.assertIn("😴", self.text(await self.press("h:accs")))
        self.assertIn("ساعت", self.text(await self.press("h:accs")))

    async def test_group_list_uses_the_same_account_numbers(self):
        first, second = await self.store.add_account("a"), await self.store.add_account("b")
        await self.store.update_account(first, removed_at=herald.utcnow(), status="removed", enabled=0)
        third = await self.store.add_account("c")
        for chat, account in ((-1, second), (-2, third)):
            await self.store.ex("INSERT INTO groups(chat_id,title,account_id,enabled,joined_at) VALUES(?,?,?,1,?)",
                                (chat, f"g{chat}", account, herald.utcnow()))
        reply = await self.press("h:groups:0")
        labels = " ".join(b["text"] for m in reply["messages"] for row in m["buttons"] for b in row)
        self.assertIn("[۱]", labels)
        self.assertIn("[۲]", labels)
        self.assertNotIn("[۳]", labels)

    async def test_inbox_hides_what_is_no_longer_a_lead(self):
        review = await self.lead(body="چه حوصله ای داری")
        self.assertNotIn(f"h:rev:{review}:0", self.data(await self.press("h:inbox:0")))

    # -- lead quality --------------------------------------------------

    def test_unrelated_messages_are_not_leads(self):
        for text in ("چه حوصله ای داری", "کسی فیلترشکن خواست بگه", "نت ملی شد همه چی قطعه", "لینکدونی کسی داره",
                     "همگی سلام پروکسی خوب کسی لازم داشته باشه درخدمتم",
                     "☑️ پروکسی ضد فیلتر https://t.me/proxy?server=a.example&port=443&secret=00",
                     "الهی خمپاره بخوره فیلترشکناتون", "جشنواره فروش ویژه کانفیگ با کد تخفیف"):
            with self.subTest(text=text):
                self.assertFalse(herald.classify_lead(text).report)
        for text in ("فیلترشکنام وصل نمیشه", "تلگرامم اصلا باز نمیکنه فیلتر شکنمم کار نمیکنه", "با چی وصل شدین؟", "کانفیگ خوب کسی داره؟", "فیلترشکن خوب معرفی کنید"):
            with self.subTest(text=text):
                self.assertTrue(herald.classify_lead(text).report)


if __name__ == "__main__":
    unittest.main()
