from pathlib import Path
import re


ROOT = Path(__file__).resolve().parent.parent


def test_tasks_open_defaults_to_gallery():
    src = (ROOT / "static/js/tasks.js").read_text()

    assert "let _completedFallbackToTasksOnce = false;" in src
    assert "const openCompletedForNotification = _taskCompletionPending && !focusId && o.filter === undefined;" in src
    assert "_completedFallbackToTasksOnce = false;" in src
    assert "_switchTab(openActivityForFailure ? 'activity' : openCompletedForNotification ? 'completed' : 'tasks');" in src
    assert "openCompletedByDefault" not in src
    assert "if (_completedFallbackToTasksOnce)" in src
    assert "_switchTab('tasks');" in src


def test_tasks_completed_default_asset_versions_are_bumped():
    app_src = (ROOT / "static/app.js").read_text()
    sw_src = (ROOT / "static/sw.js").read_text()

    app_match = re.search(r"(?:\./js|/static/js)/tasks\.js\?v=([^'\"]+)", app_src)
    sw_match = re.search(r"/static/js/tasks\.js\?v=([^'\"]+)", sw_src)

    assert app_match, "app.js must import a versioned Tasks module"
    assert sw_match, "the service worker must precache the exact versioned Tasks URL"
    assert sw_match.group(1) == app_match.group(1)


def test_tasks_filter_chips_include_active_paused_switch():
    src = (ROOT / "static/js/tasks.js").read_text()

    assert "let _taskStatusFilter = null;" in src
    assert "const _taskStatus = (t) => String(t?.status || '').toLowerCase();" in src
    assert "const activeCount = _tasks.filter(t => _taskStatus(t) === 'active').length;" in src
    assert "const pausedCount = _tasks.filter(t => _taskStatus(t) === 'paused').length;" in src
    assert "bar.style.display = _tasks.length ? 'flex' : 'none';" in src
    assert "task-status-filter-chip" in src
    assert "mkChip(`active (${activeCount})`, 'active', _taskStatusFilter === 'active', 'status');" in src
    assert "mkChip(`paused (${pausedCount})`, 'paused', _taskStatusFilter === 'paused', 'status');" in src
    assert "if (_taskStatusFilter && String(t.status || '').toLowerCase() !== _taskStatusFilter) return false;" in src
    assert "_taskStatusFilter = _taskStatusFilter === value ? null : value;" in src
    assert "_taskStatusFilter = null;" in src[src.index("if (kind === 'status')"):src.index("_renderList();", src.index("if (kind === 'status')"))]


def test_tasks_gallery_groups_by_category():
    src = (ROOT / "static/js/tasks.js").read_text()

    assert 'class="intg-gallery-toolbar tasks-gallery-toolbar"' in src
    assert "const _groupKey = (task) => _categoryFor(task);" in src
    assert "const _CATEGORY_ORDER = ['Calendar', 'Email', 'Chats', 'Documents', 'Memory', 'Research', 'Skills', 'Assistant', 'Cookbook', 'System', 'Other'];" in src
    assert "let _activeTaskGroup = null;" in src
    assert "card.className = 'intg-tile task-group-card'" in src
    assert "card.dataset.taskGroup = key;" in src
    assert "_gallery.className = 'intg-grid tasks-group-grid';" in src
    assert "const openGroup = () => {" in src
    assert "card.addEventListener('click', openGroup);" in src
    assert "page.className = 'tasks-group-page';" in src
    assert "id=\"tasks-group-back\"" in src
    assert "_taskListTarget?.appendChild(card);" in src
    assert "_taskFilter === c || _activeTaskGroup === c" in src
    assert "_taskExpandedGroups" not in src
    assert "content.addEventListener('click'" in src
    assert "titleRow.addEventListener('click'" not in src
    assert "task-builtin-tag" in src
    assert "task-status-tag task-status-tag-' + statusKey" in src
    assert "tag.appendChild(dot);" in src
    assert "tag.append(dot, statusLabel);" not in src
    css = (ROOT / "static/css/11-tasks.css").read_text()
    back_css = css[css.index(".tasks-group-back"):css.index("}", css.index(".tasks-group-back"))]
    assert "margin-left: auto;" in back_css


def test_tasks_pause_all_switch_reads_as_tasks_on():
    src = (ROOT / "static/js/tasks.js").read_text()

    assert '// The switch is "tasks on": checked means at least one task is running.' in src
    assert "input.checked = true;" in src
    assert "const pause = !input.checked;" in src
    assert "await _doToggleAll(pause);" in src
    css = (ROOT / "static/css/11-tasks.css").read_text()
    assert ".tasks-gallery .tasks-pause-all-toggle input:checked + .admin-slider" in css


def test_tasks_completed_view_exposes_active_paused_shortcuts():
    src = (ROOT / "static/js/tasks.js").read_text()

    assert "function _renderCompletedTaskStatusShortcuts()" in src
    assert 'id="tasks-completed-status-chips"' in src
    assert "_taskStatusFilter = value;" in src
    assert "_switchTab('tasks');" in src
    assert "if (_activeTab === 'completed') _renderCompletedTaskStatusShortcuts();" in src


def test_tasks_group_title_is_left_aligned():
    css = (ROOT / "static/css/11-tasks.css").read_text()
    assert ".task-group-card .intg-tile-title { text-align: left; }" in css


def test_completed_task_preview_links_research_runs_to_visual_report():
    src = (ROOT / "static/js/tasks.js").read_text()

    assert "entry.researchId" in src
    assert "task-completed-report-btn" in src
    assert "api/research/report/${encodeURIComponent(entry.researchId)}" in src
    assert "task-completed-report-btn').forEach" in src
