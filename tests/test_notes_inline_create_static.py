"""Creating a note starts an inline form in the Notes panel, not the note window."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_new_note_uses_inline_panel_form():
    quick = (ROOT / "static/js/features/notes/ui/quickAdd.js").read_text(encoding="utf-8")
    index = (ROOT / "static/js/features/notes/index.js").read_text(encoding="utf-8")

    assert "function _openInlineForm(" in quick
    assert "note-form note-form-new" in quick
    assert "body.prepend(form);" in quick
    assert "await createNote(payload);" in quick
    assert "openNewNote" not in quick
    assert "requestAnimationFrame(() => _openInlineForm('note'));" in quick

    assert "const quickAdd = createQuickAdd({" in index
    assert "openNewNote: options => noteWindow.openNew(options)," not in index
    assert "getDrawing: () => drawing," in index
    assert "createNote: async payload => {" in index
    assert "let note = await api.saveNote(payload);" in index
    assert "app.prependNote(note);" in index


def test_inline_form_has_note_todo_and_draw_types():
    quick = (ROOT / "static/js/features/notes/ui/quickAdd.js").read_text(encoding="utf-8")
    css = (ROOT / "static/css/15-notes.css").read_text(encoding="utf-8")

    assert 'data-type="note"' in quick
    assert 'data-type="todo"' in quick
    assert 'data-type="draw"' in quick
    assert "seg.classList.toggle('is-todo'" in quick
    assert "seg.classList.toggle('is-draw'" in quick
    assert "drawing._buildDrawHtml()" in quick
    assert "drawing._wireCanvas(bodyEl, note?.image_url || null)" in quick
    assert "drawing?._uploadCanvasAsPng(" in quick
    assert "note_type: 'draw'" in quick
    assert ".notes-pane.notes-view-grid .note-form.note-form-new:has(.note-form-type-seg.is-draw)" in css


def test_existing_note_edits_inline_and_exposes_open_full_note_and_agent_actions():
    quick = (ROOT / "static/js/features/notes/ui/quickAdd.js").read_text(encoding="utf-8")
    index = (ROOT / "static/js/features/notes/index.js").read_text(encoding="utf-8")
    clipboard = (ROOT / "static/js/features/notes/ui/clipboard.js").read_text(encoding="utf-8")
    agent = (ROOT / "static/js/features/notes/ui/noteAgent.js").read_text(encoding="utf-8")

    assert "function _openInlineForm(initialType = 'note', initialText = '', editNote = null)" in quick
    assert "originalCard.replaceWith(form);" in quick
    assert 'data-act="open-window"' in quick
    assert "Open full note" in quick
    assert "payload.id = note.id;" in quick
    assert "payload.body_revision = note.body_revision;" in quick
    assert "note_type: 'checklist'" in quick
    assert "function _openNoteWindow(id) { return openNoteInline(id); }" in index
    assert "async function openNoteInline(id, note = null)" in index
    assert "openNote: (id, note) => openNoteInline(id, note)," in index
    assert "openFullNote: id => noteWindow.open(id)," in index
    assert 'data-act="open-window"' in clipboard
    assert 'data-act="agent"' in clipboard
    assert 'data-act="solve"' in agent


def test_send_to_agent_and_checklist_preview_padding():
    panel = (ROOT / "static/js/features/notes/ui/panel.js").read_text(encoding="utf-8")
    selection = (ROOT / "static/js/features/notes/ui/selection.js").read_text(encoding="utf-8")
    agent = (ROOT / "static/js/features/notes/ui/noteAgent.js").read_text(encoding="utf-8")
    assert 'id="notes-send-agent"' in panel
    assert "notes-send-agent" in selection
    assert "TASK_AGENT_BUTTON" in agent.split("export function decorateTaskRows")[1]
    assert "note-card-agent-tag" in agent
    css = (ROOT / "static/css/15-notes.css").read_text(encoding="utf-8")
    assert ".note-checklist-preview ul,\n.note-checklist-preview .md-tasklist {" in css
    assert "padding-left: 0;" in css[css.index(".note-checklist-preview ul,"):][:180]
