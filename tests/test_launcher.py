# tests/test_launcher.py
import sys
import os
import subprocess
from pathlib import Path
from unittest import mock
import pytest

from launcher import NullWriter, create_tray_image, on_open_browser, on_exit, open_browser

ROOT = Path(__file__).resolve().parents[1]


def test_frozen_multiprocessing_bootstrap_precedes_gui_and_app_imports():
    source = Path("launcher.py").read_text(encoding="utf-8")

    freeze = source.index("multiprocessing.freeze_support()")
    splash = source.index("if getattr(sys, 'frozen', False):")
    app_import = source.index("from app import app")
    assert freeze < splash < app_import


def test_frozen_child_scripts_run_before_gui_and_app_imports():
    source = (ROOT / "launcher.py").read_text(encoding="utf-8")

    dispatch = source.index("run_as_python(sys.argv[1:])")
    assert dispatch < source.index("import tkinter as tk") < source.index("from app import app")


def _run_as_python(*args, input_text=None):
    code = "import sys, launcher; launcher.run_as_python(sys.argv[1:])"
    return subprocess.run(
        [sys.executable, "-c", code, *args], cwd=ROOT, input=input_text,
        capture_output=True, encoding="utf-8", timeout=60,
    )


def test_run_as_python_script_gets_arguments_and_its_own_folder(tmp_path):
    (tmp_path / "sibling_helper.py").write_text("VALUE = 'sibling'", encoding="utf-8")
    script = tmp_path / "child.py"
    script.write_text(
        "import sys, sibling_helper\n"
        "if __name__ == '__main__':\n"
        "    print(sibling_helper.VALUE, sys.argv[1:], '\u043f\u0440\u0438\u0432\u0435\u0442')\n",
        encoding="utf-8",
    )
    result = _run_as_python(str(script), "--flag", "x")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "sibling ['--flag', 'x'] \u043f\u0440\u0438\u0432\u0435\u0442"


def test_run_as_python_accepts_interpreter_flags_before_code():
    result = _run_as_python("-I", "-X", "utf8", "-c", "import sys; print(sys.argv); sys.exit(7)", "arg")
    assert result.returncode == 7
    assert result.stdout.strip() == "['-c', 'arg']"


def test_run_as_python_runs_stdin_script_with_dash():
    result = _run_as_python(
        "-", "extra",
        input_text="import sys\nVAL = 42\nprint(sys.argv, sys.modules['__main__'].VAL)\n",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['-', 'extra'] 42"


def test_run_as_python_installs_fresh_main_module_for_dash_c():
    result = _run_as_python(
        "-c",
        "import sys\nMARKER = 'ok'\nprint(sys.modules['__main__'].MARKER, hasattr(sys.modules['__main__'], 'NullWriter'))\n",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok False"


def test_run_as_python_runs_module_mode():
    result = _run_as_python("-m", "json.tool", input_text='{"a":1}')
    assert result.returncode == 0, result.stderr
    assert '"a": 1' in result.stdout


def test_run_as_python_handles_end_of_options_and_isolated_path(tmp_path):
    script = tmp_path / "-dash-script.py"
    script.write_text("import sys; print(sys.argv[1:])", encoding="utf-8")
    result = _run_as_python("--", str(script), "ok")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['ok']"

    iso = _run_as_python("-IB", "-c", "import os, sys; print('' in sys.path, os.getcwd() in sys.path)")
    assert iso.returncode == 0, iso.stderr
    assert iso.stdout.strip() == "False False"

    bundled = _run_as_python("-IX", "utf8", "-Ic", "import sys; print(sys.argv)", "z")
    assert bundled.returncode == 0, bundled.stderr
    assert bundled.stdout.strip() == "['-c', 'z']"


def test_run_as_python_reports_errors_on_stderr():
    result = _run_as_python("-c", "raise ValueError('boom')")
    assert result.returncode == 1
    assert "ValueError: boom" in result.stderr


def test_containment_worker_skips_disk_core_stub_when_frozen():
    source = (ROOT / "src" / "containment_worker.py").read_text(encoding="utf-8")
    assert 'not getattr(sys, "frozen", False)' in source


def test_null_writer_can_be_a_child_process_stream():
    result = subprocess.run(
        [sys.executable, "-c", "import sys; print('x', file=sys.stderr)"], stderr=NullWriter(), timeout=60,
    )
    assert result.returncode == 0


def test_null_writer():
    writer = NullWriter()
    # writing and flushing should not raise any exceptions
    writer.write("hello")
    writer.flush()
    assert writer.isatty() is False


def test_create_tray_image():
    try:
        from PIL import Image
        img = create_tray_image()
        assert isinstance(img, Image.Image)
        assert img.size == (64, 64)
    except ImportError:
        pytest.skip("Pillow/PIL not installed in test environment")


def test_on_open_browser():
    with mock.patch("webbrowser.open") as mock_open:
        icon_mock = mock.Mock()
        item_mock = mock.Mock()
        url = "http://127.0.0.1:7000"
        on_open_browser(icon_mock, item_mock, url)
        mock_open.assert_called_once_with(url)


def test_on_exit():
    with mock.patch("os._exit") as mock_exit:
        icon_mock = mock.Mock()
        item_mock = mock.Mock()
        on_exit(icon_mock, item_mock)
        icon_mock.stop.assert_called_once()
        mock_exit.assert_called_once_with(0)


def test_open_browser():
    with mock.patch("webbrowser.open") as mock_open, \
         mock.patch("time.sleep") as mock_sleep:

        # Test when splash_root is None
        with mock.patch("launcher.splash_root", None):
            open_browser("http://127.0.0.1:7000")
            mock_open.assert_called_once_with("http://127.0.0.1:7000")
            mock_sleep.assert_called_once_with(3.5)

    with mock.patch("webbrowser.open") as mock_open, \
         mock.patch("time.sleep") as mock_sleep:
        # Test when splash_root is present and gets destroyed
        mock_splash = mock.Mock()
        with mock.patch("launcher.splash_root", mock_splash):
            open_browser("http://127.0.0.1:7000")
            mock_splash.after.assert_called_once()
