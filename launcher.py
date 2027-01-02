# launcher.py
"""Dedicated entrypoint for the standalone Windows portable launcher.

Handles:
- Immediate GUI splash screen creation using tkinter.
- Suppressing console stream crashes in windowed GUI mode via NullWriter.
- Spawning system tray icon via pystray and Pillow (lazy-loaded).
- Auto-opening default browser pointing to the running backend.
- Launching the FastAPI server (importing and running app.py).
"""
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser

# PyInstaller multiprocessing children re-enter this executable with a private
# bootstrap argument. Consume it before splash/UI or application imports so a
# spawn-based worker does not relaunch the full desktop application.
if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()

# Define a dummy NullWriter to suppress standard stream crashes (isatty etc.) in GUI mode
class NullWriter:
    _devnull = None
    _lock = threading.Lock()

    def write(self, text):
        pass
    def flush(self):
        pass
    def isatty(self):
        return False
    def fileno(self):
        # Child processes, such as MCP servers, get this stream as their stderr.
        with NullWriter._lock:
            if NullWriter._devnull is None or NullWriter._devnull.closed:
                NullWriter._devnull = open(os.devnull, "w")
            return NullWriter._devnull.fileno()

if sys.stdout is None:
    sys.stdout = NullWriter()
if sys.stderr is None:
    sys.stderr = NullWriter()


def run_as_python(args):
    """Run ``args`` the way ``python <args>`` would.

    In the frozen build ``sys.executable`` is this program, so code that starts
    ``[sys.executable, script]`` (built-in MCP servers, the Python tool) would
    otherwise open another copy of the whole app.
    """
    import builtins
    import io
    import runpy
    import traceback
    import types

    args = list(args)
    isolated = False
    ignore_env = False
    no_user_site = False
    unbuffered = False
    mode = None
    target = None
    try:
        while args and args[0].startswith("-") and args[0] != "-":
            flag = args.pop(0)
            if flag == "--":
                break
            if flag == "--check-hash-based-pycs":
                if not args:
                    raise SystemExit(f"Argument expected for the {flag} option")
                args.pop(0)
                continue
            if flag.startswith("--"):
                continue
            chars = flag[1:]
            for idx, ch in enumerate(chars):
                if ch in ("c", "m"):
                    rest = chars[idx + 1:]
                    if rest:
                        mode, target = f"-{ch}", rest
                    elif args:
                        mode, target = f"-{ch}", args.pop(0)
                    else:
                        raise SystemExit(f"Argument expected for the -{ch} option")
                    break
                if ch in ("X", "W"):
                    if not chars[idx + 1:]:
                        if not args:
                            raise SystemExit(f"Argument expected for the -{ch} option")
                        args.pop(0)
                    break
                if ch == "I":
                    isolated = ignore_env = no_user_site = True
                elif ch == "P":
                    isolated = True
                elif ch == "E":
                    ignore_env = True
                elif ch in ("s", "S"):
                    no_user_site = True
                elif ch == "u":
                    unbuffered = True
            if mode is not None:
                break
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    kwargs = {"encoding": "utf-8"}
                    if unbuffered and stream is not sys.stdin:
                        kwargs["write_through"] = True
                    stream.reconfigure(**kwargs)
                except (ValueError, OSError, io.UnsupportedOperation):
                    pass
        if isolated or ignore_env or no_user_site:
            blocked = set()
            if isolated:
                blocked.update({"", os.getcwd()})
            if ignore_env:
                blocked.update(p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p)
            if no_user_site:
                site_mod = sys.modules.get("site")
                user_site = getattr(site_mod, "USER_SITE", None) if site_mod is not None else None
                if user_site:
                    blocked.add(user_site)
            if blocked:
                meipass = getattr(sys, "_MEIPASS", None)
                norm_meipass = os.path.normcase(os.path.abspath(meipass)) if meipass else None
                norm_blocked = {os.path.normcase(os.path.abspath(p)) if p else "" for p in blocked}
                if norm_meipass:
                    norm_blocked.discard(norm_meipass)
                sys.path[:] = [
                    p for p in sys.path
                    if (os.path.normcase(os.path.abspath(p)) if p else "") not in norm_blocked
                ]

        def _exec_main(code_text, filename):
            main_mod = types.ModuleType("__main__")
            main_mod.__dict__["__builtins__"] = builtins
            prev_main = sys.modules.get("__main__")
            sys.modules["__main__"] = main_mod
            try:
                exec(compile(code_text, filename, "exec"), main_mod.__dict__)
            finally:
                if prev_main is not None:
                    sys.modules["__main__"] = prev_main
                else:
                    sys.modules.pop("__main__", None)

        if mode == "-c":
            sys.argv = ["-c", *args]
            if not isolated:
                sys.path.insert(0, "")
            _exec_main(target, "<string>")
        elif mode == "-m":
            sys.argv = ["-m", *args]
            if not isolated:
                sys.path.insert(0, "")
            runpy.run_module(target, run_name="__main__", alter_sys=True)
        elif not args:
            raise SystemExit("Interactive Python is not available in the packaged app.")
        elif args[0] == "-":
            sys.argv = args
            if not isolated:
                sys.path.insert(0, "")
            _exec_main(sys.stdin.read(), "<stdin>")
        else:
            sys.argv = args
            if not isolated:
                sys.path.insert(0, os.path.dirname(os.path.abspath(args[0])))
            runpy.run_path(args[0], run_name="__main__")
    except Exception:
        # Left uncaught, this would open an error dialog in the windowed build.
        traceback.print_exc()
        raise SystemExit(1)


if __name__ == "__main__" and getattr(sys, 'frozen', False) and len(sys.argv) > 1:
    run_as_python(sys.argv[1:])
    sys.exit(0)


splash_root = None

# If running from a frozen PyInstaller bundle, launch the splash screen IMMEDIATELY
if getattr(sys, 'frozen', False):
    import tkinter as tk

    def show_splash_instantly():
        global splash_root
        try:
            splash_root = tk.Tk()
            splash_root.title("Odysseus")
            splash_root.overrideredirect(True)
            splash_root.configure(bg="#1a1c23")

            # Accented borders
            splash_root.config(highlightbackground="#e06c75", highlightcolor="#e06c75", highlightthickness=1)

            w, h = 360, 160
            ws = splash_root.winfo_screenwidth()
            hs = splash_root.winfo_screenheight()
            x = (ws - w) // 2
            y = (hs - h) // 2
            splash_root.geometry(f"{w}x{h}+{x}+{y}")

            tk.Label(splash_root, text="⛵ Odysseus", font=("Segoe UI", 22, "bold"), bg="#1a1c23", fg="#e06c75").pack(pady=(22, 2))
            tk.Label(splash_root, text="Launching background services...", font=("Segoe UI", 10), bg="#1a1c23", fg="#d1d4e0").pack(pady=2)
            tk.Label(splash_root, text="Please wait, this will take a few seconds.", font=("Segoe UI", 8, "italic"), bg="#1a1c23", fg="#5c6370").pack(pady=(12, 0))

            splash_root.attributes("-topmost", True)
            splash_root.mainloop()
        except Exception:
            pass

    # Launch the GUI splash screen immediately on a background thread
    threading.Thread(target=show_splash_instantly, daemon=True).start()


def create_tray_image():
    # Generate a beautiful 64x64 icon matching Odysseus brand red accent (#e06c75)
    from PIL import Image, ImageDraw
    image = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    dc = ImageDraw.Draw(image)
    accent_red = (224, 108, 117, 255)
    light_red = (224, 108, 117, 150)

    # Draw premium sailing boat
    dc.polygon([(32, 10), (32, 45), (12, 45)], fill=accent_red)
    dc.polygon([(32, 18), (32, 45), (48, 45)], fill=light_red)
    dc.polygon([(8, 48), (56, 48), (44, 56), (20, 56)], fill=accent_red)
    return image


def on_open_browser(icon, item, url):
    webbrowser.open(url)


def on_exit(icon, item):
    icon.stop()
    os._exit(0)


def setup_system_tray(url):
    try:
        import pystray
        icon_img = create_tray_image()
        menu = (
            pystray.MenuItem('Open Odysseus', lambda icon, item: on_open_browser(icon, item, url), default=True),
            pystray.MenuItem('Exit', on_exit)
        )
        tray_icon = pystray.Icon(
            "Odysseus",
            icon_img,
            "Odysseus",
            menu
        )
        tray_icon.run()
    except Exception:
        pass


def open_app_window(url):
    if sys.platform != "win32":
        webbrowser.open(url)
        return
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for exe in candidates:
        if exe and os.path.exists(exe):
            subprocess.Popen([exe, f"--app={url}", "--window-size=1280,900"])
            return
    browser = shutil.which("msedge") or shutil.which("chrome")
    if browser:
        subprocess.Popen([browser, f"--app={url}", "--window-size=1280,900"])
        return
    webbrowser.open(url)


def open_browser(url):
    # Allow uvicorn and app lifecycles to complete warmups
    time.sleep(3.5)

    # Safely close the splash screen
    try:
        global splash_root
        if splash_root:
            splash_root.after(0, splash_root.destroy)
    except Exception:
        pass

    open_app_window(url)


if __name__ == "__main__":
    import uvicorn
    # Import the FastAPI app from app.py
    from app import app

    bind_host = os.getenv("APP_BIND", "127.0.0.1")
    bind_port = int(os.getenv("APP_PORT", "7011"))
    url = f"http://{bind_host}:{bind_port}"

    if getattr(sys, 'frozen', False):
        # Start browser manager thread
        threading.Thread(target=open_browser, args=(url,), daemon=True).start()
        # Start system tray manager thread
        threading.Thread(target=setup_system_tray, args=(url,), daemon=True).start()

    uvicorn.run(app, host=bind_host, port=bind_port, log_level="info")
