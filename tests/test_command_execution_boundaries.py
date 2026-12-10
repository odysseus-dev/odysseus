"""Behavioral regression tests for subprocess and SSH/SCP argv boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from core.platform_compat import _scp_exec_argv, _ssh_exec_argv
from routes import codex_routes, cookbook_helpers, cookbook_routes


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
    assert cookbook_helpers._validate_serve_cmd(cmd) == cmd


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
    assert cookbook_helpers._validate_serve_cmd(pip_cmd) == pip_cmd
    llama_py = 'python3 -m llama_cpp.server --model /tmp/model.gguf -c 8192 --port 8080'
    assert cookbook_helpers._validate_serve_cmd(llama_py) == llama_py
    bundled_py_m = 'python3 -um llama_cpp.server --model /tmp/model.gguf -c 8192 --port 8080'
    assert cookbook_helpers._validate_serve_cmd(bundled_py_m) == bundled_py_m
    xopt_py = 'python3 -Xtracemalloc -Wdefault -m llama_cpp.server --model /tmp/model.gguf -c 8192'
    assert cookbook_helpers._validate_serve_cmd(xopt_py) == xopt_py
    script_py = 'CUDA_VISIBLE_DEVICES=0 python3 -u scripts/diffusion_server.py -c config.yaml'
    assert cookbook_helpers._validate_serve_cmd(script_py) == script_py
    node_srv = 'node --max-old-space-size=4096 server.js -p 8080 -e prod'
    assert cookbook_helpers._validate_serve_cmd(node_srv) == node_srv
    npx_srv = 'npx -y some-model-server --port 8080'
    assert cookbook_helpers._validate_serve_cmd(npx_srv) == npx_srv
    quoted_space_find = (
        "llama-server --model /tmp/a.gguf "
        "--mmproj \"$(find '/Users/My User/.cache/models' -iname 'mmproj*.gguf' 2>/dev/null | sort | head -1)\""
    )
    assert cookbook_helpers._validate_serve_cmd(quoted_space_find) == quoted_space_find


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
    assert cookbook_helpers._validate_serve_cmd(spec) == spec
    script_env = 'python3 -u scripts/diffusion_server.py --model "$HOME/models/x" --port 8080'
    assert cookbook_helpers._validate_serve_cmd(script_env) == script_env
    module_env = 'python3 -m llama_cpp.server --model "$MODEL_FILE" --port 8080'
    assert cookbook_helpers._validate_serve_cmd(module_env) == module_env
    node_env = 'node server.js --model "$HOME/models/x"'
    assert cookbook_helpers._validate_serve_cmd(node_env) == node_env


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
