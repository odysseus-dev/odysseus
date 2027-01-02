import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(Path("/bin/bash").exists(), "requires Bash")
class TestStartMacOS(unittest.TestCase):
    def test_env_key_whitespace(self):
        # Run only the configuration step, before any network or setup work.
        script = (ROOT / "start-macos.sh").read_text(encoding="utf-8")
        config, _ = script.split("\ntrap ", 1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("APP_PORT = 7861\n\t APP_BIND\t= localhost\n")
            launcher = root / "start-macos.sh"
            launcher.write_text(config + '\necho "$PORT $HOST"\n')
            result = subprocess.run(
                ["/bin/bash", str(launcher)], env={"PATH": "/usr/bin:/bin"},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "7861 localhost")
