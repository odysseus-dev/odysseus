// static/sw.js — Odysseus PWA Service Worker
// Strategy:
//   - HTML (navigation): network-first, cache fallback. Code graph updates
//     need the current app shell on the reload the user actually performs.
//   - JS/CSS (/static/*.js|.mjs|.css): network-first, cache fallback for offline.
//     (So code/style edits show up on a normal reload, no manual cache clear.)
//   - Other static assets (images/fonts/libs): cache-first with bg refresh.
//   - API / non-GET: never cached.
// Bump CACHE_NAME when the precache list, precached assets or SW logic changes.
const CACHE_NAME = 'odysseus-v1236-whatsapp';

// KaTeX resolves these from its own stylesheet, so caching the CSS without them
// gives offline math fallback glyphs instead of proper typesetting.
const KATEX_FONTS = [
  'AMS-Regular', 'Caligraphic-Bold', 'Caligraphic-Regular',
  'Fraktur-Bold', 'Fraktur-Regular',
  'Main-Bold', 'Main-BoldItalic', 'Main-Italic', 'Main-Regular',
  'Math-BoldItalic', 'Math-Italic',
  'SansSerif-Bold', 'SansSerif-Italic', 'SansSerif-Regular',
  'Script-Regular',
  'Size1-Regular', 'Size2-Regular', 'Size3-Regular', 'Size4-Regular',
  'Typewriter-Regular',
].map(name => `/static/lib/katex/fonts/KaTeX_${name}.woff2`);


// Two lists, two jobs — they are no longer the same set and must not be
// "resynced" back into one:
//
//   PRECACHE       = the app shell. Mirrors the <script type="module"> tags
//                    and <link rel="stylesheet"> in index.html — i.e. what
//                    loads before first paint.
//   PANEL_PRECACHE = modules that index.html deliberately does NOT load,
//                    because js/panels.js imports them on first use. They are
//                    off the critical path, not out of the offline manifest:
//                    without them here, a panel the user never opened while
//                    online could not open offline at all.
//
// Both are fetched at install time, in the background. Entries must match the
// exact URL the browser requests, query string included.
const PRECACHE = [
  '/static/js/modalVisibility.js',
  '/static/js/compare/sse.js',
  '/',
  '/static/css/00-tokens.css?v=20270102browserchat1',
  '/static/css/01-agent-chat.css?v=20270102browserchat1',
  '/static/css/02-compare.css?v=20270102browserchat1',
  '/static/css/03-agent-chat.css?v=20270102browserchat1',
  '/static/css/04-memory.css?v=20270102browserchat1',
  '/static/css/05-documents.css?v=20270102browserchat1',
  '/static/css/06-admin-settings.css?v=20270102browserchat1',
  '/static/css/07-documents.css?v=20270102browserchat1',
  '/static/css/08-skills.css?v=20270102browserchat1',
  '/static/css/09-gallery.css?v=20270102browserchat1',
  '/static/css/10-cookbook.css?v=20270102browserchat1',
  '/static/css/11-tasks.css?v=20270102browserchat1',
  '/static/css/12-gallery.css?v=20270102browserchat1',
  '/static/css/13-image-editor.css?v=20270102browserchat1',
  '/static/css/14-email.css?v=20270102browserchat1',
  '/static/css/15-notes.css?v=20270102browserchat1',
  '/static/css/16-calendar.css?v=20270102browserchat1',
  '/static/css/17-research.css?v=20270102browserchat1',
  '/static/css/18-whatsapp.css?v=20270102browserchat1',
  '/static/css/documents-gallery-editor.css?v=20270102browserchat1',
  '/static/css/email-calendar-notes-tasks.css?v=20270102browserchat1',
  '/static/css/cookbook-research-memory-settings.css?v=20270102browserchat1',
  '/static/app.js?v=20270102browserchat1',
  '/static/js/storage.js',
  '/static/js/appConfig.js',
  '/static/js/authStatus.js',
  '/static/js/commandsOffNotice.js',
  '/static/js/ui.js?v=20261231release104',
  '/static/js/shared/domain/html.js',
  '/static/js/shared/domain/urlSchemes.js',
  '/static/js/shared/domain/relativeTime.js',
  '/static/js/markdown.js?v=20261231release104a',
  '/static/js/markdown/tableRow.js',
  '/static/js/emojiShortcodes.js',
  '/static/js/dragSort.js',
  '/static/js/sessions.js',
  '/static/js/modelPicker.js?v=20261231release104',
  '/static/js/model/matchKey.js',
  '/static/js/chatDebugInfo.js',
  '/static/js/memory.js',
  '/static/js/emailApproval.js',
  '/static/js/skills.js?v=20270102browserchat1',
  '/static/js/skillsMetrics.js?v=20260908autonomousskills1',
  '/static/js/tourHints.js',
  '/static/js/fileHandler.js?v=20260909mobileattachmentedit1',
  '/static/js/actionMenuOrder.js',
  '/static/js/platform.js',
  '/static/js/modelSort.js',
  '/static/js/models.js',
  '/static/js/presets.js?v=20260908personaname1',
  '/static/js/search.js',
  '/static/js/spinner.js',
  '/static/js/tts-ai.js?v=20261231release104',
  '/static/js/research-tts.js?v=20261231release104',
  '/static/js/document.js?v=20261231release104',
  '/static/js/document/application/documentCommands.js',
  '/static/js/document/application/documentState.js',
  '/static/js/document/application/persistence.js',
  '/static/js/document/application/documentSession.js',
  '/static/js/document/domain/documentKinds.js',
  '/static/js/document/domain/emailMessage.js',
  '/static/js/document/domain/signedReplyDraft.js',
  '/static/js/document/domain/replyRecipients.js',
  '/static/js/document/domain/richTextRules.js',
  '/static/js/document/domain/markdownVisualCodec.js',
  '/static/js/document/domain/sourceSegmentation.js',
  '/static/js/document/domain/sourceFidelity.js',
  '/static/js/document/ui/host.js',
  '/static/js/document/ui/findReplace.js',
  '/static/js/document/ui/diffViewer.js',
  '/static/js/document/ui/exportDocx.js',
  '/static/js/document/ui/pdfTools.js',
  '/static/js/document/ui/suggestions.js',
  '/static/js/document/ui/richTables.js',
  '/static/js/document/ui/documentActions.js',
  '/static/js/document/ui/documentFlows.js',
  '/static/js/document/ui/editor/markdownImages.js',
  '/static/js/document/ui/selection/selectionHighlights.js',
  '/static/js/document/ui/toolbar/toolbar.js',
  '/static/js/document/ui/tabs/tabBar.js',
  '/static/js/document/ui/editor/sourceEditor.js',
  '/static/js/document/ui/richEditor/formatMenus.js',
  '/static/js/document/ui/richEditor/formatting.js',
  '/static/js/document/ui/richEditor/imageMenus.js',
  '/static/js/document/ui/richEditor/imageOps.js',
  '/static/js/document/ui/richEditor/links.js',
  '/static/js/document/ui/richEditor/markdownVisualSync.js',
  '/static/js/document/ui/richEditor/richBodySync.js',
  '/static/js/document/ui/richEditor/richBodyWiring.js',
  '/static/js/document/ui/richEditor/richOperations.js',
  '/static/js/document/ui/richEditor/selectionToolbar.js',
  '/static/js/document/ui/richEditor/slashMenu.js',
  '/static/js/document/ui/email/aiReply.js',
  '/static/js/document/ui/email/attachments.js',
  '/static/js/document/ui/email/composerFields.js',
  '/static/js/document/ui/email/emailBody.js',
  '/static/js/document/ui/email/emailDocuments.js',
  '/static/js/document/ui/email/localDraft.js',
  '/static/js/document/ui/email/recipients.js',
  '/static/js/document/ui/email/sendWorkflow.js',
  '/static/js/document/ui/email/signedReply.js',
  '/static/js/document/ui/aiUpdates/documentUpdate.js',
  '/static/js/document/ui/aiUpdates/liveStream.js',
  '/static/js/document/ui/history/versionHistory.js',
  '/static/js/document/ui/status/documentStatus.js',
  '/static/js/document/ui/panel/paneTemplate.js',
  '/static/js/document/ui/panel/paneLayout.js',
  '/static/js/document/ui/panel/documentPresenter.js',
  '/static/js/document/ui/panel/panelLifecycle.js',
  '/static/js/document/ui/header/headerActions.js',
  '/static/js/document/ui/header/languagePicker.js',
  '/static/js/document/ui/email/composerWiring.js',
  '/static/js/document/ui/editor/sourceEditorBinding.js',
  '/static/js/document/ui/moduleWiring.js',
  '/static/js/document/ui/previewModes.js',
  '/static/js/document/ui/importFromDevice.js',
  '/static/js/document/ui/fileProcessing.js',
  '/static/js/document/ui/library/sortPicker.js',
  '/static/js/document/ui/library/cardMenus.js',
  '/static/js/document/ui/library/documentActions.js',
  '/static/js/document/ui/library/documentsSelection.js',
  '/static/js/document/ui/library/documentsView.js',
  '/static/js/document/ui/library/chatsView.js',
  '/static/js/document/ui/library/researchView.js',
  '/static/js/document/ui/library/archiveView.js',
  '/static/js/document/ui/pdf/annotations.js',
  '/static/js/document/ui/pdf/geometry.js',
  '/static/js/document/ui/pdf/persistence.js',
  '/static/js/gallery.js?v=20261231release104',
  '/static/js/gallery/domain/library/photoMetadata.js',
  '/static/js/gallery/ui/library/photoGrid.js',
  '/static/js/chatRenderer.js?v=20270102userprose1',
  '/static/js/generatedImageResult.js',
  '/static/js/codeRunner.js?v=20261231release104',
  '/static/js/chatStream.js?v=20261231release104',
  '/static/js/chat.js?v=20270102browserchat1',
  '/static/js/executionPolicy.js?v=20270102browserchat1',
  '/static/js/workspace.js?v=20261231release104',
  '/static/js/cookbook.js',
  '/static/js/cookbook-hf-token.js',
  '/static/js/cookbook/domain/running/barPercent.js',
  '/static/js/cookbook/domain/running/taskPresentation.js',
  '/static/js/cookbook/domain/running/servePhase.js',
  '/static/js/cookbook/domain/running/stoppedServer.js',
  '/static/js/cookbookAjax.js',
  '/static/js/cookbookFound.js',
  '/static/js/cookbookInstall.js',
  '/static/js/firstPromptWarmUp.js',
  '/static/js/cookbookModelDirectories.js',
  '/static/js/cookbookSchedule.js',
  '/static/js/cookbook/domain/serve/modelMetadata.js',
  '/static/js/cookbook/domain/serve/ggufFiles.js',
  '/static/js/cookbook/domain/serve/contextMemory.js',
  '/static/js/cookbook/domain/serve/commandText.js',
  '/static/js/cookbook/domain/server/remoteCommand.js',
  '/static/js/search-chat.js',
  '/static/js/compare/index.js?v=20261231release104',
  '/static/js/compare/vote.js?v=20261231release104',
  '/static/js/colorPicker.js?v=20261231release104',
  '/static/js/panels.js?v=20261231release104',
  '/static/js/theme.js?v=20261231release104',
  '/static/js/bgEffectClock.js',
  '/static/js/censor.js',
  '/static/js/liveBrowser.js?v=20270102browserchat1',
  '/static/js/settings.js?v=20261231release104',
  // Static import graph of settings.js. A module graph fails to load if any
  // member is absent, so offline Settings needs every module listed here, at
  // the exact URL the importing module requests.
  '/static/js/providers.js',
  '/static/js/searchProviderIcons.js',
  '/static/js/settings/access.js',
  '/static/js/settings/account.js',
  '/static/js/settings/agent.js?v=20261231release104',
  '/static/js/shareFolder.js',
  '/static/js/settings/api.js',
  '/static/js/settings/apiTokens.js',
  '/static/js/settings/appearance.js',
  '/static/js/settings/defaultChat.js',
  '/static/js/settings/dom.js',
  '/static/js/settings/email.js',
  '/static/js/settings/endpointCatalog.js',
  '/static/js/settings/fallbackWidget.js',
  '/static/js/settings/html.js',
  '/static/js/shared/platform/clipboard.js',
  '/static/js/shared/platform/debounce.js',
  '/static/js/shared/platform/downloads.js',
  '/static/js/settings/imageModels.js?v=20261231release104',
  '/static/js/settings/integrations/events.js',
  '/static/js/settings/integrations/forms/agent.js',
  '/static/js/settings/integrations/forms/api.js',
  '/static/js/settings/integrations/forms/caldav.js',
  '/static/js/settings/integrations/forms/carddav.js',
  '/static/js/settings/integrations/forms/email.js',
  '/static/js/settings/integrations/forms/mcp.js',
  '/static/js/settings/integrations/forms/vault.js',
  '/static/js/settings/integrations/unified.js?v=20261231release104',
  '/static/js/settings/lifecycle.js',
  '/static/js/settings/modelDefaultCards.js',
  '/static/js/settings/modelSelects.js',
  '/static/js/settings/navigation.js',
  '/static/js/settings/oauthReturn.js',
  '/static/js/settings/peek.js',
  '/static/js/settings/registry.js',
  '/static/js/settings/reminders.js',
  '/static/js/settings/whatsapp.js',
  '/static/js/settings/researchModel.js',
  '/static/js/settings/search.js',
  '/static/js/settings/searchProviders.js',
  '/static/js/settings/shell.js',
  '/static/js/settings/shortcuts.js',
  '/static/js/settings/sidebar.js',
  '/static/js/settings/speech.js?v=20261231release104',
  '/static/js/settings/ttsVoices.js',
  '/static/js/settings/teacherModel.js',
  '/static/js/settings/utilityModel.js',
  '/static/js/settings/visionModel.js',
  '/static/js/settings/writingStyle.js',
  '/static/js/foregroundFallbackSettings.js',
  '/static/js/admin.js?v=20270102browserchat1',
  '/static/js/chatgptSubscriptionUsage.js',
  '/static/js/init.js?v=20261231release104',
  '/static/js/slashCommands.js?v=20261231release104',
  '/static/js/tours/domain/tourDefinitions.js',
  '/static/js/tours/ui/tourOverlay.js',
  '/static/js/research/jobs.js?v=20260910researcherrorpersist1',
  '/static/js/emailInbox.js?v=20261231release104',
  '/static/js/emailLibrary.js?v=20261205bubbleactions2',
  '/static/js/emailShared.js',
  '/static/js/emailLibrary/index.js',
  '/static/js/emailLibrary/aiReply.js',
  '/static/js/emailLibrary/attachments.js',
  '/static/js/emailLibrary/bodyRender.js',
  '/static/js/emailLibrary/menus.js',
  '/static/js/emailLibrary/reader.js',
  '/static/js/emailLibrary/settingsPage.js',
  '/static/js/emailLibrary/unsubscribe.js',
  '/static/js/emailLibrary/utils.js',
  '/static/js/emailLibrary/signatureFold.js',
  '/static/js/emailLibrary/state.js',
  // emailInbox.js has always imported this one; it was never precached.
  '/static/js/emailLibrary/replyRecipients.js',
  '/static/js/emailLibrary/domain/messageList/dateSections.js',
  '/static/js/emailLibrary/domain/messageList/rowMatching.js',
  '/static/js/emailLibrary/domain/search/suggestions.js',
  '/static/js/notes.js?v=20261216inlinenotes37',
  '/static/js/features/notes/domain/recurrence.js',
  // Exact legacy URLs still reached by the Notes graph.
  '/static/js/toolWindowZOrder.js',
  '/static/js/color/hex.js',
  '/static/js/windowDrag.js',
  '/static/js/modalSnap.js',
  '/static/js/windowResize.js',
  '/static/js/modalManager.js',
  '/static/js/linkPreview.js',
  '/static/js/escMenuStack.js',
  '/static/js/shared/ui/optionNavigation.js',
  '/static/js/tourHintDismiss.js',
  '/static/js/shared/ui/confetti.js',
  '/static/js/features/notes/application/selection.js',
  '/static/js/features/notes/ui/toolbar.js',
  '/static/js/features/notes/ui/windowLayout.js',
  '/static/js/features/notes/application/cardOperations.js',
  '/static/js/features/notes/application/checklistOperations.js',
  '/static/js/features/notes/ui/lifecycle.js',
  '/static/js/features/notes/ui/text.js',
  '/static/js/features/notes/ui/colors.js',
  '/static/js/features/notes/ui/panel.js',
  '/static/js/features/notes/ui/reminderDisplay.js',
  '/static/js/features/notes/ui/selection.js',
  '/static/js/features/notes/ui/filters.js',
  '/static/js/features/notes/ui/cardRendering.js',
  '/static/js/features/notes/ui/layout.js',
  '/static/js/features/notes/ui/quickAdd.js',
  '/static/js/features/notes/ui/cardInteractions.js',
  '/static/js/features/notes/ui/cardChecklist.js',
  '/static/js/features/notes/ui/cardReorder.js',
  '/static/js/features/notes/ui/reminderPicker.js',
  '/static/js/features/notes/ui/drawing.js',
  '/static/js/features/notes/ui/clipboard.js',
  '/static/js/features/notes/ui/mobileReorder.js',
  '/static/js/features/notes/application/queries.js',
  '/static/js/features/notes/application/agentActions.js',
  '/static/js/features/notes/application/agentEdits.js',
  '/static/js/features/notes/application/deletion.js',
  '/static/js/features/notes/domain/noteRules.js',
  '/static/js/features/notes/domain/markdownTasks.js',
  '/static/js/features/notes/domain/markdownSerializer.js',
  '/static/js/features/notes/domain/sourceFidelity.js',
  '/static/js/features/notes/application/externalImages.js',
  '/static/js/features/notes/application/noteSession.js',
  '/static/js/features/notes/application/noteVersions.js',
  '/static/js/features/notes/domain/historyText.js',
  '/static/js/features/notes/application/noteHistory.js',
  '/static/js/features/notes/ui/noteImages.js',
  '/static/js/features/notes/ui/sharePopover.js',
  '/static/js/features/notes/ui/noteAgent.js',
  '/static/js/features/notes/domain/contextNotes.js',
  '/static/js/features/notes/ui/contextStrip.js',
  '/static/js/features/notes/ui/richBody.js',
  '/static/js/features/notes/ui/noteTags.js',
  '/static/js/features/notes/ui/historyPanel.js',
  '/static/js/features/notes/ui/noteWindow.js',
  '/static/js/features/notes/ui/windowRoute.js',
  '/static/js/features/notes/index.js',
  '/static/js/features/notes/application/reminders.js',
  '/static/js/features/notes/infrastructure/notifications.js',
  '/static/js/features/notes/application/state.js',
  '/static/js/features/notes/application/workflows.js',
  '/static/js/features/notes/infrastructure/http.js',
  '/static/js/features/notes/infrastructure/storage.js',
  '/static/js/tasks.js?v=20270102taskzone1',
  '/static/js/calendar.js?v=20261231release104',
  '/static/js/calendar/utils.js',
  '/static/js/group.js',
  '/static/js/keyboard-shortcuts.js?v=20261231release104',
  '/static/js/sidebar-layout.js?v=20260910sidebarbounce1',
  '/static/js/tileManager.js?v=20260910responsivebounds1',
  '/static/js/section-management.js',
  '/static/lib/dompurify/purify.es.mjs',
  '/static/lib/highlight.min.js',
  // Math turns up in ordinary answers and KaTeX is small, so precaching it and
  // its fonts keeps formulas typeset offline. Mermaid is deliberately NOT
  // precached: at 3.5 MB it would re-download on every CACHE_NAME bump, a poor
  // trade for a library most sessions never touch. The cache-first rule below
  // picks it up the first time a diagram renders, which is also when it starts
  // mattering offline.
  '/static/lib/katex/katex.min.js',
  '/static/lib/katex/katex.min.css',
  ...KATEX_FONTS,
  '/static/manifest.json',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
  '/static/icons/icon-maskable-512.png',

];

// Lazily-imported panel modules (js/panels.js). Not in index.html by design;
// precached so the panel still opens with no network.
const PANEL_PRECACHE = [
  // WhatsApp, imported when its window opens first.
  '/static/js/whatsapp.js',
  '/static/js/features/whatsapp/application/session.js',
  '/static/js/features/whatsapp/domain/status.js',
  '/static/js/features/whatsapp/index.js',
  '/static/js/features/whatsapp/infrastructure/http.js',
  '/static/js/features/whatsapp/ui/chatList.js',
  '/static/js/features/whatsapp/ui/connectView.js',
  '/static/js/features/whatsapp/ui/conversation.js',
  '/static/js/features/whatsapp/ui/dom.js',
  '/static/js/features/whatsapp/ui/panel.js',
  // Image editor — galleryEditor.js and its js/editor/ graph.
  '/static/js/galleryEditor.js?v=20261231release104',
  '/static/js/editor/ai-inpaint.js?v=20260708match1',
  '/static/js/editor/ai-models.js?v=20261231release104',
  '/static/js/editor/ai-operation.js',
  '/static/js/editor/ai-rembg.js',
  '/static/js/editor/ai-tool-runner.js',
  '/static/js/editor/ai-tools-misc.js',
  '/static/js/editor/build/controls.js?v=20261231release104',
  '/static/js/editor/build/dock.js',
  '/static/js/editor/build/options-bar.js?v=20261231release104',
  '/static/js/editor/build/popups.js',
  '/static/js/editor/build/right-panel.js',
  '/static/js/editor/build/toolbar.js?v=20261010brushpresets',
  '/static/js/editor/build/topbar.js',
  '/static/js/editor/build/transform-popup.js',
  '/static/js/editor/canvas-coords.js',
  '/static/js/editor/canvas-events.js?v=20261231release104',
  '/static/js/editor/canvas-navigation.js',
  '/static/js/editor/canvas-transforms.js',
  '/static/js/editor/canvas-analysis.js',
  '/static/js/editor/canvas-loading.js',
  '/static/js/editor/brush-engine.js',
  '/static/js/editor/brush-presets.js',
  '/static/js/editor/checkerboard.js',
  '/static/js/editor/clipboard-and-drop.js',
  '/static/js/editor/composite-helpers.js',
  '/static/js/editor/composite.js',
  '/static/js/editor/draggable-dialog.js',
  '/static/js/editor/document-codec.js',
  '/static/js/editor/draft-persistence.js',
  '/static/js/editor/draft-restore.js',
  '/static/js/editor/adjustment-layer.js',
  '/static/js/editor/adjustment-layers.js',
  '/static/js/editor/blend-modes.js',
  '/static/js/editor/adjustments-worker.js',
  '/static/js/editor/thumbnail-worker.js',
  '/static/js/editor/serialization-worker.js',
  '/static/js/editor/effects.js',
  '/static/js/editor/gradient-stops.js',
  '/static/js/editor/render-cancellation.js',
  '/static/js/editor/effects-worker.js',
  '/static/js/editor/document-geometry.js',
  '/static/js/editor/aspect-fit.js',
  '/static/js/editor/ai-settings.js?v=20261231release104',
  '/static/js/editor/liquify-dialog.js',
  '/static/js/editor/liquify-field.js',
  '/static/js/editor/modelMenu.js?v=20261231release104',
  '/static/js/editor/image-generation.js',
  '/static/js/editor/image-result-geometry.js',
  '/static/js/editor/inpaint-popover.js',
  '/static/js/editor/quick-edit-job.js',
  '/static/js/editor/quick-edit/quick-edit.js',
  '/static/js/editor/quick-edit/control-ops.js',
  '/static/js/editor/quick-mask.js',
  '/static/js/editor/canvas-size-prompt.js',
  '/static/js/editor/cookbook-prompts.js',
  '/static/js/editor/crop-commands.js',
  '/static/js/editor/selection-core.js',
  '/static/js/editor/export-commands.js',
  '/static/js/editor/loading-shell.js',
  '/static/js/settings/imagePreferences.js',
  '/static/js/settings/modelDefaults.js',
  '/static/js/settings/scope.js',
  '/static/js/editor/look-recipes.js',
  '/static/js/editor/editor-control.js',
  '/static/js/editor/editor-bridge.js',
  '/static/js/editor/control-kit.js',
  '/static/js/editor/nl-edit.js',
  '/static/js/editor/editor-agent.js',
  '/static/js/editor/mask-ops.js',
  '/static/js/editor/retouch.js',
  '/static/js/editor/export-dialog.js',
  '/static/js/editor/selection-mask.js',
  '/static/js/editor/pixel-clipboard.js',
  '/static/js/editor/text-controls.js',
  '/static/js/editor/shape-controls.js',
  '/static/js/editor/path-draft.js',
  '/static/js/editor/psd-export.js',
  '/static/js/editor/draw-dispatch.js',
  '/static/js/editor/lasso-overlay.js',
  '/static/js/editor/wand-selection.js',
  '/static/js/editor/sam-selection.js',
  '/static/js/editor/selection-commands.js',
  '/static/js/editor/selection-to-mask.js',
  '/static/js/editor/inpaint-auto-match.js',
  '/static/js/editor/layer-thumb.js',
  '/static/js/editor/tool-clear-indicators.js',
  '/static/js/editor/rasterize-prompts.js',
  '/static/js/editor/retained-effects.js',
  '/static/js/editor/select-and-mask.js',
  '/static/js/editor/shape-boolean.js',
  '/static/js/editor/perspective-warp.js',
  '/static/js/editor/color-mode.js',
  '/static/js/editor/workspaces.js',
  '/static/js/editor/psd.js',
  '/static/js/editor/build/command-palette.js',
  '/static/js/editor/selection-modifiers.js',
  '/static/js/editor/tool-shortcuts.js',
  '/static/js/editor/filters/blur.js',
  '/static/js/editor/filters/effects.js',
  '/static/js/editor/filters/filter-commands.js',
  '/static/js/editor/filters/filter-prompt.js',
  '/static/js/editor/fx/adj-popup.js',
  '/static/js/editor/fx/histogram.js',
  '/static/js/editor/fx/pixel-pass.js',
  '/static/js/editor/fx/develop.js',
  '/static/js/editor/panels/panels.js',
  '/static/js/editor/panels/studio-panels.js',
  '/static/js/editor/actions-panel.js',
  '/static/js/editor/batch-runner.js',
  '/static/js/editor/harmonize-masks.js',
  '/static/js/editor/history.js',
  '/static/js/editor/history-panel.js',
  '/static/js/editor/history-budget.js',
  '/static/js/editor/keyboard-shortcuts.js',
  '/static/js/editor/layer-helpers.js',
  '/static/js/editor/layer-model.js',
  '/static/js/editor/layer-hit-test.js',
  '/static/js/editor/layer-groups.js',
  '/static/js/editor/layer-clipping.js',
  '/static/js/editor/multi-transform.js',
  '/static/js/editor/direct-manipulation-session.js',
  '/static/js/editor/placed-layer.js',
  '/static/js/editor/layer-selection.js',
  '/static/js/editor/layer-geometry.js',
  '/static/js/editor/precision-guides.js',
  '/static/js/editor/layer-panel.js',
  '/static/js/editor/layer-panel-host.js',
  '/static/js/editor/layer-style-menu.js',
  '/static/js/editor/layer-styles.js',
  '/static/js/editor/mask-utils.js',
  '/static/js/editor/shortcuts-popover.js',
  '/static/js/editor/slider-ux.js',
  '/static/js/editor/snap.js',
  '/static/js/editor/state.js',
  '/static/js/editor/stroke-pipeline.js',
  '/static/js/editor/stroke-tool-sliders.js',
  '/static/js/editor/text-layer.js',
  '/static/js/editor/text-edit-overlay.js?v=20261231release104',
  '/static/js/editor/shape-layer.js',
  '/static/js/editor/transform-frame-geometry.js',
  '/static/js/editor/tools/clone.js',
  '/static/js/editor/tools/eyedropper.js',
  '/static/js/editor/tools/crop.js',
  '/static/js/editor/tools/flood-fill.js',
  '/static/js/editor/tools/gradient.js',
  '/static/js/editor/tools/color-range.js',
  '/static/js/editor/tools/lasso-mask.js',
  '/static/js/editor/tools/lasso.js',
  '/static/js/editor/tools/marquee.js',
  '/static/js/editor/tools/move.js',
  '/static/js/editor/tools/object-select.js',
  '/static/js/editor/tools/pen-selection.js',
  '/static/js/editor/tools/liquify.js',
  '/static/js/editor/tools/pen-path.js',
  '/static/js/editor/tools/quick-select.js',
  '/static/js/editor/tools/stroke.js',
  '/static/js/editor/tools/transform-drag.js',
  '/static/js/editor/tools/transform-handles.js',
  '/static/js/editor/tools/transform-session.js',
  '/static/js/editor/tools/wand.js',
  '/static/js/editor/wire-import.js',
  '/static/js/editor/wire-extra-menus.js',
  '/static/js/editor/wire-inpaint-controls.js?v=20260708match1',
  '/static/js/editor/wire-merge-buttons.js',
  '/static/js/editor/wire-selection-controls.js',
  '/static/js/editor/wire-topbar-menus.js',
  '/static/js/editor/wire-topbar-overflow.js',
  '/static/js/editor/wire-topbar.js',
  '/static/js/editor/wire-view-menu.js',
  '/static/js/editor/zoom.js',
  '/static/js/editor/wire-toolbar.js',
  '/static/js/editor/control-commands.js',
  '/static/js/editor/editor-chrome.js',
  '/static/js/editor/document-tabs.js',
  '/static/js/editor/agent-session.js',
  // Editor modules reachable only through the lazy galleryEditor.js graph.
  '/static/js/editor/canvas-context-menu.js',
  '/static/js/editor/scroll-affordance.js',
  '/static/js/editor/panel-visibility.js',
  '/static/js/editor/submenu-toggles.js',
  '/static/js/editor/path-geometry.js',
  '/static/js/editor/select-subject.js',
  '/static/js/editor/patch-ops.js',
  '/static/js/editor/tools/bucket.js',
  '/static/js/editor/tools/patch.js',
  '/static/js/editor/perspective-crop.js',
  '/static/js/editor/perspective-crop-commands.js',
  '/static/js/editor/patch-commands.js',
  '/static/js/editor/gradient-fill.js',
  '/static/js/editor/cursor-loupe.js',
  '/static/js/editor/clone-source-ui.js',
  '/static/js/editor/marquee-overlay.js',
  '/static/js/editor/tools/perspective-crop.js',
  '/static/js/editor/filters/dehaze.js',
  '/static/js/editor/fx/cube-lut.js',
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(CACHE_NAME).then(cache =>
      // addAll is atomic — if any item fails, none are cached. Use individual
      // puts so a single 404 can't block the whole install. A URL that could
      // not be cached is reported below instead of being dropped silently.
      Promise.all(
        [...PRECACHE, ...PANEL_PRECACHE].map(url =>
          fetch(url, { cache: 'reload' })
            .then(res => (res.ok
              ? cache.put(url, res).then(() => null)
              : `${url} (HTTP ${res.status})`))
            .catch(error => `${url} (${(error && error.message) || 'network error'})`)
        )
      ).then(failed => {
        failed = failed.filter(Boolean);
        if (failed.length) {
          console.warn(`[sw] ${CACHE_NAME}: ${failed.length} precache URL(s) were not cached: ${failed.join(', ')}`);
        }
      })
    )
  );
  self.skipWaiting();
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

// Pages name scripts and styles by version (src/static_assets.py). This cache
// keeps one copy of each, under the plain address that the lists above use.
const plainAddress = url => url.pathname.replace(/^\/static\/v-[0-9a-f]+\//, '/static/') + url.search;

// Offline fallback for /static/ JS/CSS. /static is a public, unauthenticated
// mount whose bytes do not depend on the request, but CORS adds `Vary: Origin`
// and module imports send an Origin header that install-time fetches omit, so a
// strict match hides the precached copy. Ignore Vary only for entries in this
// worker's own cache whose sole Vary header is Origin.
async function cachedStaticFile(url) {
  const cache = await caches.open(CACHE_NAME);
  const request = plainAddress(url);
  const exact = await cache.match(request);
  if (exact) return atRequestedAddress(exact);
  const variesOnlyOnOrigin = response => (response.headers.get('Vary') || '')
    .split(',').map(name => name.trim().toLowerCase()).filter(Boolean)
    .every(name => name === 'origin');
  const candidates = await cache.matchAll(request, { ignoreVary: true });
  const found = candidates.find(variesOnlyOnOrigin);
  return found ? atRequestedAddress(found) : Response.error();
}

// A stored response remembers the address it came from, and a module resolves
// its imports against that. A new response takes the address of the request.
function atRequestedAddress(stored) {
  return new Response(stored.body, { status: stored.status, statusText: stored.statusText, headers: stored.headers });
}

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);

  // Never touch API calls or non-GET.
  if (url.pathname.startsWith('/api/') || e.request.method !== 'GET') return;
  // Only this origin's own files are cached; anything else goes to the network.
  if (url.origin !== self.location.origin) return;

  // HTML navigation: network-first app shell — but ONLY for the SPA root.
  // Other navigations (e.g. a deep-linked /static/*.html page) must go to the
  // network/static handlers below; otherwise every navigation was served the
  // app index, replacing the page the user actually asked for.
  if (e.request.mode === 'navigate' && url.pathname === '/') {
    e.respondWith(
      caches.open(CACHE_NAME).then(async cache => {
        const cached = await cache.match('/');
        return fetch(e.request).then(res => {
          if (res && res.ok) cache.put('/', res.clone());
          return res;
        }).catch(() => cached);
      })
    );
    return;
  }

  // JS/MJS/CSS: network-first - always try the network so code/style edits show up
  // on a normal reload; fall back to cache only when offline. Including .mjs
  // ensures ES module libraries such as DOMPurify use cachedStaticFile() and
  // match precached Vary: Origin responses offline.
  if (url.pathname.startsWith('/static/') && /\.(m?js|css)(\?|$)/.test(url.pathname + url.search)) {
    e.respondWith(
      fetch(e.request).then(res => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE_NAME).then(cache => cache.put(plainAddress(url), copy)).catch(() => {});
        }
        return res;
      }).catch(() => cachedStaticFile(url))
    );
    return;
  }

  // Other static assets (images, fonts, libs): cache-first with background refresh.
  if (url.pathname.startsWith('/static/')) {
    e.respondWith(
      caches.open(CACHE_NAME).then(async cache => {
        const cached = await cache.match(e.request);
        const fetching = fetch(e.request).then(res => {
          if (res && res.ok) cache.put(e.request, res.clone());
          return res;
        }).catch(() => cached);
        return cached || fetching;
      })
    );
    return;
  }
});
