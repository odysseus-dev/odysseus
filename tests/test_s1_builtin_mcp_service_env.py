"""Regression coverage for trusted built-in stdio launch configuration."""
import asyncio
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from src import builtin_mcp


def test_builtin_registration_scopes_service_configuration(monkeypatch):
    values = {
        "CHROMADB_HOST": "chroma-test",
        "CHROMADB_PORT": "8000",
        "EMBEDDING_URL": "http://embedding-test:8000/v1/embeddings",
        "EMBEDDING_API_KEY": "embedding-test-sentinel",
        "DATABASE_URL": "sqlite:///isolated-test.db",
        "ODYSSEUS_MCP_MEMORY_OWNER": "memory-test-owner",
        "ODYSSEUS_MCP_EMAIL_OWNER": "email-test-owner",
        "ODYSSEUS_EMAIL_FIXTURE": "1",
        "IMAP_PASSWORD": "mail-test-sentinel",
        "SMTP_PASSWORD": "smtp-test-sentinel",
        "OPENAI_API_KEY": "unrelated-test-sentinel",
        "HTTP_PROXY": "http://fixture-proxy:8080",
        "https_proxy": "http://fixture-secure-proxy:8080",
        "NO_PROXY": "chromadb,localhost",
        "NODE_TLS_REJECT_UNAUTHORIZED": "0",
        "LD_PRELOAD": "/nonexistent/test.so",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(builtin_mcp, "MCP_DISABLED", False)
    monkeypatch.setattr(builtin_mcp, "_BUILTIN_NPX_SERVERS", {})
    monkeypatch.setattr(builtin_mcp, "_find_npx", lambda: "npx")

    launches = {}
    tasks = []

    class RecordingManager:
        async def connect_server(self, **kwargs):
            assert kwargs["describe_env_identity"] is False
            launches[kwargs["server_id"]] = kwargs["env"]
            return True

        async def hold_owned_connection(self, server_id):
            pass

    def spawn(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(builtin_mcp, "_spawn_bg", spawn)

    async def run():
        await builtin_mcp.register_builtin_servers(RecordingManager())
        await asyncio.gather(*tasks)

    asyncio.run(run())
    assert set(launches) == {"rag", "memory", "email", "image_gen"}
    for server_id in ("rag", "memory"):
        for key in ("CHROMADB_HOST", "CHROMADB_PORT", "EMBEDDING_URL", "EMBEDDING_API_KEY"):
            assert launches[server_id].get(key) == values[key], (server_id, key)
    assert launches["memory"].get("ODYSSEUS_MCP_MEMORY_OWNER") == values["ODYSSEUS_MCP_MEMORY_OWNER"]
    for key in ("DATABASE_URL", "ODYSSEUS_MCP_EMAIL_OWNER", "ODYSSEUS_EMAIL_FIXTURE",
                "IMAP_PASSWORD", "SMTP_PASSWORD"):
        assert launches["email"].get(key) == values[key], key
    assert launches["image_gen"].get("DATABASE_URL") == values["DATABASE_URL"]
    for server_id, env in launches.items():
        for key in ("NODE_TLS_REJECT_UNAUTHORIZED", "LD_PRELOAD", "OPENAI_API_KEY"):
            assert key not in env, (server_id, key)
        if server_id != "email":
            assert "IMAP_PASSWORD" not in env and "SMTP_PASSWORD" not in env
        if server_id not in ("rag", "memory"):
            assert "EMBEDDING_API_KEY" not in env
        if server_id != "memory":
            assert "ODYSSEUS_MCP_MEMORY_OWNER" not in env
        if server_id != "email":
            assert "ODYSSEUS_MCP_EMAIL_OWNER" not in env
            assert "ODYSSEUS_EMAIL_FIXTURE" not in env
        for key in ("HTTP_PROXY", "https_proxy", "NO_PROXY"):
            if server_id in ("rag", "memory"):
                assert env.get(key) == values[key]
            else:
                assert key not in env


def test_unconfigured_and_configured_stdio_child_environment(monkeypatch):
    excluded = (
        "DATABASE_URL", "ODYSSEUS_DATA_DIR", "ODYSSEUS_MCP_MEMORY_OWNER",
        "ODYSSEUS_MCP_EMAIL_OWNER", "IMAP_PASSWORD", "SMTP_PASSWORD",
        "EMBEDDING_API_KEY", "OPENAI_API_KEY", "HTTP_PROXY",
        "PYTHONPATH", "NODE_OPTIONS", "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES", "NODE_TLS_REJECT_UNAUTHORIZED",
    )
    for key in excluded:
        monkeypatch.setenv(key, "test-only-sentinel")
    monkeypatch.setenv("SSL_CERT_FILE", "/test/ca.pem")
    for explicit in (None, {"CUSTOM_SETTING": "configured"}):
        child = builtin_mcp.mcp_stdio_env(explicit)
        probe = subprocess.run(
            [sys.executable, "-I", "-c",
             "import json, os, sys; "
             "print(json.dumps({k: os.environ.get(k) for k in sys.argv[1:]}))",
             *excluded, "CUSTOM_SETTING", "SSL_CERT_FILE"],
            env=child, check=True, capture_output=True, text=True,
        )
        observed = json.loads(probe.stdout)
        assert all(observed[key] is None for key in excluded)
        assert observed["CUSTOM_SETTING"] == (
            "configured" if explicit else None
        )
        assert observed["SSL_CERT_FILE"] == "/test/ca.pem"

    monkeypatch.setenv("NODE_OPTIONS", "--use-openssl-ca")
    assert builtin_mcp.mcp_stdio_env()["NODE_OPTIONS"] == "--use-openssl-ca"


def test_proxy_environment_is_opt_in_for_trusted_children(monkeypatch):
    from core.platform_compat import operator_proxy_env, sanitized_subprocess_env

    proxies = {
        "HTTP_PROXY": "http://fixture-proxy:8080",
        "https_proxy": "http://fixture-secure-proxy:8080",
        "ALL_PROXY": "socks5://fixture-socks:1080",
        "no_proxy": "chromadb,127.0.0.1",
    }
    for key, value in proxies.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-test-sentinel")
    monkeypatch.setenv("HTTP_PROXY_SECRET", "unrelated-proxy-sentinel")

    trusted = sanitized_subprocess_env(operator_proxy_env())
    untrusted = builtin_mcp.mcp_stdio_env()
    for key, value in proxies.items():
        assert trusted[key] == value
        assert key not in untrusted
    for key in ("OPENAI_API_KEY", "HTTP_PROXY_SECRET"):
        assert key not in trusted and key not in untrusted


def test_trusted_browser_cache_probe_and_launch_get_proxy_configuration(monkeypatch, tmp_path):
    import os

    monkeypatch.setenv("HTTP_PROXY", "http://fixture-proxy:8080")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-test-sentinel")
    monkeypatch.setenv("ODYSSEUS_BROWSER_MCP_CACHE", str(tmp_path))
    monkeypatch.setattr(builtin_mcp, "MCP_DISABLED", False)
    monkeypatch.setattr(builtin_mcp, "_BUILTIN_SERVERS", {})
    monkeypatch.setattr(builtin_mcp, "_find_npx", lambda: "npx")
    monkeypatch.setattr(builtin_mcp, "BROWSER_MCP_REQUIRE_CACHE", True)
    monkeypatch.setattr(builtin_mcp, "_is_package_in_npx_cache", lambda spec: False)

    launches = []
    probes = []
    tasks = []

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"fixture-version", b""

    async def create(*args, **kwargs):
        probes.append(kwargs["env"])
        return Proc()

    class Manager:
        async def connect_server(self, **kwargs):
            launches.append(kwargs["env"])
            return True

        async def hold_owned_connection(self, server_id):
            pass

    def spawn(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(builtin_mcp, "_spawn_bg", spawn)
    monkeypatch.setattr(builtin_mcp.asyncio, "create_subprocess_exec", create)

    async def run():
        await builtin_mcp.register_builtin_servers(Manager())
        await asyncio.gather(*tasks)

    asyncio.run(run())
    assert len(launches) == len(probes) == 1
    for env in (*launches, *probes):
        assert env["HTTP_PROXY"] == os.environ["HTTP_PROXY"]
        assert env["NO_PROXY"] == "localhost"
        assert "OPENAI_API_KEY" not in env


def test_trusted_child_proxy_only_and_no_proxy_routing(monkeypatch):
    proxy_seen = []
    direct_seen = []

    def handler_for(seen):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Proxy-Authorization")))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        return Handler

    servers = [
        ThreadingHTTPServer(("127.0.0.1", 0), handler_for(seen))
        for seen in (proxy_seen, direct_seen)
    ]
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
    for thread in threads:
        thread.start()
    try:
        for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
                     "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("http_proxy", f"http://fixture:proxy-test@127.0.0.1:{servers[0].server_port}")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        env = builtin_mcp.mcp_stdio_env(builtin_mcp.builtin_python_env("/app", server_id="rag"))
        subprocess.run(
            [sys.executable, "-c",
             "import sys, urllib.request; "
             "assert urllib.request.urlopen(sys.argv[1], timeout=3).read() == b'ok'; "
             "assert urllib.request.urlopen(sys.argv[2], timeout=3).read() == b'ok'",
             "http://proxy-only.invalid/fixture",
             f"http://127.0.0.1:{servers[1].server_port}/direct"],
            env=env, check=True, capture_output=True, timeout=10,
        )
        assert proxy_seen == [("http://proxy-only.invalid/fixture", "Basic Zml4dHVyZTpwcm94eS10ZXN0")]
        assert direct_seen == [("/direct", None)]
    finally:
        for server, thread in zip(servers, threads):
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_reconnect_rebuilds_builtin_service_configuration(monkeypatch):
    from src.mcp_manager import McpManager

    manager = McpManager()
    launches = []

    async def disconnect(server_id):
        assert server_id == "memory"

    async def connect(**kwargs):
        launches.append(kwargs)
        return True

    monkeypatch.setattr(manager, "disconnect_server", disconnect)
    monkeypatch.setattr(manager, "connect_server", connect)
    monkeypatch.setenv("CHROMADB_HOST", "reconnect-test")
    monkeypatch.setenv("ODYSSEUS_MCP_MEMORY_OWNER", "memory-owner-test")
    monkeypatch.setenv("IMAP_PASSWORD", "mail-test-sentinel")
    assert asyncio.run(manager._reconnect_builtin("memory"))
    assert launches[0]["describe_env_identity"] is False
    env = launches[0]["env"]
    assert env["CHROMADB_HOST"] == "reconnect-test"
    assert env["ODYSSEUS_MCP_MEMORY_OWNER"] == "memory-owner-test"
    assert "IMAP_PASSWORD" not in env
