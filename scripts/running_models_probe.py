"""List the model servers running on this machine as JSON.

Cookbook runs this file on every configured machine (`python3 -` over SSH), so
it uses only the standard library. Command lines can hold API keys and are
never part of the output.
"""

import concurrent.futures
import json
import os
import re
import socket
import subprocess
import urllib.error
import urllib.request

ENGINES = (
    ("llama.cpp", r"llama[-_]server|llama_cpp"),
    ("SGLang", r"\bsglang\b"),
    ("vLLM", r"\bvllm\b"),
    ("MLX", r"\bmlx_(?:vlm|lm)|\bmlx-(?:vlm|lm)"),
    ("Ollama", r"\bollama\b.*\b(?:serve|runner)\b"),
    ("LMDeploy", r"\blmdeploy\b"),
    ("KoboldCpp", r"\bkoboldcpp"),
    ("LM Studio", r"\blm[ -]?studio\b"),
    ("Strata", r"\bserve[./\\]server\b.*--engine[= ]strata\b"),
)
WRAPPERS = {"sh", "bash", "zsh", "dash", "fish", "ssh", "autossh", "tmux", "screen", "grep", "sudo", "systemd-run", "docker", "cmd", "powershell", "pwsh"}
# Tried when the listening process belongs to another user or a container.
COMMON_PORTS = {1234, 5001, 8000, 8001, 8002, 8080, 11434, 23333, 30000}
PATH = os.pathsep.join([os.environ.get("PATH", ""), "/usr/local/bin", "/opt/homebrew/bin", "/usr/sbin", "/sbin", "/usr/bin", "/bin"])

WINDOWS_PROCESSES = ("powershell", "-NoProfile", "-Command",
                     'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.CommandLine)" }')


def run(*argv):
    try:
        done = subprocess.run(argv, capture_output=True, timeout=5, env={**os.environ, "PATH": PATH, "LC_ALL": "C"})
        return done.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def engine_of(args):
    program = re.match(r'\s*(?:"([^"]+)"|(\S+))', args)
    if not program or re.split(r"[/\\]", program[1] or program[2])[-1].lstrip("-").rstrip(":").removesuffix(".exe") in WRAPPERS:
        return ""
    if re.match(r"\S*::(?:Engine|Worker)", args) or "multiprocessing." in args:
        return ""  # a server's helper process
    return next((name for name, pattern in ENGINES if re.search(pattern, args, re.I)), "")


def started_as(args):
    """The model name a command line gives, for servers that do not tell it without a key."""
    args = re.sub(r"""(python[\d.]*(?:\.exe)?"?)\s+-m\s+\S+""", r"\1", args, count=1)  # "-m" names a module here
    match = re.search(r"--(?:alias|served-model-name)[= ]+([^\s,-][^\s,]*)", args) \
        or re.search(r"(?:\s-m|--model|--model-path|\bvllm serve)[= ]+([^\s-]\S*)", args)
    return re.split(r"[/\\]", match.group(1).strip("\"'").rstrip("/"))[-1] if match else ""


def processes():
    """{pid: (engine, port in its command or 0, name)} for processes that look like model servers."""
    found = {}
    listing = run(*(WINDOWS_PROCESSES if os.name == "nt" else ("ps", "-axww", "-o", "pid=,args=")))
    for line in listing.splitlines():
        pid, _, args = line.strip().partition(" ")
        engine = engine_of(args) if pid.isdigit() else ""
        if engine:
            port = re.search(r"--port[= ]+(\d+)", args)
            found[int(pid)] = (engine, int(port.group(1)) if port else 0, started_as(args))
    return found


def parse_ss(text):
    for line in text.splitlines():
        cells = line.split()
        if len(cells) < 4 or ":" not in cells[3]:
            continue
        address, _, port = cells[3].rpartition(":")
        pid = re.search(r"pid=(\d+)", line)
        if port.isdigit():
            yield address.split("%")[0].strip("[]"), int(port), int(pid.group(1)) if pid else 0


def parse_lsof(text):
    pid = 0
    for line in text.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n"):
            address, _, port = line[1:].rpartition(":")
            if port.isdigit():
                yield address.strip("[]"), int(port), pid


def parse_netstat(text):
    for line in text.splitlines():
        cells = line.split()
        # The state column is translated on some systems; a listener has no remote port.
        if len(cells) == 5 and cells[0] == "TCP" and cells[2] in ("0.0.0.0:0", "[::]:0"):
            address, _, port = cells[1].rpartition(":")
            yield address.strip("[]").split("%")[0], int(port), int(cells[4])


def listeners():
    if os.name == "nt":
        return list(parse_netstat(run("netstat", "-ano")))
    return list(parse_ss(run("ss", "-ltnp"))) or list(parse_lsof(run("lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn")))


def model_names(payload):
    rows = [row for row in payload.get("data") or [] if isinstance(row, dict) and row.get("id")]
    # vLLM lists an adapter next to the base model it runs on; the adapter is the one to chat with.
    rows = [row for row in rows if row.get("parent")] or rows
    return [str(row["id"]) for row in rows]


def ask(address, port, engine):
    """(state, model names) of the server on this port."""
    host = {"0.0.0.0": "127.0.0.1", "*": "127.0.0.1", "": "127.0.0.1", "::": "127.0.0.1"}.get(address, address)
    if ":" in host:
        host = f"[{host}]"
    # Ollama lists every download under /v1/models; only loaded ones are running.
    path = "/api/ps" if engine == "Ollama" or (not engine and port == 11434) else "/v1/models"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}{path}", timeout=3) as reply:
            payload = json.loads(reply.read(2_000_000))
        if not isinstance(payload, dict):
            return "", []
        if path == "/api/ps":
            names = [str(row["name"]) for row in payload.get("models") or [] if row.get("name")]
        else:
            names = model_names(payload)
        return ("ready", names) if names else ("", [])
    except urllib.error.HTTPError as error:
        if not engine:
            return "", []
        return {401: "locked", 403: "locked", 503: "loading"}.get(error.code, ""), []
    except (OSError, ValueError):
        return ("silent" if engine else ""), []


def addresses():
    if os.name == "nt":
        return sorted(set(socket.gethostbyname_ex(socket.gethostname())[2]) - {"127.0.0.1"})
    text = run("ip", "-o", "addr") or run("ifconfig")
    return sorted(set(re.findall(r"\binet (?:addr:)?(\d+\.\d+\.\d+\.\d+)", text)) - {"127.0.0.1"})


def scan():
    known = processes()
    open_ports = listeners()
    ports = {}
    for address, port, pid in open_ports:
        engine, own_port, name = known.get(pid, ("", 0, ""))
        # Servers also open helper ports; the one in the command is the API.
        wanted = (not own_port or own_port == port) if engine else (not pid and port in COMMON_PORTS)
        # A server can listen on IPv6 and IPv4; the open address says who can reach it.
        if wanted and (port not in ports or address in ("0.0.0.0", "*")):
            ports[port] = (address, engine, name, bool(own_port))
    models = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        answers = pool.map(lambda item: ask(item[1][0], item[0], item[1][1]), ports.items())
        for (port, (address, engine, name, declared)), (state, names) in zip(ports.items(), answers):
            if state and (state != "silent" or declared):
                models.append({"port": port, "address": address, "engine": engine or ("Ollama" if port == 11434 else ""),
                               "state": state, "models": names or [name] * bool(name)})
    listening = {port for _, port, _ in open_ports}
    for engine, port, name in sorted(set(known.values())):
        if port and port not in listening and port not in {m["port"] for m in models}:
            models.append({"port": port, "address": "", "engine": engine, "state": "loading", "models": [name] * bool(name)})
    return {"host": socket.gethostname(), "addresses": addresses(), "models": sorted(models, key=lambda m: m["port"])}


if __name__ == "__main__":
    print(json.dumps(scan()))
