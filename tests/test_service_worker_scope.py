"""The service worker is served from /static/ but has to control the app at /.

That takes the scope in the registration and a header that allows it.
"""

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_registration_asks_for_root_scope():
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert re.search(
        r"navigator\.serviceWorker\.register\('/static/sw\.js(?:\?[^']*)?',\{scope:'/'\}\)",
        html,
    )


def test_only_the_worker_response_widens_its_scope(tmp_path):
    probe = textwrap.dedent(
        """
        import json
        from starlette.testclient import TestClient
        import app

        with TestClient(app.app) as client:
            out = {
                p: client.get(p).headers.get("Service-Worker-Allowed")
                for p in ("/static/sw.js", "/static/app.js")
            }
        print("RESULT=" + json.dumps(out, sort_keys=True))
        """
    )
    env = {**os.environ, "ODYSSEUS_DATA_DIR": str(tmp_path), "AUTH_ENABLED": "false"}
    result = subprocess.run(
        [sys.executable, "-c", probe], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=180, check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    line = next((l for l in result.stdout.splitlines() if l.startswith("RESULT=")), None)
    assert line is not None, result.stdout[-2000:]

    headers = json.loads(line.removeprefix("RESULT="))
    assert headers["/static/sw.js"] == "/"
    assert headers["/static/app.js"] is None
