"""Install the program Odysseus drives web pages with, and a Chrome for it.

The Docker image has both. The macOS and Windows launchers run this instead and
start the app with the printed path in AGENT_BROWSER_BIN.
"""
import base64
import hashlib
import io
import platform
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

VERSION = "0.35.0"  # keep in step with the Dockerfile
URL = f"https://registry.npmjs.org/agent-browser/-/agent-browser-{VERSION}.tgz"
SHA512 = "F09TmwbZPNR4PldK3hROrX6b6Q4KfvjDi1OTWlLSCQbbm2ujQcmuOzn/NXk/ilzM4INR+eeaEYpm6y3f/28j+w=="


def binary_name(system=None, machine=None):
    system = (system or platform.system()).lower()
    arm = (machine or platform.machine()).lower() in {"arm64", "aarch64"}
    if system == "windows":
        return "agent-browser-win32-x64.exe"  # Windows on Arm runs x64 programs
    return f"agent-browser-{system}-{'arm64' if arm else 'x64'}"


def install(folder):
    target = Path(folder) / VERSION / binary_name()
    part = target.with_name(target.name + ".part")
    if not target.is_file() or target.stat().st_size == 0:
        with urllib.request.urlopen(URL, timeout=60) as response:
            package = response.read()
        if base64.b64encode(hashlib.sha512(package).digest()).decode() != SHA512:
            raise RuntimeError("the download does not match its checksum")
        with tarfile.open(fileobj=io.BytesIO(package)) as archive:
            program = archive.extractfile(f"package/bin/{target.name}").read()
        target.parent.mkdir(parents=True, exist_ok=True)
        # Keep the .part marker until Chrome installation also succeeds so a
        # restart or retry does not treat a half-finished install as complete.
        part.write_bytes(b"")
        staged = target.with_name(target.name + ".tmp")
        staged.write_bytes(program)
        staged.chmod(0o755)
        staged.replace(target)
    browsers = Path.home() / ".agent-browser" / "browsers"
    if part.exists() or not browsers.is_dir() or not any(browsers.iterdir()):
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"")
        subprocess.run([str(target), "install"], check=True, stdout=sys.stderr, timeout=900)
    part.unlink(missing_ok=True)
    return target


if __name__ == "__main__":
    try:
        print(install(sys.argv[1]))
    except Exception as error:
        sys.exit(f"Could not install the web browser tool: {error}")
