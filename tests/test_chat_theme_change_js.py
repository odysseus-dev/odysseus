"""A theme set from chat also brings its background, without a reload."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "static" / "js" / "chatStream.js"

STUBS = """
const calls = [];
globalThis.document = { addEventListener() {} };
globalThis.window = globalThis;
const uiModule = {}, Storage = {}, sessionModule = {}, documentModule = {};
const themeModule = {
  THEMES: { dark: { bg: '#282c34' } },
  getCustomThemes: () => ({ night: { bg: '#112233', bgPattern: 'embers' } }),
  applyColors: (colors) => calls.push(['applyColors', colors.bg]),
  save: (name, colors, opts) => calls.push(['save', name, opts ? opts.bgPattern : null]),
  initThemeUI: () => calls.push(['initThemeUI']),
};
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
@pytest.mark.parametrize("name, color, pattern", [("dark", "#282c34", None), ("night", "#112233", "embers")])
def test_theme_event_saves_the_background_then_applies_the_saved_theme(tmp_path, name, color, pattern):
    source = re.sub(r"^import .*$", "", SOURCE.read_text(encoding="utf-8"), flags=re.M)
    script = tmp_path / "theme_event.mjs"
    event = json.dumps({"ui_event": "set_theme", "theme_name": name})
    script.write_text(f"{STUBS}{source}\nhandleUIControl({event});\nconsole.log(JSON.stringify(calls));\n",
                      encoding="utf-8")
    result = subprocess.run(["node", str(script)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [["applyColors", color], ["save", name, pattern], ["initThemeUI"]]
