"""The Telegram bot: who may use it, what it keeps, and what it never shows.

A local mock plays Telegram. ``test_telegram_app.py`` covers the real chat route.
"""
import asyncio
import json
import logging
import time
from pathlib import Path

import pytest

from src import constants, secret_storage, shutdown
from src.telegram import store, turn
from src.telegram.api import BotApi
from src.telegram.errors import TelegramError
from src.telegram.service import MAX_WAITING, TelegramService, private_sender, split_text
from tests.helpers.telegram_mock import TOKEN, TelegramMock

ALICE, BOB, STRANGER = 1001, 1002, 1003


class Accounts:
    def __init__(self):
        self.created = {"alice": 1.0, "bob": 2.0}

    def get_user_created_stamp(self, owner):
        return self.created.get(owner)


@pytest.fixture
def telegram(tmp_path, monkeypatch):
    mock = TelegramMock()
    monkeypatch.setattr(constants, "TELEGRAM_FILE", str(tmp_path / "telegram.json"))
    monkeypatch.setattr(constants, "TELEGRAM_API_BASE", mock.url)
    monkeypatch.setattr(constants, "TELEGRAM_POLL_SECONDS", 1)
    monkeypatch.setattr(secret_storage, "_KEY_PATH", tmp_path / ".app_key")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    secret_storage.reset_cached_key()
    shutdown.reset()
    yield mock
    mock.close()
    secret_storage.reset_cached_key()


@pytest.fixture
def asked(monkeypatch):
    """Answers without a model, and records who asked what."""
    questions = []

    async def ask(_app, link, session_id, message):
        questions.append((link.owner, session_id, message))
        return f"answer for {link.owner}"

    monkeypatch.setattr(turn, "ask", ask)
    monkeypatch.setattr(turn, "open_chat", lambda _sessions, link: f"chat-of-{link.owner}")
    return questions


def make_service(accounts=None):
    return TelegramService(app=None, session_manager=None, auth_manager=accounts or Accounts())


async def until(condition, seconds=10):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "the bot did not get there in time"
        await asyncio.sleep(0.01)


async def handled(mock, update_id):
    """Wait until the bot has asked for what comes after this update."""
    await until(lambda: any(name == "getUpdates" and (body.get("offset") or 0) > update_id
                            for name, body in list(mock.calls)))


def link(owner, telegram_id, created):
    code, _ = store.create_code(owner, created)
    return store.use_code(code, str(telegram_id), owner.title())


async def test_two_users_reach_only_their_own_account(telegram, asked):
    service = make_service()
    await service.configure(token=TOKEN, enabled=True)
    try:
        for person, owner, created in ((ALICE, "alice", 1.0), (BOB, "bob", 2.0)):
            code, _ = store.create_code(owner, created)
            telegram.write(person, f"/start {code}")
        await until(lambda: telegram.replies(ALICE) and telegram.replies(BOB))
        telegram.write(ALICE, "from alice")
        telegram.write(BOB, "from bob")
        await until(lambda: len(telegram.replies(ALICE)) == 2 and len(telegram.replies(BOB)) == 2)
    finally:
        await service.stop()
    assert sorted(asked) == [("alice", "chat-of-alice", "from alice"), ("bob", "chat-of-bob", "from bob")]
    assert telegram.replies(ALICE)[1] == "answer for alice"
    assert telegram.replies(BOB)[1] == "answer for bob"


async def test_only_private_messages_of_linked_accounts_reach_a_model(telegram, asked):
    service = make_service()
    await service.configure(token=TOKEN, enabled=True)
    link("alice", ALICE, 1.0)
    try:
        telegram.write(STRANGER, "let me in")
        for kind in ("group", "supergroup", "channel"):
            telegram.write(ALICE, "hello group", chat={"id": -5, "type": kind})
        telegram.write(ALICE, "as a business", business_connection_id="b")
        telegram.write(ALICE, "somebody else wrote this", forward_origin={"type": "user"})
        telegram.write(ALICE, None, photo=[{"file_id": "x"}])
        await handled(telegram, telegram.write(STRANGER, "/start"))
    finally:
        await service.stop()
    assert asked == []
    assert telegram.replies(-5) == []
    assert len(telegram.replies(STRANGER)) == 1 and "private Odysseus bot" in telegram.replies(STRANGER)[0]
    assert [text.split(".")[0] for text in telegram.replies(ALICE)] == [
        "Forwarded messages are not read", "Only text messages work here"]


@pytest.mark.parametrize("message", [
    {}, {"chat": {"id": 1, "type": "private"}}, {"chat": {"id": 2, "type": "private"}, "from": {"id": 1}},
    {"chat": {"id": 1, "type": "private"}, "from": {"id": 1, "is_bot": True}},
    {"chat": {"id": 1, "type": "private"}, "from": {"id": 1}, "sender_chat": {"id": 9}},
])
def test_messages_without_one_clear_private_sender_are_ignored(message):
    assert private_sender(message) is None


def test_a_code_works_once_and_expires(telegram, monkeypatch):
    code, _ = store.create_code("alice", 1.0)
    assert code not in Path(constants.TELEGRAM_FILE).read_text()
    assert store.use_code("guess", "7", "x") is None
    assert store.use_code(code, str(ALICE), "Alice").owner == "alice"
    assert store.use_code(code, str(BOB), "Bob") is None

    late, expires = store.create_code("bob", 2.0)
    monkeypatch.setattr(store.time, "time", lambda: expires + 1)
    assert store.use_code(late, str(BOB), "Bob") is None
    assert store.link_of(str(BOB)) is None


def test_a_user_has_one_telegram_account(telegram):
    link("alice", ALICE, 1.0)
    link("alice", STRANGER, 1.0)
    assert store.link_of(str(ALICE)) is None
    assert store.link_for("alice").telegram_id == str(STRANGER)


async def test_a_linked_account_cannot_be_moved_by_someone_elses_code(telegram, asked):
    service = make_service()
    await service.configure(token=TOKEN, enabled=True)
    link("alice", ALICE, 1.0)
    code, _ = store.create_code("bob", 2.0)
    try:
        telegram.write(ALICE, f"/start {code}")
        await until(lambda: telegram.replies(ALICE))
    finally:
        await service.stop()
    assert 'already linked to "alice"' in telegram.replies(ALICE)[0]
    assert store.link_of(str(ALICE)).owner == "alice"


async def test_deleted_or_recreated_account_loses_its_link(telegram):
    accounts = Accounts()
    service = make_service(accounts)
    link("alice", ALICE, 1.0)
    assert service.linked(str(ALICE)).owner == "alice"
    accounts.created["alice"] = 9.0
    assert service.linked(str(ALICE)) is None
    del accounts.created["alice"]
    assert service.linked(str(ALICE)) is None


def test_rename_and_removal_follow_the_account(telegram):
    link("alice", ALICE, 1.0)
    link("bob", BOB, 2.0)
    store.rename_owner("alice", "ann")
    assert store.link_of(str(ALICE)).owner == "ann"
    store.remove_owner("ann")
    assert store.link_of(str(ALICE)) is None
    assert store.link_of(str(BOB)).owner == "bob"


async def test_unlink_stops_a_running_answer(telegram, monkeypatch):
    service = make_service()
    started, ended = asyncio.Event(), asyncio.Event()

    async def ask(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    monkeypatch.setattr(turn, "ask", ask)
    monkeypatch.setattr(turn, "open_chat", lambda *_: "chat")
    await service.configure(token=TOKEN, enabled=True)
    link("alice", ALICE, 1.0)
    try:
        telegram.write(ALICE, "long question")
        await asyncio.wait_for(started.wait(), 10)
        telegram.write(ALICE, "/unlink")
        await asyncio.wait_for(ended.wait(), 10)
        await until(lambda: telegram.replies(ALICE))
    finally:
        await service.stop()
    assert [text[:38] for text in telegram.replies(ALICE)] == ["This Telegram account is disconnected."]
    assert store.link_of(str(ALICE)) is None


async def test_messages_work_after_unlinking_and_linking_again(telegram, asked):
    """Telegram can deliver a question and /unlink together, after an outage."""
    service = make_service()
    store.save_bot(TOKEN, 1, "bot")
    store.set_enabled(True)
    link("alice", ALICE, 1.0)
    telegram.write(ALICE, "question")
    telegram.write(ALICE, "/unlink")
    await service.start()
    try:
        await until(lambda: telegram.replies(ALICE))
        link("alice", ALICE, 1.0)
        telegram.write(ALICE, "after")
        await until(lambda: "answer for alice" in telegram.replies(ALICE))
    finally:
        await service.stop()
    assert [message for _, _, message in asked] == ["after"]
    assert not service._workers and not service._senders


async def test_a_stranger_cannot_hold_up_the_others(telegram, asked):
    service = make_service()
    await service.configure(token=TOKEN, enabled=True)
    link("alice", ALICE, 1.0)
    send = service._send

    async def slow_for_strangers(bot, telegram_id, text, **options):
        if telegram_id == str(STRANGER):
            assert options["attempts"] == 1
            await asyncio.Event().wait()
        await send(bot, telegram_id, text, **options)

    service._send = slow_for_strangers
    try:
        for _ in range(4):
            telegram.write(STRANGER, "/start")
        telegram.write(ALICE, "/status")
        await until(lambda: telegram.replies(ALICE), 5)
        assert len(service._senders) == 1 and not service._replies[str(STRANGER)]
    finally:
        await service.stop()


async def test_new_chat_starts_after_the_messages_before_it(telegram, monkeypatch):
    service = make_service()
    seen = []

    async def ask(_app, _link, session, message):
        seen.append((message, session))
        await asyncio.sleep(0.05)
        return "done"

    def open_chat(_sessions, person):
        if not person.session_id:
            store.set_session(person, f"chat {len(seen)}")
        return store.link_for("alice").session_id

    monkeypatch.setattr(turn, "ask", ask)
    monkeypatch.setattr(turn, "open_chat", open_chat)
    store.save_bot(TOKEN, 1, "bot")
    store.set_enabled(True)
    link("alice", ALICE, 1.0)
    for text in ("A", "/new", "B"):
        telegram.write(ALICE, text)
    await service.start()
    try:
        await until(lambda: len(telegram.replies(ALICE)) == 3)
    finally:
        await service.stop()
    assert seen == [("A", "chat 0"), ("B", "chat 1")]
    assert telegram.replies(ALICE) == ["done", "Your next message starts a new chat.", "done"]


async def test_too_many_waiting_messages_are_refused(telegram, monkeypatch):
    service = make_service()
    release, asked = asyncio.Event(), []

    async def ask(_app, _link, _session, message):
        asked.append(message)
        await release.wait()
        return "done"

    monkeypatch.setattr(turn, "ask", ask)
    monkeypatch.setattr(turn, "open_chat", lambda *_: "chat")
    await service.configure(token=TOKEN, enabled=True)
    link("alice", ALICE, 1.0)
    try:
        telegram.write(ALICE, "0")
        await until(lambda: asked == ["0"])
        for number in range(1, MAX_WAITING + 2):
            telegram.write(ALICE, str(number))
        await until(lambda: telegram.replies(ALICE))
        assert "was not read" in telegram.replies(ALICE)[0]
        release.set()
        await until(lambda: telegram.replies(ALICE).count("done") == MAX_WAITING + 1)
    finally:
        await service.stop()
    assert asked == [str(number) for number in range(MAX_WAITING + 1)]


async def test_a_restart_does_not_answer_twice(telegram, asked):
    first = make_service()
    await first.configure(token=TOKEN, enabled=True)
    link("alice", ALICE, 1.0)
    # Telegram keeps sending an update until a later position confirms it.
    position = telegram.write(ALICE, "only once")
    await until(lambda: store.offset() == position + 1 and len(asked) == 1)
    await first.stop()

    second = make_service()
    await second.start()
    try:
        telegram.write(ALICE, "second")
        await until(lambda: len(asked) == 2)
    finally:
        await second.stop()
    assert [message for _, _, message in asked] == ["only once", "second"]


def test_an_old_position_is_dropped(telegram, monkeypatch):
    store.advance(50)
    assert store.offset() == 51
    later = time.time() + 7 * 24 * 3600
    monkeypatch.setattr(store.time, "time", lambda: later)
    assert store.offset() is None


async def test_nothing_runs_while_the_feature_is_off(telegram):
    service = make_service()
    await service.start()
    assert service.state == "off" and service._poller is None and telegram.calls == []
    assert not Path(constants.TELEGRAM_FILE).exists()

    await service.configure(token=TOKEN)
    assert [name for name, _ in telegram.calls] == ["getMe"] and service._poller is None


async def test_turning_it_off_stops_polling(telegram):
    service = make_service()
    await service.configure(token=TOKEN, enabled=True)
    await until(lambda: service.state == "running")
    await service.configure(enabled=False)
    count = telegram.count("getUpdates")
    await asyncio.sleep(1.2)
    assert telegram.count("getUpdates") == count and service.state == "off"


async def test_changing_settings_leaves_one_poller(telegram):
    service = make_service()
    await service.configure(token=TOKEN, enabled=True)
    await asyncio.gather(*(service.configure(enabled=True) for _ in range(4)))
    try:
        running = [task for task in asyncio.all_tasks() if task.get_name() == "telegram-poll" and not task.done()]
        assert running == [service._poller]
    finally:
        await service.stop()


async def test_a_second_process_on_the_same_data_does_not_poll(telegram):
    first, second = make_service(), make_service()
    await first.configure(token=TOKEN, enabled=True)
    await until(lambda: first.state == "running")
    await second.start()
    await until(lambda: second.state == "error")
    assert "Another Odysseus process" in second.error and second._lock is None
    await first.stop()
    try:
        await until(lambda: second.state == "running")  # It takes over by itself.
    finally:
        await second.stop()


async def test_one_failed_message_does_not_silence_the_next(telegram, asked, monkeypatch):
    service = make_service()
    await service.configure(token=TOKEN, enabled=True)
    link("alice", ALICE, 1.0)
    answer, calls = service._answer, []

    async def fails_once(bot, person, text):
        calls.append(text)
        if text == "first":
            await until(lambda: len(service._waiting[str(ALICE)]) == MAX_WAITING)
            raise OSError("disk")
        return await answer(bot, person, text)

    monkeypatch.setattr(service, "_answer", fails_once)
    try:
        for text in ("first", "a", "b", "c"):
            telegram.write(ALICE, text)
            await until(lambda: calls)
        await until(lambda: len(telegram.replies(ALICE)) == 3)
    finally:
        await service.stop()
    assert calls == ["first", "a", "b", "c"]


async def test_an_endless_answer_is_stopped(telegram, monkeypatch):
    from src.telegram import service as module

    service = make_service()
    monkeypatch.setattr(module, "ANSWER_SECONDS", 0.05)
    monkeypatch.setattr(turn, "ask", lambda *_: asyncio.Event().wait())
    monkeypatch.setattr(turn, "open_chat", lambda *_: "chat")
    await service.configure(token=TOKEN, enabled=True)
    link("alice", ALICE, 1.0)
    try:
        telegram.write(ALICE, "hello")
        await until(lambda: telegram.replies(ALICE))
    finally:
        await service.stop()
    assert telegram.replies(ALICE)[0].startswith("This took too long")


async def test_unlink_is_confirmed_even_right_after_another_command(telegram):
    service = make_service()
    store.save_bot(TOKEN, 1, "bot")
    store.set_enabled(True)
    link("alice", ALICE, 1.0)
    telegram.write(ALICE, "/status")
    telegram.write(ALICE, "/unlink")
    await service.start()
    try:
        await until(lambda: len(telegram.replies(ALICE)) == 2)
    finally:
        await service.stop()
    assert "is disconnected" in telegram.replies(ALICE)[1]


def test_the_token_is_stored_encrypted_and_never_used_as_plain_text(telegram):
    store.save_bot(TOKEN, 1, "bot")
    assert TOKEN not in Path(constants.TELEGRAM_FILE).read_text()
    assert store.token() == TOKEN
    assert TOKEN not in json.dumps(store.settings())

    data = json.loads(Path(constants.TELEGRAM_FILE).read_text())
    for stored in (TOKEN, data["token"][:-6] + "AAAAAA"):
        Path(constants.TELEGRAM_FILE).write_text(json.dumps({**data, "token": stored}))
        with pytest.raises(TelegramError) as error:
            store.token()
        assert TOKEN not in str(error.value)


def test_file_tools_cannot_open_the_settings_file():
    from src.agent_runtime.path_policy import _is_sensitive_path
    from src.agent_runtime.resources import _control_plane_snapshot, canonical_root

    assert _is_sensitive_path(constants.TELEGRAM_FILE)
    assert canonical_root(constants.TELEGRAM_FILE) in _control_plane_snapshot()[1]


@pytest.mark.parametrize("status", [400, 401, 404, 409, 429, 500, 502])
async def test_the_token_is_absent_from_logs_errors_and_replies(telegram, asked, caplog, status):
    """The mock repeats the address, with the token, in its error text."""
    for name in ("", "httpx", "httpcore"):
        caplog.set_level(logging.DEBUG, logger=name)
    echo = {"description": f"failed: /bot{TOKEN}/getUpdates", "parameters": {"retry_after": 1}}
    async with BotApi(TOKEN) as bot:
        telegram.failures.append((status, echo))
        with pytest.raises(TelegramError) as error:
            await bot.call("getUpdates")
        assert error.value.__cause__ is None

    service = make_service()
    await service.configure(token=TOKEN, enabled=True)
    link("alice", ALICE, 1.0)
    try:
        await until(lambda: service.state == "running")
        telegram.failures.append((status, echo))
        telegram.write(ALICE, "/status")
        await until(lambda: service.error or telegram.replies(ALICE) or telegram.failures == [])
        seen = [str(error.value), repr(error.value), service.error, *telegram.replies(ALICE)]
    finally:
        await service.stop()
    assert "HTTP Request" in caplog.text  # httpx does log addresses here.
    assert TOKEN not in caplog.text + "".join(seen)


async def test_an_unreachable_telegram_does_not_show_the_address(telegram, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(constants, "TELEGRAM_API_BASE", "http://127.0.0.1:9")
    async with BotApi(TOKEN) as bot:
        with pytest.raises(TelegramError, match="cannot be reached") as error:
            await bot.call("getMe")
    assert TOKEN not in caplog.text + str(error.value)


async def test_a_refused_token_ends_the_loop_and_a_conflict_does_not(telegram):
    service = make_service()
    await service.configure(token=TOKEN, enabled=True)
    await until(lambda: service.state == "running")
    telegram.failures.append((409, {}))
    await until(lambda: "Another program" in service.error)
    assert not service._poller.done()
    await service.stop()

    telegram.failures.append((401, {}))
    await service.start()
    await asyncio.wait_for(service._poller, 10)
    assert service.state == "error" and "token" in service.error


async def test_a_send_waits_when_telegram_asks_for_it_and_opens_no_previews(telegram):
    service = make_service()
    async with BotApi(TOKEN) as bot:
        telegram.failures.append((429, {"parameters": {"retry_after": 1}}))
        await service._send(bot, str(ALICE), "https://example.com/?q=private")
    assert len(telegram.sent) == 1
    assert telegram.sent[0]["link_preview_options"] == {"is_disabled": True}


def test_long_answers_are_cut_at_telegrams_limit():
    text = "word " * 3000 + "\U0001F600" * 5000
    parts = split_text(text)
    assert all(0 < len(part.encode("utf-16-le")) // 2 <= 4096 for part in parts)
    assert "".join("".join(parts).split()) == "".join(text.split())
    assert split_text("  ") == []


def sse(*events):
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"


def test_answer_is_the_final_text_without_steps_or_thinking():
    stream = sse({"delta": "Let me look."}, {"type": "agent_step"}, {"delta": "hidden", "thinking": True},
                 {"delta": "It is "}, {"delta": "Friday."})
    assert turn.read_answer(stream) == "It is Friday."
    assert turn.read_answer(stream + sse({"type": "final_response", "content": "Checked."})) == "Checked."
    assert turn.read_answer(stream + sse({"type": "message_saved", "id": "m"}), {"m": "Saved."}.get) == "Saved."


def test_an_approval_card_is_never_shown_as_something_to_answer():
    card = {"kind": "tool_approval", "question": "Allow this?", "options": [{"label": "Allow"}]}
    assert turn.read_answer(sse({"delta": "Allow this?"}, {"type": "ask_user", "data": card})) == turn.OPEN_ODYSSEUS
    question = {"question": "Which one?", "options": [{"label": "Red"}, {"label": "Blue"}]}
    assert turn.read_answer(sse({"delta": "Which one?"}, {"type": "ask_user", "data": question})) == (
        "Which one?\n\n- Red\n- Blue")


def test_a_refused_tool_is_reported_unless_a_retry_worked():
    refused = {"type": "tool_output", "tool": "manage_notes", "execution_attempted": False}
    assert turn.read_answer(sse(refused, {"delta": "Done."})) == f"Done.\n\n{turn.OPEN_ODYSSEUS}"
    worked = {"type": "tool_output", "tool": "manage_notes", "exit_code": 0}
    assert turn.read_answer(sse(refused, worked, {"delta": "Done."})) == "Done."


@pytest.mark.parametrize("mark", ["blocked", "approval_required"])
def test_a_blocked_action_is_reported_even_if_the_same_tool_works_later(mark):
    blocked = {"type": "tool_output", "tool": "manage_notes", "command": "add", mark: True}
    listed = {"type": "tool_output", "tool": "manage_notes", "command": "list", "exit_code": 0}
    assert turn.OPEN_ODYSSEUS in turn.read_answer(sse(blocked, listed, {"delta": "Saved."}))


def test_model_server_errors_are_not_passed_on():
    answer = turn.read_answer(sse({"error": "401 from http://10.0.0.5 with key sk-private"}))
    assert "10.0.0.5" not in answer and "sk-private" not in answer and "error" in answer
