#!/usr/bin/env python3
"""Start the mlx-vlm server for tool-using agents such as Ajax. Takes the same options as `python -m mlx_vlm.server`.

Four defaults of mlx-vlm do not suit an agent:
- a request without a seed gets seed 0, so the model makes the same "random" choices at every step. Here each
  request gets a new seed; a seed sent by the client is still respected.
- the prompt cache is off, so every step reads the whole conversation again. Here it is on. Only the start every chat shares is also
  kept on disk, so the next launch does not read it again; chats stay in memory.
- a request naming another model replaces the running one, which later comes back without its adapter. Here the
  server keeps the model and adapter it was started with, and lists only that model.
- a tool argument of the wrong type, such as a plain date where an object belongs, ends the whole reply with an
  error. Here the argument is passed on as text, so the client can tell the model what to correct.

When this Python has no mlx-vlm, the first run installs it into its own folder and starts from there; the Python that
was used stays as it is.
"""
import importlib
import importlib.util
import os
import secrets
import shutil
import subprocess
import sys
import threading
from pathlib import Path

MLX_VLM = "mlx-vlm==0.8.6"
TESTED_WITH = ("mlx==0.33.0", "transformers==5.27.1")
PRIVATE_ENV = Path("~/.local/share/odysseus/ajax-mlx").expanduser()

os.environ.setdefault("APC_ENABLED", "1")
os.environ.setdefault("APC_DISK_PATH", str(PRIVATE_ENV / "chat-start"))
os.environ.setdefault("APC_DISK_MAX_GB", "4")
os.environ.setdefault("APC_CHECKPOINT_ENTRIES", "200")
# Reuse is only possible up to the last checkpoint, so a wide spacing rereads more of a changed prompt.
os.environ.setdefault("APC_CHECKPOINT_INTERVAL_TOKENS", "512")
# An eighth of the memory, at most 12 GB, so that a 16 GB Mac still has room for the model.
_memory_gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30 if hasattr(os, "sysconf") else 16
os.environ.setdefault("APC_MEMORY_MAX_GB", str(max(1, min(12, int(_memory_gb // 8)))))


def random_seed_per_request(build):
    """Wrap mlx-vlm's request parser so a request without its own seed gets a random one."""
    def wrapped(request, *args, **kwargs):
        built = build(request, *args, **kwargs)
        if "seed" not in getattr(request, "model_fields_set", ()):
            built.seed = secrets.randbits(31)
        return built
    return wrapped


class ChatStart:
    """Lets mlx-vlm's disk cache keep the start every chat shares, and nothing a user wrote.

    Odysseus has a fresh model read that start with a request for one token. mlx-vlm hands over a growing copy every
    few hundred tokens; the last two are enough to continue from, so only those are written once reading ends.
    """
    SHORT = 4000  # characters; no saved copy can come from a shorter request

    def __init__(self, wait=3):
        self.wait, self.chatting, self.latest, self.timer, self.lock = wait, False, [], None, threading.Lock()

    def watch(self, build):
        def wrapped(request, *args, **kwargs):
            built = build(request, *args, **kwargs)
            if built.max_tokens != 1 and len(str(request)) > self.SHORT:
                self.chatting = True
            return built
        return wrapped

    def keep_last(self, save):
        def wrapped(store, key, tokens, *args, synchronous=False, **kwargs):
            if self.chatting or synchronous or len(tokens) < self.SHORT:
                return False
            with self.lock:
                self.latest = [*self.latest[-1:], lambda: save(store, key, tokens, *args, **kwargs)]
                if self.timer:
                    self.timer.cancel()
                self.timer = threading.Timer(self.wait, self.write)
                self.timer.daemon = True
                self.timer.start()
            return True
        return wrapped

    def write(self):
        with self.lock:
            latest, self.latest = self.latest, []
        for save in latest:
            save()


def keep_unreadable_arguments(convert):
    """Wrap mlx-vlm's tool argument reader so a value it cannot convert stays text."""
    def wrapped(value, *args, **kwargs):
        try:
            return convert(value, *args, **kwargs)
        except (ValueError, SyntaxError, TypeError):
            return value
    return wrapped


def option(argv, name):
    """The value given for a command-line option, as `--name value` or `--name=value`."""
    for at, arg in enumerate(argv):
        if arg == name and at + 1 < len(argv):
            return argv[at + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


def keep_started_model(load, model, adapter):
    """Wrap mlx-vlm's model loader so every text request uses the model and adapter the server was started with."""
    def wrapped(model_path, *args, model_kind="auto", **kwargs):
        if model_kind in ("auto", "text_generation"):
            model_path, args = model, (adapter,)
            kwargs.pop("adapter_path", None)
        return load(model_path, *args, model_kind=model_kind, **kwargs)
    return wrapped


def drop_mtp_without_weights(argv):
    """Leave MTP out when the model folder has no MTP weights (older downloads); mlx-vlm would fail to load."""
    if "--draft-model" not in argv:
        return argv
    at = argv.index("--draft-model")
    folder = Path(argv[at + 1]).expanduser()
    if not folder.is_dir():
        from huggingface_hub import snapshot_download
        folder = Path(snapshot_download(argv[at + 1]))
    if (folder / "mtp.safetensors").is_file():
        return argv
    print("No MTP weights in this download; starting without MTP. Download the model again to get them.", flush=True)
    kept, skip = [], False
    for arg in argv:
        if skip or arg in ("--draft-model", "--draft-kind", "--draft-block-size"):
            skip = not skip
            continue
        kept.append(arg)
    return kept


def private_python(home=PRIVATE_ENV):
    """A Python with mlx-vlm in a folder of its own, installed when it is missing or was cut off."""
    def run(*cmd):
        print("+", " ".join(map(str, cmd)), flush=True)
        if subprocess.run([str(c) for c in cmd]).returncode:
            sys.exit(f"ERROR: {Path(cmd[0]).name} failed, see the lines above.")

    env = home / MLX_VLM.replace("==", "-")
    python, done = env / "bin" / "python", env / ".installed"
    if done.is_file() and python.exists():
        return python
    print(f"First launch: installing {MLX_VLM} into {env}. This takes a few minutes.", flush=True)
    uv = shutil.which("uv")
    if not uv:
        uv = home / "tools" / "bin" / "uv"
        if not uv.is_file():
            run(sys.executable, "-m", "venv", home / "tools")
            run(home / "tools" / "bin" / "python", "-m", "pip", "install", "--quiet", "uv")
    shutil.rmtree(env, ignore_errors=True)
    run(uv, "venv", "--quiet", "--python", "3.13", env)
    run(uv, "pip", "install", "--python", python, MLX_VLM, *TESTED_WITH)
    done.touch()
    return python


if __name__ == "__main__":
    if importlib.util.find_spec("mlx_vlm") is None:
        python = str(private_python())
        if Path(sys.prefix).resolve() == Path(python).parent.parent.resolve():
            sys.exit("ERROR: mlx-vlm did not install correctly. Delete " + str(PRIVATE_ENV) + " and launch again.")
        os.execv(python, [python, *sys.argv])
    import mlx_vlm.server as server
    from mlx_vlm.server import request_normalization as requests

    from mlx_vlm import apc

    start = ChatStart()
    apc.DiskBlockStore.save_exact_cache = start.keep_last(apc.DiskBlockStore.save_exact_cache)
    apc.DiskBlockStore.save_layer_major_blocks = lambda *args, **kwargs: None
    requests._build_gen_args = start.watch(random_seed_per_request(requests._build_gen_args))
    parser = importlib.import_module("mlx_vlm.tools.parsers.qwen3_coder")
    parser._convert_param_value = keep_unreadable_arguments(parser._convert_param_value)
    sys.argv = drop_mtp_without_weights(sys.argv)
    if model := option(sys.argv, "--model"):
        app = importlib.import_module("mlx_vlm.server.app")  # the package name `app` is the web app itself
        app._get_cached_model = keep_started_model(app._get_cached_model, model, option(sys.argv, "--adapter-path"))
        app.discover_models = lambda *args, **kwargs: []
    server.main()
