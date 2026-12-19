"""Application side of a supervisor-provisioned protected workspace (SEC-01).

A protected workspace exists only after the trusted launcher integration has
delivered an authenticated broker channel to this sealed application process
and status recovery of the private effect store has completed on that same
channel. Nothing in a request, session, project setting, environment variable,
model output or HTTP route can install, select, replace or widen the mount.

While a mount is installed for a workspace:

* ``apply_patch`` is the only workspace writer. It runs inside the normal
  Gate08 dispatch (request authority or exact approval, external-context gate,
  action journal) and leaves this process only as a sealed broker admission
  whose status key is durable before submission.
* Every other workspace filesystem, shell and process tool is unavailable for
  that workspace (fail closed). The OS boundary established by the launcher
  denies raw backing access regardless; this keeps the model surface honest.
* A transport failure after a possible send poisons the channel. Further
  patches fail closed until a supervised restart reconciles the pending
  admission by status. Mutations are never resubmitted.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
from pathlib import Path
import time

from .authority import WorkspaceScope
from .client import BrokerOutcomeUnknown, BrokerUnavailable, WorkspaceBrokerClient

ADMISSION_LIFETIME_MS = 60_000

# Workspace tools that would read or write the protected workspace without the
# broker. ``apply_patch`` is the mediated writer and is intentionally absent.
UNMEDIATED_WORKSPACE_TOOLS = frozenset({
    "bash", "python", "host_shell", "write_file", "edit_file", "read_file", "ls",
    "glob", "grep", "get_workspace", "extract_text", "todowrite", "manage_bg_jobs",
})


@dataclass
class ProtectedWorkspace:
    scope: WorkspaceScope
    client: WorkspaceBrokerClient
    policy_revision: str
    effects_dir: Path
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    poisoned: bool = False

    @property
    def available(self) -> bool:
        return not self.poisoned and self.client.uncertain_exchange_id is None


_MOUNT: ProtectedWorkspace | None = None


def install_protected_workspace(mount: ProtectedWorkspace) -> ProtectedWorkspace:
    """Install the single process mount. Startup only; never from a request."""
    global _MOUNT
    from src.agent_runtime.effect_log import effects_dir

    if _MOUNT is not None:
        raise RuntimeError("A protected workspace is already installed")
    if not isinstance(mount, ProtectedWorkspace) or not isinstance(mount.scope, WorkspaceScope):
        raise TypeError("Protected workspace requires a trusted scope and broker client")
    # Canonical, so request roots (sealed by realpath) and aliases of the
    # workspace resolve to exactly this mount.
    if not os.path.isabs(mount.scope.app_path) or os.path.realpath(mount.scope.app_path) != mount.scope.app_path:
        raise ValueError("Protected workspace path must be absolute and canonical")
    if not isinstance(mount.policy_revision, str) or not mount.policy_revision:
        raise ValueError("Protected workspace requires a policy revision")
    # Recovery scanned this store; new runs must reserve into the same one.
    if Path(mount.effects_dir).resolve() != effects_dir().resolve():
        raise ValueError("Protected workspace effect store differs from the runtime effect store")
    _MOUNT = mount
    return mount


async def start_protected_workspace(control, *, expected_uid: int, peer_uid: int, supervisor,
                                    scope: WorkspaceScope, policy_revision: str,
                                    effects_dir, timeout: float = 30.0) -> ProtectedWorkspace:
    """Sealed application startup: authenticate, reconcile, then install.

    The caller owns and closes ``control``. It must run before the process
    serves any request and while no other submitter can append to the store.
    """
    from .delivery import receive_channel
    from .protocol import MAX_FRAME_BYTES
    from .recovery import reconcile_store

    channel = receive_channel(control, role="app", expected_uid=expected_uid,
                              peer_uid=peer_uid, supervisor=supervisor)
    client = WorkspaceBrokerClient(channel, max_frame_bytes=MAX_FRAME_BYTES, timeout=timeout)
    try:
        await reconcile_store(effects_dir, [(scope, client)])
        return install_protected_workspace(ProtectedWorkspace(
            scope, client, policy_revision, Path(effects_dir)))
    except BaseException:
        client.close()
        raise


@dataclass(frozen=True)
class ProtectedLaunch:
    """What the trusted launcher hands the sealed application process."""

    control: object
    expected_uid: int
    peer_uid: int
    supervisor: object
    scope: WorkspaceScope
    policy_revision: str


_LAUNCH: ProtectedLaunch | None = None


def configure_protected_workspace(launch: ProtectedLaunch) -> None:
    """Launcher only, in the sealed process before the application starts.

    One shot: the configuration cannot be replaced, and it is consumed by the
    application lifespan, which refuses to serve unless startup succeeds.
    """
    global _LAUNCH
    if _LAUNCH is not None or _MOUNT is not None:
        raise RuntimeError("A protected workspace launch is already configured")
    if not isinstance(launch, ProtectedLaunch) or not isinstance(launch.scope, WorkspaceScope):
        raise TypeError("Protected workspace launch requires a trusted launch record")
    _LAUNCH = launch


async def open_configured_workspace(ownership) -> ProtectedWorkspace | None:
    """Application lifespan: authenticate, reconcile and install, or refuse.

    Runs before any request, scheduler or background owner can start a run.
    Requires the startup-owned persistence domain: its lock is the exclusion
    that status recovery needs, and its effect store is where HTTP and
    canonical runs reserve broker admissions.
    """
    global _LAUNCH
    launch, _LAUNCH = _LAUNCH, None
    if launch is None:
        return None
    try:
        if ownership is None:
            raise RuntimeError("A protected workspace requires the owned Harness V2 persistence domain")
        ownership.check()
        return await start_protected_workspace(
            launch.control, expected_uid=launch.expected_uid, peer_uid=launch.peer_uid,
            supervisor=launch.supervisor, scope=launch.scope, policy_revision=launch.policy_revision,
            effects_dir=ownership.path.parent)
    finally:
        launch.control.close()


def close_protected_workspace() -> None:
    """Application shutdown. The mount is not reinstallable in this process."""
    if _MOUNT is not None:
        _MOUNT.poisoned = True
        _MOUNT.client.close()


def protected_workspace(workspace) -> ProtectedWorkspace | None:
    mount = _MOUNT
    if mount is None or not workspace:
        return None
    # A symlinked alias of the mounted workspace is the same workspace.
    try:
        candidate = os.path.realpath(str(workspace))
    except (OSError, ValueError):
        return mount
    return mount if candidate == mount.scope.app_path else None


def protected_mode() -> bool:
    return _MOUNT is not None


def _reset_for_tests() -> None:
    global _MOUNT, _LAUNCH
    _LAUNCH = None
    if _MOUNT is not None:
        try:
            _MOUNT.client.close()
        except Exception:
            pass
    _MOUNT = None


def _failure(message: str, *, kind: str, attempted: bool = False, uncertain: bool = False) -> dict:
    result = {"error": message, "exit_code": 1, "success": False, "failure_kind": kind}
    if uncertain:
        result.update(effect_uncertain=True, operation_settlement="unverified",
                      settlement_message="Patch effect is unknown until the broker status is recovered.")
    elif not attempted:
        result["operation_settlement"] = "refused_before_entry"
    return result


async def dispatch_protected_patch(mount: ProtectedWorkspace, *, operation, approval=None) -> dict:
    """Run one entered Gate08 patch dispatch through the broker.

    Called inside ``dispatched()`` with the request authority, action receipt,
    invocation and durable claim already bound by the dispatcher.
    """
    from src.agent_runtime.authority import active_request_authority
    from src.agent_runtime.invocation import current_invocation
    from src.agent_runtime.journal import current_action_receipt, record_legacy_patch_progress
    from .authority import record_broker_outcome
    from .producer import prepare_patch

    async with mount.lock:
        if not mount.available:
            return _failure("The protected workspace broker channel is unavailable until a supervised "
                            "restart recovers it.", kind="broker_unavailable")
        authority, action, invocation = active_request_authority(), current_action_receipt(), current_invocation()
        try:
            admission = await prepare_patch(
                mount.client, authority=authority, operation=operation, action=action,
                invocation=invocation, scope=mount.scope, policy_revision=mount.policy_revision,
                expires_at_ms=int(time.time() * 1000) + ADMISSION_LIFETIME_MS, approval=approval,
            )
        except (BrokerUnavailable, BrokerOutcomeUnknown):
            # Seal and read exchanges carry no mutation. The channel is closed.
            mount.poisoned = True
            return _failure("The protected workspace broker could not prepare the patch.",
                            kind="broker_unavailable")
        except ValueError as exc:
            # Includes refused seals, hunk mismatches and stale preimages.
            return _failure(f"apply_patch: {exc}", kind="patch_refused")
        try:
            settlement = await mount.client.submit_patch(admission)
        except BrokerUnavailable:
            # Nothing was sent. The durable reservation is resolved by status at
            # the next supervised startup (the broker reports refusal for it).
            mount.poisoned = True
            return _failure("The protected workspace broker refused the patch before sending.",
                            kind="broker_unavailable")
        except BrokerOutcomeUnknown:
            mount.poisoned = True
            record_legacy_patch_progress("mutation_attempted")
            record_legacy_patch_progress("uncertain")
            return _failure("The patch may have been applied; its outcome is recovered at the next "
                            "supervised restart.", kind="patch_recovery_unresolved", attempted=True,
                            uncertain=True)
        outcome = record_broker_outcome(admission=admission, settlement=settlement,
                                        authority=authority, operation=operation,
                                        action=action, invocation=invocation)
    paths = ", ".join(target.path for target in admission.targets)
    if outcome.kind == "verified_commit":
        return {"output": f"Patched {paths} through the protected workspace broker.", "exit_code": 0}
    message = {
        "verified_rollback": f"The broker rolled back the patch to {paths}; no change remains.",
        "refused_before_entry": "The broker refused the patch before any change.",
        "uncertain_partial": "The broker could not verify the patch outcome; the change may be partial.",
    }[outcome.kind]
    return {"error": message, "exit_code": 1, "success": False}
