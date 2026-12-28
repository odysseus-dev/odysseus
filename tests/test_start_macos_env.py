"""Exercise the macOS launcher's configuration before any network or setup steps."""

import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "start-macos.sh"


@unittest.skipUnless(Path("/bin/bash").exists(), "requires Bash")
class MacOSStartupEnvTest(unittest.TestCase):
    def test_dotenv_values(self):
        setup, marker, _ = SCRIPT.read_text().partition("PROBE_HOST=")
        self.assertTrue(marker)
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / SCRIPT.name
            script.write_text(setup + 'printf "%s\\n" "$PORT" "$HOST" "$LABEL"\n')
            for port in ("7901", "'7901'", '"7901"'):
                with self.subTest(port=port):
                    (script.parent / ".env").write_text(
                        f"APP_PORT=  {port}  # custom port\n"
                        'APP_BIND="localhost"\n'
                        "LABEL='a#b' # comment\n"
                    )
                    output = subprocess.check_output(
                        ["/bin/bash", str(script)], env={"PATH": "/usr/bin:/bin"}, text=True
                    )
                    self.assertEqual(output.splitlines(), ["7901", "localhost", "a#b"])
