"""Static files the browser may keep, without ever showing an old version.

The app ships plain ES modules, so a page asks for hundreds of files. Pages
name them under ``/static/v-<version>/``, where the version stands for the
contents of all scripts and styles. Such an address never changes its content
and can be kept for good, so the next page load needs no request per file. Any
change to a file gives the next page a new version, with no build step.
"""
import hashlib
import json
import os
import re
import threading

from fastapi.staticfiles import StaticFiles

_SOURCES = (".js", ".mjs", ".css")
_VERSIONED = re.compile(r"v-([0-9a-f]{16})/(.+)")
_TAG = re.compile(r"<(?:script|link)\b[^>]*>", re.I)
_ADDRESS = re.compile(r"""(\s(?:src|href)=["'])/static/(?=[^"'?#]+\.(?:js|mjs|css)["'?#])""")


class StaticVersion:
    """The version of the scripts and styles in one directory."""

    def __init__(self, directory: str):
        self.directory = directory
        self._lock = threading.Lock()
        self._files: dict[str, tuple[int, int]] = {}
        self._version = ""

    def _scan(self) -> dict[str, tuple[int, int]]:
        found = {}
        folders = [""]
        while folders:
            folder = folders.pop()
            with os.scandir(os.path.join(self.directory, folder)) as entries:
                for entry in entries:
                    name = folder + entry.name
                    if entry.is_dir():
                        folders.append(name + "/")
                    elif name.endswith(_SOURCES):
                        stat = entry.stat()
                        found[name] = (stat.st_mtime_ns, stat.st_size)
        return found

    def current(self) -> str:
        """The version for a page served now. Contents are read again only after a change."""
        with self._lock:
            files = self._scan()
            if files != self._files:
                digest = hashlib.sha256()
                for name in sorted(files):
                    with open(os.path.join(self.directory, name), "rb") as source:
                        digest.update(f"{name}\0{files[name][1]}\0".encode())
                        digest.update(source.read())
                self._files, self._version = files, digest.hexdigest()[:16]
            return self._version

    def describes(self, version: str, name: str) -> bool:
        """Whether this file is still the one that the version was made from."""
        if version != self._version:
            return False
        try:
            stat = os.stat(os.path.join(self.directory, name))
        except OSError:
            return False
        return self._files.get(name) == (stat.st_mtime_ns, stat.st_size)


class CachedStaticFiles(StaticFiles):
    """Serve static files, telling the browser which ones it may keep.

    Sources under any other address, or under the version of an older page that
    is still open, are checked on every load; unchanged ones cost a 304.
    """

    def __init__(self, *, directory: str, **kwargs):
        super().__init__(directory=directory, **kwargs)
        self.version = StaticVersion(directory)

    async def get_response(self, path, scope):
        versioned = _VERSIONED.fullmatch(path.replace(os.sep, "/"))
        name = versioned[2] if versioned else path
        response = await super().get_response(name, scope)
        if versioned and response.status_code in (200, 304) and self.version.describes(versioned[1], name):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif name.endswith((*_SOURCES, ".html")):
            response.headers["Cache-Control"] = "no-cache"
        return response


def use_versioned_addresses(html: str, version: str, nonce: str) -> str:
    """Point a page's scripts and styles at their versioned addresses.

    Relative imports follow the importing module. The import map does the same
    for modules that import by absolute path, which would load a second copy.
    """
    base = f"/static/v-{version}/"
    html = _TAG.sub(lambda tag: _ADDRESS.sub(rf"\g<1>{base}", tag[0]), html)
    imports = json.dumps({"imports": {"/static/": base, base: base}})
    first = _TAG.search(html)
    if first is None:
        return html
    script = f'<script type="importmap" nonce="{nonce}">{imports}</script>\n  '
    return html[:first.start()] + script + html[first.start():]
