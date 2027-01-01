"""Canonical reader dispatch with synthetic mailbox account metadata."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import database
from src import tool_approvals
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.mailbox import MailboxMessage
from src.agent_runtime.resources import ExternalResource
from src.prompt_security import untrusted_context_message
from tests.approval_security_helpers import security_admin
from tests.helpers.database import disposable_database
from tests.test_canonical_execution_candidate import call, frames, request, run, script


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's prompt-injection gate and authority assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


@pytest.mark.parametrize("mode", ["direct", "approval", "changed", "different_account"])
async def test_active_email_read_binds_exact_owner_account_folder_and_uid(monkeypatch, tmp_path, security_admin, mode):
    account = "selected-account"
    args = {"uid": "42", "folder": "INBOX", "account": account}
    backend = ExternalResource("mcp", "stdio:fixture-email", "email", "read_email",
                               "fixture-mcp-version", owner="alice")
    execute = AsyncMock(return_value={"output": "Selected message", "exit_code": 0})
    manager = SimpleNamespace(resource_identity=lambda name: backend, call_tool=execute)
    monkeypatch.setattr("src.tool_execution.get_mcp_manager", lambda: manager)
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: manager)

    store = tool_approvals.ToolApprovalStore()
    monkeypatch.setattr(tool_approvals, "tool_approval_store", store)
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, "SessionLocal", factory)
        with factory() as db:
            db.add_all([
                database.EmailAccount(id=account, owner="alice", name="Selected", enabled=True),
                database.EmailAccount(id="another", owner="alice", name="Another", enabled=True),
                database.EmailAccount(id="foreign", owner="bob", name="Foreign", enabled=True),
            ])
            db.commit()
        assert MailboxMessage.from_reader(dict(args, account="foreign"), owner="alice", session_id="candidate") is None
        selection = MailboxMessage.from_reader(args, owner="alice", session_id="candidate")
        assert selection is not None
        authority, admitted = selection.bind_read_authority(
            RequestAuthority.empty(owner="alice", session_id="candidate", workspace=str(security_admin)),
        )
        assert admitted
        options = request(security_admin, "main", forced_tools={"read_email"})
        options.update(turn_contract=None, active_email=dict(args, body_preview="Untrusted sample"),
                       request_authority=authority,
                       messages=[{"role": "user", "content": "Read the selected email."}])
        if mode in {"approval", "changed"}:
            options["messages"].insert(0, untrusted_context_message("web_fetch", "Synthetic external input."))
        proposed = {"uid": "42"} if mode != "different_account" else {"uid": "42", "account": "another"}
        script(monkeypatch, [frames(call("mail-read", "read_email", proposed)),
                             frames(answer="Read attempt finished.")])
        chunks, events = await run(options)
        if mode in {"approval", "changed"}:
            card = next((event["data"] for event in events if event.get("type") == "ask_user"), None)
            assert card, [event for event in events if event.get("type") == "tool_output"]
            exact = store.consume(card["approval_id"], decision="approve_task", owner="alice", session_id="candidate")
            assert exact.pending.mailbox_message == selection
            assert json.loads(exact.pending.content) == args
            execute.assert_not_called()
            if mode == "changed":
                with factory() as db:
                    db.get(database.EmailAccount, account).enabled = False
                    db.commit()
            script(monkeypatch, [frames(answer="Read attempt finished.")])
            chunks, events = await run(dict(options, active_email=None, exact_approval=exact))
            assert store.consume(card["approval_id"], decision="approve_task", owner="alice",
                                 session_id="candidate") is None

        output = next((event for event in events if event.get("type") == "tool_output"), None)
        assert output, chunks
        if mode in {"direct", "approval"}:
            assert output["operation_succeeded"]
            execute.assert_awaited_once()
            tool, sent = execute.await_args.args
            assert tool == "mcp__email__read_email"
            assert {key: sent[key] for key in args} == args
            assert sent["_odysseus_owner"] == "alice"
            assert sent["_odysseus_session_id"] == "candidate"
        else:
            assert not output["execution_attempted"]
            execute.assert_not_called()
