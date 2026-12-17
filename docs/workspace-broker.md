# Protected workspace broker bootstrap

The protected workspace profile is experimental and requires a trusted Linux launcher.
A trusted supervisor must first establish the process inspection boundary,
then deliver a private connected anonymous Unix packet socket. The service
takes ownership of the supplied endpoint without duplicating it. The API
requires an already non-dumpable process, sets close on exec, and closes the
socket in a Python fork child. Raw native forks, inherited aliases, and
general-purpose shell file descriptor passing are outside this bootstrap
contract.

Adoption establishes no peer role or protected-workspace readiness. In
particular, connection-time peer credentials for a supervisor-created
socket pair can identify the creator. Before protected startup, the real
protocol must verify endpoint roles after credential changes, backing
storage isolation, policy revision synchronization, and completed recovery.
Only the broker can retain authoritative workspace descriptors. A transport
or readiness failure in protected mode must refuse protected access.

Existing installation modes continue using their existing configuration and
are unaffected unless a trusted launcher configures a protected workspace.

## Application integration

A protected workspace is configured only by the trusted launcher, inside the
sealed application process and before the ASGI application starts:
`src.workspace_broker.runtime.configure_protected_workspace(ProtectedLaunch(...))`
with the supervisor control channel, the expected application and broker
UIDs, the supervisor principal, the workspace scope and the policy revision.
No request, session, project setting, environment variable or model output
can configure, select or widen it, and the configuration is one shot.

The application lifespan then, before any request, scheduler or background
owner can start a run:

1. requires the startup-owned Harness V2 persistence domain
   (`ODYSSEUS_HV2_ACTIVATE`); its lock is the exclusion status recovery needs;
2. authenticates the supervisor delivery and the broker peer
   (`delivery.receive_channel`);
3. reconciles every pending patch reservation in the owned effect store by
   broker status (`recovery.reconcile_store`); nothing is resubmitted;
4. installs the mount.

Any failure refuses startup. While mounted:

* `apply_patch` for the mounted workspace runs inside the Gate08 dispatch
  (request authority, external-context gate, action journal), is sealed and
  read through the broker, durably reserved before it is sent and settled from
  the broker's verified disposition;
* `read_file`, `ls`, `glob`, `grep` and `get_workspace` use bounded broker queries
  and require a current root covering the full workspace;
* `bash` and `python` run in a disposable copy using mandatory filesystem and
  process containment. The result states that the command wrote no persistent
  workspace changes. A bounded text diff carries the original SHA-256 of every
  updated or deleted file. A subsequent `apply_patch` must pass normal admission
  and stale-preimage checks before the broker commits it;
* background jobs and unmediated workspace tools are withheld and refused;
* a lost or ambiguous exchange poisons the channel; further patches fail
  closed until a supervised restart recovers the outcome by status.

An exact approval for a protected patch binds its text and the observed file
preimages. Approval refuses if an existing target changes before admission.
Shell changes to Git metadata, sensitive paths, links, directories, file modes,
binary files and CRLF files are reported as unpersisted when the comparison detects
them. The broker supports bounded UTF-8/LF text patches. Protected snapshots,
reads and patch review require a full-workspace root. External editing and
held-native HTTP patch dispatch are outside this experimental profile.

Qualification: `tests/test_sec01_protected_patch_dispatch.py` (real broker
server and canonical turns) and `scripts/qualification/sec01/run-guest ISO REV
VENV`, which boots a disposable guest twice under separate UIDs, drives
authenticated HTTP patch turns, crashes the application after a broker commit
and proves recovery by status on restart.
