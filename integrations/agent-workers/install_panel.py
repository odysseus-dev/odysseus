#!/usr/bin/env python3
"""Install pinned browser libraries without npm, build scripts or a runtime CDN."""

import base64
import hashlib
import io
import re
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

LIB = Path(__file__).resolve().parent / "panel" / "lib"
# Exact releases and npm dist.integrity values, including bundled dependencies.
PACKAGES = (
    ("@novnc/novnc", "1.7.0", "novnc",
     "sha512-ucEJOx4T2avIRCleodk7YobZj5O2Ga2AeLfQ69A/yjG9HHba2+PDgwSkN3FttrmG+70ZGx21sElNFouK13RzyA==",
     {"AUTHORS", "LICENSE.txt", "docs/LICENSE.MPL-2.0", "docs/LICENSE.OFL-1.1",
      "docs/LICENSE.BSD-2-Clause", "docs/LICENSE.BSD-3-Clause", "vendor/pako/LICENSE"}),
    ("@xterm/xterm", "6.0.0", "xterm",
     "sha512-TQwDdQGtwwDt+2cgKDLn0IRaSxYu1tSUjgKarSDkUM0ZNiSRXFpjxEsvc/Zgc5kq5omJ+V0a8/kIM2WD3sMOYg==",
     {"lib/xterm.js", "css/xterm.css", "LICENSE"}),
    ("@xterm/addon-fit", "0.11.0", "fit",
     "sha512-jYcgT6xtVYhnhgxh3QgYDnnNMYTcf8ElbxxFzX0IZo+vabQqSPAjC3c1wJrKB5E19VwQei89QCiZZP86DCPF7g==",
     {"lib/addon-fit.js", "LICENSE"}),
)
# Hash of selected relative paths and file contents. Bundled copies work offline.
TREE_SHA256 = "6267bbd2db41dfb27f42c455e99243fa245796b33d3b5d7bd384e34a628ba77c"


def digest(files):
    result = hashlib.sha256()
    for path in sorted(files):
        result.update(path.encode() + b"\0" + hashlib.sha256(files[path]).digest())
    return result.hexdigest()


def fetch(package, version, folder, integrity, required):
    url = f"https://registry.npmjs.org/{package}/-/{package.split('/')[-1]}-{version}.tgz"
    with urlopen(url, timeout=30) as response:
        data = response.read(4 * 1024 * 1024)
    if "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode() != integrity:
        raise ValueError(f"Integrity check failed for {package}@{version}")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            if not member.isfile() or not member.name.startswith("package/"):
                continue
            name = member.name.removeprefix("package/")
            if name not in required and not (folder == "novnc" and re.fullmatch(
                    r"(core|vendor/pako/lib)/([a-z0-9_-]+/)*[a-z0-9_-]+\.js", name)):
                continue
            target = name if folder == "novnc" else Path(name).name
            files[f"{folder}/{target}"] = archive.extractfile(member).read()
    return files


def main():
    if LIB.parent.is_symlink() or LIB.is_symlink() or any(p.is_symlink() for p in LIB.rglob("*")):
        raise ValueError("Refusing symlinks in panel library paths")
    existing = {p.relative_to(LIB).as_posix(): p.read_bytes() for p in LIB.rglob("*") if p.is_file()}
    if digest(existing) == TREE_SHA256:
        print("Panel libraries verified locally.")
        return
    files = {}
    for release in PACKAGES:
        files.update(fetch(*release))
    if digest(files) != TREE_SHA256:
        raise ValueError("Unexpected panel files or content")
    LIB.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=LIB) as tmp:
        for name, data in files.items():
            dest = LIB / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            staged = Path(tmp) / "file"
            staged.write_bytes(data)
            staged.replace(dest)
    print(f"Installed {len(files)} verified panel files including upstream licenses.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, tarfile.TarError) as error:
        raise SystemExit(f"Could not install the panel libraries. {error}") from error
