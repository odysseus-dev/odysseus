"""A launched model's card follows its status until the launch is over."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SOURCE = (Path(__file__).resolve().parents[1] / "static/js/cookbookRunning.js").read_text(encoding="utf-8")


def _function(name):
    match = re.search(rf"^(?:export )?((?:async )?function {name}\(.*?^\}})", SOURCE, re.M | re.S)
    assert match, name
    return match.group(1)


def _run(script):
    if not shutil.which("node"):
        pytest.skip("node is required")
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.parametrize("chatting, looking, leader, expected", [
    (False, False, True, "true"),
    (False, False, False, "false"),
    (True, False, True, "false"),
    (True, True, True, "true"),
    (False, True, False, "true"),
])
def test_an_open_running_tab_keeps_its_status_live(chatting, looking, leader, expected):
    js = lambda value: str(value).lower()
    assert _run(f"""
const document = {{ visibilityState: 'visible' }};
const _foregroundChatBusy = () => {js(chatting)};
const _isRunningTabVisible = () => {js(looking)};
const _claimBackgroundLeader = () => {js(leader)};
{_function('_canBackgroundPoll')}
console.log(_canBackgroundPoll());
""") == expected


@pytest.mark.parametrize("local_status, stops", [("running", "false"), ("stopped", "true")])
def test_an_empty_answer_does_not_end_the_watch_on_a_new_launch(local_status, stops):
    assert _run(f"""
const document = {{ getElementById: () => null, querySelector: () => null }};
const localStorage = {{ setItem() {{}} }};
let _bgPollInFlight = false, _bgPollLastAt = 0, stopped = false;
const _canBackgroundPoll = () => true;
const _loadTasks = () => [{{ sessionId: 'serve-1', type: 'serve', status: '{local_status}' }}];
const _downloadOutputLooksActive = () => false;
const _isLiveTask = task => task.status === 'running';
const _processQueue = () => {{}};
const _isTombstoned = () => false;
const knownInstallId = () => '';
const _fetchWithTimeout = async () => ({{ ok: true, json: async () => ({{ tasks: [] }}) }});
const _clearCookbookNotif = () => {{}};
const _showCookbookNotif = () => {{}};
const _stopBackgroundMonitor = () => {{ stopped = true; }};
{_function('_hasLiveTasks')}
{_function('_pollBackgroundStatus')}
_pollBackgroundStatus().then(() => console.log(stopped));
""") == stops
