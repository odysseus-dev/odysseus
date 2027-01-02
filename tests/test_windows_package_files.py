"""The packaged Windows app has only the files that its build names, besides the imported modules."""
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FOLDERS = ("backend", "core", "routes", "services", "src")


def files_read_by_path():
    """Every file of the repository that the app finds from its own location."""
    found = set()
    for folder in FOLDERS:
        for path in (ROOT / folder).rglob("*.py"):
            for line in path.read_text(encoding="utf-8").splitlines():
                if "__file__" not in line:
                    continue
                names = re.findall(r'"([\w./-]+)"', line)
                for name in re.findall(r'with_name\("([^"]+)"\)', line):
                    found.add((path.parent / name).relative_to(ROOT).as_posix())
                found.update(joined for end in range(len(names))
                             if (ROOT / (joined := "/".join(names[:end + 1]))).is_file())
    return found


def packaged(build):
    text = (ROOT / build).read_text(encoding="utf-8")
    if build.endswith(".spec"):
        return dict(re.findall(r"\('([^']+)', '([^']+)'\)", text))
    return dict(re.findall(r'"--add-data", "([^;"]+);([^"]+)"', text))


@pytest.mark.parametrize("build", ["build-windows-portable.ps1", "Odysseus.spec"])
def test_every_file_read_by_path_is_packaged(build):
    data = packaged(build)
    needed = files_read_by_path()
    assert "routes/cookbook/package_probe.py" in needed
    missing = [name for name in sorted(needed)
               if not any(name == source or name.startswith(source + "/") for source in data)]
    assert missing == []
    for source, target in data.items():
        if source.endswith((".py", ".js")):
            assert target == source.rsplit("/", 1)[0]


def test_the_packaged_program_runs_helpers_like_python(tmp_path):
    script = tmp_path / "helper.py"
    script.write_text("import sys; print('script', sys.argv[1:], __name__)", encoding="utf-8")
    source = (
        "import sys, runpy; args = sys.argv[1:]; sys.frozen = True; sys.argv = ['Odysseus.exe', *args]; "
        f"runpy.run_path({str(ROOT / 'launcher.py')!r}, run_name='__main__')"
    )

    def run(*args):
        done = subprocess.run([sys.executable, "-c", source, *args], capture_output=True, text=True, timeout=30)
        return done.stdout.strip() or done.stderr.strip()

    assert run(str(script), "a") == "script ['a'] __main__"
    assert run("-I", "-S", str(script)) == "script [] __main__"
    assert run("-I", "-X", "utf8", "-c", "import sys\nprint('code', sys.argv[1:], __name__)", "b") == "code ['b'] __main__"
    assert "cannot run: -m pip" in run("-m", "pip")
