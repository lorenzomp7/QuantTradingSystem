"""Finto Telegram per i test della voce 104: nessuna rete. Si passa come `transport` di `TelegramClient`."""
from __future__ import annotations

from collections import deque

CHAT = "5550142"
TOKEN = "123456:SECRET-TOKEN-XYZ"


class FakeTelegram:
    """Registra sendMessage/answerCallbackQuery/editMessageReplyMarkup e serve getUpdates da una coda."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.sent: list[dict] = []            # payload di sendMessage
        self.answers: list[dict] = []
        self.edits: list[dict] = []
        self.queue: deque = deque()
        self.fail: BaseException | None = None      # sollevata a ogni chiamata (Telegram giù)
        self._next_id = 1

    def __call__(self, method: str, payload: dict) -> dict:
        self.calls.append((method, payload))
        if self.fail is not None:
            raise self.fail
        if method == "sendMessage":
            self.sent.append(payload)
            return {"ok": True, "result": {"message_id": len(self.sent)}}
        if method == "answerCallbackQuery":
            self.answers.append(payload)
            return {"ok": True, "result": True}
        if method == "editMessageReplyMarkup":
            self.edits.append(payload)
            return {"ok": True, "result": True}
        if method == "getUpdates":
            offset = payload.get("offset") or 0
            out = [u for u in self.queue if u["update_id"] >= offset]
            self.queue = deque(out)
            return {"ok": True, "result": list(out)}
        return {"ok": False, "error_code": 404}

    # ------------------------------------------------------------ Aggiornamenti in ingresso
    def _uid(self) -> int:
        self._next_id += 1
        return self._next_id

    def message(self, text: str, chat: str = CHAT, date: float | None = None) -> int:
        uid = self._uid()
        msg = {"chat": {"id": int(chat)}, "text": text}
        if date is not None:
            msg["date"] = date
        self.queue.append({"update_id": uid, "message": msg})
        return uid

    def tap(self, data: str, chat: str = CHAT, message_id: int = 7) -> int:
        uid = self._uid()
        self.queue.append({"update_id": uid, "callback_query": {
            "id": f"cb{uid}", "data": data, "message": {"chat": {"id": int(chat)}, "message_id": message_id}}})
        return uid

    # ------------------------------------------------------------ Lettura dei messaggi inviati
    def texts(self) -> list[str]:
        return [p["text"] for p in self.sent]

    def buttons(self, index: int = -1) -> list[str]:
        markup = self.sent[index].get("reply_markup") or {}
        return [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]
