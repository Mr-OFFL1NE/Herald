import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.errors import RPCError
from telethon.tl import functions, types

import herald
import herald_sales as sales
import herald_sales_sync as sync


class RavenSalesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.catalog = Path(tmp.name) / "catalog.json"
        self.product = {
            "paid_bot": "Ravens_robot", "free_bot": "JarvisVPN_Robot", "channel": "RavensVPN",
            "checked_at": datetime.now(timezone.utc).isoformat(), "buy_enabled": True,
            "trial": {"gb": 1, "hours": 3},
            "plans": [{"gb": 30, "days": 30, "toman": 129000}, {"gb": 200, "days": 30, "toman": 169000}],
        }
        self.write_catalog()
        env = patch.dict(os.environ, {"HERALD_VPN_CATALOG": str(self.catalog)})
        env.start()
        self.addCleanup(env.stop)
        db_path = Path(tmp.name) / "herald.db"
        self.store = herald.Store(str(db_path))
        self.addCleanup(self.store.close)
        self.sync_db = sqlite3.connect(db_path)
        self.sync_db.row_factory = sqlite3.Row
        self.addCleanup(self.sync_db.close)
        cfg = herald.Config()
        cfg.admin_ids = [10]
        cfg.control_chat_id = 10
        settings = herald.Settings(self.store, cfg)
        await settings.load()
        await settings.set("lead_ai", 1)
        await settings.set("lead_ai_auto", 1)
        self.bot = AsyncMock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=300)
        self.mgr = herald.Accounts(self.store, cfg, settings)
        self.mgr.send_reply = AsyncMock(return_value=None)
        self.control = herald.Control(self.bot, self.store, cfg, self.mgr)

    def write_catalog(self):
        self.catalog.write_text(json.dumps(self.product), encoding="utf-8")

    def enable_custom(self, min_days=1):
        self.product["custom"] = {"button": "پنل تحت وب", "min_days": min_days, "max_days": 90, "max_gb": 80,
                                  "prices": [[1000 * days + 2000 * gb for gb in range(1, 81)]
                                             for days in range(min_days, 91)]}
        self.product["reseller_example"] = {"gb": 30, "days": 30, "cost": 68000, "retail": 129000}
        self.write_catalog()

    def test_owner_conversation_examples(self):
        self.enable_custom()
        # Kept as evaluation examples. Customers never see a prompt containing this table.
        examples = [
            ("کسی پروکسی داره وصل شه؟", "", [], "proxy", "JarvisVPN_Robot"),
            ("فقط پروکسی تلگرام می‌خوام، کانفیگ نه.", "proxy", [], "proxy_only", "فعلاً پروکسی تلگرام نداریم"),
            ("یکی کانفیگ رایگان بده، عجله دارم.", "", [], "free", "JarvisVPN_Robot"),
            ("بچه‌ها وی‌پی‌ان معرفی کنین.", "", [], "interest", "رایگان می‌خوای"),
            ("رایگان می‌خوام.", "interest", [], "free", "JarvisVPN_Robot"),
            ("این جارویس چرا می‌گه عضو کانال شو؟ مگه رایگان نیست؟", "", [], "jarvis_join", "شرط عضویت"),
            ("کسی یه وی‌پی‌ان بده قبل خرید تست کنم؟", "", [], "trial", "تست رایگان"),
            ("ارزون‌ترین چیزی که می‌شه خرید چنده؟", "", [], "lowest", "۱ گیگ برای ۱ روزه"),
            ("فقط واسه امشب می‌خوام، ماهانه نمی‌خوام.", "", [], "price", "چند گیگ"),
            ("۲ گیگ بسه.", "price", ["فقط واسه امشب می‌خوام"], "price", "۲ گیگ برای ۱ روز"),
            ("۱۰ گیگ می‌خوام، چند؟", "", [], "price", "برای چند روز می‌خوای؟"),
            ("یه هفته.", "price", ["۱۰ گیگ می‌خوام، چند؟"], "price", "۲۷٬۰۰۰"),
            ("۱۵ گیگ ده‌روزه چنده؟", "", [], "price", "۴۰٬۰۰۰"),
            ("فقط یه گیگ می‌خوام. می‌شه؟", "", [], "price", "چند روز"),
            ("با ۵۰ هزار تومن برای یه هفته چقدر می‌تونم بگیرم؟", "", [], "budget", "۲۱ گیگ"),
            ("من فقط سه روز سفرم. چرا باید یه ماه بخرم؟", "", [], "price", "۳ روز"),
            ("پنجاه گیگ ماهانه چند؟", "", [], "price", "۵۰ گیگ برای ۳۰ روز"),
            ("اگه ۲۰ گیگ بگیرم چی؟", "price", ["پنجاه گیگ ماهانه چند؟"], "price", "۲۰ گیگ برای ۳۰ روز"),
            ("بین ۳۰ و ۶۰ گیگ موندم. ماه قبل حدود ۳۵ گیگ مصرف کردم.", "", [], "price", "۳۵ گیگ برای ۳۰ روز"),
            ("همین ۲۰ گیگ ده‌روزه خوبه، از کجا بگیرم؟", "", [], "buy", "خرید از کیف پول"),
            ("قبلی رو ایرانسل وصل نشد. مال شما کار می‌کنه؟", "", [], "trial", "همون اینترنت"),
            ("تست کردم، خوب بود. ۳۰ گیگ سی‌روزه چند؟", "trial", [], "price", "۳۰ گیگ برای ۳۰ روز"),
            ("گرونه.", "price", [], "objection", "چند گیگ"),
            ("فقط تا آخر هفته لازمش دارم.", "objection", ["قیمت ۱۰ گیگ ۳۰ روزه"], "price", "چند روز"),
            ("یه جا همین حجم رو ارزون‌تر می‌ده.", "price", ["۱۰ گیگ برای ۷ روز"], "compare", "همون تعداد روزه"),
            ("واسه کالاف می‌خوام. پینگش چنده؟", "", [], "ping", "پینگ روی خط خودت"),
            ("دوتایی می‌خوایم استفاده کنیم. هم‌زمان می‌شه؟", "", [], "devices", "پشتیبانی"),
            ("پول زدم ولی سرویسم نیومده.", "", [], "support_check", "کدوم سرویس"),
            ("همون اشتراک قبلیم رو چطوری تمدید کنم؟", "", [], "renew", "تمدید سرویس"),
            ("برای مشتریام کانفیگ می‌گیرم. عمده هم دارین؟", "", [], "reseller_active", "درخواست نمایندگی"),
            ("می‌خوام فروش رو شروع کنم. ربات خودمم می‌تونم داشته باشم؟", "", [], "reseller_bot", "ربات فروش خودت"),
            ("خودم ربات فروش دارم. همکاری با شما چه فایده‌ای داره؟", "", [], "reseller_discover", "قیمت تأمین"),
            ("بیشتر قیمت تأمین مهمه.", "reseller_discover", [], "reseller_terms", "کدوم حجم و مدت"),
            ("از هر فروش چند تومن برام می‌مونه؟", "", [], "reseller_margin", "۶۱٬۰۰۰"),
            ("خودمم می‌تونم نماینده بگیرم؟", "reseller_margin", [], "reseller_growth", "زیرنمایندگی"),
            ("زهرا پروکسی داری برام بفرستی؟", "", [], None, ""),
            ("بیا یه چنل بهت بدم پروکسی داره", "", [], None, ""),
            ("فعلاً نمی‌خوام، اگه خواستم می‌گم.", "price", [], "decline", "باشه"),
            ("ده روز می‌رم سفر، روزی حدود یه گیگ مصرف دارم", "", [], "price", "۱۰ گیگ برای ۱۰ روز"),
            ("بیاید وی پی آن بخرید تست هم میدم برید حال کنید", "", [], None, ""),
            ("فک کن فیلتر شکن بفروشی", "", [], None, ""),
        ]
        for text, prior, history, expected, phrase in examples:
            with self.subTest(text=text):
                normalized = herald.normalize_lead_text(text)
                topic = None if not prior and sales.addressed_elsewhere(normalized) else herald.vpn_sales_intent(normalized, previous_topic=prior)
                self.assertEqual(topic, expected)
                if topic:
                    need = sales.Need.in_conversation([herald.normalize_lead_text(x) for x in history], normalized)
                    offer = self.control.vpn_desk.offer(topic, "standard", normalized, links=False, need=need)
                    self.assertIn(phrase, offer.options[0])
                    self.assertFalse(herald.AD_LINK_RE.search(offer.options[0]))
        self.assertIsNone(herald.vpn_sales_intent(herald.normalize_lead_text(examples[1][0])))

    def test_one_day_is_compared_only_when_live_raven_limit_permits_it(self):
        self.enable_custom(min_days=7)
        desk = self.control.vpn_desk
        self.assertIn("حداقل مدت", desk.offer("price", "standard", "1 گیگ 1 روز", links=False).options[0])
        self.assertIn("۱ گیگ برای ۷ روزه", desk.offer("lowest", "standard", "", links=False).options[0])
        self.enable_custom(min_days=1)
        self.assertIn("۱ گیگ برای ۱ روزه", desk.offer("lowest", "standard", "", links=False).options[0])

    async def test_group_buyers_keep_separate_amounts_and_direct_decline_closes_one(self):
        self.enable_custom()
        self.store.vpn_ok.add(-1000)
        poster = herald.Poster(AsyncMock(), self.store, self.control.cfg, self.control.st, account_id=1)

        async def send(lead, body, mode, *, plain, delivery_ids, used_mode):
            delivery_ids.append(1000 + lead["msg_id"])

        self.mgr.send_reply.side_effect = send
        first = await self.approve(await self.group_review("۱۰ گیگ می‌خوام، چند؟", 1))
        second = await self.approve(await self.group_review("۲۰ گیگ می‌خوام، چند؟", 2))
        for buyer, parent, index, reply, expected in (
            (201, first, 3, "یه هفته", "۱۰ گیگ برای ۷ روز"),
            (202, second, 4, "یه هفته", "۲۰ گیگ برای ۷ روز"),
            (201, first, 5, "فعلاً نمی‌خوام، اگه خواستم می‌گم.", "باشه، هر وقت خواستی."),
        ):
            await poster._radar(-1000, SimpleNamespace(id=index, sender_id=buyer, message=reply,
                                reply_to=SimpleNamespace(reply_to_msg_id=parent["outgoing_msg_id"])), None)
            row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (index,))
            await self.control.make_queued_ai_review(row)
            row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (row["id"],))
            self.assertIn(expected, row["draft"])
            self.assertEqual((await self.approve(row))["state"], "sent")
        root, = await self.store.q("SELECT conversation_closed FROM ai_reply_reviews WHERE id=?", (first["id"],))
        self.assertTrue(root["conversation_closed"])

    async def test_group_free_choice_with_emojis_creates_jarvis_draft(self):
        self.store.vpn_ok.add(-1000)
        poster = herald.Poster(AsyncMock(), self.store, self.control.cfg, self.control.st, account_id=1)

        async def send(lead, body, mode, *, plain, delivery_ids, used_mode):
            delivery_ids.append(1000 + lead["msg_id"])

        self.mgr.send_reply.side_effect = send
        parent = await self.approve(await self.group_review("تلگرامم اصلا باز نمیکنه فیلتر شکنمم کار نمیکنه"))
        incoming = "گزینه رایگان مسلمن 😂😂😂"
        self.assertIsNone(herald.vpn_sales_intent(herald.normalize_lead_text(incoming)))
        self.assertIsNone(herald.vpn_sales_intent(
            herald.normalize_lead_text("گزینه رایگان نیست"), parent["sent_body"], "interest", direct=True,
        ))
        await poster._radar(-1000, SimpleNamespace(
            id=2, sender_id=201, message=incoming,
            reply_to=SimpleNamespace(reply_to_msg_id=parent["outgoing_msg_id"]),
        ), None)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=2")
        await self.control.make_queued_ai_review(row)
        review, = await self.store.q("SELECT state,scope,draft FROM ai_reply_reviews WHERE id=?", (row["id"],))
        self.assertEqual((review["state"], review["scope"]), ("ready", "vpn:free"))
        self.assertIn("JarvisVPN_Robot", review["draft"])
        self.assertFalse(herald.AD_LINK_RE.search(review["draft"]))
        self.mgr.send_reply.assert_awaited_once()

    async def group_review(self, incoming, message_id=1):
        await self.store.queue_lead_v2(
            group_id=-1000, msg_id=message_id, account_id=1, sender_id=200 + message_id,
            sender_name="test", sender_username=None, group_title="test", msg_link="https://t.me/example/1",
            body=incoming, category="purchase", score=90,
        )
        await self.store.update_lead(-1000, message_id, report_msg_id=100 + message_id)
        await self.store.mark_lead_reported(-1000, message_id, queue_ai=True)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (message_id,))
        await self.control.make_queued_ai_review(row)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (row["id"],))
        return row

    async def test_cooperation_groups_only_draft_matching_leads_and_reply_in_topic(self):
        account = await self.store.add_account("coop-test")
        group_id = -1001234567890
        client = AsyncMock()
        client.get_entity.return_value = SimpleNamespace(first_name="Test", username="buyer", bot=False)
        poster = herald.Poster(client, self.store, self.control.cfg, self.control.st, account_id=account)
        poster.online = True
        self.mgr.posters[account] = poster
        await self.store.add_channel_sources(["https://t.me/coopgroup"], kind="cooperation")
        source, = await self.store.channel_sources(kind="cooperation")
        await self.store.activate_channel_source(source, group_id, "Forum", account, username="coopgroup")
        await poster.refresh()
        self.assertTrue(await poster.group_send_guard(group_id))
        self.assertIsNone(await herald.pick_group(self.store, self.control.cfg, self.control.st))
        self.assertFalse(herald.cooperation_lead("فروش کانفیگ تکی گیگی ۱۰ تومان پیوی"))
        self.assertTrue(herald.cooperation_lead("تانل دارم، برای همکاری پیام بدید"))
        self.assertFalse(herald.cooperation_lead("پنل خورشیدی دارین؟"))

        message = SimpleNamespace(
            id=90, sender_id=201, message="کسی پنل و تانل برای همکاری داره؟",
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=30, reply_to_top_id=12),
        )
        await poster._radar(group_id, message, None)
        review, = await self.store.q("SELECT * FROM ai_reply_reviews")
        self.assertEqual((review["scope"], review["topic_id"]), ("cooperation", 12))
        self.assertEqual(review["source_url"], "https://t.me/coopgroup/12/90")
        with self.mock_chat_completion('{"choice": 2}') as complete:
            await self.control.make_queued_ai_review(review)
        complete.assert_called_once()
        review, = await self.store.q("SELECT * FROM ai_reply_reviews")
        self.assertEqual(review["state"], "ready")
        self.assertEqual(review["draft"], herald.cooperation_replies(message.message)[1])
        client.assert_not_awaited()
        client.get_input_entity.return_value = types.InputPeerChannel(1234567890, 1)
        client.get_messages.return_value = message
        client.side_effect = [RPCError(None, "TOPIC_CLOSED", 406), SimpleNamespace()]
        self.assertEqual((await self.approve(review))["state"], "ready")
        self.assertEqual((await self.approve(review))["state"], "sent")
        request = client.await_args.args[0]
        self.assertIsInstance(request, functions.messages.SendMessageRequest)
        self.assertEqual((request.reply_to.reply_to_msg_id, request.reply_to.top_msg_id), (90, 12))
        await self.store.remove_channel_source(source["id"], kind="cooperation")
        self.assertTrue(await poster.group_send_guard(group_id))
        self.assertIn("متوقف شده", await self.mgr.send_cooperation_reply(review, "جواب"))
        self.assertEqual(client.await_count, 2)

    async def test_cooperation_filters_general_ads_and_keeps_real_requests_and_offers(self):
        for incoming in (
            "دنبال یه ربات حرفه‌ای برای فروش VPN هستی؟ ربات فروش با پنل GUI حرفه‌ای و قیمت مناسب",
            "خبر فوری\nپنل DNS موجود بدون سرور واسطه، اولین بار در ایران",
            "یه سؤال: واسه کانفیگ موبایل اول DNS رو چک می‌کنید یا حالت تونل رو؟ من خودم اول DNS رو چک می‌کنم",
            "یه انتخاب حرفه‌ای برای فروشندگانی که دنبال پنل با کیفیت هستن. معرفی سرویس با پشتیبانی عالی.",
            "سرور میخوای؟",
            "دوستان چرا کپ کات با تانل بالا نمیاد؟",
        ):
            with self.subTest(incoming=incoming):
                self.assertEqual(herald.cooperation_replies(incoming), ())
        for incoming, hint in (
            ("پنل نمایندگی گیگی چند میدید", "پنل نمایندگی"),
            ("تانل دارم، برای همکاری پیام بدید", "ما هم پنل نمایندگی و کانفیگ عمده داریم"),
            ("دوستان هرکس مشتری فروش کانفیگ داره پنل از من فروش از تو سود نصف نصف", "ما هم پنل نمایندگی و کانفیگ عمده داریم"),
            ("دنبال تانل ایران برای فروش هستم", "ما پنل نمایندگی آماده داریم"),
            ("پنل نمایندگی میدید تو سایت میشه مدیریت کرد یا فقط داخل ربات؟", "پنل نمایندگی داریم"),
        ):
            with self.subTest(incoming=incoming):
                self.assertIn(hint, herald.cooperation_replies(incoming)[0])
        for incoming in ("پنل نمایندگی گیگی چند میدید", "پنل دارم، همکاری می‌کنم", "دنبال پنل برای فروش هستم",
                         "تانل دارم، برای همکاری پیام بدید"):
            for reply in herald.cooperation_replies(incoming):  # we supply; we are never the buyer
                with self.subTest(reply=reply):
                    self.assertRegex(reply, r"داریم|می‌دیم")
                    self.assertNotRegex(reply, r"تعرفه‌ت|قیمتت|شرایطت|لازم داریم|می‌خریم")
        options = herald.cooperation_replies("برای همکاری دنبال پنل هستم")
        with self.mock_chat_completion('{"choice": "Okay, so the user ..."}'):
            model, body = await self.control.lead_ai.choose_reply_option(
                "برای همکاری دنبال پنل هستم", options, "همکاری فروش VPN", "cooperation-catalog",
            )
        self.assertEqual((model, body), ("cooperation-catalog", options[0]))

    async def test_cooperation_panel_enrolls_groups_separately_from_channels(self):
        panel = herald.Panel(self.control)
        home = await panel.v_home()
        self.assertIn(
            "h:cgroups:0", [button.callback_data for row in home.kb.inline_keyboard for button in row],
        )
        incoming = SimpleNamespace(
            text="@PublicGroup\nhttps://t.me/+PrivateGroup", caption=None,
            entities=[], caption_entities=[], reply_markup=None,
        )
        view, done = await panel._take_sources(incoming, kind="cooperation")
        self.assertTrue(done)
        self.assertEqual(view.kb.inline_keyboard[0][0].callback_data, "h:in:coopgroup")
        self.assertEqual(await self.store.channel_sources(), [])
        private, public = await self.store.channel_sources(kind="cooperation")
        account = await self.store.add_account("join-test")
        client = AsyncMock()
        poster = herald.Poster(client, self.store, self.control.cfg, self.control.st, account_id=account)
        client.get_entity.return_value = types.Channel(
            1234567890, "Group", types.ChatPhotoEmpty(), datetime.now(timezone.utc), megagroup=True, left=True,
        )
        await poster._join_channel_source(public)
        self.assertIsInstance(client.await_args.args[0], functions.channels.JoinChannelRequest)
        active = await self.store.active_channel_source(-1001234567890, account, kind="cooperation")
        self.assertEqual(active["id"], public["id"])
        self.assertTrue((await self.store.group(-1001234567890))["cooperation_only"])
        self.assertFalse(await self.store.remove_channel_source(private["id"]))
        self.assertTrue(await self.store.remove_channel_source(private["id"], kind="cooperation"))

    def mock_chat_completion(self, result):
        ai = self.control.lead_ai
        ai._connection = AsyncMock(return_value=("local-test", "test-80b", ""))
        return patch.object(ai, "_completion", return_value=result)

    async def test_off_topic_reactions_and_unrelated_purchase_do_not_get_drafts(self):
        for i, message in enumerate(("🤣🤣 چه طبیعی جواب میده", "تو براش بگیر ببین چی میگه", "قیمت آیفون چنده؟"), 1):
            result = await self.group_review(message, i)
            self.assertEqual(result["state"], "obsolete")
        self.bot.send_message.assert_not_awaited()

    async def test_proxy_and_free_go_to_jarvis_while_paid_and_trial_go_to_raven(self):
        for index, (question, name, topic) in enumerate((
            ("پروکسی تلگرام دارین؟", "JarvisVPN_Robot", "proxy"),
            ("فیلترشکن می‌خوام", "رایگان می‌خوای", "interest"),
            ("کانفیگ رایگان دارین؟", "JarvisVPN_Robot", "free"),
            ("قبل خرید می‌تونم تست کنم؟", "Ravens_robot", "trial"),
        ), 1):
            with self.mock_chat_completion('{"choice": 1}'):
                result = await self.group_review(question, index)
            self.assertEqual(result["sales_topic"], topic)
            self.assertEqual(result["state"], "ready")
            self.assertIn(name, result["draft"])
            self.assertFalse(herald.AD_LINK_RE.search(result["draft"]))

    async def test_real_messages_are_ranked_by_intent_and_side_conversations_are_skipped(self):
        poster = herald.Poster(AsyncMock(), self.store, self.control.cfg, self.control.st, account_id=1)
        sender = AsyncMock(return_value=SimpleNamespace(bot=False, first_name="مشتری", last_name=""))
        cases = (
            ("دوستان فیلترشکن می‌خوام، کسی داره بفرسته؟", "free", "JarvisVPN_Robot"),
            ("کسی فروشنده کانفیگ وی‌توری ارزون و پرسرعت و بدون قطعی می‌شناسه؟", "value", "۱۲۹٬۰۰۰"),
            ("یکی یه کانفیگ بده", "free", "JarvisVPN_Robot"),
            ("من فیلتر شکنم خریدم ولی وصل نمیشم", "support_check", "از کدوم سرویس گرفتی؟"),
            ("پروکسی فرق داره", None, None),
            ("بیا یه چنل بهت بدم پروکسی داره", None, None),
            ("یکی پروکسی خوبی اگه داری میتونی بفرستی", "proxy", "JarvisVPN_Robot"),
            ("اسم مخاطب، پروکسی خوبی اگه داری میتونی بفرستی", None, None),
            ("کسی پروکسی داره که وصل بشه", "proxy", "JarvisVPN_Robot"),
            ("بچه‌ها وی پی ان شمام وصل نمیشه؟", None, None),
            ("۳۰ گیگ چنده؟", "price", "برای چند روز می‌خوای؟"),
            ("فیلترشکن ریون رو خریدم ولی وصل نمیشم", "support", "پشتیبانی"),
        )
        for msg_id, (question, expected, _) in enumerate(cases, 1):
            await poster._radar(-1000, SimpleNamespace(id=msg_id, sender_id=200 + msg_id, message=question), sender)
            lead = await self.store.lead(-1000, msg_id)
            self.assertEqual(lead is not None, expected is not None, question)
        pending = await self.store.pending_leads(limit=len(cases))
        self.assertLess([row["msg_id"] for row in pending].index(2), [row["msg_id"] for row in pending].index(1))
        for lead in pending:
            msg_id = lead["msg_id"]
            await self.store.update_lead(-1000, msg_id, report_msg_id=100 + msg_id)
            await self.store.mark_lead_reported(-1000, msg_id, queue_ai=True)
            row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (msg_id,))
            with self.mock_chat_completion('{"choice": 1}'):
                await self.control.make_queued_ai_review(row)
            result, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (row["id"],))
            _, topic, expected = cases[msg_id - 1]
            self.assertEqual(result["sales_topic"], topic)
            self.assertIn(expected, result["draft"])
            self.assertFalse(herald.AD_LINK_RE.search(result["draft"]))

    async def test_stale_group_draft_with_a_link_cannot_be_approved_and_private_link_is_preserved(self):
        row = await self.group_review("کانفیگ رایگان می‌خوام")
        await self.store.ex("UPDATE ai_reply_reviews SET draft='@JarvisVPN_Robot' WHERE id=?", (row["id"],))
        self.assertEqual((await self.approve(row))["state"], "ready")
        self.mgr.send_reply.assert_not_awaited()
        await self.store.record_ai_dm(1, 38, SimpleNamespace(id=502, username=None), "test", "لینک جارویس", queue_ai=True)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE kind='dm'")
        await self.control.make_queued_ai_review(row)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE kind='dm'")
        self.assertEqual(row["state"], "ready")
        self.assertIn("@JarvisVPN_Robot", row["draft"])

    def test_support_and_reseller_followups_use_the_previous_stage(self):
        for text, prior, expected in (
            ("از ریون گرفتم", "support_check", "support"),
            ("از یه ربات دیگه خریدم", "support_check", None),
            ("برای مشتری‌هام می‌گیرم", "reseller", "reseller_active"),
            ("تازه می‌خوام شروع کنم", "reseller", "reseller_start"),
            ("چطوری زیرنماینده بگیرم؟", "reseller_active", "reseller_growth"),
        ):
            self.assertEqual(herald.vpn_sales_intent(herald.normalize_lead_text(text), "پاسخ قبلی", prior), expected)
        self.product["reseller_example"] = {"gb": 30, "days": 30, "cost": 68000, "retail": 129000}
        self.write_catalog()
        offer = self.control.vpn_desk.offer("reseller_start", "standard", "تازه می‌خوام شروع کنم", links=False)
        self.assertIn("۶۸٬۰۰۰", offer.options[0])
        self.assertIn("۶۱٬۰۰۰ تومن اختلاف", offer.options[0])
        self.assertIn("قبل از هزینه‌های دیگه", offer.options[0])

    async def test_funnel_only_matches_the_first_result_after_a_relevant_sent_reply(self):
        sent = datetime.now(timezone.utc) - timedelta(days=3)
        research = {"reviewed_at": sent.isoformat(), "id": 1}
        fresh = (sent + timedelta(days=1)).isoformat()
        past = (sent - timedelta(days=1)).isoformat()
        later = (sent + timedelta(days=9)).isoformat()
        qualified = {"buyer": 100, "started_at": fresh, "occurred_at": fresh}
        old_customer = {"buyer": 101, "started_at": past, "occurred_at": fresh}
        outside = {"buyer": 102, "started_at": fresh, "occurred_at": later}
        reviews = {100: [research], 101: [dict(research, id=2)], 102: [dict(research, id=3)]}
        self.assertEqual(sync.store_first_events(self.sync_db, "jarvis_config", reviews, [qualified, old_customer, outside]), 1)
        row, = await self.store.q("SELECT review_id,outcome FROM ai_vpn_funnel_events")
        self.assertEqual(tuple(row), (1, "jarvis_config"))

    async def test_conversion_counts_unique_new_users_for_each_bot_from_sent_replies(self):
        sent = datetime.now(timezone.utc) - timedelta(days=10)
        observed = sent + timedelta(days=20)
        for i, (buyer, body, days, state) in enumerate((
            (100, "از «Ravens_robot» بگیر.", -10, "sent"),
            (100, "توی «ریون» تست بگیر.", 0, "sent"),
            (100, "از @JarvisVPN_Robot بگیر.", 0, "sent"),
            (100, "از JarvisVPN_Robot رایگان بگیر.", 1, "sent"),
            (101, "لینک ریون https://t.me/Ravens_robot", 0, "sent"),
            (102, "از «جارویس» بگیر.", 0, "sent"),
            (103, "از @Ravens_robot بگیر.", 0, "ready"),
            (105, "برای چند روز می‌خوای؟", 0, "sent"),
        ), 1):
            stamp = (sent + timedelta(days=days)).isoformat()
            await self.store.ex(
                "INSERT INTO ai_reply_reviews(kind,account_id,peer_id,message_id,sender_id,incoming,state,draft,created_at,reviewed_at) "
                "VALUES('dm',1,?,?,?,'test',?,?,?,?)", (buyer, i, buyer, state, body, stamp, stamp),
            )
        await self.store.queue_lead_v2(
            group_id=-1000, msg_id=44, account_id=1, sender_id=104, sender_name="test", sender_username=None,
            group_title="test", msg_link="", body="تست VPN می‌خوام", category="trial", score=90,
        )
        await self.store.ex("INSERT INTO lead_replies(group_id,msg_id,mode,body,ok,created_at) VALUES(-1000,44,'g',?,1,?)",
                            ("ریون رو توی «Ravens_robot» پیدا کن.", sent.isoformat()))
        raven = [(100, (sent + timedelta(days=1)).replace(tzinfo=None).isoformat()),
                 (101, (sent - timedelta(days=11)).isoformat()), (103, (sent + timedelta(days=1)).isoformat()),
                 (104, (sent + timedelta(days=6)).isoformat())]
        jarvis = [(100, (sent + timedelta(days=2)).isoformat()), (102, (sent + timedelta(days=9)).isoformat())]
        with patch.object(sync, 'raven_registrations', return_value=raven) as get_raven, \
             patch.object(sync, 'jarvis_registrations', return_value=jarvis) as get_jarvis:
            totals = sync.sync_acquisition(self.sync_db, 'Ravens_robot', 'JarvisVPN_Robot', self.catalog, observed.isoformat())
        self.assertEqual(totals, {'raven': 2, 'jarvis': 1})
        self.assertEqual(set(get_raven.call_args.args[0]), {100, 101, 104})
        self.assertEqual(set(get_jarvis.call_args.args[1]), {100, 102})
        view = (await self.control.panel.v_conversion()).text
        self.assertIn("ریون", view)
        self.assertIn("ثبت‌نام تازه · <b>۲</b>", view)
        self.assertIn("ثبت‌نام تازه · <b>۱</b>", view)

    async def test_short_proxy_request_reaches_herald_radar(self):
        poster = herald.Poster(AsyncMock(), self.store, self.control.cfg, self.control.st, account_id=1)
        sender = AsyncMock(return_value=SimpleNamespace(bot=False, first_name="مشتری", last_name=""))
        await poster._radar(-1000, SimpleNamespace(id=1, sender_id=51, message="پروکسی لطفا"), sender)
        lead = await self.store.lead(-1000, 1)
        self.assertIsNotNone(lead)
        self.assertEqual(lead["category"], "proxy")

    async def test_seller_pitches_are_excluded_but_the_same_sender_can_request_wholesale(self):
        poster = herald.Poster(AsyncMock(), self.store, self.control.cfg, self.control.st, account_id=1)
        sender = AsyncMock(return_value=SimpleNamespace(bot=False, first_name="فروشنده", last_name=""))
        await self.store.set_seller(51, True)
        await poster._radar(-1000, SimpleNamespace(id=1, sender_id=51, message="خودم کانفیگ VPN می‌فروشم"), sender)
        await poster._radar(-1000, SimpleNamespace(id=2, sender_id=52, message="فروش کانفیگ VPN",
                                                  fwd_from=SimpleNamespace(channel_post=10)), sender)
        self.assertIsNone(await self.store.lead(-1000, 1))
        self.assertIsNone(await self.store.lead(-1000, 2))
        await poster._radar(-1000, SimpleNamespace(id=3, sender_id=51, message="خودم کانفیگ VPN می‌فروشم. برای مشتری‌هام عمده دارین؟"), sender)
        lead = await self.store.lead(-1000, 3)
        self.assertEqual(lead["category"], "reseller")
        await self.store.update_lead(-1000, 3, report_msg_id=101)
        await self.store.mark_lead_reported(-1000, 3, queue_ai=True)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews")
        with self.mock_chat_completion('{"choice": 1}'):
            await self.control.make_queued_ai_review(row)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews")
        self.assertEqual(row["sales_topic"], "reseller_active")
        self.assertIn("درخواست نمایندگی", row["draft"])
        self.assertNotIn("۱۲۹٬۰۰۰", row["draft"])
        self.mgr.send_reply.assert_not_awaited()

    def test_radar_regressions_from_recent_groups(self):
        cases = (
            ("سلام وی پی ان بدون قطعی میخوای بیا پی پیام بده", "seller"),
            ("هر کس کانفیگ میخواد پیوی من بیاد", "seller"),
            ("کانفیگ پر سرعت با تست رایگان میخوای؟ بزن رو پروفایلم", "seller"),
            ("سرور قوی ترکیه ۱۰ گیگ ۶۵ هزار تومن تست موجود", "seller"),
            ("پنل نمایندگی موجود شد، هر ترابایت فقط ۴۹۷ هزار تومن، بایو چک شه", "seller"),
            ("دوستان کسی فیلتر شکن نمیخرع!؟", "seller"),
            ("وی پی ان پرسرعت بدون قطی قیمت مناسب هرکی خاس پی درخدمتم", "seller"),
            ("اگه مشکل سرعت داری سرویس های فیلترشکن ما رو تست کن، سرعت و پایداری عالی", "seller"),
            ("S VPN بالاترین سرعت، یک گیگ تست رایگان قبل خرید برای همه، جهت خرید pv", "seller"),
            ("فیلترشکن اختصاصی با گارانتی؛ کسایی که بار اول از ما خرید کنن ۳ گیگ هدیه می‌گیرن", "seller"),
            ("این پروکسی جدیده که گذاشتم بیو پینگش عجیب پایینه اگه لازم دارید بردارید", "seller"),
            ("سلام کسی وی پی ان یا فیلترشکن بدون قطعی و سریع میخواد و ارزون بیاد پیوی", "seller"),
            ("فیلتر شکن نداری بیا برات بفرستم", "seller"),
            ("پینگ", "irrelevant"),
            ("یه گپ دعوت شدم ببین چه خبره ۳۰ نفر ایز تایپینگ", "irrelevant"),
            ("از شطرنج‌بازا چرا تست دوپینگ می‌گیرن؟", "irrelevant"),
            ("تست کردم دیدم آخرش یه خواب خوب میچسبه", "irrelevant"),
            ("https://t.me/proxy?port=443", "irrelevant"),
            ("فقط واسه امشب ماشین می‌خوام", "irrelevant"),
            ("فروش کانفیگ VPN دارین؟", "purchase"),
            ("کسی فروشنده کانفیگ وی‌توری ارزون و پرسرعت و بدون قطعی می‌شناسه؟", "purchase"),
            ("خریدارم، کانفیک ۳۰ گیگ ماهانه برای ایرانسل تا ۱۲۰ هزار تومن", "purchase"),
            ("کسی کانفیگ ۳۰ گیگ پرسرعت ۱۰۰ هزار تومنی نداره؟", "purchase"),
            ("بچه‌ها وی پی ان با تست رایگان و پشتیبانی ۲۴ ساعته برای ایرانسل میخوام https://t.me/example", "trial"),
            ("پروکسی داره کسی من وصل نمیشمم", "proxy"),
            ("پروکسی خوب داری", "proxy"),
            ("باپروکسی نمیشه ویسکال وصل شد؟", "connectivity"),
            ("والا فیلتر شکنم جواب نمیده", "connectivity"),
            ("با چی وصل شدین؟", "connectivity"),
            ("یه فیل‌شکن خوب معرفی میکنید بی‌زحمت", "purchase"),
            ("هنوز فیلترشکن پایدار پیدا نکردم", "purchase"),
            ("فقط پروکسی می‌خوام کانفیگ نه", "proxy"),
            ("کانفیگ وی۲ری برای کالاف میخوام", "purchase"),
            ("کان\u200bفیگ رایگان می‌خوام", "free"),
            ("کانفیگ\u200bرایگان می‌خوام", "free"),
            ("پرو\u200bکسی تلگرام می‌خوام", "proxy"),
            ("کان\u200bفیگ موجوده، جهت خرید پیام بده", "seller"),
            ("کان\u200bفیگ روتر می‌خوام", "irrelevant"),
            ("۱۰ گیگ برای ۷ روز چند درمیاد؟", "purchase"),
            ("با ۵۰ هزار تومن برای یه هفته چقدر می‌تونم بگیرم؟", "purchase"),
            ("برای مشتریام کانفیگ میگیرم عمده دارین؟", "reseller"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                result = herald.classify_lead(text)
                self.assertEqual(result.category, expected)
                self.assertEqual(result.report, expected not in {"seller", "irrelevant"})
        normalized = herald.normalize_lead_text("برای یه هفته تا ۱۰۰٬۰۰۰ تومن بودجه دارم")
        self.assertIn("100000", normalized)
        self.assertEqual(herald.normalize_lead_text("کانفیگ\u200bرایگان"), "کانفیگ رایگان")

    async def test_short_price_reply_reads_the_local_product_context(self):
        poster = herald.Poster(AsyncMock(), self.store, self.control.cfg, self.control.st, account_id=1)
        sender = AsyncMock(return_value=SimpleNamespace(bot=False, first_name="مشتری", last_name=""))
        for index, context in enumerate(("فروش فیلترشکن ۳۰ گیگ ۱۰۰ هزار تومن", "فروش گوشی آیفون"), 1):
            msg = SimpleNamespace(id=index, sender_id=50+index, message="قیمتش؟", reply_to=SimpleNamespace(reply_to_msg_id=77),
                                  get_reply_message=AsyncMock(return_value=SimpleNamespace(message=context)))
            await poster._radar(-1000, msg, sender)
        self.assertEqual((await self.store.lead(-1000, 1))["category"], "ad_reply")
        self.assertIsNone(await self.store.lead(-1000, 2))

    async def test_seller_feedback_retires_the_preview(self):
        row = await self.group_review("کانفیگ وی‌پی‌ان می‌خوام")
        cb = self.review_action(row, "send")
        cb.data = "vf:-1000:1:seller"
        await self.control.feed_callback(cb)
        saved, = await self.store.q("SELECT state FROM ai_reply_reviews WHERE id=?", (row["id"],))
        self.assertEqual(saved["state"], "obsolete")
        self.mgr.send_reply.assert_not_awaited()

    def review_action(self, row, action, suffix=""):
        return SimpleNamespace(
            data=f"ar:{action}:{row['id']}{suffix}", from_user=SimpleNamespace(id=10, first_name="owner", last_name=""),
            message=SimpleNamespace(chat=SimpleNamespace(id=10, type="private"), message_id=row["admin_msg_id"]),
            answer=AsyncMock(),
        )

    async def manual_reply(self, row, body, message_id=410):
        self.bot.send_message.return_value = SimpleNamespace(message_id=305)
        await self.control.feed_callback(self.review_action(row, "manual"))
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        await self.control.feed_message(
            herald.Message(self.bot, message_id, herald.TgChat(10), SimpleNamespace(id=10, first_name="owner", last_name=""),
                           body, reply_to=305))
        saved, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (row["id"],))
        return saved

    def card(self):
        call = self.bot.edit_message_text.await_args
        markup = call.kwargs["reply_markup"]
        return call.args[0], [b.callback_data for line in markup.inline_keyboard for b in line] if markup else []

    async def test_manual_answer_is_sent_at_once_and_exact_text_can_be_saved_afterwards(self):
        question = "کانفیگ VPN می‌خوام"
        with self.mock_chat_completion('{"choice": 1}'):
            row = await self.group_review(question, 1)
        body = "اگه کانفیگ می‌خوای یه سر به «Ravens_robot» بزن، همون‌جا بگیر."
        saved = await self.manual_reply(row, body)
        self.mgr.send_reply.assert_awaited_once()
        self.assertEqual(self.mgr.send_reply.await_args.args[1], body)
        self.assertEqual((saved["state"], saved["feedback"], saved["draft"], saved["sent_body"]),
                         ("sent", "manual", row["draft"], body))
        example, = await self.store.q("SELECT body,mode FROM ai_reply_examples")
        self.assertEqual(tuple(example), (body, "tone"))
        text, buttons = self.card()
        self.assertIn(body, text)
        self.assertIn("ارسال و ذخیره شد", text)
        self.assertEqual(buttons, [f"ar:saveexact:{row['id']}"])
        self.assertIn("ارسال و ذخیره شد", self.bot.send_message.await_args.args[1])

        # Buttons of an old card cannot send again.
        for action, suffix in (("sendtone", ":410"), ("sendexact", ":410"), ("manualback", ":410"), ("send", "")):
            await self.control.feed_callback(self.review_action(row, action, suffix))
        await self.control.feed_callback(self.review_action(row, "saveexact"))
        self.mgr.send_reply.assert_awaited_once()
        example, = await self.store.q("SELECT body,mode FROM ai_reply_examples")
        self.assertEqual(tuple(example), (body, "exact"))
        self.assertEqual(self.card()[1], [])
        self.assertIn(body, (await self.control.panel.v_ai_examples()).text)
        for i in range(10, 23):
            await self.store.ex("INSERT INTO ai_reply_examples VALUES(?,1,'lead','interest','سوال',?,'tone',?)",
                                (i, "بگو تا پلن‌ها رو بفرستم.", herald.utcnow()))
        next_draft = await self.group_review(question + "؟", 2)
        self.assertEqual((next_draft["model"], next_draft["draft"]), ("manual-template", body))

    async def test_limited_admin_answer_is_credited_with_the_synced_purchase_but_not_learned(self):
        self.control.cfg.lead_chat_id = 10
        self.assertTrue(await self.store.redeem_admin_invite(await self.store.create_admin_invite(), 20, "سارا", None))
        question = "کانفیگ VPN می‌خوام"
        with self.mock_chat_completion('{"choice": 1}'):
            row = await self.group_review(question, 1)
        body = "اگه کانفیگ می‌خوای یه سر به «Ravens_robot» بزن، همون‌جا بگیر."
        self.bot.send_message.return_value = SimpleNamespace(message_id=305)
        user = herald.TgUser(20, "سارا")
        press = herald.CallbackQuery(f"ar:manual:{row['id']}", user, herald.Message(self.bot, 300, herald.TgChat(20)))
        await self.control.feed_callback(press)
        await self.control.feed_message(herald.Message(self.bot, 410, herald.TgChat(20), user, body, reply_to=305))
        self.assertEqual(self.mgr.send_reply.await_args.args[1], body)
        with self.mock_chat_completion('{"choice": 1}'):
            unlearned = await self.group_review(question, 2)
        self.assertNotEqual(unlearned["draft"], body)

        paid = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(tzinfo=None).isoformat()
        with patch.object(sync, "first_confirmed_purchases", return_value=[{"buyer": 201, "payment_id": 7, "paid_at": paid}]):
            self.assertEqual(sync.sync_outcomes(self.sync_db, herald.utcnow()), (1, 1))
        result, = await self.store.admin_performance(30)
        self.assertEqual((result["name"], result["customers"], result["buyers"]), ("سارا", 1, 1))

        answer, = await self.store.q("SELECT id FROM admin_answers")
        owner = herald.TgUser(10, "owner")
        await self.control.feed_callback(herald.CallbackQuery(
            f"aa:exact:{answer['id']}", owner, herald.Message(self.bot, row["admin_msg_id"], herald.TgChat(10))))
        learned = await self.group_review(question, 3)
        self.assertEqual((learned["model"], learned["draft"]), ("manual-template", body))

    async def test_private_looking_manual_answer_is_sent_without_exact_save(self):
        row = await self.group_review("کانفیگ VPN می‌خوام")
        saved = await self.manual_reply(row, "کد سفارشت 123456 بود.")
        self.assertEqual(saved["state"], "sent")
        self.assertEqual(self.card()[1], [])
        await self.control.feed_callback(self.review_action(row, "saveexact"))
        example, = await self.store.q("SELECT mode FROM ai_reply_examples")
        self.assertEqual(example["mode"], "tone")

    async def test_failed_manual_answer_stays_open_for_retry_or_return(self):
        body = "بگو چه حجمی می‌خوای تا راهنماییت کنم."
        for index, action in enumerate(("sendtone", "sendexact", "manualback"), 1):
            with self.subTest(action=action):
                row = await self.group_review("کانفیگ VPN می‌خوام", index)
                self.mgr.send_reply.reset_mock()
                self.mgr.send_reply.return_value = "اکانتی که این پیام را دیده الان وصل نیست."
                saved = await self.manual_reply(row, body, 410 + index)
                self.mgr.send_reply.assert_awaited_once()
                self.assertEqual((saved["state"], saved["manual_body"]), ("ready", body))
                self.bot.send_message.assert_awaited_once()
                self.assertIn("الان وصل نیست", self.bot.send_message.await_args.args[1])
                text, buttons = self.card()
                self.assertIn(body, text)
                self.assertEqual(buttons, [f"ar:{name}:{row['id']}:{410 + index}"
                                           for name in ("sendtone", "sendexact", "manualback")])
                self.mgr.send_reply.return_value = None
                await self.control.feed_callback(self.review_action(row, action, f":{410 + index}"))
                saved, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (row["id"],))
                if action == "manualback":
                    self.mgr.send_reply.assert_awaited_once()
                    self.assertEqual((saved["state"], saved["manual_body"]), ("ready", None))
                    self.assertIn(row["draft"], self.card()[0])
                else:
                    self.assertEqual(self.mgr.send_reply.await_count, 2)
                    self.assertEqual((saved["state"], saved["sent_body"]), ("sent", body))
                    example, = await self.store.q("SELECT mode FROM ai_reply_examples WHERE review_id=?", (row["id"],))
                    self.assertEqual(example["mode"], action.removeprefix("send"))

    async def test_manual_answer_is_kept_when_sending_is_blocked_or_uncertain(self):
        row = await self.group_review("کانفیگ VPN می‌خوام", 1)
        with patch.object(self.control, "ai_review_enabled", return_value=False):
            saved = await self.manual_reply(row, "در خدمتم، بپرس.")
        self.mgr.send_reply.assert_not_awaited()
        self.assertEqual(saved["state"], "ready")
        self.assertIn("ارسال نشد", self.bot.send_message.await_args.args[1])
        self.assertIn(f"ar:sendtone:{row['id']}:410", self.card()[1])

        # The message may have gone out, so a one-tap retry could send it twice.
        row = await self.group_review("کانفیگ VPN می‌خوام", 2)
        self.mgr.send_reply.side_effect = TimeoutError
        saved = await self.manual_reply(row, "در خدمتم، بپرس.", 411)
        self.assertEqual(saved["state"], "uncertain")
        self.assertIn("مشخص نیست", self.bot.send_message.await_args.args[1])
        self.assertEqual(self.card()[1], [])
        self.assertEqual(await self.store.q("SELECT * FROM ai_reply_examples"), [])

    async def test_reply_that_arrived_before_a_lost_connection_is_not_sent_twice(self):
        account = await self.store.add_account("reply-test")
        await self.store.upsert_group(-1000, "test", None, 5000, account)
        del self.mgr.send_reply  # use the real one
        delivered = []

        async def deliver_then_fail(peer, text, **kwargs):
            delivered.append(text)
            raise error

        client = AsyncMock()
        client.send_message.side_effect = deliver_then_fail
        poster = herald.Poster(client, self.store, self.control.cfg, self.control.st, account_id=account)
        poster.online = True
        poster._write_block = AsyncMock(return_value=("unknown", None))
        self.mgr.posters[account] = poster
        await poster.refresh()
        for index, error in enumerate((TimeoutError(), ConnectionError(), RPCError(None, "INTERNAL", 500)), 1):
            with self.subTest(type(error).__name__):
                delivered.clear()
                row = await self.group_review("کانفیگ VPN می‌خوام", index)
                self.assertEqual(row["account_id"], account)
                saved = await self.manual_reply(row, "در خدمتم، بپرس.", 410 + index)
                self.assertEqual(delivered, ["در خدمتم، بپرس."])
                self.assertEqual(saved["state"], "uncertain")
                self.assertIn("مشخص نیست", self.bot.send_message.await_args.args[1])
                self.assertEqual(self.card()[1], [])
                for action, suffix in (("sendtone", f":{410 + index}"), ("sendexact", f":{410 + index}"), ("send", "")):
                    await self.control.feed_callback(self.review_action(row, action, suffix))
                self.assertEqual(len(delivered), 1)

    async def test_uncertain_cooperation_reply_is_raised(self):
        poster = SimpleNamespace(online=True, client=AsyncMock(), reply_guard=lambda: "",
                                 group_send_guard=AsyncMock(return_value=""), sending=nullcontext)
        self.mgr.posters[1] = poster
        poster.client.get_messages.return_value = SimpleNamespace(id=5, sender_id=7, reply_to=None)
        poster.client.get_input_entity.return_value = types.InputPeerChannel(1000, 1)
        poster.client.side_effect = ValueError("Request was unsuccessful 6 time(s)")
        row = {"peer_id": -1000, "account_id": 1, "message_id": 5, "sender_id": 7, "topic_id": None}
        with patch.object(self.store, "active_channel_source", AsyncMock(return_value=True)):
            with self.assertRaises(ValueError):
                await self.mgr.send_cooperation_reply(row, "سلام")

    async def test_sent_confirmation_survives_a_failed_card_edit(self):
        row = await self.group_review("کانفیگ VPN می‌خوام")
        self.bot.edit_message_text.side_effect = RuntimeError("edit failed")
        with self.assertLogs(herald.log, "WARNING") as logs:
            saved = await self.manual_reply(row, "در خدمتم، بپرس.")
        self.assertEqual(saved["state"], "sent")
        self.assertIn("ارسال و ذخیره شد", self.bot.send_message.await_args.args[1])
        self.assertIn("card", "\n".join(logs.output))
        self.mgr.send_reply.assert_awaited_once()

    async def test_style_learning_uses_traits_without_copying_private_example(self):
        await self.store.ex(
            "INSERT INTO ai_reply_examples VALUES(1,1,'lead','interest','سوال',?,'tone',?)",
            ("دمت گرم. کد سفارشت ۱۲۳۴۵۶ بود.", herald.utcnow()),
        )
        rewrite = AsyncMock(return_value=("test-80b", "پلن‌ها توی «Ravens_robot» هستن."))
        with patch.object(self.control.lead_ai, "rewrite_vpn_copy", rewrite):
            await self.group_review("کانفیگ VPN می‌خوام", 1)
        _, profile, examples, _ = rewrite.await_args.args
        self.assertIn("دمت گرم", profile)
        self.assertNotIn("۱۲۳۴۵۶", profile)
        self.assertEqual(examples, [])
        self.assertFalse(self.control.reusable_ai_example("کد سفارشت ۱۲۳۴۵۶ بود."))

    def test_style_rewrite_retains_price_and_checkout_tokens(self):
        body = "۳۰ گیگ برای ۳۰ روز می‌شه ۱۲۹٬۰۰۰ تومن. توی @Ravens_robot بزن روی «خرید سرویس»."
        protected, facts = sales.lock_reply_facts(body)
        self.assertEqual(protected, "[F1] توی [F2] بزن روی [F3].")
        self.assertEqual(sales.restore_reply_facts("[F1] اگه خواستی، برو توی [F2] و بزن روی [F3].", facts),
                         "۳۰ گیگ برای ۳۰ روز می‌شه ۱۲۹٬۰۰۰ تومن. اگه خواستی، برو توی @Ravens_robot و بزن روی «خرید سرویس».")
        self.assertIsNone(sales.restore_reply_facts("[F1] قیمت جدید ۱۴۰ تومن توی [F2] و [F3].", facts))
        self.assertIsNone(sales.restore_reply_facts("[F1] برو توی [F2].", facts))

    async def test_model_edits_invitation_after_immutable_price_sentence(self):
        body = "۳۰ گیگ برای ۳۰ روز می‌شه ۱۲۹٬۰۰۰ تومن. توی @Ravens_robot بزن روی «خرید سرویس»."
        with self.mock_chat_completion('{"reply":"اگه VPN می‌خوای، یه سر به [F2] بزن و [F3] رو انتخاب کن."}') as complete:
            source, reply = await self.control.lead_ai.rewrite_vpn_copy(body, "لحن خودمونی", [], "")
        self.assertIn('"جواب پایه": "توی [F2] بزن روی [F3]."', complete.call_args.args[4])
        self.assertEqual(source, "test-80b")
        self.assertEqual(reply, "۳۰ گیگ برای ۳۰ روز می‌شه ۱۲۹٬۰۰۰ تومن. اگه VPN می‌خوای، یه سر به @Ravens_robot بزن و «خرید سرویس» رو انتخاب کن.")

    async def test_model_rewrite_with_extra_fields_uses_base_copy(self):
        body = "۳۰ گیگ برای ۳۰ روز می‌شه ۱۲۹٬۰۰۰ تومن. توی @Ravens_robot بزن روی «خرید سرویس»."
        output = '{"reply":"اگه خواستی یه سر به [F2] بزن و [F3] رو انتخاب کن.", "extra": true}'
        with self.mock_chat_completion(output):
            source, reply = await self.control.lead_ai.rewrite_vpn_copy(body, "لحن خودمونی", [], "")
        self.assertEqual((source, reply), ("catalog", body))

    async def approve(self, row):
        cb = SimpleNamespace(
            data=f"ar:send:{row['id']}", from_user=SimpleNamespace(id=10, first_name="owner", last_name=""),
            message=SimpleNamespace(chat=SimpleNamespace(id=10, type="private"), message_id=300), answer=AsyncMock(),
        )
        await self.control.feed_callback(cb)
        saved, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (row["id"],))
        return saved

    async def test_six_group_replies_only_follow_the_same_buyer_and_require_approval(self):
        self.store.vpn_ok.add(-1000)
        poster = herald.Poster(AsyncMock(), self.store, self.control.cfg, self.control.st, account_id=1)

        async def send(lead, body, mode, *, plain, delivery_ids, used_mode):
            self.assertEqual((lead["group_id"], lead["sender_id"], mode, plain), (-1000, 201, "g", True))
            delivery_ids.append(1000 + lead["msg_id"])

        self.mgr.send_reply.side_effect = send
        with self.mock_chat_completion('{"choice": 1}'):
            row = await self.group_review("کانفیگ VPN می‌خوام", 1)
            self.mgr.send_reply.assert_not_awaited()
            root = row["id"]
            row = await self.approve(row)
            self.assertEqual(row["outgoing_msg_id"], 1001)

            for other, message in ((999, "قیمت؟"), (201, "قیمت هندونه چنده؟")):
                await poster._radar(-1000, SimpleNamespace(id=2, sender_id=other, message=message,
                                    reply_to=SimpleNamespace(reply_to_msg_id=1001)), None)
            self.assertEqual(len(await self.store.q("SELECT id FROM ai_reply_reviews")), 1)

            for seq, question in enumerate(("اندروید", "قیمت ۳۰ گیگ ۳۰ روزه؟", "گرونه", "تست دارین؟", "از کجا بخرم؟"), 2):
                await poster._radar(-1000, SimpleNamespace(id=seq, sender_id=201, message=question,
                                    reply_to=SimpleNamespace(reply_to_msg_id=row["outgoing_msg_id"])), None)
                candidates = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (seq,))
                self.assertEqual(len(candidates), 1, question)
                candidate = candidates[0]
                self.assertEqual(candidate["conversation_id"], root)
                await self.control.make_queued_ai_review(candidate)
                row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (candidate["id"],))
                self.assertEqual(row["state"], "ready", question)
                self.assertEqual(self.mgr.send_reply.await_count, seq - 1)
                if seq == 3:
                    self.assertIn("۱۲۹٬۰۰۰ تومن", row["draft"])
                row = await self.approve(row)
                self.assertEqual(row["state"], "sent")

            await poster._radar(-1000, SimpleNamespace(id=7, sender_id=201, message="قیمتش رو بفرست",
                                reply_to=SimpleNamespace(reply_to_msg_id=row["outgoing_msg_id"])), None)
            self.assertEqual(self.mgr.send_reply.await_count, 6)
            self.assertEqual(len(await self.store.q("SELECT id FROM ai_reply_reviews")), 6)

    async def test_dm_continues_the_same_sale_but_ignores_greetings_and_new_unrelated_topics(self):
        sender = SimpleNamespace(id=321, username="test")
        client = SimpleNamespace(get_input_entity=AsyncMock(return_value=types.InputPeerUser(321, 1)),
                                 get_messages=AsyncMock(return_value=[]), send_message=AsyncMock(return_value=SimpleNamespace(id=90)))
        self.mgr.posters[2] = SimpleNamespace(online=True, client=client, reply_guard=lambda: '', sending=nullcontext)
        for message_id, text, expected in (
            (1, "سلام خوبی؟", "obsolete"), (2, "فیلترشکن دارین؟", "ready"),
            (3, "قیمت سیب‌زمینی چنده؟", "obsolete"), (4, "قیمت ۳۰ گیگ ماهانه چقدره؟", "ready"),
        ):
            await self.store.record_ai_dm(2, message_id, sender, "مشتری", text, queue_ai=True)
            candidate, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (message_id,))
            with self.mock_chat_completion('{"choice": 1}'):
                await self.control.make_queued_ai_review(candidate)
            row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (candidate["id"],))
            self.assertEqual(row["state"], expected, text)
            if message_id == 2:
                root = row["id"]
                client.get_messages.return_value = [SimpleNamespace(id=2, out=False, message=text)]
                self.assertEqual((await self.approve(row))["state"], "sent")
            if message_id == 4:
                self.assertEqual(row["conversation_id"], root)
                self.assertIn("۱۲۹٬۰۰۰", row["draft"])

    async def test_direct_prices_and_checkout_are_grounded_even_if_model_returns_analysis(self):
        with self.mock_chat_completion("Wait, maybe suggest a competitor"):
            result = await self.group_review("قیمت اشتراک وی پی ان ۳۰ گیگ ۳۰ روزه چقدره؟")
        self.assertEqual(result["model"], "catalog")
        self.assertEqual(result["sales_topic"], "price")
        self.assertIn("۱۲۹٬۰۰۰ تومن", result["draft"])
        self.assertIn("Ravens_robot", result["draft"])
        self.assertNotIn("۱۶۹٬۰۰۰", result["draft"])
        self.assertNotIn("Wait", result["draft"])
        self.mgr.send_reply.assert_not_awaited()

    async def test_price_change_invalidates_an_awaiting_approval(self):
        with self.mock_chat_completion('{"choice": 2}'):
            row = await self.group_review("وی پی ان ۳۰ گیگ ۳۰ روزه چنده؟")
        self.assertEqual(row["model"], "catalog")
        self.product["plans"][0]["toman"] = 135000
        self.write_catalog()
        cb = SimpleNamespace(
            data=f"ar:send:{row['id']}", from_user=SimpleNamespace(id=10, first_name="owner"),
            message=SimpleNamespace(chat=SimpleNamespace(id=10, type="private"), message_id=300), answer=AsyncMock(),
        )
        await self.control.feed_callback(cb)
        self.mgr.send_reply.assert_not_awaited()
        self.assertIn("تغییر کرده", cb.answer.await_args.args[0])

    def test_trial_and_unlimited_are_not_invented(self):
        desk = self.control.vpn_desk
        trial = desk.offer("trial", "standard", "تست", links=True)
        self.assertIn("تست رایگان", trial.options[0])
        self.product["trial"] = None
        self.write_catalog()
        self.assertNotIn("تست رایگان", desk.offer("trial", "standard", "تست", links=True).options[0])
        free = desk.offer("free", "standard", "رایگان", links=True)
        self.assertIn("@JarvisVPN_Robot", free.options[0])
        unlimited = desk.offer("price", "direct", "نامحدود", links=True)
        self.assertIn("قیمت پلن بدون سقف رو اینجا ندارم", unlimited.options[0])
        self.assertIn("۲۰۰ گیگ", unlimited.options[0])
        self.assertTrue(self.control.ai_review_sendable(trial.options[0], True))
        self.assertFalse(self.control.ai_review_sendable("@randomvpn_bot", True))

    def test_experiments_wait_for_enough_evidence(self):
        variants = ("direct", "next_step")
        assignments = [sales.select_approach(variants, user, "price", {}) for user in range(500)]
        sparse = {"direct": (2, 2), "next_step": (0, 3)}
        self.assertEqual(assignments, [sales.select_approach(variants, user, "price", sparse) for user in range(500)])
        strong = {"direct": (25, 30), "next_step": (1, 30)}
        learned = [sales.select_approach(variants, user, "price", strong) for user in range(500)]
        self.assertGreater(learned.count("direct"), 400)
        self.assertIn("next_step", learned)

    async def test_only_first_reply_and_later_real_purchase_count(self):
        sent = datetime.now(timezone.utc) - timedelta(days=8)
        for index, buyer in enumerate((1001, 1001, 1002), 1):
            stamp = (sent + timedelta(minutes=index)).isoformat()
            await self.store.ex(
                "INSERT INTO ai_reply_reviews(kind,account_id,peer_id,message_id,sender_id,incoming,"
                "state,sales_topic,sales_approach,created_at,reviewed_at) VALUES ('lead',1,-1000,?,?,'test',"
                "'sent','price','direct',?,?)", (index, buyer, stamp, stamp),
            )
        paid = (sent + timedelta(hours=5)).replace(tzinfo=None).isoformat()
        prior = (sent - timedelta(days=2)).replace(tzinfo=None).isoformat()
        with patch.object(sync, "first_confirmed_purchases", return_value=[
            {"buyer": 1001, "payment_id": 55, "paid_at": paid},
            {"buyer": 1002, "payment_id": 56, "paid_at": prior},
        ]):
            self.assertEqual(sync.sync_outcomes(self.sync_db, datetime.now(timezone.utc).isoformat()), (2, 1))
        self.assertEqual(await self.control.vpn_sales_results("lead", "price"), {"direct": (1, 1)})


if __name__ == "__main__":
    unittest.main()
