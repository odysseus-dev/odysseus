"""Trusted launcher for hosts without namespaces, such as a Docker container.

    python -I landlock_launcher.py '<json boundary>' command [args...]

Two processes. The child restricts itself with Landlock (files), seccomp (the
ways around it) and no_new_privs, proves the restriction holds, reports ready,
and only then becomes the command. The parent stays outside as supervisor: it is
the subreaper, so a descendant that daemonizes is still its child, and it exits
only once the kernel confirms that no descendant is left.

Compared with bubblewrap: hidden files are refused instead of absent, the
workspace is not mounted at /workspace, names and permission bits outside the
workspace are visible (contents are not), and Unix sockets are refused because
Landlock cannot tell which ones belong to the workspace.
"""
import ctypes
import errno
import json
import os
import platform
import shutil
import signal
import socket
import struct
import sys
import tempfile

READ = 1 | 4 | 8  # execute, read file, read directory
FILE_RIGHTS = 1 | 2 | 4 | 1 << 14 | 1 << 15
MAKE_DEVICE = 1 << 6 | 1 << 11
SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc")
DEVICES = ("/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom")
FACTS = ("/proc/cpuinfo", "/proc/meminfo", "/proc/stat", "/proc/loadavg", "/proc/uptime", "/proc/version",
         "/proc/filesystems", "/sys/devices/system/cpu")

NEW_NAMESPACE = 0x7E020000
COMMON = {"io_uring_setup": 425, "io_uring_enter": 426, "io_uring_register": 427, "pidfd_open": 434,
          "clone3": 435, "pidfd_getfd": 438, "fchmodat2": 452}
ARCHES = {
    "x86_64": (0xC000003E, {**COMMON, "socket": 41, "clone": 56, "kill": 62, "truncate": 76, "chmod": 90,
                            "ptrace": 101, "rt_sigqueueinfo": 129, "tkill": 200, "tgkill": 234,
                            "fchmodat": 268, "unshare": 272, "rt_tgsigqueueinfo": 297, "prlimit64": 302,
                            "setns": 308, "process_vm_readv": 310, "process_vm_writev": 311}),
    "aarch64": (0xC00000B7, {**COMMON, "truncate": 45, "fchmodat": 53, "unshare": 97, "ptrace": 117,
                             "kill": 129, "tkill": 130, "tgkill": 131, "rt_sigqueueinfo": 138,
                             "socket": 198, "clone": 220, "rt_tgsigqueueinfo": 240, "prlimit64": 261,
                             "setns": 268, "process_vm_readv": 270, "process_vm_writev": 271}),
}

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long


def syscall(*args):
    values = [arg if isinstance(arg, (bytes, type(None), ctypes.Structure)) else ctypes.c_long(arg) for arg in args]
    result = libc.syscall(*values)
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def prctl(option, value):
    if libc.prctl(option, ctypes.c_ulong(value), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def landlock_abi():
    return syscall(444, None, 0, 1)


def restrict_files(abi, readable, writable):
    handled = (1 << 13) - 1
    for since, right in ((2, 1 << 13), (3, 1 << 14), (5, 1 << 15)):
        if abi >= since:
            handled |= right
    # From ABI 6 the kernel itself keeps signals and abstract sockets inside.
    rules = struct.pack("QQQ", handled, 0, 3) if abi >= 6 else struct.pack("Q", handled)
    ruleset = syscall(444, rules, len(rules), 0)

    def allow(path, rights):
        try:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except FileNotFoundError:
            return
        try:
            if not os.path.isdir(path):
                rights &= FILE_RIGHTS
            syscall(445, ruleset, 1, struct.pack("=Qi", rights & handled, fd), 0)
        finally:
            os.close(fd)

    for path in (*SYSTEM, *FACTS, *readable):
        allow(path, READ)
    for path in DEVICES:
        allow(path, 2 | 4)
    for path in writable:
        allow(path, handled & ~MAKE_DEVICE)
    syscall(446, ruleset, 0)
    os.close(ruleset)


def seccomp_filter(machine, abi, supervisor):
    """The calls Landlock does not cover. Everything else stays allowed."""
    arch, numbers = ARCHES[machine]
    load, equal, at_least, masked, give = 0x20, 0x15, 0x35, 0x54, 0x06
    allow, kill = 0x7FFF0000, 0x80000000
    code = [(load, 0, 0, 4), (equal, 1, 0, arch), (give, 0, 0, kill), (load, 0, 0, 0)]

    def refuse(error):
        return give, 0, 0, 0x00050000 | error

    def rule(name, argument, *body):
        """``body`` runs with the argument loaded; falling through allows the call."""
        if name not in numbers:
            return
        steps = ([(load, 0, 0, 16 + 8 * argument)] if argument is not None else []) + list(body)
        if steps[-1][0] != give:
            steps.append((give, 0, 0, allow))
        code.append((equal, 0, len(steps), numbers[name]))
        code.extend(steps)

    if machine == "x86_64":
        code += [(at_least, 0, 1, 0x40000000), refuse(errno.EPERM)]
    for name in ("io_uring_setup", "io_uring_enter", "io_uring_register", "clone3"):
        rule(name, None, refuse(errno.ENOSYS))  # callers fall back to the ordinary calls
    for name in ("unshare", "setns", "ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd") + (
        ("truncate",) if abi < 3 else ()
    ):
        rule(name, None, refuse(errno.EPERM))
    rule("socket", 0, (equal, 0, 1, socket.AF_UNIX), refuse(errno.EACCES))
    rule("clone", 0, (masked, 0, 0, NEW_NAMESPACE), (equal, 1, 0, 0), refuse(errno.EPERM))
    # Processes up to the supervisor existed before the command: the app, its helpers and PID 1. The upper range is
    # the same pids as negative numbers (process groups), and -1 (everyone).
    for name in ("kill", "tkill", "tgkill", "rt_sigqueueinfo", "rt_tgsigqueueinfo", "pidfd_open", "prlimit64"):
        rule(name, 0, (equal, 3, 0, 0), (at_least, 1, 0, 2 ** 32 - supervisor), (at_least, 1, 0, supervisor + 1),
             refuse(errno.EPERM))
    # Landlock leaves chmod alone. Never let it take the app's own access to a file away.
    # Ordinary modes such as 0644 and 0755 must work: pip, venv and shutil.copy set them.
    for name, argument in (("chmod", 1), ("fchmodat", 2), ("fchmodat2", 2)):
        rule(name, argument, (masked, 0, 0, 0o600), (equal, 1, 0, 0o600), refuse(errno.EPERM))
    code.append((give, 0, 0, allow))
    return b"".join(struct.pack("HBBI", *step) for step in code)


def restrict_calls(program):
    class Program(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ushort), ("code", ctypes.c_char_p)]

    prog = Program(len(program) // 8, program)
    if libc.prctl(22, ctypes.c_ulong(2), ctypes.byref(prog), ctypes.c_ulong(0), ctypes.c_ulong(0)):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def refused(attempt):
    try:
        attempt()
    except OSError as error:
        return error.errno in (errno.EACCES, errno.EPERM)
    return False


def become_command(boundary, command, scratch, supervisor):
    os.setsid()  # a command signalling its own group must not reach the supervisor
    for name in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(name, signal.SIG_DFL)
    os.closerange(3, 4096)
    abi = landlock_abi()
    workspace = boundary["workspace"]
    writable = [workspace, scratch, *boundary["writable"]]
    prctl(38, 1)  # no_new_privs
    libc.capset(struct.pack("Ii", 0x20080522, 0), bytes(24))
    restrict_files(abi, boundary["readable"], writable)
    restrict_calls(seccomp_filter(platform.machine(), abi, supervisor))
    if not (refused(lambda: os.listdir("/")) and refused(lambda: socket.socket(socket.AF_UNIX))
            and refused(lambda: os.kill(supervisor, 0))):
        raise RuntimeError("the restriction is not effective on this kernel")
    os.listdir(workspace)
    os.environ.update(TMPDIR=scratch, TMP=scratch, TEMP=scratch)
    home = os.path.realpath(os.environ.get("HOME") or "/")
    if not any(home == path or home.startswith(path + os.sep) for path in map(os.path.realpath, writable)):
        os.environ["HOME"] = scratch
    os.chdir(workspace)
    marker = boundary.get("marker")
    if marker:
        expected = marker.encode() + b"\n"
        os.write(1, expected)
        received = b""
        while len(received) < len(expected):
            byte = os.read(0, 1)
            if not byte:
                break
            received += byte
        if received != expected:
            os._exit(125)
    signal.pthread_sigmask(signal.SIG_SETMASK, ())
    try:
        os.execvp(command[0], command)
    except OSError as error:
        os.write(2, f"{command[0]}: {error.strerror}\n".encode())
        os._exit(127 if error.errno == errno.ENOENT else 126)


def descendants(root):
    children = {}
    if not os.path.isdir("/proc"):
        return []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/stat", "rb") as stat:
                    parent = int(stat.read().rpartition(b")")[2].split()[1])
            except (OSError, IndexError, ValueError):
                continue
            children.setdefault(parent, []).append(int(name))
    found, pending = [], [root]
    while pending:
        below = children.get(pending.pop(), ())
        found += below
        pending += below
    return found


def reap(statuses):
    """Collect finished children. False once the kernel reports there are none left."""
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return False
        if not pid:
            return True
        statuses[pid] = status


def main():
    boundary, command = json.loads(sys.argv[1]), sys.argv[2:]
    prctl(1, signal.SIGTERM)  # parent death
    if os.getppid() != boundary["parent"]:
        return 125
    prctl(36, 1)  # subreaper
    watched = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGCHLD}
    signal.pthread_sigmask(signal.SIG_BLOCK, watched)
    scratch = os.path.realpath(tempfile.mkdtemp(prefix="odysseus-run-"))
    supervisor = os.getpid()
    child = os.fork()
    if not child:
        try:
            become_command(boundary, command, scratch, supervisor)
        except BaseException as error:
            os.write(2, f"containment: {error}\n".encode())
        os._exit(125)
    statuses, stopped = {}, False
    while child not in statuses and not stopped:
        stopped = signal.sigwait(watched) != signal.SIGCHLD
        reap(statuses)
    while reap(statuses):
        for pid in descendants(supervisor):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        signal.sigtimedwait({signal.SIGCHLD}, 0.01)
    shutil.rmtree(scratch, ignore_errors=True)
    if stopped:
        return 128 + signal.SIGTERM
    code = os.waitstatus_to_exitcode(statuses[child])
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    os._exit(main())
