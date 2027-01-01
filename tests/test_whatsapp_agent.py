"""The agent reads its own user's WhatsApp and sends only what that user confirmed."""
import asyncio
import json
import os
from types import SimpleNamespace

import pytest

import src.agent_tools  # noqa: F401
import src.tool_security as tool_security
from src import settings
from src.agent_runtime import execution_policy
from src.agent_runtime.authority import (
    ExactOperation, OperationGrant, create_request_authority, request_authority_for_http, seal_task_authority)
from src.agent_tools import ToolBlock
from src.tool_approvals import tool_approval_store
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_execution import _is_app_state_path, execute_tool_block
from src.tool_policy import build_effective_tool_policy
from src.tool_utils import set_upload_handler
from src.upload_handler import UploadHandler
from src.whatsapp.names import ALL_TOOLS, READ_TOOLS, SEND_TOOLS
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.helpers.whatsapp import connect, whatsapp  # noqa: F401

SEND = {"chat_id": 1, "text": "See you at eight"}
MODES = ["ask", "full access", "yolo"]


@pytest.fixture
def agent(whatsapp, security_admin, tmp_path, monkeypatch):  # noqa: F811
    """Alice is an administrator, Bob is not. Both have their own account."""
    from core.auth import AuthManager

    assert AuthManager().create_user("bob", "a-long-password-for-bob")
    monkeypatch.setattr(execution_policy, "_store_path", lambda: str(tmp_path / "policies.json"))
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    handler = UploadHandler(str(tmp_path), str(uploads))
    set_upload_handler(handler)
    accounts = {owner: connect(whatsapp, owner) for owner in ("alice", "bob")}

    def upload(owner, name, text):
        path = uploads / f"{len(list(uploads.iterdir())):032x}.txt"
        path.write_text(text, encoding="utf-8")
        index = uploads / "uploads.json"
        rows = json.loads(index.read_text()) if index.exists() else {}
        rows[f"{owner}:{path.stem}"] = {
            "id": path.name, "path": str(path), "owner": owner, "name": name, "original_name": name,
            "mime": "text/plain", "hash": path.stem, "size": len(text)}
        index.write_text(json.dumps(rows))
        return path

    def authority(owner="alice", mode="ask", request="Tell Ann on WhatsApp that I will be there at eight", **options):
        monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: mode == "full access")
        if mode == "yolo":
            options["autonomy"] = execution_policy.set_policy(
                owner, "chat", "yolo", workspace=str(security_admin)).binding()
            options["workspace"] = str(security_admin)
        return create_request_authority(request, owner=owner, session_id="chat", **{
            "canonical_catalog": True, "allow_manager_proposals": True, "execution_allowed": True,
            "allow_full_access": mode == "full access", "live_owner_chat": True, **options})

    def call(tool, arguments, *, owner="alice", granted=None, approval=None, security=None):
        granted = granted or authority(owner)
        content = arguments if isinstance(arguments, str) else ExactOperation.normalize(tool, json.dumps(arguments)).input
        return asyncio.run(execute_tool_block(
            ToolBlock(tool, content), session_id="chat", owner=owner, workspace=granted.workspace or None,
            security_context=security or ToolRunSecurityContext(run_id="run"), exact_approval=approval,
            request_authority=granted))[1]

    yield SimpleNamespace(service=whatsapp, call=call, authority=authority, upload=upload, **accounts)
    set_upload_handler(None)


def _confirm(card, owner="alice", decision="approve_task"):
    return tool_approval_store.consume(card["approval_id"], decision=decision, owner=owner, session_id="chat")


def _sent(account):
    return [row["text"] for row in account.store.messages(1) if row["from_me"]]


@pytest.mark.parametrize("mode", MODES)
def test_a_send_waits_for_the_user_in_every_mode(agent, mode):
    granted = agent.authority(mode=mode)

    result = agent.call("whatsapp_send_message", SEND, granted=granted)

    assert result["approval_required"] and _sent(agent.alice) == []
    action = result["ask_user"]["action"]
    assert action["send"] == {"recipient": "Ann Example", "number": "+15550100002", "group": False,
                              "name_by_contact": False, "text": "See you at eight"}
    assert [option["label"] for option in result["ask_user"]["options"]] == ["Send", "Do not send"]

    done = agent.call("whatsapp_send_message", SEND, granted=granted, approval=_confirm(result["ask_user"]))
    assert done["exit_code"] == 0 and _sent(agent.alice) == ["See you at eight"]


def test_one_confirmation_sends_one_message(agent):
    granted = agent.authority()
    approval = _confirm(agent.call("whatsapp_send_message", SEND, granted=granted)["ask_user"])

    changed = agent.call("whatsapp_send_message", {**SEND, "text": "Something else"}, granted=granted, approval=approval)
    assert changed.get("blocked") and _sent(agent.alice) == []
    assert agent.call("whatsapp_send_message", SEND, granted=granted, approval=approval)["exit_code"] == 0
    assert agent.call("whatsapp_send_message", SEND, granted=granted, approval=approval).get("blocked")
    assert _sent(agent.alice) == ["See you at eight"]


def test_a_refused_message_is_not_sent(agent):
    card = agent.call("whatsapp_send_message", SEND)["ask_user"]

    assert _confirm(card, decision="deny") is None
    assert _confirm(card) is None and _sent(agent.alice) == []


def test_an_earlier_approval_for_the_chat_does_not_cover_a_send(agent):
    security = ToolRunSecurityContext(run_id="run", approval_gate_bypassed=True)

    result = agent.call("whatsapp_send_message", SEND, security=security)

    assert result["approval_required"] and _sent(agent.alice) == []


def test_a_grant_never_permits_a_send(agent):
    from dataclasses import replace

    for tool in SEND_TOOLS:
        granted = agent.authority()
        forged = replace(granted, grants=(*granted.grants, OperationGrant(tool)))
        assert not forged.permits(ExactOperation.normalize(tool, json.dumps(SEND)))


def test_the_send_handler_refuses_without_a_confirmation(agent):
    from src.whatsapp.agent import TOOL_HANDLERS

    for tool in SEND_TOOLS:
        result = asyncio.run(TOOL_HANDLERS[tool](json.dumps(SEND), {"owner": "alice"}))
        assert "not confirmed" in result["error"]
    assert _sent(agent.alice) == []


@pytest.mark.parametrize("options", [
    {"allow_manager_proposals": False}, {"allow_manager_proposals": False, "allow_full_access": False},
    {"request": "Which WhatsApp messages are new? Read only, do not change anything."},
])
def test_nobody_is_asked_when_nobody_can_answer(agent, options):
    result = agent.call("whatsapp_send_message", SEND, granted=agent.authority(**options))

    assert result.get("blocked") and not result.get("approval_required") and _sent(agent.alice) == []


def test_a_scheduled_task_cannot_send(agent):
    from src.agent_runtime.authority import RequestAuthority

    sealed = json.loads(seal_task_authority("Send Ann a WhatsApp every morning", "llm", None, owner="alice",
                                            parent_authority=agent.authority(mode="full access")))
    granted = RequestAuthority.from_dict(sealed["authority"])

    result = agent.call("whatsapp_send_message", SEND, granted=granted)
    assert result.get("blocked") and not result.get("approval_required") and _sent(agent.alice) == []


def test_an_api_token_reaches_no_whatsapp_tool(agent):
    assert ALL_TOOLS <= tool_security.delegated_credential_blocked_tools()
    policy = build_effective_tool_policy(disabled_tools=tool_security.delegated_credential_blocked_tools(),
                                         last_user_message="Read my WhatsApp")
    granted = agent.authority(policy=policy)
    for tool in ALL_TOOLS:
        assert agent.call(tool, {**SEND, "query": "x"}, granted=granted,
                          security=ToolRunSecurityContext(delegated_credential=True)).get("blocked")


def test_the_agent_of_one_user_reads_only_that_user(agent):
    agent.alice.store.save_draft(1, "Draft of alice", by_agent=False)

    for tool, arguments in (
        ("whatsapp_list_chats", {}), ("whatsapp_read_messages", {"chat_id": 1}),
        ("whatsapp_search_messages", {"query": "Private"}), ("whatsapp_list_drafts", {}),
        ("whatsapp_read_attachment", {"message_id": 2}),
        # The model cannot name an owner.
        ("whatsapp_search_messages", {"query": "Private", "owner": "alice"}),
    ):
        result = json.dumps(agent.call(tool, arguments, owner="bob"))
        assert "15550100001" not in result and "Ann" not in result and "Draft of alice" not in result
    assert "15550100003" in agent.call("whatsapp_search_messages", {"query": "Private"}, owner="bob")["output"]


def test_a_user_who_is_not_an_administrator_confirms_and_sends_from_the_own_account(agent):
    granted = agent.authority("bob")
    card = agent.call("whatsapp_send_message", SEND, owner="bob", granted=granted)["ask_user"]
    assert card["action"]["send"]["recipient"] == "Ben Example"
    assert _confirm(card, owner="alice") is None

    done = agent.call("whatsapp_send_message", SEND, owner="bob", granted=granted, approval=_confirm(card, owner="bob"))

    assert done["exit_code"] == 0 and _sent(agent.bob) == ["See you at eight"] and _sent(agent.alice) == []


def test_files_go_out_by_upload_id_of_the_same_user_only(agent, tmp_path):
    own, foreign = agent.upload("bob", "report.txt", "report of bob"), agent.upload("alice", "alice.txt", "private")
    secret = tmp_path / "auth.json"
    secret.write_text("{}")

    for upload_id in (foreign.name, "auth.json", str(secret), "../auth.json", str(own), ""):
        result = agent.call("whatsapp_send_file", {"chat_id": 1, "upload_id": upload_id}, owner="bob")
        assert result.get("blocked") and not result.get("approval_required"), upload_id
    # An administrator may open the uploads of others in the browser. The agent may not send them.
    assert not agent.call("whatsapp_send_file", {"chat_id": 1, "upload_id": own.name}).get("approval_required")

    granted = agent.authority("bob")
    arguments = {"chat_id": 1, "upload_id": own.name, "caption": "Here it is"}
    card = agent.call("whatsapp_send_file", arguments, owner="bob", granted=granted)["ask_user"]
    assert card["action"]["send"]["file"]["name"] == "report.txt" and card["action"]["send"]["text"] == "Here it is"
    done = agent.call("whatsapp_send_file", arguments, owner="bob", granted=granted, approval=_confirm(card, owner="bob"))
    assert done["exit_code"] == 0 and _sent(agent.bob) == ["Here it is"]


@pytest.mark.parametrize("change", ["file", "recipient"])
def test_a_change_after_the_confirmation_stops_the_send(agent, change):
    path = agent.upload("alice", "report.txt", "first")
    granted, arguments = agent.authority(), {"chat_id": 1, "upload_id": path.name}
    approval = _confirm(agent.call("whatsapp_send_file", arguments, granted=granted)["ask_user"])
    if change == "file":
        path.write_text("other")
    else:
        agent.alice.store.save_contacts([{"id": "15550100002@s.whatsapp.net", "name": "Somebody else"}])

    result = agent.call("whatsapp_send_file", arguments, granted=granted, approval=approval)

    assert "changed after the user confirmed" in result["error"] and _sent(agent.alice) == []


def test_a_draft_is_saved_and_not_sent(agent):
    result = agent.call("whatsapp_save_draft", SEND)

    assert result["exit_code"] == 0 and agent.alice.store.drafts()[0]["by_agent"]
    assert _sent(agent.alice) == [] and not agent.bob.store.drafts()


def test_received_text_counts_as_text_from_outside(agent):
    security = ToolRunSecurityContext(run_id="run")

    agent.call("whatsapp_read_messages", {"chat_id": 1}, security=security)

    assert security.external_untrusted_context_seen and security.external_origin_seen


def test_the_tools_exist_only_with_the_feature_and_an_account(agent):
    def offered(owner="alice", **options):
        granted = agent.authority(owner, **options)
        return ALL_TOOLS & ({grant.tool for grant in granted.grants} | granted.approvable)

    assert offered() == offered(mode="full access") == ALL_TOOLS
    agent.service.remove("alice")
    assert not offered() and not offered(mode="full access")
    settings.save_features(settings.DEFAULT_FEATURES)
    assert not offered("bob")
    assert agent.call("whatsapp_list_chats", {}, owner="bob").get("blocked")


def test_plan_mode_reads_and_changes_nothing():
    blocked = tool_security.plan_mode_disabled_tools()

    assert not READ_TOOLS & blocked and ALL_TOOLS - READ_TOOLS <= blocked


def test_file_tools_and_the_generic_api_stay_out():
    from src.tools.system import _APP_API_BLOCKLIST_PREFIXES
    from src import constants

    assert _is_app_state_path(os.path.join(os.path.realpath(constants.DATA_DIR), "whatsapp", "x", "store.db"))
    assert "/api/whatsapp" in _APP_API_BLOCKLIST_PREFIXES


def test_a_tool_calling_back_into_the_app_gets_no_tools(agent):
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN

    request = SimpleNamespace(headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN}, state=SimpleNamespace())
    granted = request_authority_for_http(request, "Send it", owner="alice", session_id="chat", canonical_catalog=True,
                                         allow_manager_proposals=True, allow_full_access=True)
    assert agent.call("whatsapp_send_message", SEND, granted=granted).get("blocked")


def test_the_tool_router_sees_whatsapp_only_for_a_user_who_has_it():
    from src import ajax_loop, spec_router

    def menu(*offered):
        return {schema["function"]["name"] for schema in ajax_loop._spec_router_menu(
            SimpleNamespace(offered=offered, executable=()))}

    without = menu("manage_notes")
    assert not without & ALL_TOOLS
    # A longer menu is cut down to the offered tools, which changes the answers for everybody.
    assert "web_search" in without and len(without) <= spec_router.max_router_options()
    assert "whatsapp_list_chats" in menu("manage_notes", "whatsapp_list_chats")
