"""Planning-tool requirements and owned browser cleanup."""

import json


from core import platform_compat
import src.agent_tools.web_tools as al_web


def _contract(offered=("ask_user", "update_plan", "manage_notes"),
              required=("manage_notes",)):
    """A minimal valid TurnContract.

    The dataclass validates required <= offered <= executable and that the
    schema inventory matches offered exactly, so the schemas are built from
    the same names rather than hand-written.
    """
    from src.turn_contract import TurnContract

    return TurnContract(
        capabilities=frozenset({"notes"}),
        required=frozenset(required),
        offered=frozenset(offered),
        executable=frozenset(offered),
        unavailable=frozenset(),
        schema_json=tuple(
            json.dumps({"type": "function", "function": {"name": n, "parameters": {}}})
            for n in offered
        ),
    )


def test_update_plan_is_permitted_but_never_the_requirement():
    contract = _contract()

    assert contract.permits("update_plan") is True
    assert "update_plan" not in contract.required


def test_chrome_sweep_kills_only_this_runtimes_profile(monkeypatch, tmp_path):
    import shutil

    from src import process_ownership
    from src.agent_tools.web_tools import PrivateBrowserTool

    proc = tmp_path / "proc"
    tmpdir = tmp_path / "runtime-tmp"
    tmpdir.mkdir()
    ours = str(tmpdir.resolve() / "agent-browser-chrome-")

    # A fake process needs an identity, not only a command line: the sweep
    # signals a process only after verifying the start token it matched on.
    # Without a stat here the token would be read from the host's real /proc,
    # so the outcome would depend on whether this pid happens to exist.
    boot = proc / "sys/kernel/random/boot_id"
    boot.parent.mkdir(parents=True)
    boot.write_text("fake-boot\n")

    def _pid(pid, cmdline):
        entry = proc / pid
        entry.mkdir(parents=True)
        starttime = " ".join(["0"] * 15 + [str(1000 + int(pid))])
        (entry / "stat").write_text(f"{pid} (chrome) S 1 {pid} {pid} {starttime}")
        (entry / "cmdline").write_bytes(cmdline.replace(" ", "\0").encode())

    _pid("101", f"chrome --user-data-dir={ours}session-a")
    _pid("202", "chrome --user-data-dir=/Users/someone/Library/Chrome")
    _pid("303", "chrome --user-data-dir=/tmp/other-worktree/agent-browser-chrome-x")
    (proc / "self").mkdir()

    monkeypatch.setattr(platform_compat, "PROC_ROOT", proc)
    monkeypatch.setattr(process_ownership, "PROC_ROOT", proc)
    killed = []

    def _kill(pid, sig):
        killed.append(pid)
        shutil.rmtree(proc / str(pid), ignore_errors=True)

    monkeypatch.setattr(al_web.os, "kill", _kill)

    PrivateBrowserTool._terminate_owned_chrome({"TMPDIR": str(tmpdir)})

    assert killed == [101], f"swept a process that was not ours: {killed}"
