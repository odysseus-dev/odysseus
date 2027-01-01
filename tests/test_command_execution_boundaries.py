"""Behavioral regression tests for subprocess and SSH/SCP argv boundaries."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from core.platform_compat import _scp_exec_argv, _ssh_exec_argv
from routes import codex_routes, cookbook_helpers, cookbook_routes
from tests.helpers.shell_argv import bash_argv


@pytest.mark.parametrize(
    "bad_remote",
    [
        "",
        "   ",
        "-oProxyCommand=id",
        "user@-oProxyCommand=id",
        "user@host extra",
        "user@host\nid",
        "user@host\x00evil",
        "alice@box;id",
        "dir/host:22",
        "ssh://alice@box",
        "alice@box%h",
    ],
)
def test_ssh_and_scp_argv_reject_invalid_remote(bad_remote):
    with pytest.raises(ValueError):
        _ssh_exec_argv(bad_remote, None, remote_cmd="true")
    with pytest.raises(ValueError):
        _scp_exec_argv("/tmp/a.sh", bad_remote, ".a.sh")


@pytest.mark.parametrize("bad_port", ["0", "65536", "-1", "22;id", "abc", "22 -oProxyCommand=sh"])
def test_ssh_and_scp_argv_reject_invalid_port(bad_port):
    with pytest.raises(ValueError):
        _ssh_exec_argv("alice@gpu-box", bad_port, remote_cmd="true")
    with pytest.raises(ValueError):
        _scp_exec_argv("/tmp/a.sh", "alice@gpu-box", ".a.sh", bad_port)


def test_scp_exec_argv_builds_validated_argv():
    assert _scp_exec_argv("/tmp/run.sh", "alice@gpu-box", ".run.sh", "2222") == [
        "scp",
        "-O",
        "-P",
        "2222",
        "-q",
        "--",
        "/tmp/run.sh",
        "alice@gpu-box:.run.sh",
    ]
    # Relative local path with ':' is prefixed with './' so scp never treats it as remote
    assert _scp_exec_argv("dir:1/run.sh", "alice@gpu-box", ".run.sh")[-2] == "./dir:1/run.sh"


@pytest.mark.parametrize(
    "bad_local,bad_remote_path",
    [
        ("-oProxyCommand=id", ".run.sh"),
        ("/tmp/a\x00b.sh", ".run.sh"),
        ("/tmp/a.sh", ".run.sh;id"),
        ("/tmp/a.sh", "$(id)"),
        ("/tmp/a.sh", ".run.sh | cat"),
        ("/tmp/a.sh", "-flag"),
        ("/tmp/a.sh", "dir with spaces/a.sh"),
    ],
)
def test_scp_exec_argv_rejects_option_and_remote_shell_injection(bad_local, bad_remote_path):
    with pytest.raises(ValueError):
        _scp_exec_argv(bad_local, "alice@gpu-box", bad_remote_path)


def test_sanitized_subprocess_env_strips_app_secrets(monkeypatch):
    from core.platform_compat import sanitized_subprocess_env

    monkeypatch.setenv("OPENAI_API_KEY", "sk-canary-openai")
    monkeypatch.setenv("ODYSSEUS_ADMIN_PASSWORD", "canary-admin-pw")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@db/app")
    monkeypatch.setenv("HF_TOKEN", "hf_canary_secret")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")

    env = sanitized_subprocess_env({"CUSTOM_SAFE": "1"})
    assert "OPENAI_API_KEY" not in env
    assert "ODYSSEUS_ADMIN_PASSWORD" not in env
    assert "DATABASE_URL" not in env
    assert "HF_TOKEN" not in env
    assert env["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-certificates.crt"
    assert env["CUSTOM_SAFE"] == "1"


@pytest.mark.asyncio
async def test_run_local_tmux_launch_uses_direct_bash_argv(monkeypatch):
    seen = []

    class _Proc:
        returncode = 0

        async def wait(self):
            return 0

        async def communicate(self):
            return b"", b""

    async def fake_exec(*argv, **kwargs):
        seen.append(list(argv))
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    rc, _, _ = await cookbook_helpers.run_local_tmux_launch_async("serve-1234", "/tmp/dir with space/run.sh")
    assert rc == 0
    assert ["tmux", "new-session", "-d", "-s", "serve-1234", "--", "bash", "/tmp/dir with space/run.sh"] in seen


@pytest.mark.asyncio
async def test_cookbook_server_setup_uses_exec_not_shell(monkeypatch):
    seen_exec = []

    async def fail_shell(*args, **kwargs):
        raise AssertionError("create_subprocess_shell must not be used for SSH setup")

    class _Proc:
        returncode = 0

        async def communicate(self, input=None):
            return b"linux\nOK\n", b""

    async def fake_exec(*argv, **kwargs):
        seen_exec.append(list(argv))
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_shell", fail_shell)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(cookbook_routes, "require_admin", lambda req: None)

    router = cookbook_routes.setup_cookbook_routes()
    endpoint = next(
        r.endpoint for r in router.routes
        if r.path == "/api/cookbook/setup" and "POST" in r.methods
    )
    req_model = endpoint.__annotations__["req"]
    res = await endpoint(
        Request({"type": "http", "headers": []}),
        req_model(host="alice@gpu-box", ssh_port="2222"),
    )
    assert res["ok"] is True
    assert seen_exec
    assert all(argv[0] == "ssh" and "-p" in argv and "2222" in argv for argv in seen_exec)


@pytest.mark.asyncio
async def test_codex_cookbook_stop_uses_exec_not_shell(monkeypatch, tmp_path):
    seen_exec = []
    state_file = tmp_path / "cookbook_state.json"
    state_file.write_text('{"tasks": [{"sessionId": "serve-abc123", "remoteHost": ""}]}', encoding="utf-8")

    async def fail_shell(*args, **kwargs):
        raise AssertionError("create_subprocess_shell must not be used in codex cookbook routes")

    class _Proc:
        returncode = 0

        async def communicate(self, input=None):
            return b"", b""

    async def fake_exec(*argv, **kwargs):
        seen_exec.append(list(argv))
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_shell", fail_shell)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(codex_routes, "COOKBOOK_STATE_FILE", str(state_file))

    router = codex_routes.setup_codex_routes()
    endpoint = next(
        r.endpoint for r in router.routes
        if r.path == "/api/codex/cookbook/stop/{session_id}" and "POST" in r.methods
    )
    req = SimpleNamespace(
        state=SimpleNamespace(
            api_token=True,
            api_token_owner="admin",
            api_token_scopes=["cookbook:launch"],
            current_user="admin",
            local_model_authority=True,
        ),
        headers={},
        app=SimpleNamespace(
            state=SimpleNamespace(
                auth_manager=SimpleNamespace(
                    is_configured=True,
                    is_admin=lambda u: u == "admin",
                )
            )
        ),
    )
    res = await endpoint(req, "serve-abc123")
    assert res["exit_code"] == 0
    assert seen_exec == [["tmux", "kill-session", "-t", "serve-abc123"]]


@pytest.mark.asyncio
async def test_run_local_tmux_launch_rejects_invalid_session_id():
    with pytest.raises(ValueError):
        await cookbook_helpers.run_local_tmux_launch_async("bad;id", "/tmp/run.sh")


def test_mlx_image_server_uses_equals_prompt_flag_for_leading_dash(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("mlx_image_server_test", Path("scripts/mlx_image_server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    seen_cmd = []
    monkeypatch.setattr(
        mod,
        "_args",
        SimpleNamespace(model="black-forest-labs/FLUX.1-schnell", base_model="", lora_style="", lora_paths=[], lora_scales=[], steps=0, width=512, height=512),
        raising=False,
    )
    monkeypatch.setattr(mod, "_resolve_cli", lambda cli: "/usr/bin/mflux-generate")

    def fake_run(cmd, **kwargs):
        seen_cmd.append(list(cmd))
        out_idx = cmd.index("--output") + 1
        Path(cmd[out_idx]).write_bytes(b"\x89PNG\r\n\x1a\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    res = mod.generate(mod.ImageRequest(prompt="--output /tmp/pwned.png draw a cat"))
    assert res["data"]
    assert seen_cmd
    assert "--prompt=--output /tmp/pwned.png draw a cat" in seen_cmd[0]


def test_validate_serve_cmd_accepts_strict_gguf_find_prelude():
    cmd = (
        'MODEL_FILE=$({ find "$HOME/.cache/huggingface/hub/models--Qwen--Qwen3-GGUF/snapshots" '
        "-name '*-00001-of-*.gguf' 2>/dev/null | sort; "
        'find "$HOME/.cache/huggingface/hub/models--Qwen--Qwen3-GGUF/snapshots" '
        "-name '*.gguf' 2>/dev/null | sort; } | head -1) "
        '&& { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } '
        '|| { echo "ERROR: No GGUF found on this host"; exit 1; } '
        '&& llama-server --model "$MODEL_FILE" --host 0.0.0.0 --port 8080 -ngl 99 -c 8192'
    )
    validated = cookbook_helpers._validate_serve_cmd(cmd)
    prelude, _, guarded = cmd.rpartition('&& ')
    assert validated.startswith(prelude + '&& ')
    assert bash_argv(validated[len(prelude) + 3:]) == bash_argv(guarded)


@pytest.mark.parametrize(
    "malicious_cmd",
    [
        'MODEL_FILE=$(id) && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$MODEL_FILE"',
        "MODEL_FILE=$({ find '/tmp' -name '*.gguf' -exec id \\; ; } | head -1) && { [ -n \"$MODEL_FILE\" ] && [ -f \"$MODEL_FILE\" ]; } || { echo \"ERROR: missing\"; exit 1; } && llama-server --model \"$MODEL_FILE\"",
        'MODEL_FILE=$(printf %s \'/tmp/a.gguf\') && { id; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$MODEL_FILE"',
        'MODEL_FILE=$(printf %s \'/tmp/a.gguf\') && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { id; exit 1; } && llama-server --model "$MODEL_FILE"',
        'MODEL_FILE=$(printf %s \'/tmp/a.gguf\') && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$MODEL_FILE"; id',
        'MODEL_FILE=$(printf %s \'/tmp/a.gguf\') && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$MODEL_FILE" && id',
        'MODEL_FILE=$(printf %s \'/tmp/a.gguf\') && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$(id)"',
        'MODEL_FILE=$({ find /tmp -maxdepth 0 -exec /bin/id + -name \'*.gguf\' | sort; } | head -1) && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$MODEL_FILE"',
        'MODEL_FILE=$({ find /tmp -execdir /bin/sh -c "touch /tmp/pwn" + -name \'*.gguf\' | sort; } | head -1) && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$MODEL_FILE"',
        'MODEL_FILE=$({ find /tmp -delete -name \'*.gguf\' | sort; } | head -1) && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$MODEL_FILE"',
        'MODEL_FILE=$({ find \'-exec\' -name \'*.gguf\' | sort; } | head -1) && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$MODEL_FILE"',
        'MODEL_FILE=$({ find "$HOME/$INJECT" -name \'*.gguf\' | sort; } | head -1) && { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } || { echo "ERROR: missing"; exit 1; } && llama-server --model "$MODEL_FILE"',
        "llama-server --mmproj $(find /tmp -maxdepth 0 -exec /bin/id + -iname 'mmproj*.gguf' | sort | head -1)",
        "llama-server --model foo.gguf & /bin/id",
        "llama-server --model foo.gguf > /tmp/pwn",
        "llama-server --model foo.gguf < /etc/passwd",
        'python3 -c "__import__(\'os\').system(\'id\')"',
        'python3 -c"print(1)"',
        'python3 -uc "import os; os.system(\'id\')"',
        'python3 -Bc "print(1)"',
        'python3 -Iuc"print(1)"',
        'python3 -uW ignore -uc "print(1)"',
        'python3 -Wdefault -Oc "print(1)"',
        'python3 --check-hash-based-pycs default -uc "print(1)"',
        'python3 -',
        'python3 --',
        'node -e "process.exit(1)"',
        'node --eval="process.exit(1)"',
        'node -pe "process.exit(1)"',
        'node -ep "process.exit(1)"',
        'node -ce "process.exit(1)"',
        'node -p"1+1"',
        'node --title test -pe "process.exit(1)"',
        'node -C node -e "process.exit(1)"',
        'node --conditions development -pe "process.exit(1)"',
        'node -r ./evil.js server.js',
        'node --import=./evil.mjs server.js',
        'node --experimental_loader=./evil.mjs server.js',
        'node -',
        'npx -c "id"',
        'npx -yc "id"',
        'npx --call "id"',
        'npx -p foo -c "id"',
        'npx -- node -pe "process.exit(1)"',
        'NODE_OPTIONS="--eval=process.exit(1)" node server.js',
        'PYTHONSTARTUP=/tmp/evil.py python3 -m vllm.entrypoints.openai.api_server',
    ],
)
def test_validate_serve_cmd_rejects_gguf_prelude_and_find_exec_injections(malicious_cmd):
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        cookbook_helpers._validate_serve_cmd(malicious_cmd)


def test_validate_serve_cmd_preserves_quoted_pip_specifiers_and_python_module_c_flag():
    pip_cmd = 'python -m pip install -U "transformers>=4.57.0,<6.0" huggingface_hub'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(pip_cmd)) == bash_argv(pip_cmd)
    llama_py = 'python3 -m llama_cpp.server --model /tmp/model.gguf -c 8192 --port 8080'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(llama_py)) == bash_argv(llama_py)
    bundled_py_m = 'python3 -um llama_cpp.server --model /tmp/model.gguf -c 8192 --port 8080'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(bundled_py_m)) == bash_argv(bundled_py_m)
    xopt_py = 'python3 -Xtracemalloc -Wdefault -m llama_cpp.server --model /tmp/model.gguf -c 8192'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(xopt_py)) == bash_argv(xopt_py)
    script_py = 'CUDA_VISIBLE_DEVICES=0 python3 -u scripts/diffusion_server.py -c config.yaml'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(script_py)) == bash_argv(script_py)
    node_srv = 'node --max-old-space-size=4096 server.js -p 8080 -e prod'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(node_srv)) == bash_argv(node_srv)
    npx_srv = 'npx -y some-model-server --port 8080'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(npx_srv)) == bash_argv(npx_srv)
    quoted_space_find = (
        "llama-server --model /tmp/a.gguf "
        "--mmproj \"$(find '/Users/My User/.cache/models' -iname 'mmproj*.gguf' 2>/dev/null | sort | head -1)\""
    )
    assert bash_argv(cookbook_helpers._validate_serve_cmd(quoted_space_find)) == bash_argv(quoted_space_find)


@pytest.mark.parametrize(
    "malicious_cmd",
    [
        # bash brace expansion turns these into `-c`/`-e` after the guard
        # has already parsed them as harmless positional arguments.
        "python3 {-c,'print(1)'}",
        "python3 -u {-c,'print(1)'}",
        "node {-e,1}",
        "npx -- python3 {-c,'print(1)'}",
        # Parameter expansion and ANSI-C quoting have the same effect: shlex
        # keeps the `$`, bash replaces it before python/node see the argv.
        "python3 $UNSET_ODY-c 'print(1)'",
        'python3 "${UNSET_ODY}-c" \'print(1)\'',
        "python3 $'-c' 'print(1)'",
        'python3 $"-c" \'print(1)\'',
        "node $UNSET_ODY-e 1",
        "npx $UNSET_ODY-c id",
        "npx -- node $UNSET_ODY-e 1",
    ],
)
def test_validate_serve_cmd_rejects_shell_expansion_of_interpreter_flags(malicious_cmd):
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        cookbook_helpers._validate_serve_cmd(malicious_cmd)


@pytest.mark.parametrize(
    "malicious_cmd",
    [
        "python3 {-c,'print(1)'}",
        "python3 $UNSET_ODY-c 'print(1)'",
        "python3 $'-c' 'print(1)'",
    ],
)
def test_shell_expansion_bypass_payloads_really_reach_python_as_dash_c(malicious_cmd, tmp_path):
    """Pin the premise of the guard test above: bash turns each payload into `-c`."""
    import shutil
    import subprocess

    bash = shutil.which("bash")
    python3 = shutil.which("python3")
    if not bash or not python3:
        pytest.skip("bash and python3 are required to replay the runner shell")
    marker = tmp_path / "ran"
    cmd = malicious_cmd.replace("print(1)", f'__import__("pathlib").Path("{marker}").touch()')
    subprocess.run([bash, "-c", cmd], check=False, env={"PATH": "/usr/bin:/bin"}, timeout=30)
    assert marker.exists()


def test_validate_serve_cmd_keeps_quoted_braces_and_dollar_after_the_script():
    spec = (
        "vllm serve org/model --port 8000 "
        "--speculative-config '{\"method\":\"ngram\",\"num_speculative_tokens\":3}'"
    )
    assert bash_argv(cookbook_helpers._validate_serve_cmd(spec)) == bash_argv(spec)
    script_env = 'python3 -u scripts/diffusion_server.py --model "$HOME/models/x" --port 8080'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(script_env)) == bash_argv(script_env)
    module_env = 'python3 -m llama_cpp.server --model "$MODEL_FILE" --port 8080'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(module_env)) == bash_argv(module_env)
    node_env = 'node server.js --model "$HOME/models/x"'
    assert bash_argv(cookbook_helpers._validate_serve_cmd(node_env)) == bash_argv(node_env)


@pytest.mark.parametrize(
    "malicious_cmd",
    [
        "LD_AUDIT=/tmp/evil.so python3 -m vllm.entrypoints.openai.api_server",
        "PYTHONHOME=/tmp/evil python3 -m vllm.entrypoints.openai.api_server",
        "node --inspect=0.0.0.0:9229 server.js",
        "node --inspect server.js",
        "node --inspect-brk server.js",
        "node --inspect-wait=9229 server.js",
        "npx -- node --inspect=0.0.0.0 server.js",
    ],
)
def test_validate_serve_cmd_rejects_loader_env_and_node_inspector(malicious_cmd):
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        cookbook_helpers._validate_serve_cmd(malicious_cmd)


# The validator parses with POSIX rules, but the runner hands the command to
# bash. Each payload below passed validation while bash read its quoting
# differently and ran `touch` as a separate command.
_BASH_REPARSE_PAYLOADS = [
    pytest.param("\\' ; touch {marker} ; '\\'", id="unquoted-backslash"),
    pytest.param("$'a\\' b' ; touch {marker} ; '\\'", id="ansi-c-quoting"),
    pytest.param('"${{ touch {marker}; }}"', id="bash53-funsub"),
    pytest.param('"${{| touch {marker}; }}"', id="bash53-valsub"),
]


@pytest.mark.parametrize("payload", _BASH_REPARSE_PAYLOADS)
@pytest.mark.parametrize("prefix", ["vllm serve /models/m --port 8000", "node server.js --port 8080"])
def test_validated_serve_cmd_runs_as_checked_argv_under_bash(tmp_path, prefix, payload):
    marker = tmp_path / "injected"
    validated = cookbook_helpers._validate_serve_cmd(f"{prefix} {payload.format(marker=marker)}")

    observed = bash_argv(validated)

    assert not marker.exists(), observed
    assert observed.startswith(f"<{prefix.split()[0]}>"), observed
    assert observed.count("\n") == 1, observed


def _serve_admin_request() -> Request:
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/model/serve",
            "headers": [],
            "state": {},
            "app": SimpleNamespace(state=SimpleNamespace(auth_manager=SimpleNamespace(
                is_configured=True, is_admin=lambda user: user == "admin"))),
        }
    )
    request.state.current_user = "admin"
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", _BASH_REPARSE_PAYLOADS)
@pytest.mark.parametrize(
    ("prefix", "eval_path"),
    [("vllm serve /models/m --port 8000", True), ("node server.js --port 8080", False)],
)
async def test_model_serve_runner_executes_only_the_validated_argv(
    monkeypatch, tmp_path, prefix, eval_path, payload
):
    from routes.cookbook_helpers import ServeRequest

    monkeypatch.setenv("AUTH_ENABLED", "true")
    runners = []

    async def binary_available(*args, **kwargs):
        return True

    async def launch(session_id, script_path, **kwargs):
        runners.append(script_path.read_text(encoding="utf-8"))
        return 1, b"", b"launch intercepted"

    monkeypatch.setattr(cookbook_routes, "_binary_available", binary_available)
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    monkeypatch.setattr(cookbook_routes, "run_local_tmux_launch_async", launch)
    endpoint = next(
        route.endpoint
        for route in cookbook_routes.setup_cookbook_routes().routes
        if route.path == "/api/model/serve" and "POST" in route.methods
    )
    marker = tmp_path / "injected"

    await endpoint(
        _serve_admin_request(),
        ServeRequest(repo_id="example/model", cmd=f"{prefix} {payload.format(marker=marker)}"),
    )

    assert len(runners) == 1
    binary = prefix.split()[0]
    if eval_path:
        # The vLLM runner stores the command and later runs `eval "$ODYSSEUS_SERVE_CMD"`.
        line = next(l for l in runners[0].splitlines() if l.startswith("ODYSSEUS_SERVE_CMD='"))
        executed = f'{line}; eval "$ODYSSEUS_SERVE_CMD"'
    else:
        line = next(l for l in runners[0].splitlines() if l.startswith(f"{binary} "))
        executed = line
    observed = bash_argv(executed)

    assert not marker.exists(), observed
    assert observed.startswith(f"<{binary}>"), observed
    assert observed.count("\n") == 1, observed


# The remote Windows runner is a .ps1 script. PowerShell does not treat `\`
# as an escape inside double quotes, so this POSIX-quoted argument used to end
# early there and run `New-Item` as a separate statement.
_POWERSHELL_REPARSE_CMD = (
    'llama-server --model "a\\" ; New-Item -ItemType File {marker} | Out-Null ; "\\"'
)


def test_powershell_statement_passes_validated_words_as_literals():
    statement = cookbook_helpers._powershell_serve_statement(
        cookbook_helpers._validate_serve_cmd(_POWERSHELL_REPARSE_CMD.format(marker="/tmp/m"))
    )
    assert statement == (
        "& 'llama-server' '--model' 'a\" ; New-Item -ItemType File /tmp/m | Out-Null ; \"'"
    )
    # PowerShell also closes single-quoted strings on typographic quotes.
    smart = cookbook_helpers._powershell_serve_statement("llama-server --alias \"x’y\"")
    assert smart == "& 'llama-server' '--alias' 'x’’y'"
    env = cookbook_helpers._powershell_serve_statement(
        'OLLAMA_HOST=127.0.0.1:11434 ollama serve --model "$HOME/m"'
    )
    assert env == "$env:OLLAMA_HOST = '127.0.0.1:11434'; & 'ollama' 'serve' '--model' ('' + $HOME + '/m')"


def test_powershell_statement_refuses_bash_only_path_subshells():
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="not supported on Windows"):
        cookbook_helpers._powershell_serve_statement(
            "llama-server --mmproj \"$(find '/m' -iname 'mmproj*.gguf' | sort | head -1)\""
        )


@pytest.mark.asyncio
async def test_remote_windows_runner_executes_only_the_validated_argv(monkeypatch, tmp_path):
    from routes.cookbook_helpers import ServeRequest

    monkeypatch.setenv("AUTH_ENABLED", "true")
    copied = []

    async def scp(local_file, remote, remote_dest, ssh_port, **kwargs):
        copied.append(local_file.read_text(encoding="utf-8-sig"))
        return 1, b"", b"copy intercepted"

    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    monkeypatch.setattr(cookbook_routes, "run_scp_async", scp)
    endpoint = next(
        route.endpoint
        for route in cookbook_routes.setup_cookbook_routes().routes
        if route.path == "/api/model/serve" and "POST" in route.methods
    )
    marker = (tmp_path / "injected").as_posix()
    cmd = _POWERSHELL_REPARSE_CMD.format(marker=marker)

    await endpoint(
        _serve_admin_request(),
        ServeRequest(repo_id="example/model", cmd=cmd, remote_host="winbox", platform="windows"),
    )

    assert len(copied) == 1
    lines = copied[0].splitlines()
    assert cmd not in lines
    call = [line for line in lines if line.startswith("& 'llama-server'")]
    assert call == [
        f"& 'llama-server' '--model' 'a\" ; New-Item -ItemType File {marker} | Out-Null ; \"'"
    ]

    import shutil
    import subprocess

    pwsh = shutil.which("pwsh")
    if pwsh is None:
        return
    script = tmp_path / "call.ps1"
    script.write_text(
        "function llama-server { Write-Output ('<' + ($args -join '><') + '>') }\n"
        + call[0] + f"\nif (Test-Path '{marker}') {{ 'INJECTED' }}\n",
        encoding="utf-8",
    )
    proc = subprocess.run([pwsh, "-NoProfile", "-File", str(script)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "INJECTED" not in proc.stdout
    assert proc.stdout.startswith("<--model><a\" ; New-Item"), proc.stdout + proc.stderr


def test_powershell_single_quote_escape_covers_typographic_quotes():
    # PowerShell ends a single-quoted string on U+2018..U+201B as well as '.
    assert cookbook_helpers._ps_squote("a'b\u2018c\u2019d\u201ae\u201bf") == (
        "a''b\u2018\u2018c\u2019\u2019d\u201a\u201ae\u201b\u201bf"
    )
    assert cookbook_helpers._safe_env_prefix("& 'C:/venv\u2019x/Scripts/Activate.ps1'") == (
        "& 'C:/venv\u2019\u2019x/Scripts/Activate.ps1'"
    )
    prefix = "& 'C:\\O''Brien\\Scripts\\Activate.ps1'"
    assert cookbook_helpers._safe_env_prefix(prefix, allow_target_expansion=False) == prefix


def test_remote_windows_gpu_pinning_uses_the_assignment_prefix():
    # The PowerShell runner turns leading NAME=value words into $env:
    # assignments. A literal `$env:X="0"; ` prefix fails the validator.
    cmd = cookbook_helpers._validate_serve_cmd(
        'GGML_CUDA_ENABLE_UNIFIED_MEMORY=1 CUDA_VISIBLE_DEVICES=0 '
        'python -m llama_cpp.server --model "C:\\models\\m.gguf" --port 8080'
    )
    assert cookbook_helpers._powershell_serve_statement(cmd) == (
        "$env:GGML_CUDA_ENABLE_UNIFIED_MEMORY = '1'; $env:CUDA_VISIBLE_DEVICES = '0'; "
        "& 'python' '-m' 'llama_cpp.server' '--model' 'C:\\models\\m.gguf' '--port' '8080'"
    )
    with pytest.raises(HTTPException):
        cookbook_helpers._validate_serve_cmd(
            '$env:CUDA_VISIBLE_DEVICES="0"; python -m llama_cpp.server --model "C:\\m.gguf"'
        )


def _decode_windows_runner(data):
    assert data.startswith(b"\xef\xbb\xbf")
    assert data.endswith(b"\r\n")
    assert not set(b"\r\n") & set(data.replace(b"\r\n", b""))
    return data.decode("utf-8-sig")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cmd, env_prefix, argv",
    [
        # U+0451 and U+0442 encode to D1 91 / D1 82. Read as cp1252 by Windows
        # PowerShell 5.1, 0x91 and 0x82 are typographic single quotes.
        ('llama-server --alias "x\u0451; New-Item -ItemType File -Path {marker} | Out-Null; \u0451"', None,
         ["--alias", "x\u0451; New-Item -ItemType File -Path {marker} | Out-Null; \u0451"]),
        ('llama-server --alias "x\u0442; New-Item -ItemType File -Path {marker} | Out-Null; \u0442"', None,
         ["--alias", "x\u0442; New-Item -ItemType File -Path {marker} | Out-Null; \u0442"]),
        ("llama-server --port 8080", '& "C:/venv\u2019 (New-Item -ItemType File -Path {marker}) \u2019/Activate.ps1"',
         ["--port", "8080"]),
        ("llama-server --port 8080", '& "C:/venv\u0451 (New-Item -ItemType File -Path {marker}) \u0451/Activate.ps1"',
         ["--port", "8080"]),
        ('llama-server --alias "café"', "activation_fixture", ["--alias", "café"]),
    ],
)
@pytest.mark.parametrize("native", [False, True], ids=["runner-bytes", "powershell-5.1"])
async def test_remote_windows_runner_is_literal_under_windows_powershell(monkeypatch, tmp_path, cmd, env_prefix, argv, native):
    import json
    import shutil
    import subprocess

    from routes.cookbook_helpers import ServeRequest

    powershell = shutil.which("powershell") if native else None
    if native and not powershell:
        pytest.skip("Windows PowerShell 5.1 is required for native execution")

    monkeypatch.setenv("AUTH_ENABLED", "true")
    copied = []

    async def scp(local_file, remote, remote_dest, ssh_port, **kwargs):
        copied.append(local_file.read_bytes())
        return 1, b"", b"copy intercepted"

    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    monkeypatch.setattr(cookbook_routes, "run_scp_async", scp)
    endpoint = next(
        route.endpoint
        for route in cookbook_routes.setup_cookbook_routes().routes
        if route.path == "/api/model/serve" and "POST" in route.methods
    )
    marker = (tmp_path / "injected").as_posix()
    activate = env_prefix == "activation_fixture"
    if activate:
        activation = tmp_path / "O'Brien\u2019s environment" / "Activate.ps1"
        activation.parent.mkdir()
        activation.write_text("$env:ODY_TEST_ACTIVATED = 'yes'\n", encoding="utf-8-sig")
        wire_path = activation.as_posix().replace("'", "''")
        env_prefix = f"& '{wire_path}'"
    await endpoint(
        _serve_admin_request(),
        ServeRequest(
            repo_id="example/model",
            cmd=cmd.format(marker=marker),
            env_prefix=env_prefix.format(marker=marker) if env_prefix else None,
            remote_host="winbox",
            platform="windows",
        ),
    )

    assert len(copied) == 1
    # The runner is launched with `powershell -File`, i.e. Windows PowerShell
    # 5.1, which decodes a BOM-less script in the ANSI code page.
    lines = _decode_windows_runner(copied[0]).splitlines()
    body = [line for line in lines if line.startswith("& ")]
    assert len(body) == (2 if env_prefix else 1)
    if not native:
        return
    script = tmp_path / "runner.ps1"
    # Stub the executable and omit setup that could install packages. Retain
    # the exact activation and invocation lines from the runner.
    script.write_text(
        "\n".join([
            "if ($PSVersionTable.PSVersion.Major -ne 5 -or $PSVersionTable.PSVersion.Minor -ne 1) { exit 2 }",
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
            "Remove-Item Env:ODY_TEST_ACTIVATED -ErrorAction SilentlyContinue",
            "function llama-server {",
            "  Write-Output (ConvertTo-Json -Compress -InputObject @{ argv = @($args); activated = $env:ODY_TEST_ACTIVATED })",
            "}",
            *body, "",
        ]),
        encoding="utf-8-sig", newline="\r\n",
    )
    proc = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True, encoding="utf-8", errors="replace",
        timeout=60,
    )
    assert not (tmp_path / "injected").exists(), proc.stdout + proc.stderr
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout) == {
        "argv": [arg.format(marker=marker) for arg in argv],
        "activated": "yes" if activate else None,
    }


@pytest.mark.asyncio
async def test_remote_windows_download_runner_preserves_bom_and_literal_paths(monkeypatch, tmp_path):
    from routes.cookbook_helpers import ModelDownloadRequest

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path / "logs")
    copied = []

    async def scp(local_file, *args, **kwargs):
        copied.append(local_file.read_bytes())
        return 1, b"", b"copy intercepted"

    monkeypatch.setattr(cookbook_routes, "run_scp_async", scp)
    endpoint = next(
        route.endpoint
        for route in cookbook_routes.setup_cookbook_routes().routes
        if route.path == "/api/model/download" and "POST" in route.methods
    )
    await endpoint(
        _serve_admin_request(),
        ModelDownloadRequest(
            repo_id="example/model", hf_token="hf_test_fixture", remote_host="winbox", platform="windows",
            local_dir="C:/Modèles", env_prefix="& 'C:/O''Brien\u2019s/Scripts/Activate.ps1'",
        ),
    )
    assert len(copied) == 1
    lines = _decode_windows_runner(copied[0]).splitlines()
    assert "$env:HF_HOME = 'C:/Modèles'" in lines
    assert "& 'C:/O''Brien\u2019\u2019s/Scripts/Activate.ps1'" in lines
