#!/usr/bin/env python3
"""Start the optional Agent Workers overlay without changing the checkout or .env."""
import argparse
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MANAGER = "docker-compose.workers.yml"


def invoke(args, *, capture=False, env=None):
    result = subprocess.run(["docker", "compose", *args], cwd=ROOT, text=True,
                            stdout=subprocess.PIPE if capture else None, env=env, check=True)
    return result.stdout


def base_files():
    # Ask Compose to resolve COMPOSE_FILE, including local .env and GPU setup.
    # Never echo the interpolation environment: it can contain credentials.
    values = {}
    for line in invoke(["config", "--environment"], capture=True).splitlines():
        key, _, value = line.partition("=")
        if key in ("COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR"):
            values[key] = value
    if values.get("COMPOSE_FILE"):
        return values["COMPOSE_FILE"].split(values.get("COMPOSE_PATH_SEPARATOR") or os.pathsep)
    return ["docker-compose.yml", *[name for name in ("docker-compose.override.yml", "docker-compose.override.yaml")
                                  if (ROOT / name).is_file()][:1]]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--native", action="store_true", help="Use a native Odysseus already running on this machine")
    mode.add_argument("--manager-only", action="store_true", help="Add Workers to an existing Compose project")
    mode.add_argument("--source", action="store_true", help="Also build Odysseus from this checkout")
    parser.add_argument("-p", "--project-name", help="Match your existing Compose project name")
    parser.add_argument("-f", "--file", action="append", help="Additional Compose override, repeatable")
    parser.add_argument("--check", action="store_true", help="Validate settings without starting containers")
    options = parser.parse_args(argv)
    env = os.environ.copy()
    files = [] if options.native else base_files()
    if not any(Path(f).name == MANAGER for f in files):
        files.append(MANAGER)
    if options.native:
        linux = sys.platform.startswith("linux")
        files.append("docker-compose.workers-linux.yml" if linux else "docker-compose.workers-native.yml")
        if sys.platform == "darwin":
            env.setdefault("WORKERS_NATIVE_PORT", "7860")
    files.extend(options.file or [])
    args = ["-p", options.project_name] if options.project_name else []
    for path in files:
        args.extend(["-f", path])
    # Limit displayed configuration to public addresses.
    config = json.loads(invoke([*args, "config", "--format", "json"], capture=True, env=env))
    services = config["services"]
    if not options.native:
        auth = services["odysseus"].get("environment", {})
        if (str(auth.get("AUTH_ENABLED", "true")).lower() not in ("true", "1", "yes", "on")
                or str(auth.get("LOCALHOST_BYPASS", "false")).lower() not in ("false","0","off","no")):
            parser.error("Workers needs AUTH_ENABLED=true and LOCALHOST_BYPASS=false.")
    manager = services["agent-workers"]["environment"]
    # Reuse the manager's standard-library validator without importing its runtime.
    module = ROOT / "integrations" / "agent-workers" / "portable_config.py"
    validate = runpy.run_path(str(module))["_origin"]
    try:
        origin = validate(manager.get("AW_ORIGIN") or "", local_http=True)
    except ValueError:
        parser.error("Set WORKERS_ORIGIN to an HTTPS origin or local HTTP origin without paths or credentials.")
    try:
        validate(manager.get("AW_UPSTREAM") or "")
    except ValueError:
        parser.error("Set WORKERS_UPSTREAM to an HTTP(S) origin without paths or credentials.")
    if options.check:
        print("Workers Compose configuration is valid.")
        return
    print("Starting the trusted Workers manager with Docker host access.", flush=True)
    if options.manager_only or options.native:
        invoke([*args, "up", "-d", "--build", "--no-deps", "agent-workers"], env=env)
    elif options.source:
        invoke([*args, "up", "-d", "--build"], env=env)
    else:
        invoke([*args, "build", "agent-workers"], env=env)
        invoke([*args, "up", "-d"], env=env)
    print("Finish first-time admin setup at the original Odysseus address if needed.")
    print(f"Open {origin}/ and sign in as an administrator. Choose Workers > Connect agent.")


if __name__ == "__main__":
    try:
        main()
    except FileNotFoundError:
        sys.exit("Install Docker with the Compose plugin and check that docker is on PATH.")
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
