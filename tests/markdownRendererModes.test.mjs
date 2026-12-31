// static/js/markdown.js serves three callers through explicit options: Chat (no
// options), Notes ({ tasks: 'interactive', images: 'notes' }) and Documents
// ({ commonmark: true }). Each option set must change only its own caller, and
// combining them must not leak internal placeholders.
import test from 'node:test';
import assert from 'node:assert/strict';
import { loadMarkdown } from './streaming/markdownHarness.mjs';

const { mdToHtml } = await loadMarkdown();

const DOCUMENT = { shortcodes: false, commonmark: true };
const NOTES = { tasks: 'interactive', images: 'notes' };

const ESCAPES = 'a \\*b\\* \\| c `x\\y` 2\\*3';
const TASKS = '- [ ] a\n- [x] b';
const EXTERNAL_IMAGE = '![x](https://evil.example/p.png)';
const FENCES = '~~~js\nconst a = 1;\n~~~\n```\n- [ ] in fence\n```\n- [ ] real';

test('Documents do not change Chat: no options and commonmark:false render alike', () => {
  for (const source of [ESCAPES, TASKS, EXTERNAL_IMAGE, FENCES]) {
    assert.equal(mdToHtml(source, { commonmark: false }), mdToHtml(source), source);
    assert.equal(mdToHtml(source, {}), mdToHtml(source), source);
  }
  assert.equal(mdToHtml(ESCAPES), '<p>a \\<em>b\\</em> \\| c <code>x\\y</code> 2\\*3</p>');
});

test('Documents resolve escapes and code spans that Notes and Chat leave alone', () => {
  assert.equal(mdToHtml(ESCAPES, DOCUMENT), '<p>a *b* | c <code>x\\y</code> 2*3</p>');
  assert.equal(mdToHtml(ESCAPES, NOTES), mdToHtml(ESCAPES));
});

test('Documents keep static task rows and their images unrestricted by the Notes policy', () => {
  const tasks = mdToHtml(TASKS, DOCUMENT);
  assert.match(tasks, /<li class="task-item"><span class="task-check"/);
  assert.equal(tasks.includes('md-task'), false);
  assert.equal(tasks.includes('data-task-index'), false);
  assert.match(mdToHtml(EXTERNAL_IMAGE, DOCUMENT), /<img class="chat-inline-image" src="https:\/\/evil\.example\/p\.png"/);
});

test('Notes keep interactive tasks and same-origin images, and ignore the Document fence scanner', () => {
  const tasks = mdToHtml(TASKS, NOTES);
  assert.match(tasks, /<ul class="md-tasklist"><li class="md-task" data-task-index="0"/);
  assert.match(tasks, /<li class="md-task md-task-done" data-task-index="1"/);
  const external = mdToHtml(EXTERNAL_IMAGE, NOTES);
  assert.equal(external.includes('<img'), false);
  assert.match(external, /<a href="https:\/\/evil\.example\/p\.png"/);

  const fenced = mdToHtml(FENCES, NOTES);
  assert.match(fenced, /<code class="language-js" data-lang="js">const a = 1;<\/code>/);
  assert.match(fenced, /<code data-lang="">- \[ \] in fence<\/code>/);
  assert.equal([...fenced.matchAll(/data-task-index="(\d+)"/g)].map(m => m[1]).join(), '0');
});

test('Document fences keep their text exactly while Notes trim it as before', () => {
  assert.match(mdToHtml(FENCES, DOCUMENT), /<code class="language-js" data-lang="js">const a = 1;\n<\/code>/);
  assert.match(mdToHtml(FENCES, NOTES), /<code class="language-js" data-lang="js">const a = 1;<\/code>/);
});

test('combined options leak no placeholders and keep both contracts', () => {
  const source = '- [ ] a \\*b\\* `c\\d`\n\n![up](/api/upload/1)\n\n![ext](https://evil.example/p.png)\n\n```\n- [ ] fenced\n```\n\n- [x] done';
  const html = mdToHtml(source, { ...DOCUMENT, ...NOTES });
  for (const marker of ['___MD_TASK_', '___ESC', '___CODE_BLOCK_', '___INLINE_CODE_', '___ALLOWED_HTML_']) {
    assert.equal(html.includes(marker), false, marker);
  }
  assert.match(html, /<li class="md-task" data-task-index="0"[^>]*>.*<span class="md-task-text">a \*b\* <code>c\\d<\/code><\/span>/);
  assert.match(html, /<li class="md-task md-task-done" data-task-index="1"/);
  assert.match(html, /<img class="md-note-image" src="\/api\/upload\/1"/);
  assert.equal(html.includes('evil.example/p.png" alt'), false);
  // Notes extract fences while numbering tasks, so the fence text is trimmed as in Notes alone.
  assert.match(html, /<code data-lang="">- \[ \] fenced<\/code>/);
});

test('a source containing the escape marker text still renders literally in Documents and Notes', () => {
  const source = 'literal ___ESC_92___ and \\*x\\*';
  assert.equal(mdToHtml(source, DOCUMENT), '<p>literal ___ESC_92___ and *x*</p>');
  assert.equal(mdToHtml('- [ ] ___ESC_92___', { ...DOCUMENT, ...NOTES }).includes('___ESC_92___'), true);
});

test('Notes preserve literal markers in code and keep nested markup in text', () => {
  const options = { ...NOTES, dialect: 'notes', sourceMap: true };
  const literal = '___MD_TAG_u___ ___MD_ESC_0___ ___MD_TASK_0_0___ ___MD_OL_0___';
  assert.ok(mdToHtml('`' + literal + '`', options).includes('<code>' + literal + '</code>'));
  const nested = mdToHtml('<details><summary>s</summary><u>text</u> `x`</details>', options);
  assert.match(nested, /<u>text<\/u> <code>x<\/code>/);
  assert.doesNotMatch(nested, /___(?:MD_|INLINE_CODE_)/);
  assert.match(mdToHtml('<a title="> `value`">link</a>'), /title="(?:>|&gt;) `value`"/);
});

test('literal angle brackets in a serialized title stay in their own block', () => {
  // The default harness preserves angle brackets in attributes, as older
  // browsers did. Use plain formatting so the test needs no active content.
  const first = '<details><summary>s</summary><a title="___ALLOWED_HTML_1___">More</a></details>';
  const second = '<details><summary>t</summary><a title="><b>sample</b>">Next</a></details>';
  const result = mdToHtml(first + '\n\n' + second);
  assert.ok(result.includes(first));
  assert.ok(result.includes(second));
});

test('literal block names survive in text, code and sanitized attributes', async t => {
  const { templateDocument } = await import('./helpers/miniDom.mjs');
  const { window: previousWindow, document, DOMParser, MutationObserver } = globalThis;
  const { mdToHtml } = await loadMarkdown({ templates: templateDocument() });
  globalThis.katex = window.katex = { renderToString: text => text };
  t.after(() => {
    delete globalThis.katex;
    Object.assign(globalThis, { window: previousWindow, document, DOMParser, MutationObserver });
  });
  const html = mdToHtml('<details><summary>s</summary><pre><a title="___ALLOWED_HTML_1___">More</a></pre></details> <a title="example">Next</a>');
  assert.match(html, /title="___ALLOWED_HTML_1___"/);
  assert.match(html, /<a title="example">Next<\/a>/);
  for (const [type, source] of [
    ['CODE_BLOCK', '```js\nx\n```'],
    ['MERMAID_BLOCK', '```mermaid\ngraph TD\n```'],
    ['SVG_BLOCK', '```svg\n<svg></svg>\n```'],
    ['INLINE_CODE', '`x`'],
    ['MATH_BLOCK', '$x$'],
    ['ALLOWED_HTML', '<a title="sample">sample</a>'],
  ]) {
    const marker = '___' + type + '_0___';
    const result = mdToHtml('keep ' + marker + '\n\n' + source);
    assert.ok(result.startsWith('keep ' + marker) || result.startsWith('<p>keep ' + marker), type);
    assert.equal(result.split(marker).length, 2, type);
  }
  assert.match(mdToHtml('[`x`](https://example.org)'), /<code>x<\/code><\/a>/);
});

test('sanitized attributes resolve slots before cleaning across chat, Notes and Document modes', async t => {
  const { templateDocument, parseHtml } = await import('./helpers/miniDom.mjs');
  const { window: previousWindow, document, DOMParser, MutationObserver } = globalThis;
  const { mdToHtml: sanitizedMdToHtml } = await loadMarkdown({ templates: templateDocument() });
  globalThis.katex = window.katex = { renderToString: text => text };
  t.after(() => {
    delete globalThis.katex;
    Object.assign(globalThis, { window: previousWindow, document, DOMParser, MutationObserver });
  });

  const modes = [
    ['chat', undefined],
    ['notes', { ...NOTES, dialect: 'notes' }],
    ['document', DOCUMENT],
  ];
  const slotLeakRe = /___(?:CODE_BLOCK|MERMAID_BLOCK|SVG_BLOCK|INLINE_CODE|ALLOWED_HTML|MATH_BLOCK|ESC|MD_TASK|MD_ESC|MD_TAG|MD_OL)_/;
  const assertSafeAttributes = (html, label) => {
    assert.doesNotMatch(html, slotLeakRe, `${label}: leaked placeholder`);
    const root = parseHtml(html);
    for (const el of root.querySelectorAll('*')) {
      const href = el.getAttribute('href');
      if (href !== null) {
        const compactHref = href.replace(/[\u0000-\u0020\u007f-\u009f]+/g, '').toLowerCase();
        assert.doesNotMatch(compactHref, /^(?:javascript|vbscript|data):/, `${label}: unsafe href ${href}`);
      }
      const style = el.getAttribute('style');
      if (style !== null) {
        const compactStyle = style.replace(/[\u0000-\u0020\u007f-\u009f]+/g, '').toLowerCase();
        assert.doesNotMatch(compactStyle, /javascript:|vbscript:|data:|expression\(/, `${label}: unsafe style ${style}`);
      }
    }
  };

  const cases = [
    ['inline-code href', '<a href="`javascript:alert(1)`">Click</a>'],
    ['split inline-code href', '<a href="j`avascript:alert(1)`">Click</a>'],
    ['inline-code data href', '<a href="`data:text/html,<script>alert(1)</script>`">Click</a>'],
    ['prefixed inline-code href', '<a href="javascript:`alert(1)`">Click</a>'],
    ['inline-code style', '<a style="`background:url(javascript:alert(1))`">Click</a>'],
    ['details inline-code href', '<details><summary>s</summary><a href="`javascript:alert(1)`">Click</a></details>'],
    ['details inline-code style', '<details><summary>s</summary><a style="`background:url(javascript:alert(1))`">Click</a></details>'],
    ['fenced code href', '<a href="\n```js\njavascript:alert(1)\n```\n">Click</a>'],
    ['fenced code split href', '<a href="j\n```js\nx\n```\navascript:alert(1)">Click</a>'],
    ['fenced code style', '<a style="\n```js\nbackground:url(javascript:alert(1))\n```\n">Click</a>'],
    ['mermaid href', '<a href="\n```mermaid\njavascript:alert(1)\n```\n">Click</a>'],
    ['mermaid split href', '<a href="j\n```mermaid\ngraph TD\n```\navascript:alert(1)">Click</a>'],
    ['mermaid style', '<a style="\n```mermaid\nbackground:url(javascript:alert(1))\n```\n">Click</a>'],
    ['fenced svg href', '<a href="\n```svg\n<svg></svg>\n```\n">Click</a>'],
    ['fenced svg split href', '<a href="j\n```svg\n<svg></svg>\n```\navascript:alert(1)">Click</a>'],
    ['fenced svg style', '<a style="\n```svg\n<svg style=\'background:url(javascript:alert(1))\'></svg>\n```\n">Click</a>'],
    ['raw svg href', '<a href="<svg>javascript:alert(1)</svg>">Click</a>'],
    ['raw svg prefixed href', '<a href="javascript:<svg>alert(1)</svg>">Click</a>'],
    ['raw svg style', '<a style="<svg>background:url(javascript:alert(1))</svg>">Click</a>'],
    ['inline math href', '<a href="$javascript:alert(1)$">Click</a>'],
    ['prefixed inline math href', '<a href="javascript:$alert(1)$">Click</a>'],
    ['inline math style', '<a style="$background:url(javascript:alert(1))$">Click</a>'],
    ['display math href', '<a href="$$javascript:alert(1)$$">Click</a>'],
    ['display math style', '<a style="$$background:url(javascript:alert(1))$$">Click</a>'],
    ['paren math href', '<a href="javascript:\\(alert(1)\\)">Click</a>'],
    ['paren math style', '<a style="background:url(javascript:\\(alert(1)\\))">Click</a>'],
  ];

  for (const [modeName, opts] of modes) {
    for (const [caseName, input] of cases) {
      const html = sanitizedMdToHtml(input, opts);
      assertSafeAttributes(html, `${modeName} / ${caseName}`);
    }
  }

  // Document mode preserves backtick delimiters in literal attribute text and strips unsafe style.
  const docHref = sanitizedMdToHtml('<a href="`javascript:alert(1)`">Click</a>', DOCUMENT);
  assert.match(docHref, /href="`javascript:alert\(1\)`"/);
  const docStyle = sanitizedMdToHtml('<a style="`background:url(javascript:alert(1))`">Click</a>', DOCUMENT);
  assert.doesNotMatch(docStyle, /style=/);
  // Notes mode strips non-allowlisted hrefs and keeps inline code inside image alt text literal.
  const notesImg = sanitizedMdToHtml('![`label`](/api/upload/1)', { ...NOTES, dialect: 'notes' });
  assert.match(notesImg, /alt="`label`"/);
  assert.doesNotMatch(notesImg, slotLeakRe);
});
