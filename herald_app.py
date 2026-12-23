"""Local door for the Jarvis app: the owner's Herald panel over a Unix socket.

The app shows the very same screens as the Telegram panel. A button press or a
typed answer goes through the normal bot handlers, in a chat that exists only
here, so nothing has to be written twice and new screens appear in the app by
themselves. One JSON object per connection, in both directions.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

import herald_board

log = logging.getLogger("herald.app")

CHAT_ID = 1  # no Telegram user has this id
MAX_FILE = 5 * 1024 * 1024
MAX_REQUEST = MAX_FILE * 4 // 3 + 64 * 1024
SECRET_INPUTS = {"acc_code", "acc_pass", "acc_email_code", "accountapi"}
SINGLE_LINE = {"acc_phone", "acc_qr_phone", "acc_email", "acc_code", "acc_pass", "acc_email_code", "leadapi", "leadmodel", "tbio"}


class Screen:
    """The messages the app currently shows. A new action replaces what the last one showed."""

    KEEP = 40

    def __init__(self) -> None:
        self._messages: dict[int, dict[str, Any]] = {}
        self._next = 1
        self._turn = 0

    def begin(self) -> None:
        self._turn += 1

    def put(self, text: str, markup: Any = None, *, html: bool = False, image: bytes = b"", message_id: int = 0) -> int:
        if not message_id:
            message_id, self._next = self._next, self._next + 1
        self._next = max(self._next, message_id + 1)
        self._messages[message_id] = {
            "id": message_id, "text": text, "html": html, "turn": self._turn,
            "image": base64.b64encode(image).decode() if image else "",
            "buttons": [
                [{"text": b.text, "data": b.callback_data or "", "url": b.url or ""} for b in row]
                for row in (markup.inline_keyboard if markup else []) if row
            ],
        }
        while len(self._messages) > self.KEEP:
            self._messages.pop(min(self._messages))
        return message_id

    def changed(self) -> bool:
        """Did the current action show anything, or was it only a toast?"""
        return any(m["turn"] == self._turn for m in self._messages.values())

    def remove(self, message_id: int) -> None:
        self._messages.pop(message_id, None)

    def visible(self) -> list[dict[str, Any]]:
        """Newest action's messages; an action that only gave a toast keeps the old ones."""
        if not self._messages:
            return []
        turn = max(m["turn"] for m in self._messages.values())
        for key in [key for key, m in self._messages.items() if m["turn"] < turn]:
            del self._messages[key]
        return [{k: v for k, v in m.items() if k != "turn"} for _, m in sorted(self._messages.items())]


class BadRequest(Exception):
    pass


class AppDoor:
    def __init__(self, control: Any, types: Any) -> None:
        self.control, self.types = control, types
        self.screen = Screen()
        self._lock = asyncio.Lock()
        self.board = herald_board.Board(control)
        control.bot.app = self.screen

    @property
    def owner(self) -> Any:
        return self.types.TgUser(self.control.cfg.control_chat_id, "مدیر")

    async def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        if op == "state":
            return self.state()
        if op == "board":
            view = request.get("view")
            if view not in herald_board.VIEWS:
                raise BadRequest("unknown view")
            return {"board": await self.board.view(view, int(request.get("days") or 7))}
        async with self._lock:  # one owner, one thing at a time
            if op == "press":
                return await self.press(str(request.get("data") or ""), int(request.get("id") or 0))
            if op == "input":
                return await self.input(request)
        raise BadRequest("unknown op")

    async def press(self, data: str, message_id: int) -> dict[str, Any]:
        if not data.startswith(("h:", "aa:")) or len(data) > 200:
            raise BadRequest("bad button")
        answers: list[tuple[str, bool]] = []

        async def answer(text: str | None, alert: bool) -> None:
            if text:
                answers.append((text, alert))

        self.screen.begin()
        panel, key = self.control.panel, (CHAT_ID, self.owner.id)
        prompt = panel._waiting.get(key)
        message = self.types.Message(self.control.bot, message_id, self.types.TgChat(CHAT_ID))
        await self.control.feed_callback(self.types.CallbackQuery(data, self.owner, message, answer=answer))
        if prompt is not None and panel._waiting.get(key) is prompt and self.screen.changed():
            # Moved on to another screen: what is typed next must not land in the old question.
            panel._waiting.pop(key, None)
            if prompt[0].startswith("acc_"):
                await self.control.mgr.login_cancel(self.owner.id)
        toast, alert = answers[-1] if answers else ("", False)
        return {**self.state(), "toast": toast, "alert": alert}

    async def input(self, request: dict[str, Any]) -> dict[str, Any]:
        if self._prompt() is None:
            return {**self.state(), "toast": "مهلت این ورودی تمام شده. دوباره دکمه‌اش را بزن.", "alert": True}
        text = request.get("text")
        if text is not None and (not isinstance(text, str) or len(text) > 8000):
            raise BadRequest("bad text")
        raw, voice = None, None
        if request.get("file"):
            try:
                raw = base64.b64decode(request["file"], validate=True)
            except (binascii.Error, ValueError, TypeError):
                raise BadRequest("bad file") from None
            if not raw or len(raw) > MAX_FILE:
                raise BadRequest("bad file size")
            voice = True
        self.screen.begin()
        message = self.types.Message(self.control.bot, 0, self.types.TgChat(CHAT_ID), self.owner, text or "",
                                     raw=raw, voice=voice)
        await self.control.feed_message(message)
        return {**self.state(), "toast": "", "alert": False}

    def _prompt(self) -> str | None:
        waiting = self.control.panel.waiting_for(CHAT_ID, self.owner.id)
        return waiting.partition(":")[0] if waiting else None

    def state(self) -> dict[str, Any]:
        mode = self._prompt()
        return {
            "messages": self.screen.visible(), "toast": "", "alert": False,
            "input": None if mode is None else {
                "mode": mode, "secret": mode in SECRET_INPUTS, "single_line": mode in SINGLE_LINE, "file": mode == "voice",
            },
        }

    # -- socket ----------------------------------------------------------

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), 30)
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise BadRequest("bad request")
                reply = {"ok": True, **await self.handle(request)}
            except (BadRequest, ValueError, TypeError, TimeoutError) as error:
                # Never the request itself: it may hold a login code or a password.
                reply = {"ok": False, "error": str(error) if isinstance(error, BadRequest) else "bad request"}
            except Exception as error:
                log.error("app request failed: %s", type(error).__name__)
                reply = {"ok": False, "error": "failed"}
            writer.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def run(self, path: str, group: str = "") -> None:
        """Serve until cancelled. The socket is for root and `group` only."""
        target = Path(path)
        target.unlink(missing_ok=True)
        old = os.umask(0o177)
        try:
            server = await asyncio.start_unix_server(self._serve, path=str(target), limit=MAX_REQUEST)
        finally:
            os.umask(old)
        if group:
            shutil.chown(target.parent, group=group)
            shutil.chown(target, group=group)
            target.chmod(0o660)
        try:
            async with server:
                await server.serve_forever()
        finally:
            target.unlink(missing_ok=True)


