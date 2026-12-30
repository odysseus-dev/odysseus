from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "static/js/cookbookRunning.js"


def test_completed_downloads_use_the_finished_ui_label():
    source = SOURCE.read_text(encoding="utf-8")

    assert "status === 'done' || status === 'completed'" in source
    assert "if (_isFinishedDownload(status, type)) return 'finished';" in source
    assert "_isFinishedDownload(task.status, task.type)" in source


def test_launch_button_is_in_every_card_and_follows_the_task_status():
    source = SOURCE.read_text(encoding="utf-8")
    update_task = source.split("function _updateTask(", 1)[1].split("\n}\n", 1)[0]

    assert source.count('class="cookbook-task-serve-btn"') == 1
    assert "? '<button type=\"button\" class=\"cookbook-task-serve-btn\"" not in source
    assert "_canLaunchDownloadedTask(task) ? '' : 'none'" in update_task
    assert "!task.payload?._dep && ['done', 'completed']" in source


def test_only_run_launches_the_model_after_its_download():
    static = SOURCE.parent
    hwfit = (static / "cookbook-hwfit.js").read_text(encoding="utf-8")
    running = SOURCE.read_text(encoding="utf-8")

    assert hwfit.count("runAfter: true") == 1
    assert "{ runAfter = false } = {}" in (static / "cookbookDownload.js").read_text(encoding="utf-8")
    assert "if (updates.status === 'done') _runFinishedDownload(task);" in running
    assert "if (updates._userStopped && task?.payload?.repo_id) _setRunAfterDownload(" in running
