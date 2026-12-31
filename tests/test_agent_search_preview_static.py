"""Agent web_search should preview the same query through SearXNG inline."""

from pathlib import Path


def test_agent_web_search_previews_searxng_results_live():
    slash = Path("static/js/slashCommands.js").read_text(encoding="utf-8")
    chat = Path("static/js/chat.js").read_text(encoding="utf-8")
    renderer = Path("static/js/chatRenderer.js").read_text(encoding="utf-8")
    turn = Path("static/js/turnRendering.js").read_text(encoding="utf-8")
    routes = Path("routes/search/search_routes.py").read_text(encoding="utf-8")

    assert "export async function showInlineSearchPreview(" in slash
    assert "skipDomain: true" in slash
    assert "options.expanded !== false" in slash
    assert "options.label || 'SearXNG'" in slash
    assert "function _stripSearchPreviewChrome(el)" in slash
    assert "const role = el.querySelector(':scope > .role');" in slash
    assert "role.textContent = 'SearxNG';" in slash
    assert "quickTag.textContent = '(Quick Search)';" in slash
    assert "data-quick-lookup-search-more" in slash
    assert "data-quick-lookup-search-more-sep" in slash
    assert "data-quick-lookup-search-more-label>Search more<" in slash
    assert "display:${showExtras ? 'inline-flex' : 'none'}" in slash
    assert "setSearchMoreVisible(expanded);" in slash
    assert "setSearchMoreVisible(false);" in slash
    assert "const setSearchMoreBusy = (busy) => {" in slash
    assert "searchMoreSpinner = spinnerModule.createWhirlpool(13);" in slash
    assert "const setMoreBusy = (busy) => {" in slash
    assert "moreSpinner = spinnerModule.createWhirlpool(13);" in slash
    assert "const setImagesBusy = (busy) => {" in slash
    assert "imagesSpinner = spinnerModule.createWhirlpool(13);" in slash
    assert "const imageMoreSpinner = spinnerModule.createWhirlpool(16);" in slash
    assert "setSearchMoreLabel('Searching…')" not in slash
    assert "Loading more results…" not in slash
    assert "Loading images…" not in slash
    assert "expanded = false;\n      setSearchMoreVisible(false);\n      _scrollQuickLookupToBottom(reply);" in slash
    assert "setImagesLabel('Search Images');\n      expanded = false;\n      _scrollQuickLookupToBottom(reply);" in slash
    assert "searchMoreBtn.addEventListener('click', () => load(panel.dataset.loaded === 'true'));" in slash
    assert "_stripSearchPreviewChrome(reply.el);" in slash
    assert "reply.el.dataset.quickLookupReady = 'true';" in slash
    assert "export function hydrateInlineSearchPreview(" in slash
    assert "quick_lookup: {" in slash
    assert "window.__odysseusHydrateQuickLookup = hydrateInlineSearchPreview;" in slash
    assert "window.__odysseusHydrateQuickLookup(wrap, savedLookup)" in renderer
    assert "const savedLookup = metadata?.quick_lookup || _quickLookupFromSavedText(content);" in renderer

    assert "let _agentSearchPreviewShown = false;" in chat
    assert "_agentSearchPreviewShown = false;" in chat
    assert "_webSearchQueryFromCommand(json.full_command || json.command || '')" in chat
    assert "if (_isSearchTool && !_agentSearchPreviewShown)" in chat
    assert "let _autoQuickLookupReply = null;" in chat
    _auto_decl = chat.index("let _autoQuickLookupReply = null;")
    assert "_autoQuickLookupReply = null;" not in chat[:_auto_decl]
    assert "_autoQuickLookupReply = null;" in chat
    assert "slashCommands.showQuickLookupCard(_pendingQuickLookup, { persist: !isIncognitoForSend, sessionId: streamSessionId })" in chat
    assert "dataset.quickLookupReady === 'true'" in chat
    assert "_agentSearchPreviewShown = true;" in chat
    assert "_autoQuickLookupReply?.el?.remove();" in chat
    assert chat.index("dataset.quickLookupReady === 'true'") < chat.index(
        "slashCommands.showInlineSearchPreview(_searchQuery, { expanded: false, persist: !isIncognitoForSend, sessionId: streamSessionId })"
    )
    assert "slashCommands.showInlineSearchPreview(_searchQuery, { expanded: false, persist: !isIncognitoForSend, sessionId: streamSessionId })" in chat
    assert "_agentSearchPreviewQueries" not in chat
    assert "await slashCommands.runInlineSearch(_searchQuery)" not in chat
    assert "window.__odysseusQueueComposerText = (text) => {" in chat
    assert "if (!isStreaming && !_sendInFlight) return false;" in chat
    assert "return _queueAgentRequest(text);" in chat

    assert 'skip_domain = _parse_bool(values.get("skip_domain"))' in routes
    assert "if not skip_domain and domain_store is not None:" in routes
    assert "if (node.matches('.generated-image-wrap, .searxng-search-preview')) continue;" in turn
