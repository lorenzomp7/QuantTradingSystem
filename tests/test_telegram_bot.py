"""Voce 104: lettura dei comandi e dei tasti (TelegramBot) con il finto Telegram, nessuna rete."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from core.telegram_bot import TelegramBot, TelegramClient
from tests.fake_telegram import CHAT, TOKEN, FakeTelegram
from tests.test_approval_engine import ROUND, _pending_id, make

OTHER = "8675309"


def run(coro):
    return asyncio.run(coro)


def _relay(active, primary_ok):
    return SimpleNamespace(standby=SimpleNamespace(active=active), primary_ok=primary_ok)


# ------------------------------------------------------------------ is_active
@pytest.mark.parametrize("relay, expected", [
    (None, True),                              # VM: sempre attivo
    (_relay(True, False), True),               # Render attivo con la VM giù
    (_relay(False, True), False),              # Render con la VM su: nessun getUpdates
    (_relay(True, True), False),
    (_relay(True, None), False),               # VM non ancora sondata
])
def test_is_active(relay, expected):
    bot, fake, tbot = make()
    tbot.relay = relay
    assert tbot.is_active() is expected


def test_loop_does_not_poll_when_the_relay_says_the_vm_is_up():
    bot, fake, tbot = make()
    tbot.relay = _relay(False, True)
    calls = []

    async def sleep(seconds):
        calls.append(seconds)
        tbot._stopping = True

    tbot._sleep = sleep
    run(tbot._loop())
    assert not [c for c in fake.calls if c[0] == "getUpdates"] and calls and tbot.active_reader is False


def test_loop_polls_when_active_and_waits_after_an_error():
    bot, fake, tbot = make()
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        tbot._stopping = True

    tbot._sleep = sleep
    fake.fail = ConnectionError("giù")
    run(tbot._loop())
    assert waits == [5.0] and tbot.client.ok is False and tbot.status()["ok"] is False
    assert set(tbot.status()) == {"configured", "active_reader", "ok", "last_error", "last_ok_at"}


# ------------------------------------------------------------------ f) altra chat
def test_updates_from_another_chat_are_ignored_and_logged_without_content(caplog):
    bot, fake, tbot = make()
    bot.cycle(0)
    pid = _pending_id(bot)
    fake.message("/stop segretissimo", chat=OTHER)
    fake.tap(f"ok:{pid}", chat=OTHER)
    with caplog.at_level(logging.INFO):
        assert run(tbot.poll_once()) == 2
    assert bot.broker.orders == [] and bot.engine.approvals.pending and fake.answers == [] and not bot.engine.kill_switch
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name == "quant.telegram")
    assert "chat non autorizzata (message" in ours and "chat non autorizzata (callback" in ours
    assert "segretissimo" not in caplog.text and OTHER not in ours and pid not in ours


# ------------------------------------------------------------------ tasti
def test_procedi_tap_runs_the_order_and_answers_once():
    bot, fake, tbot = make()
    bot.cycle(0)
    pid = _pending_id(bot)
    fake.tap(f"ok:{pid}")
    fake.tap(f"ok:{pid}")                                   # doppio tocco
    run(tbot.poll_once())
    assert len(bot.broker.orders) == 1
    assert [a["text"][:8] for a in fake.answers] == ["eseguito", "scaduta"]
    assert len(fake.edits) == 2 and fake.edits[0]["reply_markup"] == {"inline_keyboard": []}
    assert run(tbot.poll_once()) == 0                       # già letti: l'offset avanza


def test_lascia_stare_tap_cancels():
    bot, fake, tbot = make()
    bot.cycle(0)
    fake.tap(f"no:{_pending_id(bot)}")
    run(tbot.poll_once())
    assert bot.broker.orders == [] and bot.engine.approvals.pending == {} and fake.answers[0]["text"] == "annullato"


def test_unknown_or_malformed_button_does_nothing():
    bot, fake, tbot = make()
    fake.tap("boh")
    fake.tap("ok:")
    run(tbot.poll_once())
    assert bot.broker.orders == [] and len(fake.answers) == 2


# ------------------------------------------------------------------ comandi
def test_stato_and_riprendi_and_old_commands():
    bot, fake, tbot = make()
    bot.cycle(0)
    bot.engine.kill_switch = True
    fake.message("/stato")
    fake.message("/riprendi")
    fake.message("/stato", date=1_000)                      # più vecchio del TTL: ignorato
    tbot.clock = lambda: 1_000 + 3_600
    run(tbot.poll_once())
    texts = fake.texts()
    assert "kill_switch: attivo" in texts[-2] and "In attesa: BUY" in texts[-2]
    assert "Ripresa" in texts[-1] and bot.engine.kill_switch is False
    assert len(fake.sent) == 4                              # 2 della proposta + /stato + /riprendi


def test_riproponi_command():
    bot, fake, tbot = make()
    bot.cycle(0)
    bot.engine.decline(_pending_id(bot))
    fake.message("/riproponi")
    run(tbot.poll_once())
    assert "nuova proposta" in fake.texts()[-1] and len(bot.engine.approvals.pending) == 1


def test_stop_needs_a_confirmation_and_the_nonce_is_single_use():
    bot, fake, tbot = make(ROUND)
    done = []

    async def stop_all(command_id):
        done.append(command_id)
        return 200, {"detail": "Venduto; bot fermo"}

    tbot.stop_all = stop_all
    fake.message("/stop")
    run(tbot.poll_once())
    assert done == [] and "Confermi" in fake.texts()[-1]
    nonce = fake.buttons()[0]
    assert nonce.startswith("stop:")
    uid1, uid2 = fake.tap(nonce), fake.tap(nonce)
    run(tbot.poll_once())
    assert done == [f"tg{uid1}"] and fake.answers[0]["text"] == "Venduto; bot fermo"
    assert fake.answers[1]["text"] == "scaduta" and uid2


def test_stop_nonce_expires_after_the_ttl():
    bot, fake, tbot = make()
    now = {"t": 1_000.0}
    tbot.clock = lambda: now["t"]
    fake.message("/stop")
    run(tbot.poll_once())
    now["t"] += 11 * 60
    fake.tap(fake.buttons()[0])

    async def stop_all(command_id):
        raise AssertionError("non deve partire")

    tbot.stop_all = stop_all
    run(tbot.poll_once())
    assert fake.answers[0]["text"] == "scaduta"


def test_stop_from_another_chat_never_arrives_at_the_flatten():
    bot, fake, tbot = make()
    tbot.stop_all = lambda command_id: (_ for _ in ()).throw(AssertionError("no"))
    fake.tap("stop:abcd", chat=OTHER)
    run(tbot.poll_once())
    assert fake.answers == []


def test_polling_errors_never_leak_the_token(caplog):
    bot, fake, tbot = make()
    fake.fail = RuntimeError(f"boom {TOKEN}")
    with caplog.at_level(logging.DEBUG):
        run(tbot.poll_once())
    assert TOKEN not in caplog.text and TOKEN not in str(tbot.status())
