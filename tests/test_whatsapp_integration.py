import asyncio
from pathlib import Path

from src.agent_loop import (
    _DOMAIN_TOOL_MAP,
    _classify_agent_request,
    _compact_native_route_tools,
)
from src.tool_security import (
    BUILTIN_WHATSAPP_TOOLS,
    email_tool_policy_names,
    plan_mode_disabled_tools,
)

ROOT = Path(__file__).resolve().parent.parent


def _intent(text: str) -> dict:
    return _classify_agent_request([{"role": "user", "content": text}], text)


def test_whatsapp_mcp_exposes_expected_tools():
    import mcp_servers.whatsapp_server as server

    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names == set(BUILTIN_WHATSAPP_TOOLS)
    assert len(names) == 10


def test_whatsapp_security_aliases_and_plan_mode():
    assert email_tool_policy_names("whatsapp_search_messages") == frozenset({
        "whatsapp_search_messages",
        "mcp__whatsapp__whatsapp_search_messages",
    })
    assert email_tool_policy_names("mcp__whatsapp__whatsapp_send_message") == frozenset({
        "whatsapp_send_message",
        "mcp__whatsapp__whatsapp_send_message",
    })
    disabled = plan_mode_disabled_tools()
    assert "whatsapp_list_chats" not in disabled
    assert "whatsapp_search_messages" not in disabled
    for name in (
        "whatsapp_download_attachment",
        "whatsapp_send_message",
        "whatsapp_send_media",
        "whatsapp_save_draft",
        "whatsapp_delete_draft",
    ):
        assert name in disabled


def test_whatsapp_read_request_gets_read_tools_without_email_tools():
    prompt = "Read my WhatsApp messages from Alex"
    intent = _intent(prompt)
    assert "whatsapp" in intent["domains"]

    available = set(_DOMAIN_TOOL_MAP["whatsapp"]) | {
        "ask_user", "bash", "python", "read_file", "web_search", "web_fetch",
        "mcp__email__search_emails", "mcp__email__read_email",
    }
    compact = _compact_native_route_tools(available, prompt, intent["domains"])
    assert compact is not None
    assert {
        "whatsapp_status", "whatsapp_list_chats", "whatsapp_list_messages",
        "whatsapp_search_messages",
    } <= compact
    assert not any(name.startswith(("whatsapp_send", "whatsapp_save")) for name in compact)
    assert not any(name.startswith("mcp__email__") for name in compact)


def test_whatsapp_explicit_send_request_keeps_send_tool():
    prompt = "Send a WhatsApp message to Alex saying I am running late"
    intent = _intent(prompt)
    available = set(_DOMAIN_TOOL_MAP["whatsapp"]) | {"ask_user", "read_file"}
    compact = _compact_native_route_tools(available, prompt, intent["domains"])
    assert compact is not None
    assert "whatsapp_send_message" in compact


def test_whatsapp_routes_are_registered_with_expected_paths():
    from routes.whatsapp_routes import setup_whatsapp_routes

    router = setup_whatsapp_routes()
    paths = {route.path for route in router.routes}
    assert router.prefix == "/api/whatsapp"
    for path in (
        "/status", "/connect", "/logout", "/chats", "/messages", "/search",
        "/media/{message_id}", "/send", "/send-media", "/drafts",
        "/drafts/{draft_id}",
    ):
        assert "/api/whatsapp" + path in paths


def test_whatsapp_ui_is_wired_into_sidebar_and_boot():
    html = (ROOT / "static/index.html").read_text(encoding="utf-8")
    app_js = (ROOT / "static/app.js").read_text(encoding="utf-8")
    sw = (ROOT / "static/sw.js").read_text(encoding="utf-8")
    js = (ROOT / "static/js/whatsapp.js").read_text(encoding="utf-8")
    settings_js = (ROOT / "static/js/settings.js").read_text(encoding="utf-8")
    css = (ROOT / "static/css/18-whatsapp.css").read_text(encoding="utf-8")
    shell_css = (ROOT / "static/css/01-agent-chat.css").read_text(encoding="utf-8")
    section_js = (ROOT / "static/js/section-management.js").read_text(encoding="utf-8")

    email_at = html.index('id="email-section"')
    whatsapp_at = html.index('id="whatsapp-section"')
    tools_at = html.index('id="tools-section"')
    assert email_at < whatsapp_at < tools_at
    assert 'id="whatsapp-section"' in html
    assert 'id="whatsapp-section" style="display:none"' in html
    assert 'id="tool-whatsapp-btn"' in html
    assert "/static/css/18-whatsapp.css?v=20261128lbcontrols1" in html
    assert "./js/whatsapp.js?v=20261128lbcontrols1" in app_js
    assert "/static/css/18-whatsapp.css?v=20261128lbcontrols1" in sw
    assert "/static/js/whatsapp.js?v=20261128lbcontrols1" in sw
    assert "#whatsapp-section .list-item" in shell_css
    assert "function syncSidebarVisibility" in js
    assert "syncSidebarFromStatus" in js
    assert "whatsapp-status-changed" in js
    assert "if (!hadChats) renderChats();" in js
    assert "previousScroll" in js
    assert "if (!state.chats.length) await loadChats" not in js
    assert "whatsapp-status-changed" in settings_js
    assert "modal-content doclib-modal-content wa-window" in js
    assert "doclib-card memory-item wa-chat-card" in js
    assert "doclib-card-expanded" in js
    assert "buildReader" in js
    assert ".wa-chat-card.doclib-card-expanded" in css
    assert "var(--ai-bubble-bg, var(--panel))" in css
    assert "--green, #25d366" in css
    assert "if (!msg.text && !msg.has_media) continue;" in js
    assert "const isPreviewable" in js
    assert "overflow-wrap: anywhere" in css
    assert "min-height: 56px" in css
    assert "section.id !== 'email-section'" in section_js
    assert "section.id !== 'whatsapp-section'" in section_js
    assert "Open WhatsApp" not in html
    assert "section-collapse-btn" in section_js
    # WhatsApp is an Available connector and opens its setup in the shared form.
    assert 'id="settings-whatsapp-card"' not in html
    assert "initWhatsAppIntegrationCard" not in settings_js
    assert "showWhatsAppForm" in settings_js
    assert "if (data && !data.connected) startPoll();" in settings_js
    assert "Waiting for WhatsApp to finish linking" in settings_js
    assert "type: 'whatsapp'" in settings_js
    assert "data-intg-add" in settings_js
    assert "/api/whatsapp/status" in settings_js
    assert "/api/whatsapp/connect" in settings_js
    assert "/api/whatsapp/logout" in settings_js
    assert "wa-settings-card" in css
    assert "whatsapp:" in settings_js

    for marker in (
        "api/whatsapp", "/connect", "/chats", "/search", "/messages",
        "/media/", "/send", "/send-media", "/drafts", "wa-qr-img",
        "doclib-card-expanded",
    ):
        assert marker in js
    for marker in (
        ".wa-overlay", "#whatsapp-modal .wa-window", ".wa-chat-card", "@media (max-width: 768px)",
    ):
        assert marker in css
    assert ".wa-panel" not in css
    bridge = (ROOT / "whatsapp_bridge/server.js").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS contacts" in bridge
    assert "function saveContact" in bridge
    assert "saveContact(sender, message.pushName)" in bridge
    assert "LEFT JOIN contacts" in bridge
    assert "displayChatName(row)" in bridge
    assert "function looksLikeJunkText" in bridge
    assert "cleanStoredJunkTexts()" in bridge
    assert "async function syncGroupNames" in bridge
    assert "groupFetchAllParticipating" in bridge
    assert "syncFullHistory: false" in bridge
    assert "fetchMessageHistory" not in bridge


def test_mcp_wraps_synchronous_bridge_off_the_event_loop():
    source = Path('mcp_servers/whatsapp_server.py').read_text()
    assert 'async def _bridge(call, *args, **kwargs)' in source
    assert 'await _bridge(whatsapp_bridge.status)' in source
    assert 'await whatsapp_bridge.' not in source
    routes = Path('routes/whatsapp_routes.py').read_text()
    assert 'await asyncio.to_thread(' in routes
