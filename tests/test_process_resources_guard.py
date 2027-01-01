"""No owner, authority or setting may launch a command over the app's own data."""
import os

import pytest

from src import constants
from src.agent_runtime.process_resources import guard_launch_workspace
from src.agent_runtime.resources import FilesystemRoot, ResourceIdentityError


def _control_state_root(tmp_path, monkeypatch, *, owner="alice"):
    workspace = tmp_path / "home"
    workspace.mkdir()
    (workspace / "app.db").write_text("x", encoding="utf-8")
    monkeypatch.setattr(constants, "APP_DB", str(workspace / "app.db"))
    return FilesystemRoot.seal(str(workspace), owner=owner)


def test_guard_launch_workspace_rejects_admin_when_unsandboxed_commands_off(tmp_path, monkeypatch):
    root = _control_state_root(tmp_path, monkeypatch)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": True, "agent_unsandboxed_commands": False},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: False if key == "agent_unsandboxed_commands" else default,
    )
    with pytest.raises(ResourceIdentityError):
        guard_launch_workspace(root)


def test_guard_launch_workspace_rejects_admin_when_full_access_off(tmp_path, monkeypatch):
    root = _control_state_root(tmp_path, monkeypatch)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": False, "agent_unsandboxed_commands": True},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: True if key == "agent_unsandboxed_commands" else default,
    )
    with pytest.raises(ResourceIdentityError):
        guard_launch_workspace(root)


def test_guard_launch_workspace_rejects_non_admin_even_when_settings_enabled(tmp_path, monkeypatch):
    root = _control_state_root(tmp_path, monkeypatch)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: False)
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": True, "agent_unsandboxed_commands": True},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: True if key == "agent_unsandboxed_commands" else default,
    )
    with pytest.raises(ResourceIdentityError):
        guard_launch_workspace(root)


def test_guard_launch_workspace_rejects_trusted_admin_when_both_settings_on(tmp_path, monkeypatch):
    from src.agent_runtime.authority import ExactOperation, bind_request_authority, create_request_authority
    from src.agent_runtime.process_resources import bind_process_operation, resolve_process_operation
    from src.agent_runtime.resources import NativeBackendResource

    root = _control_state_root(tmp_path, monkeypatch)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": True, "agent_unsandboxed_commands": True},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: True if key == "agent_unsandboxed_commands" else default,
    )
    live_auth = create_request_authority(
        "run bash", owner="alice", session_id="s", workspace=root.path,
        execution_allowed=True, allow_full_access=True,
    )
    assert live_auth.live_owner_chat and live_auth.full_access_granted
    # Go through the launch itself: it knows the owner, so an exemption for
    # trusted owners would show up here and not in a bare guard call.
    bound = resolve_process_operation(
        live_auth, ExactOperation.normalize("bash", "cat app.db"), NativeBackendResource("bash"))
    with bind_request_authority(live_auth):
        with pytest.raises(ResourceIdentityError, match="server control state"):
            with bind_process_operation(bound):
                pytest.fail("launch was admitted over the app's own data")


def test_guard_launch_workspace_rejects_scheduled_task_continuation_and_unbound_caller(tmp_path, monkeypatch):
    from src.agent_runtime.authority import (
        bind_request_authority,
        create_request_authority,
        restore_task_authority,
        seal_task_authority,
    )

    root = _control_state_root(tmp_path, monkeypatch)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": True, "agent_unsandboxed_commands": True},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: True if key == "agent_unsandboxed_commands" else default,
    )

    # 1. Unbound caller (unclear who is running) fails closed.
    with pytest.raises(ResourceIdentityError, match="server control state"):
        guard_launch_workspace(root)

    # 2. Scheduled task refuses app.db inside workspace even with default settings on.
    snap = seal_task_authority("Run script", "llm", None, owner="alice")
    task_auth = restore_task_authority(snap, "Run script", "llm", None, owner="alice", session_id="task-1")
    with bind_request_authority(task_auth):
        with pytest.raises(ResourceIdentityError, match="server control state"):
            guard_launch_workspace(root)

    # 3. Non-full-access interactive chat and continuations refuse app.db inside workspace.
    narrow_auth = create_request_authority(
        "hello", owner="alice", session_id="s", workspace=root.path,
        allow_full_access=False, live_owner_chat=True,
    )
    with bind_request_authority(narrow_auth):
        with pytest.raises(ResourceIdentityError, match="server control state"):
            guard_launch_workspace(root)

    full_auth = create_request_authority(
        "run bash", owner="alice", session_id="s", workspace=root.path,
        execution_allowed=True, allow_full_access=True,
    )
    continued = full_auth.continuation(owner="alice", session_id="s")
    with bind_request_authority(continued):
        with pytest.raises(ResourceIdentityError, match="server control state"):
            guard_launch_workspace(root)


@pytest.fixture
def project(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "deep" / "er").mkdir(parents=True)
    (data / "deep" / "er" / "state.json").write_text("{}", encoding="utf-8")
    (data / "app.db").write_text("x", encoding="utf-8")
    monkeypatch.setattr(constants, "DATA_DIR", str(data))
    monkeypatch.setattr(constants, "APP_DB", str(data / "app.db"))
    workspace = tmp_path / "project"
    (workspace / "node_modules" / ".bin").mkdir(parents=True)
    return data, workspace, lambda: guard_launch_workspace(FilesystemRoot.seal(str(workspace), owner="alice"))


def test_hardlinked_packages_do_not_stop_commands(tmp_path, project):
    _data, workspace, guard = project
    store = tmp_path / "package-store"
    store.mkdir()
    (store / "tool").write_text("x", encoding="utf-8")
    modules = workspace / "node_modules"
    os.link(store / "tool", modules / "from-store")
    (modules / "first").write_text("y", encoding="utf-8")
    os.link(modules / "first", modules / "second")
    (modules / ".bin" / "tool").symlink_to(modules / "first")
    (modules / ".bin" / "store-tool").symlink_to(store / "tool")
    guard()


@pytest.mark.parametrize("state", ["app.db", "deep/er/state.json"])
@pytest.mark.parametrize("way", ["hardlink", "two hardlinks", "symlink", "symlink to a hardlink"])
def test_links_to_the_apps_own_data_stop_commands(tmp_path, project, state, way):
    data, workspace, guard = project
    if way == "symlink":
        (workspace / "x").symlink_to(data / state)
    elif way == "symlink to a hardlink":
        os.link(data / state, tmp_path / "elsewhere")
        (workspace / "x").symlink_to(tmp_path / "elsewhere")
    else:
        os.link(data / state, workspace / "x")
        if way == "two hardlinks":
            os.link(data / state, workspace / "node_modules" / "y")
    with pytest.raises(ResourceIdentityError, match="aliases server control state"):
        guard()


def test_a_workspace_in_the_data_folder_is_not_its_own_alias(tmp_path, project):
    data, _workspace, _guard = project
    workspace = data / "agent" / "project"
    workspace.mkdir(parents=True)
    (tmp_path / "outside").write_text("x", encoding="utf-8")
    os.link(tmp_path / "outside", workspace / "package")
    guard_launch_workspace(FilesystemRoot.seal(str(workspace), owner="alice"))
    os.link(data / "deep" / "er" / "state.json", workspace / "state")
    with pytest.raises(ResourceIdentityError):
        guard_launch_workspace(FilesystemRoot.seal(str(workspace), owner="alice"))


@pytest.fixture
def inspected(monkeypatch):
    """Files that the guard reads one by one."""
    paths, lstat = [], os.lstat

    def recorded(path, **options):
        paths.append(str(path))
        return lstat(path, **options)

    monkeypatch.setattr(os, "lstat", recorded)
    return paths


def _fill(folder, count=200):
    for number in range(count):
        (folder / f"{number}.txt").write_text("x", encoding="utf-8")


def test_files_of_a_large_workspace_are_not_read_one_by_one(project, inspected):
    data, workspace, guard = project
    _fill(workspace)
    guard()
    assert str(data / "deep" / "er" / "state.json") in inspected
    assert not [path for path in inspected if path.endswith(".txt")]


def test_a_small_workspace_does_not_pay_for_a_large_data_folder(project, inspected):
    data, workspace, guard = project
    (workspace / "only.txt").write_text("x", encoding="utf-8")
    _fill(data)
    guard()
    assert [path for path in inspected if path.endswith(".txt")] == [str(workspace / "only.txt")]


@pytest.mark.parametrize("count", [0, 1, 60])
def test_a_large_data_folder_is_not_listed_past_the_workspace_size(project, monkeypatch, count):
    data, workspace, guard = project
    _fill(workspace, count)
    for number in range(300):
        (data / str(number)).mkdir()
        (data / str(number) / "state.json").write_text("{}", encoding="utf-8")
    listed, scandir = [], os.scandir

    def recorded(path="."):
        listed.append(str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", recorded)
    guard()
    # One file per folder, besides the data folder itself and the two of the fixture.
    assert len([path for path in listed if path.startswith(str(data))]) <= count + 3


def test_a_file_deleted_during_the_scan_does_not_stop_commands(project, monkeypatch):
    from src.agent_runtime import process_resources

    data, workspace, guard = project
    gone = workspace / "gone.txt"

    def deleted_meanwhile(*args, **options):
        gone.unlink()
        return True

    monkeypatch.setattr(process_resources, "_state_has_second_names", deleted_meanwhile)
    gone.write_text("x", encoding="utf-8")
    guard()
    gone.write_text("x", encoding="utf-8")
    os.link(data / "app.db", workspace / "x")
    with pytest.raises(ResourceIdentityError, match="aliases server control state"):
        guard()


def test_hardlinks_in_a_large_workspace_are_still_compared(tmp_path, project):
    data, workspace, guard = project
    _fill(workspace)
    os.link(workspace / "0.txt", tmp_path / "package-store")
    guard()
    state = data / "deep" / "er" / "state.json"
    os.link(state, tmp_path / "backup")
    guard()
    os.link(state, workspace / "node_modules" / "x")
    with pytest.raises(ResourceIdentityError, match="aliases server control state"):
        guard()


def test_state_that_cannot_be_listed_does_not_rule_out_an_alias(project, monkeypatch):
    data, workspace, guard = project
    _fill(workspace)
    os.link(data / "app.db", workspace / "x")
    scandir = os.scandir

    def unreadable(path="."):
        if str(path) == str(data / "deep"):
            raise PermissionError(path)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", unreadable)
    with pytest.raises(ResourceIdentityError):
        guard()
