"""A document Visual mode cannot edit exactly opens in Source mode and says why."""

import json

from tests.test_document_visual_editor import _run_browser

CASES = {
    "underscore-italic": "Intro\n\nSome _italic_ text",
    "titled-link": "Intro\n\n[docs](https://example.com \"Title\")",
    "inline-math": "Intro\n\nEnergy $x$ here",
    "footnote": "Intro[^1]\n\n[^1]: A note",
    "multi-paragraph-item": "- one\n\n  continued\n\n- two",
}


def test_unsupported_documents_open_in_source_with_a_specific_unalarming_reason():
    cases = json.dumps(CASES)
    data = _run_browser(r"""
      await boot('compat-banner');
      const results = {};
      for (const [id, source] of Object.entries(__CASES__)) {
        await open({ id, title: id, language: 'markdown', current_content: source });
        await page.waitForFunction((docId) => window.__state.activeDocId === docId, id);
        await page.waitForTimeout(250);
        results[id] = await page.evaluate((docId) => ({
          banner: document.getElementById('doc-visual-compat-banner').textContent,
          bannerVisible: getComputedStyle(document.getElementById('doc-visual-compat-banner')).display !== 'none',
          visual: getComputedStyle(document.getElementById('doc-email-richbody')).display !== 'none',
          sourceVisible: getComputedStyle(document.getElementById('doc-editor-wrap')).display !== 'none',
          content: window.__state.docs.get(docId).content,
        }), id);
      }
      await finish(results);
    """.replace("__CASES__", cases))

    for case_id, source in CASES.items():
        result = data[case_id]
        assert result["bannerVisible"] and not result["visual"] and result["sourceVisible"], result
        assert result["content"] == source, "opening never rewrites the document"
        banner = result["banner"]
        assert "Source mode" in banner and "has not been changed" in banner, banner
        assert "corrupt" not in banner.lower() and "error" not in banner.lower(), banner
    assert "line 3" in data["underscore-italic"]["banner"] or "line 2" in data["underscore-italic"]["banner"]
    assert "footnote" in data["footnote"]["banner"]
    assert "multi-paragraph list item" in data["multi-paragraph-item"]["banner"]


def test_convert_to_visual_and_save_anyway_recover_without_reblocking():
    data = _run_browser(r"""
      await boot('convert-and-save-anyway');
      const source = '# Heading Title\n\nSome _italic_ text';
      await open({ id: 'conv-1', title: 'conv', language: 'markdown', current_content: source });
      await page.waitForFunction(() => window.__state.activeDocId === 'conv-1');
      await page.waitForTimeout(250);

      const convertBtn = page.locator('#doc-visual-compat-banner button[data-action="convert-markdown-visual"]');
      const convertVisibleBefore = await convertBtn.isVisible();
      await convertBtn.click();
      await page.waitForFunction(() => {
        const rich = document.getElementById('doc-email-richbody');
        return rich && getComputedStyle(rich).display !== 'none';
      });
      await page.waitForTimeout(350);

      const afterConvert = await page.evaluate(() => ({
        visualVisible: getComputedStyle(document.getElementById('doc-email-richbody')).display !== 'none',
        bannerVisible: getComputedStyle(document.getElementById('doc-visual-compat-banner')).display !== 'none',
        content: window.__state.docs.get('conv-1').content,
        blocked: !!window.__state.docs.get('conv-1')._visualSyncBlocked,
      }));

      // Insert a line break inside the heading to trigger a lossy visual edit (Save blocked).
      await page.locator('#doc-email-richbody').evaluate((el) => {
        el.focus();
        const text = el.querySelector('h1').firstChild;
        const r = document.createRange();
        r.setStart(text, 7);
        r.collapse(true);
        getSelection().removeAllRanges();
        getSelection().addRange(r);
      });
      await page.keyboard.press('Shift+Enter');
      await page.keyboard.type('X');
      await page.waitForSelector('#doc-visual-compat-banner button[data-action="save-visual-anyway"]', { timeout: 5000 });

      const blockedState = await page.evaluate(() => ({
        blocked: !!window.__state.docs.get('conv-1')._visualSyncBlocked,
        bannerText: document.getElementById('doc-visual-compat-banner').textContent,
      }));

      await page.locator('#doc-visual-compat-banner button[data-action="save-visual-anyway"]').click();
      await page.waitForTimeout(200);

      // Fire another input event without changing the visual DOM; sameLossyBaseline must prevent re-blocking.
      await page.evaluate(() => {
        const rich = document.getElementById('doc-email-richbody');
        rich.dispatchEvent(new Event('input', { bubbles: true }));
      });
      await page.waitForTimeout(200);

      const afterSaveAnyway = await page.evaluate(() => ({
        blocked: !!window.__state.docs.get('conv-1')._visualSyncBlocked,
        bannerVisible: getComputedStyle(document.getElementById('doc-visual-compat-banner')).display !== 'none',
        content: window.__state.docs.get('conv-1').content,
      }));

      await finish({ convertVisibleBefore, afterConvert, blockedState, afterSaveAnyway });
    """)

    assert data["convertVisibleBefore"] is True
    assert data["afterConvert"]["visualVisible"] is True
    assert data["afterConvert"]["blocked"] is False
    assert "*italic*" in data["afterConvert"]["content"]
    assert data["blockedState"]["blocked"] is True
    assert "Save anyway" in data["blockedState"]["bannerText"]
    assert data["afterSaveAnyway"]["blocked"] is False
    assert data["afterSaveAnyway"]["bannerVisible"] is False
    assert "Heading" in data["afterSaveAnyway"]["content"] and "X" in data["afterSaveAnyway"]["content"]

