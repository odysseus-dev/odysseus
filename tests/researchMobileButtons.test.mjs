import test from 'node:test';
import assert from 'node:assert/strict';
import { appCss } from './helpers/stylesheets.mjs';
import { chromium } from 'playwright';

test('research primary actions retain shipped cascade sizing and click targets across normal and zero-source cards', async () => {
  const css = await appCss();
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage();
    await page.setContent(`<div id="research-pane"><div id="research-past-list">
      <div class="research-job-card" data-kind="normal">
        <div class="research-job-header">
          <span class="research-job-query">A long research title that must still fit on a narrow phone</span>
          <button class="task-status-badge task-state-badge research-job-read-badge" data-action="read" title="Read report here"><svg></svg><span class="task-state-label">Read</span></button>
          <button class="task-status-badge task-state-badge research-job-report-badge" data-action="report" title="Open visual report"><svg></svg><span class="task-state-label">Visual</span></button>
          <button class="task-status-badge task-state-badge research-job-discuss-badge" data-action="chat" title="Chat"><svg></svg><span class="task-state-label">Chat</span></button>
        </div>
        <div class="research-job-summary">
          <span class="research-job-thumb-frame research-job-thumb-empty" aria-hidden="true"></span>
          <div class="research-job-summary-copy"><span class="research-job-meta">12s · 4 sources</span></div>
        </div>
      </div>
      <div class="research-job-card research-job-failed" data-kind="zero-source">
        <div class="research-job-header">
          <span class="research-job-query">Zero source research card with a long title on mobile</span>
          <button class="task-status-badge task-state-badge research-job-read-badge" data-action="read" title="Read report here"><svg></svg><span class="task-state-label">Read</span></button>
          <button class="task-status-badge task-state-badge research-job-report-badge" data-action="report" title="Open visual report"><svg></svg><span class="task-state-label">Visual</span></button>
          <button class="task-status-badge task-state-badge research-job-discuss-badge" data-action="chat" title="Chat"><svg></svg><span class="task-state-label">Chat</span></button>
        </div>
        <div class="research-job-summary">
          <span class="research-job-thumb-frame research-job-thumb-empty" aria-hidden="true"></span>
          <div class="research-job-summary-copy">
            <span class="research-job-meta">4s · 0 sources</span>
            <div class="research-job-failnote">Couldn't extract, try again or change Settings.</div>
          </div>
        </div>
      </div>
    </div></div>`);
    await page.addStyleTag({ content: css });
    for (const width of [320, 390, 600, 1024]) {
      await page.setViewportSize({ width, height: 800 });
      for (const kind of ['normal', 'zero-source']) {
        const buttons = await page.locator(`.research-job-card[data-kind="${kind}"] .research-job-header button`).evaluateAll(nodes => nodes.map(node => {
          const rect = node.getBoundingClientRect();
          const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
          return {
            action: node.dataset.action,
            width: rect.width,
            height: rect.height,
            icon: node.querySelector('svg').getBoundingClientRect().width,
            labelHidden: getComputedStyle(node.querySelector('.task-state-label')).display === 'none',
            clickable: Boolean(hit && (hit === node || node.contains(hit))),
            hitClass: hit ? hit.className : '',
          };
        }));
        for (const button of buttons) {
          assert.equal(button.clickable, true, `${kind} ${button.action} at ${width}px intercepted by ${button.hitClass}`);
          if (width <= 600) {
            // Assert the complete shipped cascade, not the historical
            // style.css-only result. Later app styles keep the action labels
            // visible and use the larger mobile control geometry.
            assert.ok(button.width > 24);
            assert.equal(button.height, 28);
            assert.equal(button.icon, 13);
            assert.equal(button.labelHidden, false);
          } else {
            assert.equal(button.height, 20);
            assert.equal(button.icon, 10);
            assert.equal(button.labelHidden, false);
          }
        }
      }
    }
  } finally { await browser.close(); }
});
