import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="requires Bash")
@pytest.mark.parametrize("ending", ["\n", ""])
def test_final_env_port_with_and_without_newline(tmp_path, ending):
    source = (Path(__file__).resolve().parents[2] / "start-macos.sh").read_text(encoding="utf-8")
    # Run only the configuration block, before the port probe and setup.
    prefix = source[:source.index("PROBE_HOST=")]
    script = tmp_path / "start-macos.sh"
    script.write_text(prefix + 'printf "%s" "$APP_PORT"\n', encoding="utf-8")
    (tmp_path / ".env").write_text("APP_PORT=7900" + ending, encoding="utf-8")

    port = subprocess.check_output(
        ["/bin/bash", str(script)], env={"PATH": "/usr/bin:/bin"}, text=True
    )
    assert port == "7900"
