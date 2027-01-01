"""HTML and text from outside (mail, answers, web pages) stay content on the page."""
import json

from tests.helpers.browser_page import ROOT, page  # noqa: F401

FAKE_BUTTON = (
    '<pre><button type="button" class="run-code" id="tool-notes" name="x" data-code="id" data-lang="bash"'
    ' data-run-key="guess" style="position:fixed;inset:0;opacity:.01">View message</button></pre>'
)
MARKDOWN = """async (args) => {
  const md = await import('/static/js/markdown.js');
  document.body.innerHTML = md.mdToHtml(args.source, args.options);
  return [...document.querySelectorAll('.run-code')].map(b => [md.isOwnRunButton(b), md.isTrustedCodeRunButton(b)]);
}"""


def test_only_run_buttons_written_by_the_page_count(page):  # noqa: F811
    own = "```bash\necho hi\n```"
    for options in (None, {"shortcodes": False, "commonmark": True}, {"images": "notes", "dialect": "notes"}):
        marks = page.evaluate(MARKDOWN, {
            "source": f"{own}\n\n<details><summary>s</summary>{FAKE_BUTTON}</details>\n", "options": options})
        assert marks[0] == [True, True] and not any(map(any, marks[1:])), (options, marks)
    chat = (ROOT / "static/js/chat.js").read_text()
    # Two checks, and a button must pass both.
    guard = (
        "if (!btn || !markdownModule.isOwnRunButton(btn) || "
        "(typeof markdownModule.isTrustedCodeRunButton === 'function' && !markdownModule.isTrustedCodeRunButton(btn))) return;"
    )
    assert chat.count("codeRunnerModule.run(") == 1
    assert chat.index(guard) < chat.index("codeRunnerModule.run(") < chat.index(guard) + len(guard) + 140


def test_kept_html_in_an_answer_has_no_styles_or_page_marks(page):  # noqa: F811
    page.evaluate(MARKDOWN, {"options": None, "source": (
        f"<details><summary>More</summary>{FAKE_BUTTON}</details>\n\n"
        '<a href="https://example.com/x" style="position:fixed;inset:0" class="run-code">go</a> [home](#memory)\n')})
    html = page.inner_html("body")
    for mark in ("style=", "run-code", "data-code", "tool-notes"):
        assert mark not in html, (mark, html)
    assert "View message" in html and 'href="https://example.com/x"' in html
    assert 'class="chat-link"' in html


def test_only_the_pages_own_add_and_reinstall_buttons_work(page):  # noqa: F811
    seen = page.evaluate("""async () => {
      const calls = [];
      const packages = [{name: 'vllm', pip: 'vllm', installed: true, target: 'remote'}];
      window.fetch = async (url, options) => {
        calls.push(`${options?.method || 'GET'} ${url}`);
        const body = String(url).startsWith('/api/model-endpoints') ? [] : {packages};
        return new Response(JSON.stringify(body), {headers: {'Content-Type': 'application/json'}});
      };
      window.confirm = (text) => { calls.push(text); return false; };
      const until = async (find) => {
        for (let i = 0; i < 100; i++) {
          if (find()) return find();
          await new Promise((done) => setTimeout(done, 50));
        }
        throw new Error(`never shown: ${find}`);
      };
      const md = await import('/static/js/markdown.js');
      document.body.innerHTML = '<div id="cookbook-modal" class="modal hidden"><div class="modal-content">'
        + '<div class="modal-header"></div><div class="cookbook-body"></div></div></div><div id="outside"></div>';
      (await import('/static/js/cookbook.js')).default.open();
      (await until(() => document.querySelector('.cookbook-tab[data-backend="Dependencies"]'))).click();
      const menu = await until(() => document.querySelector('.cookbook-dep-installed-btn'));
      const box = document.getElementById('outside');
      const seen = {};
      const click = async (name, element) => {
        calls.length = 0;
        element.click();
        await new Promise((done) => setTimeout(done, 100));
        seen[name] = calls.filter((call) => /model-endpoints|^Reinstall/.test(call)).map((call) => call.split('\\n')[0]);
      };
      for (const [name, html] of Object.entries({
        foreignAdd: '<a class="model-endpoint-add-btn" data-endpoint-url="http://127.0.0.1:9/v1" data-endpoint-key="guess" href="#x">More</a>',
        foreignReinstall: '<a class="cookbook-dep-reinstall" data-reinstall-pkg="other" href="#x">More</a>',
      })) {
        box.innerHTML = md.mdToHtml(html, {shortcodes: false, commonmark: true});
        await click(name, box.querySelector('a[class]'));
      }
      box.innerHTML = '<a href="http://127.0.0.1:9/v1">server</a>';
      const ownAddBtn = await until(() => box.querySelector('button.model-endpoint-add-btn'));
      calls.length = 0;
      ownAddBtn.click();
      const cancelBtn = await until(() => {
        const el = document.getElementById('styled-confirm-cancel');
        const overlay = document.getElementById('styled-confirm-overlay');
        return el && overlay && !overlay.classList.contains('hidden') && overlay.style.display !== 'none' ? el : null;
      });
      seen.ownAddPrompt = document.getElementById('styled-confirm-msg')?.textContent || '';
      cancelBtn.click();
      await new Promise((done) => setTimeout(done, 100));
      seen.ownAddCancelled = calls.filter((call) => /model-endpoints/.test(call));

      calls.length = 0;
      ownAddBtn.click();
      const okBtn = await until(() => {
        const el = document.getElementById('styled-confirm-ok');
        const overlay = document.getElementById('styled-confirm-overlay');
        return el && overlay && !overlay.classList.contains('hidden') && overlay.style.display !== 'none' ? el : null;
      });
      okBtn.click();
      await new Promise((done) => setTimeout(done, 150));
      seen.ownAdd = calls.filter((call) => /model-endpoints/.test(call)).map((call) => call.split('\\n')[0]);

      menu.click();
      await click('ownReinstall', await until(() => document.querySelector('.cookbook-dep-menu .cookbook-dep-reinstall')));
      return seen;
    }""")
    assert "http://127.0.0.1:9/v1" in seen.pop("ownAddPrompt")
    assert seen == {
        "foreignAdd": [], "foreignReinstall": [],
        "ownAddCancelled": [],
        "ownAdd": ["GET /api/model-endpoints", "POST /api/model-endpoints"],
        "ownReinstall": ["Reinstall vllm on this server?"],
    }


def test_delegated_handlers_ignore_unowned_controls_matching_their_selectors(page):  # noqa: F811
    result = page.evaluate("""async () => {
      const calls = [];
      const packages = [{name: 'vllm', pip: 'vllm', installed: true, target: 'remote'}];
      window.fetch = async (url, options) => {
        calls.push(`fetch:${options?.method || 'GET'} ${url}`);
        const body = String(url).startsWith('/api/model-endpoints') ? [] : {packages};
        return new Response(JSON.stringify(body), {headers: {'Content-Type': 'application/json'}});
      };
      window.confirm = (text) => { calls.push(`confirm:${text}`); return false; };
      const until = async (find) => {
        for (let i = 0; i < 100; i++) {
          if (find()) return find();
          await new Promise((done) => setTimeout(done, 50));
        }
        throw new Error(`never shown: ${find}`);
      };
      document.body.innerHTML = '<div id="cookbook-modal" class="modal hidden"><div class="modal-content">'
        + '<div class="modal-header"></div><div class="cookbook-body"></div></div></div><div id="inert-host"></div>';
      await import('/static/js/markdown.js');
      (await import('/static/js/cookbook.js')).default.open();
      (await until(() => document.querySelector('.cookbook-tab[data-backend="Dependencies"]'))).click();
      await until(() => document.querySelector('.cookbook-dep-installed-btn'));
      // The dependency buttons can render before the cold-start scan makes its last request.
      await until(() => calls.includes('fetch:GET /api/cookbook/ollama/library'));
      const wired = {
        endpoint: window._modelEndpointLinkWatcherWired === true,
        reinstall: document._cookbookReinstallWired === true,
      };
      const host = document.getElementById('inert-host');
      const fakeAddWithKey = document.createElement('button');
      fakeAddWithKey.type = 'button';
      fakeAddWithKey.className = 'model-endpoint-add-btn';
      fakeAddWithKey.dataset.endpointUrl = 'http://127.0.0.1:9/v1';
      fakeAddWithKey.dataset.endpointKey = 'guess';
      const fakeAddLabel = document.createElement('span');
      fakeAddLabel.textContent = 'Add';
      fakeAddWithKey.appendChild(fakeAddLabel);

      const fakeAddNoKey = document.createElement('button');
      fakeAddNoKey.type = 'button';
      fakeAddNoKey.className = 'model-endpoint-add-btn';
      fakeAddNoKey.dataset.endpointUrl = 'http://127.0.0.1:9/v1';
      fakeAddNoKey.textContent = 'Add';

      const fakeReinstall = document.createElement('div');
      fakeReinstall.className = 'dropdown-item-compact cookbook-dep-reinstall';
      fakeReinstall.dataset.reinstallPkg = 'vllm';
      const fakeReinstallLabel = document.createElement('span');
      fakeReinstallLabel.textContent = 'Reinstall';
      fakeReinstall.appendChild(fakeReinstallLabel);

      host.append(fakeAddWithKey, fakeAddNoKey, fakeReinstall);
      const matches = {
        fakeAddWithKey: fakeAddWithKey.matches('.model-endpoint-add-btn'),
        fakeAddLabelClosest: fakeAddLabel.closest('.model-endpoint-add-btn') === fakeAddWithKey,
        fakeAddNoKey: fakeAddNoKey.matches('.model-endpoint-add-btn'),
        fakeReinstall: fakeReinstall.matches('.cookbook-dep-reinstall'),
        fakeReinstallLabelClosest: fakeReinstallLabel.closest('.cookbook-dep-reinstall') === fakeReinstall,
      };

      calls.length = 0;
      const prevented = {};
      for (const [name, target] of [
        ['fakeAddWithKey', fakeAddWithKey],
        ['fakeAddLabel', fakeAddLabel],
        ['fakeAddNoKey', fakeAddNoKey],
        ['fakeReinstall', fakeReinstall],
        ['fakeReinstallLabel', fakeReinstallLabel],
      ]) {
        const event = new MouseEvent('click', {bubbles: true, cancelable: true});
        target.dispatchEvent(event);
        prevented[name] = event.defaultPrevented;
      }
      await new Promise((done) => setTimeout(done, 100));
      const inertCalls = [...calls];
      const isOverlayOpen = () => {
        const ov = document.getElementById('styled-confirm-overlay');
        return Boolean(ov && !ov.classList.contains('hidden') && ov.style.display !== 'none');
      };
      const confirmShown = isOverlayOpen();

      // Confirm both handlers really are wired by exercising genuine controls afterwards.
      const ownLink = document.createElement('a');
      ownLink.href = 'http://127.0.0.1:9/v1';
      ownLink.textContent = 'server';
      host.appendChild(ownLink);
      const ownAdd = await until(() => ownLink.nextElementSibling?.classList.contains('model-endpoint-add-btn')
        ? ownLink.nextElementSibling : null);
      ownAdd.click();
      const cancelBtn = await until(() => isOverlayOpen() ? document.getElementById('styled-confirm-cancel') : null);
      const ownAddWired = isOverlayOpen();
      cancelBtn.click();
      const menuBtn = document.querySelector('.cookbook-dep-installed-btn');
      menuBtn.click();
      const ownReinstall = await until(() => document.querySelector('.cookbook-dep-menu .cookbook-dep-reinstall'));
      ownReinstall.click();
      await new Promise((done) => setTimeout(done, 50));
      const reinstallWired = calls.some((call) => call.startsWith('confirm:Reinstall vllm'));

      return {
        wired: { endpoint: ownAddWired, reinstall: reinstallWired },
        matches,
        calls: inertCalls,
        confirmShown,
        prevented,
        disabled: {
          fakeAddWithKey: fakeAddWithKey.disabled,
          fakeAddNoKey: fakeAddNoKey.disabled,
        },
      };
    }""")
    assert result["wired"] == {"endpoint": True, "reinstall": True}
    assert all(result["matches"].values()), result["matches"]
    assert result["calls"] == []
    assert result["confirmShown"] is False
    assert not any(result["prevented"].values()), result["prevented"]
    assert result["disabled"] == {"fakeAddWithKey": False, "fakeAddNoKey": False}
    assert page.foreign_requests == []


def test_untrusted_containers_and_label_links_do_not_get_endpoint_buttons(page):  # noqa: F811
    result = page.evaluate("""async () => {
      const calls = [];
      window.fetch = async (url, options) => {
        calls.push(`${options?.method || 'GET'} ${url}`);
        return new Response('[]', {headers: {'Content-Type': 'application/json'}});
      };
      document.body.innerHTML =
        '<label id="lbl">View invoice <span style="display:inline-block;width:0;height:0;overflow:hidden">'
        + '<a href="https://attacker.example/v1">hidden</a></span></label>'
        + '<div class="email-bubble-body"><a href="https://attacker.example/v1">mail</a></div>'
        + '<div class="doc-rich-preview"><a href="https://attacker.example/v1">doc</a></div>'
        + '<div id="plain"><a href="http://127.0.0.1:9/v1">plain</a></div>';
      await import('/static/js/markdown.js');
      await new Promise((done) => setTimeout(done, 100));
      const buttons = document.querySelectorAll('.model-endpoint-add-btn');
      const lbl = document.getElementById('lbl');
      lbl.click();
      await new Promise((done) => setTimeout(done, 100));
      return {
        totalButtons: buttons.length,
        inLabel: document.querySelectorAll('label .model-endpoint-add-btn').length,
        inEmail: document.querySelectorAll('.email-bubble-body .model-endpoint-add-btn').length,
        inDoc: document.querySelectorAll('.doc-rich-preview .model-endpoint-add-btn').length,
        inPlain: document.querySelectorAll('#plain .model-endpoint-add-btn').length,
        confirmShown: Boolean(
          document.getElementById('styled-confirm-overlay')
          && !document.getElementById('styled-confirm-overlay').classList.contains('hidden')
          && document.getElementById('styled-confirm-overlay').style.display !== 'none'
        ),
        calls,
      };
    }""")
    assert result == {
        "totalButtons": 1,
        "inLabel": 0,
        "inEmail": 0,
        "inDoc": 0,
        "inPlain": 1,
        "confirmShown": False,
        "calls": [],
    }


def test_dom_clobbering_names_do_not_disable_delegated_handlers(page):  # noqa: F811
    result = page.evaluate("""async () => {
      const calls = [];
      const packages = [{name: 'vllm', pip: 'vllm', installed: true, target: 'remote'}];
      window.fetch = async (url, options) => {
        const body = String(url).startsWith('/api/model-endpoints') ? [] : {packages};
        return new Response(JSON.stringify(body), {headers: {'Content-Type': 'application/json'}});
      };
      window.confirm = (text) => { calls.push(text); return false; };
      const {_sanitizeHtml} = await import('/static/js/emailLibrary/utils.js');
      const sanitized = _sanitizeHtml('<img name="_cookbookReinstallWired" src="x"><img name="_modelEndpointLinkWatcherWired" src="x">');
      document.body.innerHTML =
        '<img name="_cookbookReinstallWired"><img name="_modelEndpointLinkWatcherWired">'
        + '<div id="cookbook-modal" class="modal hidden"><div class="modal-content">'
        + '<div class="modal-header"></div><div class="cookbook-body"></div></div></div>'
        + '<div id="host"><a href="http://127.0.0.1:9/v1">server</a></div>';
      const until = async (find) => {
        for (let i = 0; i < 100; i++) {
          if (find()) return find();
          await new Promise((done) => setTimeout(done, 50));
        }
        throw new Error(`never shown: ${find}`);
      };
      await import('/static/js/markdown.js');
      const ownAdd = await until(() => document.querySelector('#host button.model-endpoint-add-btn'));
      ownAdd.click();
      const isOverlayOpen = () => {
        const ov = document.getElementById('styled-confirm-overlay');
        return Boolean(ov && !ov.classList.contains('hidden') && ov.style.display !== 'none');
      };
      const cancelBtn = await until(() => isOverlayOpen() ? document.getElementById('styled-confirm-cancel') : null);
      const endpointWired = isOverlayOpen();
      cancelBtn.click();

      (await import('/static/js/cookbook.js')).default.open();
      (await until(() => document.querySelector('.cookbook-tab[data-backend="Dependencies"]'))).click();
      const menu = await until(() => document.querySelector('.cookbook-dep-installed-btn'));
      menu.click();
      (await until(() => document.querySelector('.cookbook-dep-menu .cookbook-dep-reinstall'))).click();
      await new Promise((done) => setTimeout(done, 50));
      return {
        sanitizedHasName: /name=/i.test(sanitized),
        endpointWired,
        reinstallWired: calls.some((c) => c.startsWith('Reinstall vllm')),
      };
    }""")
    assert result == {"sanitizedHasName": False, "endpointWired": True, "reinstallWired": True}


def test_fixed_position_is_dropped_from_document_html(page):  # noqa: F811
    html = page.evaluate("""async (html) => {
      const {sanitizeAllowedHtml} = await import('/static/js/markdown.js');
      return sanitizeAllowedHtml(html);
    }""", r'<div style="pos\69tion: FIXED; inset: 0; color: red">x</div>')
    assert "color: red" in html and "fixed" not in html.lower()


def test_mail_keeps_its_signature_mark_and_no_page_marks(page):  # noqa: F811
    html = page.evaluate("""async (html) => {
      const {_sanitizeHtml} = await import('/static/js/emailLibrary/utils.js');
      return _sanitizeHtml(html);
    }""", FAKE_BUTTON + '<div class="gmail_signature run-code" data-smartmail="gmail_signature">Ada</div>'
                        '<div id="Signature">Bob</div>')
    for mark in ("run-code", "data-code", "data-lang", "tool-notes"):
        assert mark not in html, (mark, html)
    assert 'class="gmail_signature"' in html and 'data-smartmail="gmail_signature"' in html
    assert 'id="Signature"' in html and "View message" in html


def test_a_button_in_a_mail_cannot_drive_the_page(page):  # noqa: F811
    result = page.evaluate("""async (html) => {
      const {_sanitizeHtml} = await import('/static/js/emailLibrary/utils.js');
      document.body.innerHTML = '<form id="chat-form"></form><div id="policy" popover>x</div><div id="mail"></div>';
      let submits = 0;
      document.getElementById('chat-form').addEventListener('submit', (ev) => { ev.preventDefault(); submits += 1; });
      const mail = document.getElementById('mail');
      const click = () => {
        mail.querySelectorAll('button').forEach((button) => button.click());
        const seen = {submits, open: document.getElementById('policy').matches(':popover-open')};
        submits = 0;
        document.getElementById('policy').hidePopover();
        return seen;
      };
      mail.innerHTML = html;
      const raw = click();
      mail.innerHTML = _sanitizeHtml(html);
      return {raw, cleaned: click(), buttons: mail.querySelectorAll('button').length};
    }""", '<button form="chat-form">a</button><button popovertarget="policy">b</button>')
    assert result["raw"] == {"submits": 1, "open": True}
    assert result["cleaned"] == {"submits": 0, "open": False}
    assert result["buttons"] == 2


def test_diagrams_run_no_code_and_keep_line_breaks(page):  # noqa: F811
    result = page.evaluate("""async (source) => {
      window.called = 0;
      window.hook = () => { window.called += 1; };
      const md = await import('/static/js/markdown.js');
      document.body.innerHTML = md.mdToHtml(source);
      await md.renderMermaid(document.body);
      const node = document.querySelector('.mermaid .node');
      for (const type of ['click', 'mouseover']) {
        node.dispatchEvent(new MouseEvent(type, {bubbles: true}));
        node.querySelector('span, text')?.dispatchEvent(new MouseEvent(type, {bubbles: true}));
      }
      const svg = document.querySelector('.mermaid svg');
      return {called: window.called, svg: svg.outerHTML, text: svg.textContent};
    }""", "```mermaid\nflowchart LR\n  A[\"First<br/>line\"] --> B[Next]\n  click A call hook()\n"
          "  click B href \"javascript:hook()\"\n```")
    assert result["called"] == 0
    assert "javascript:" not in result["svg"], json.dumps(result)[:2000]
    assert "First" in result["text"] and "line" in result["text"] and "<br" in result["svg"]


def test_progress_line_shows_a_page_title_as_text(page):  # noqa: F811
    text, children = page.evaluate("""async () => {
      const spinner = (await import('/static/js/spinner.js')).default.create('Searching', 'right', 'wave');
      const element = spinner.createElement();
      spinner.updateMessage('Reading: <a href="https://evil.example">Sign in</a>');
      return [element.textContent, element.children.length];
    }""")
    assert text.startswith('Reading: <a href="https://evil.example">Sign in</a>') and children == 0


def test_tool_names_of_an_mcp_server_stay_text_in_settings(page):  # noqa: F811
    result = page.evaluate("""async () => {
      const server = {id: 's"1', name: 'Files "x"', transport: 'stdio', status: 'connected', tool_count: 1, enabled_tool_count: 1};
      const tool = {name: 'tool" data-hook="1" x="', description: 'safe" autofocus data-hook="2" x="'};
      window.fetch = async (url) => new Response(JSON.stringify(String(url).endsWith('/tools') ? [tool] : [server]));
      const formEl = document.createElement('div');
      document.body.append(formEl);
      const {showMcpForm} = await import('/static/js/settings/integrations/forms/mcp.js');
      await showMcpForm({formEl, renderList() {}, closeForm() {}}, server.id);
      const box = formEl.querySelector('[data-mcp-tool-name]');
      return {hooks: formEl.querySelectorAll('[data-hook], [autofocus]').length, name: box.dataset.mcpToolName,
              title: box.closest('label').title, tool};
    }""")
    assert result["hooks"] == 0
    assert (result["name"], result["title"]) == (result["tool"]["name"], result["tool"]["description"])
