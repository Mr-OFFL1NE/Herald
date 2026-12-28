"""Acceptance tests for the profile photos of the accounts. The photos are made-up bytes."""
import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from telethon.errors import FloodWaitError, PeerFloodError, PhotoCropSizeSmallError
from telethon.tl import functions, types

import herald as h
from test_herald_spec import ADMIN, SpecCase, run_loop

JPG, PNG = b"\xff\xd8\xff\xe0", b"\x89PNG\r\n\x1a\n"
HOUR = 3600


def ref(name):
    return h.photo_ref(Path(name))


class MediaDirectoryTests(unittest.TestCase):
    def test_media_defaults_to_db_parent_after_loading_env(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            code = Path(folder)
            state = code / "state"
            voice = state / "voices" / "v1.ogg"
            voice.parent.mkdir(parents=True)
            voice.write_bytes(b"OggS")
            (code / ".env").write_text(f"DB_PATH={state / 'herald.db'}\n", encoding="utf-8")
            with patch.object(h, "HERE", code):
                self.assertEqual(h.photo_folder(3), code / "photos" / "acc_3")
                self.assertEqual(h.list_voices(), [])
                h.load_env()
                self.assertEqual(h.photo_folder(3), state / "photos" / "acc_3")
                self.assertEqual(h.list_voices(), [voice])
                self.assertEqual(h.pick_voice(), voice)

    def test_media_environment_overrides(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            photos = root / "custom-photos"
            voice = root / "custom-voices" / "v1.ogg"
            voice.parent.mkdir()
            voice.write_bytes(b"OggS")
            with patch.dict(os.environ, {
                "DB_PATH": str(root / "herald.db"),
                "HERALD_PHOTOS_DIR": str(photos),
                "HERALD_VOICES_DIR": str(voice.parent),
            }):
                self.assertEqual(h.photo_folder(0), photos / "global")
                self.assertEqual(h.list_voices(), [voice])

    def test_photos_module_override_takes_precedence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.dict(os.environ, {"HERALD_PHOTOS_DIR": str(root / "env")}), patch.object(h, "PHOTOS_DIR", root):
                self.assertEqual(h.photo_folder(0), root / "global")


class PhotoCase(SpecCase):
    env = {"PROXY_ENABLED": "0"}

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "photos"
        await super().asyncSetUp()
        self.quiet = Mock(return_value=False)
        for patcher in (patch.object(h, "PHOTOS_DIR", self.root), patch.object(self.st, "in_quiet_hours", self.quiet),
                        patch.object(self.panel, "PHOTO_BATCH_WAIT", 0.05)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client.upload_file.side_effect = lambda path: types.InputFile(1, 1, Path(path).name, "")
        await self.age(hours=49)

    async def age(self, account_id=None, **kw):
        await self.store.ex("UPDATE accounts SET added_at=? WHERE id=?", (self.ago(**kw), account_id or self.account_id))

    def photo(self, name, owner=0, content=None):
        path = h.photo_folder(owner, create=True) / name
        path.write_bytes(content or (PNG if name.endswith(".png") else JPG) + name.encode())
        return path

    async def row(self, account_id=None):
        return await self.store.account(account_id or self.account_id)

    def uploads(self, client=None):
        return [Path(call.args[0]).name for call in (client or self.client).upload_file.await_args_list]


class RotationTests(PhotoCase):
    async def test_own_photos_replace_the_shared_ones(self):
        self.photo("shared.jpg")
        self.assertEqual(await self.mgr.change_photo(self.account_id), (True, ""))
        self.photo("own.png", self.account_id)
        self.assertEqual(await self.mgr.change_photo(self.account_id), (True, ""))
        self.assertEqual(self.uploads(), ["shared.jpg", "own.png"])
        request = self.client.await_args.args[0]
        self.assertIsInstance(request, functions.photos.UploadProfilePhotoRequest)
        self.assertEqual(request.file.name, "own.png")
        self.assertEqual((await self.row())["last_photo"], "own.png")
        self.assertFalse((await self.mgr.change_photo(self.account_id))[0])  # the only one is in use
        self.assertEqual(len(self.uploads()), 2)

    async def test_recent_photos_are_avoided(self):
        for n in range(6):
            self.photo(f"{n}.jpg")
        for _ in range(30):
            self.assertTrue((await self.mgr.change_photo(self.account_id))[0])
        used = self.uploads()
        for i in range(3, len(used)):
            self.assertNotIn(used[i], used[i - 3:i])

    async def test_next_change_is_24_to_80_hours_away(self):
        for n in range(4):
            self.photo(f"{n}.jpg")
        for edge, expected in ((min, 24), (max, 80)):
            with patch.object(h.random, "uniform", side_effect=lambda *limits: edge(limits)):
                await self.mgr.change_photo(self.account_id)
            self.assertAlmostEqual((await self.row())["next_photo_at"], time.time() + expected * HOUR, delta=5)

    async def test_schedule(self):
        self.photo("a.jpg")
        await self.mgr.photo_round()
        planned = (await self.row())["next_photo_at"]
        self.assertGreaterEqual(planned, time.time() + 24 * HOUR - 5)
        self.assertLessEqual(planned, time.time() + 80 * HOUR)
        await self.mgr.photo_round()
        self.assertEqual((await self.row())["next_photo_at"], planned)
        self.assertEqual(self.uploads(), [])
        await self.store.plan_photo(self.account_id, time.time() - 1)
        await self.mgr.photo_round()
        self.assertEqual(self.uploads(), ["a.jpg"])

    async def test_a_schedule_without_photos_starts_over(self):
        await self.store.plan_photo(self.account_id, time.time() - 1)
        await self.mgr.photo_round()
        self.assertEqual((await self.row())["next_photo_at"], 0)

    async def test_when_the_schedule_waits(self):
        self.photo("a.jpg")
        await self.store.plan_photo(self.account_id, time.time() - 1)
        cases = {
            "quiet hours": lambda: patch.object(self.st, "in_quiet_hours", lambda: True),
            "memory soft": lambda: patch.object(self.mgr.memory, "level", "soft"),
            "memory hard": lambda: patch.object(self.mgr.memory, "level", "hard"),
            "offline": lambda: patch.object(self.poster, "online", False),
            "stopped": lambda: patch.object(self.poster, "enabled", False),
            "resting": lambda: patch.object(self.poster, "rest_until", time.time() + 60),
            "limited": lambda: patch.object(self.poster, "limited_until", time.monotonic() + 60),
            "proxy down": lambda: patch.object(self.poster, "proxy_block", "x"),
        }
        for name, state in cases.items():
            with self.subTest(name), state():
                await self.mgr.photo_round()
                self.assertEqual(self.uploads(), [])
        await self.mgr.photo_round()
        self.assertEqual(self.uploads(), ["a.jpg"])

    async def test_new_account_keeps_its_photo_for_48_hours(self):
        self.photo("a.jpg")
        await self.age(hours=47)
        done, reason = await self.mgr.change_photo(self.account_id)
        self.assertFalse(done)
        self.assertIn("۴۸ ساعت", reason)
        await self.store.plan_photo(self.account_id, time.time() - 1)
        await self.mgr.photo_round()
        self.assertEqual(self.uploads(), [])
        await self.age(hours=0)
        await self.store.plan_photo(self.account_id, 0)
        with patch.object(h.random, "uniform", return_value=24):
            await self.mgr.photo_round()
        self.assertAlmostEqual((await self.row())["next_photo_at"], time.time() + 48 * HOUR, delta=5)
        await self.store.ex("UPDATE accounts SET added_at=NULL")
        self.assertTrue((await self.mgr.change_photo(self.account_id))[0])

    async def test_one_account_per_round(self):
        self.photo("a.jpg")
        other = await self.store.add_account("other-session")
        await self.age(other, hours=60)
        client = AsyncMock()
        self.mgr.posters[other] = h.Poster(client, self.store, self.cfg, self.st, other)
        self.mgr.posters[other].online = True
        await self.store.plan_photo(self.account_id, time.time() - 1)
        await self.store.plan_photo(other, time.time() - 9)
        await self.mgr.photo_round()
        self.assertEqual((self.uploads(client), self.uploads()), (["a.jpg"], []))
        await self.mgr.photo_round()
        self.assertEqual(self.uploads(), ["a.jpg"])

    async def test_failures(self):
        self.photo("a.jpg")
        self.client.side_effect = FloodWaitError(request=None, capture=1000 * HOUR)
        self.assertFalse((await self.mgr.change_photo(self.account_id))[0])
        self.assertGreater((await self.row())["next_photo_at"], time.time() + 1000 * HOUR)
        self.assertEqual(self.poster.reply_guard(), "")  # only photos have to wait
        self.client.side_effect = ConnectionError
        self.assertFalse((await self.mgr.change_photo(self.account_id))[0])
        self.assertAlmostEqual((await self.row())["next_photo_at"], time.time() + 6 * HOUR, delta=5)
        self.assertIsNone((await self.row())["last_photo"])
        self.client.side_effect = PhotoCropSizeSmallError(request=None)
        self.assertIn("a.jpg", (await self.mgr.change_photo(self.account_id))[1])
        self.photo("b.jpg")
        self.client.side_effect = None
        self.assertTrue((await self.mgr.change_photo(self.account_id))[0])
        self.assertEqual(self.uploads()[-1], "b.jpg")  # a refused file is not tried again at once
        self.client.side_effect = PeerFloodError(request=None)
        self.assertEqual(await self.mgr.change_photo(self.account_id), (False, h.ACCOUNT_LIMITED))
        self.assertEqual(self.mgr._photo_changes, set())

    async def test_only_one_change_at_a_time(self):
        self.photo("a.jpg")
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(path):
            entered.set()
            await release.wait()

        self.client.upload_file.side_effect = slow
        first = asyncio.create_task(self.mgr.change_photo(self.account_id))
        await asyncio.wait_for(entered.wait(), 5)
        self.assertEqual(self.poster._sends, 1)  # a proxy change would wait
        self.assertFalse((await self.mgr.change_photo(self.account_id))[0])
        release.set()
        self.assertTrue((await first)[0])

    async def test_loop_survives_an_error(self):
        with patch.object(self.mgr, "photo_round", AsyncMock(side_effect=TypeError("bug"))) as work:
            delays = await run_loop(self.mgr.photo_loop(), 3)
        self.assertEqual(work.await_count, 3)
        self.assertTrue(all(300 <= delay <= 900 for delay in delays))

    async def test_which_files_count(self):
        self.photo("ok.JPG")
        self.photo("empty.jpg").write_bytes(b"")
        self.photo("note.gif")
        self.photo("x.part")
        with open(self.photo("big.png"), "r+b") as file:
            file.truncate(h.PHOTO_MAX_BYTES + 1)
        (self.root / "global" / "link.jpg").symlink_to(self.root / "global" / "ok.JPG")
        self.assertEqual([p.name for p in h.list_photos(0)], ["ok.JPG"])


class PanelTests(PhotoCase):
    async def press(self, data):
        self.bot.edit_message_text.reset_mock()
        answer = AsyncMock()
        message = h.Message(self.bot, 200, h.TgChat.of(ADMIN), h.TgUser(ADMIN), text="")
        await self.control.feed_callback(h.CallbackQuery(data, h.TgUser(ADMIN), message, answer))
        shown = self.bot.edit_message_text.await_args
        buttons = [b.callback_data for row in shown.kwargs["reply_markup"].inline_keyboard for b in row] if shown else []
        self.assertTrue(all(len(b.encode()) <= 64 for b in buttons))
        return shown.args[0] if shown else "", buttons, answer.await_args.args[0]

    def files(self, *files):
        """Messages as the bot sees them; each file is (name, content[, size told by Telegram])."""
        contents = {}

        async def download(message, destination):
            await asyncio.sleep(0)
            Path(destination).write_bytes(contents[message])

        self.bot.download = AsyncMock(side_effect=download)
        for name, content, *size in files:
            message = h.Message(self.bot, 300, h.TgChat.of(ADMIN), h.TgUser(ADMIN), text="",
                                image=(name, size[0] if size else len(content)))
            contents[message] = content
        return list(contents)

    async def upload(self, *files):
        await asyncio.gather(*(self.control.feed_message(m) for m in self.files(*files)))

    async def test_saved_photo_survives_code_dir_change(self):
        root = self.root.parent
        state = root / "state"
        old_release = root / "old-release"
        new_release = root / "new-release"
        for folder in (state, old_release, new_release):
            folder.mkdir()
        message, = self.files(("photo.jpg", JPG))
        with patch.dict(os.environ, {"DB_PATH": str(state / "herald.db")}, clear=True), patch.object(h, "PHOTOS_DIR", None):
            with patch.object(h, "HERE", old_release):
                self.assertTrue(await self.control.save_photo(message, self.account_id))
                saved, = h.list_photos(self.account_id)
                self.assertEqual(saved.parent, state / "photos" / f"acc_{self.account_id}")
            with patch.object(h, "HERE", new_release):
                self.assertEqual(h.list_photos(self.account_id), [saved])
                self.assertEqual(saved.read_bytes(), JPG)

    async def test_album_upload(self):
        _, buttons, _ = await self.press("h:accs")
        self.assertIn("h:photos:0", buttons)
        _, buttons, _ = await self.press("h:photos:0")
        self.assertIn("h:in:photo:0", buttons)
        await self.press("h:in:photo:0")
        await self.upload(("photo.jpg", JPG + b"1"), ("a.PNG", PNG + b"2"), ("photo.jpg", JPG + b"1"),
                          ("a.gif", b"GIF8"), ("fake.jpg", PNG), ("big.jpg", JPG, h.PHOTO_MAX_BYTES + 1))
        self.bot.send_message.assert_awaited_once()  # one answer for the whole album
        for part in ("✅ ۲ عکس", "۱ عکس تکراری", "فقط فایل .jpg و .png", "با پسوندش", "۱۰ مگابایت"):
            self.assertIn(part, self.bot_said())
        self.assertEqual(self.bot.download.await_count, 4)  # refused by name or size before downloading
        photos = h.list_photos(0)
        self.assertEqual(sorted(p.suffix for p in photos), [".jpg", ".png"])
        for path, mode in ((self.root, 0o700), (self.root / "global", 0o700), (photos[0], 0o600)):
            self.assertEqual(path.stat().st_mode & 0o777, mode)
        self.assertEqual(len(list((self.root / "global").iterdir())), 2)  # nothing half-finished

        await self.upload(("photo.jpg", JPG + b"3"))  # the prompt stays open
        self.assertEqual(len(h.list_photos(0)), 3)
        text, _, toast = await self.press("h:cancel:photo:0")
        self.assertIn("۳ عکس", text)
        self.assertEqual(toast, "✔️ تمام شد")
        await self.upload(("photo.jpg", JPG + b"4"))
        self.assertEqual(len(h.list_photos(0)), 3)

    async def test_finish_during_a_download_stays_finished(self):
        await self.press("h:in:photo:0")
        message, = self.files(("photo.jpg", JPG))
        saving = asyncio.create_task(self.control.feed_message(message))
        await asyncio.sleep(0)
        await self.press("h:cancel:photo:0")
        await saving
        self.assertEqual(self.panel._waiting, {})
        self.assertEqual(len(h.list_photos(0)), 1)

    async def test_text_is_not_a_photo(self):
        await self.press("h:in:photo:0")
        await self.send_to_bot("سلام")
        self.assertIn("این پیام عکس نبود", self.bot_said())
        self.assertEqual(h.list_photos(0), [])

    async def test_account_page_and_change_now(self):
        page = f"h:acc:{self.account_id}"
        text, buttons, _ = await self.press(page)
        self.assertIn("هنوز عکسی اضافه نشده", text)
        self.assertNotIn(f"h:photonow:{self.account_id}", buttons)
        await self.press(f"h:in:photo:{self.account_id}")
        await self.upload(("photo.jpg", JPG))
        self.assertEqual((len(h.list_photos(self.account_id)), h.list_photos(0)), (1, []))
        self.quiet.return_value = True  # a tap does not wait for the morning
        text, buttons, toast = await self.press(f"h:photonow:{self.account_id}")
        self.assertIn("عوض شد", toast)
        self.assertIn("اختصاصی (۱)", text)
        self.assertIn("آخرین تغییر: همین الان", text)
        self.assertIn(f"h:photos:{self.account_id}", buttons)
        self.assertEqual(len(self.uploads()), 1)
        self.poster.online = False
        _, _, toast = await self.press(f"h:photonow:{self.account_id}")
        self.assertIn("وصل نیست", toast)

    async def test_long_persian_name_fits_in_the_buttons(self):
        name = "عکس-پروفایل-فروشگاه-نسخه-دوم.jpg"
        self.photo(name)
        _, buttons, _ = await self.press("h:photos:0")
        for data in (f"h:photo:0:{ref(name)}", f"h:photodel:0:{ref(name)}"):
            self.assertIn(data, buttons)
            text, buttons, _ = await self.press(data)
            self.assertIn(name, text)
            self.assertLessEqual(max(len(b.encode()) for b in buttons), 64)

    async def test_preview_and_delete(self):
        for n in range(12):
            os.utime(self.photo(f"{n}.jpg"), (n, n))
        _, buttons, _ = await self.press("h:photos:0:1")
        self.assertEqual([b for b in buttons if b.startswith("h:photo:")], [f"h:photo:0:{ref('10.jpg')}", f"h:photo:0:{ref('11.jpg')}"])
        self.assertIn("h:photos:0:0", buttons)
        await self.press("h:photoshow:0:1")
        _, paths, captions = self.bot.send_photos.await_args.args
        self.assertEqual(([p.name for p in paths], captions), (["10.jpg", "11.jpg"], ["🖼 ۱۱", "🖼 ۱۲"]))
        await self.press(f"h:photoshow:0:{ref('3.jpg')}")
        self.assertEqual([p.name for p in self.bot.send_photos.await_args.args[1]], ["3.jpg"])
        _, buttons, _ = await self.press(f"h:photodel:0:{ref('3.jpg')}")
        self.assertTrue((self.root / "global" / "3.jpg").exists())
        self.assertIn(f"h:photodel!:0:{ref('3.jpg')}", buttons)
        await self.press(f"h:photodel!:0:{ref('3.jpg')}")
        self.assertFalse((self.root / "global" / "3.jpg").exists())

    async def test_bad_buttons(self):
        outside = self.root.parent / "secret.jpg"
        self.photo("a.jpg")
        outside.write_bytes(JPG)
        for data in ("h:photodel!:0:../../secret.jpg", "h:photodel!:0", f"h:photodel!:99:{ref('a.jpg')}", f"h:photodel!:x:{ref('a.jpg')}",
                     "h:photo:0:b.jpg", "h:photos:99", "h:photoshow:99:0", "h:photonow:99", "h:in:photo:99"):
            with self.subTest(data):
                await self.press(data)
        self.assertTrue(outside.exists())
        self.assertEqual(len(h.list_photos(0)), 1)
        self.assertEqual(self.panel._waiting, {})

    async def test_preview_is_sent_as_photos(self):
        client = AsyncMock()
        bot = h.Bot(client)
        await bot.send_photos(ADMIN, [Path("a.jpg")], ["1"])
        client.send_file.assert_awaited_with(ADMIN, "a.jpg", caption="1", force_document=False)
        await bot.send_photos(ADMIN, [Path("a.jpg"), Path("b.jpg")], ["1", "2"])
        client.send_file.assert_awaited_with(ADMIN, ["a.jpg", "b.jpg"], caption=["1", "2"], force_document=False)

    async def test_files_of_real_messages(self):
        def message(media, **fields):
            return h.Message.from_telethon(self.bot, NS(
                id=1, chat_id=ADMIN, sender_id=ADMIN, message="", reply_to_msg_id=None, voice=None, audio=None,
                entities=None, media=media, **fields), None).image
        self.assertEqual(message(types.MessageMediaPhoto(), photo=object(), file=NS(name=None, size=5)), ("photo.jpg", 5))
        self.assertEqual(message(types.MessageMediaDocument(), photo=None, file=NS(name="x.png", size=6)), ("x.png", 6))
        self.assertIsNone(message(None))
