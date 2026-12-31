from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "static/js/emailLibrary/unsubscribe.js").read_text()


def test_remaining_cleanup_batches_large_spam_delete_runs():
    assert "const batchSize = 20;" in SOURCE
    assert "offset += batchSize" in SOURCE
    assert "signal: controller.signal" in SOURCE
    assert "Mail server timed out" in SOURCE


def test_remaining_cleanup_keeps_button_busy_feedback_after_confirm():
    start = SOURCE.index("box.querySelector('.email-unsub-clean-remaining-btn')")
    end = SOURCE.index("box.querySelector('.email-unsub-agent-all-btn')", start)
    handler = SOURCE[start:end]
    assert "const button = event.currentTarget;" in handler
    assert "_runUnsubscribeCleanup(modal, candidates, 'junk_delete', button)" in handler
    assert "event.currentTarget);" not in handler


def test_cleanup_reports_progress_and_partial_failures():
    assert "updateProgress(Math.min(offset + batch.length, total));" in SOURCE
    assert "could not be changed" in SOURCE


SETTINGS_SOURCE = (ROOT / "static/js/emailLibrary/settingsPage.js").read_text()
CSS_SOURCE = (ROOT / "static/css/14-email.css").read_text()


def test_cleanup_uses_linear_scan_remove_delete_done_flow():
    assert "<span>Scan</span>" in SETTINGS_SOURCE
    assert "Scan for newsletters" in SETTINGS_SOURCE
    assert "['Scan', 'Remove', 'Delete', 'Done']" in SOURCE
    assert "_renderInlineUnsubFlow(modal, phase, {" in SOURCE
    assert "cleanupCategory === 'spam' ? 'found-spam' : 'found'" in SOURCE
    assert "data-flow-action=\"agent\"" in SOURCE
    assert "Remove with Agent" in SOURCE
    assert "data-flow-action=\"delete\"" in SOURCE
    assert "Delete remaining" in SOURCE
    assert "data-flow-action=\"rescan\"" in SOURCE
    assert ".email-unsub-flow-primary" in CSS_SOURCE
    assert ".email-unsub-flow-danger" in CSS_SOURCE


def test_cleanup_flow_hands_agent_result_to_delete_prompt():
    assert "_askAgentToUnsubscribeAll(runCandidates)" in SOURCE
    assert "remainingCandidates = flowCandidates.filter" in SOURCE
    assert "_renderInlineUnsubFlow(modal, remainingCandidates.length ? 'remaining' : 'done'" in SOURCE
    assert "_startBackgroundCleanup(modal, toDelete, keptCount, modal._unsubFlowContext, 'newsletters')" in SOURCE
    assert "_renderInlineUnsubFlow(modal, 'done'" in SOURCE


def test_cleanup_flow_newsletter_pills_are_selected_and_excludable():
    assert "data-flow-sender=\"${index}\"" in SOURCE
    assert "aria-pressed=\"${on ? 'true' : 'false'}\"" in SOURCE
    assert "_unsubFlowCandidateKey(candidate)" in SOURCE
    assert "Select at least one newsletter first" in SOURCE
    assert "Click a newsletter to exclude it." in SOURCE
    assert ".email-unsub-flow-sender.is-selected" in CSS_SOURCE
    assert "opacity: 0.45;" in CSS_SOURCE


def test_cleanup_flow_unsticks_when_terminal_event_is_missed():
    assert "_activeAgentUnsubRun" in SOURCE
    assert "_startAgentUnsubWatchdog(run)" in SOURCE
    assert "chat-agent-working" in SOURCE
    assert "_finishAgentUnsubscribeRun(modal, run, null)" in SOURCE
    assert "modalId: 'email-unsubscribe-review-modal'" in SOURCE


def test_remaining_flow_starts_all_selected_and_lets_user_keep_some():
    start = SOURCE.index("if (phase === 'remaining')")
    end = SOURCE.index("if (phase === 'done')", start)
    block = SOURCE[start:end]
    assert "const selected = new Set(allKeys);" in block
    assert "_unsubFlowSenderPills(groups, selected, 'Click a newsletter to keep it.')" in block
    assert "const toDelete = selectedCandidates();" in block
    assert "_startBackgroundCleanup(modal, toDelete, keptCount, modal._unsubFlowContext, 'newsletters')" in block
    assert "deleteButton.disabled = nextCount === 0;" in block
    assert "selectedKeys: toDelete.map(_unsubFlowCandidateKey)" in SOURCE
    assert "kept: keptCount" in SOURCE


def test_primary_scan_again_icon_uses_button_text_color():
    assert ".email-unsub-flow-primary > svg" in CSS_SOURCE
    assert "color: currentColor;" in CSS_SOURCE[CSS_SOURCE.index(".email-unsub-flow-primary > svg"):CSS_SOURCE.index(".email-unsub-flow-primary > svg") + 80]


def test_cleanup_runs_in_background_without_blocking_the_panel():
    assert "if (phase === 'background')" in SOURCE
    assert "data-flow-delete-progress" in SOURCE
    assert "Continue in background" in SOURCE
    assert "background: true" in SOURCE
    assert "Background cleanup finished:" in SOURCE
    assert "_renderBackgroundCleanupResult(modal, result, toDelete, keptCount, context, category)" in SOURCE
    assert "You can close this panel and keep working" in SOURCE
