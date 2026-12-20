"""Desktop entry point for the packaged Airwave app.

Starts the web server, opens the dashboard in the browser and shows a small
control window with Open and Quit. Without a display (for example on a headless
Linux server) or with --headless it runs in the terminal instead; stop it with Ctrl+C.
"""

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path


def bundle_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def extend_path() -> None:
    """Make rtl_433 findable when launched from Finder, Explorer or a desktop menu."""
    extra = [str(Path(sys.executable).resolve().parent)]  # rtl_433 placed next to the app
    if sys.platform == "darwin":
        extra += ["/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"]
    elif sys.platform.startswith("linux"):
        extra += ["/usr/local/bin", "/usr/bin"]
    current = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(current + [entry for entry in extra if entry not in current])


def ensure_streams() -> None:
    """Windowed builds have no console; give logging somewhere to write."""
    if sys.stdout is None or sys.stderr is None:
        from app import default_history_path

        log_path = default_history_path().parent / "airwave.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stream = open(log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream


def port_in_use(host: str, port: int) -> bool:
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
        connection.settimeout(0.5)
        return connection.connect_ex((probe_host, port)) == 0


def has_display() -> bool:
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def browser_url(host: str, port: int) -> str:
    shown = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"http://{shown}:{port}"


def run_headless(server, url: str, version: str, open_browser: bool) -> None:
    print(f"Airwave {version} is running at {url}  (press Ctrl+C to stop)", flush=True)
    if open_browser:
        threading.Thread(target=wait_and_open, args=(server, url), daemon=True).start()
    server.run()


def wait_and_open(server, url: str) -> None:
    for _ in range(200):
        if server.started:
            webbrowser.open(url)
            return
        time.sleep(0.05)


def run_window(server, url: str, host: str, version: str, open_browser: bool) -> None:
    import tkinter as tk

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    root = tk.Tk()
    root.title(f"Airwave {version}")
    root.resizable(False, False)
    root.configure(bg="#f4f6f1", padx=22, pady=18)
    icon_path = bundle_dir() / "src" / "screenshots" / "icon.png"
    if icon_path.exists():
        try:
            root.iconphoto(True, tk.PhotoImage(file=str(icon_path)))
        except tk.TclError:
            pass

    tk.Label(root, text="Airwave", bg="#f4f6f1", fg="#1d3a2b", font=("Helvetica", 17, "bold")).pack(anchor="w")
    status = tk.Label(root, text="Starting…", bg="#f4f6f1", fg="#5f6b62", font=("Helvetica", 11), justify="left")
    status.pack(anchor="w", pady=(4, 2))
    detail_text = f"Version {version}"
    if host in ("0.0.0.0", "::"):
        detail_text += "  ·  open to your network: use this machine's IP address"
    tk.Label(root, text=detail_text, bg="#f4f6f1", fg="#8a948b", font=("Helvetica", 9)).pack(anchor="w")

    buttons = tk.Frame(root, bg="#f4f6f1")
    buttons.pack(anchor="w", pady=(14, 0))
    open_button = tk.Button(buttons, text="Open in browser", state="disabled", command=lambda: webbrowser.open(url))
    open_button.pack(side="left")

    def quit_app() -> None:
        status.configure(text="Stopping…")
        root.update_idletasks()
        server.should_exit = True
        thread.join(timeout=8)
        root.destroy()

    tk.Button(buttons, text="Quit", command=quit_app).pack(side="left", padx=(8, 0))
    root.protocol("WM_DELETE_WINDOW", quit_app)

    def check_started(opened: list[bool] = [False]) -> None:
        if server.started and not opened[0]:
            opened[0] = True
            status.configure(text=f"Running at {url}")
            open_button.configure(state="normal")
            if open_browser:
                webbrowser.open(url)
        elif not thread.is_alive() and not server.started:
            status.configure(text="The server stopped unexpectedly. See airwave.log in the Airwave data folder.", fg="#bb503a")
            return
        if not opened[0]:
            root.after(100, check_started)

    root.after(100, check_started)
    root.mainloop()


def main() -> None:
    extend_path()
    ensure_streams()

    from app import APP_VERSION, app

    parser = argparse.ArgumentParser(prog="airwave", description="Airwave rtl_433 dashboard")
    parser.add_argument("--host", default=os.environ.get("AIRWAVE_HOST", "127.0.0.1"),
                        help="address to listen on; 0.0.0.0 allows other machines (env AIRWAVE_HOST)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("AIRWAVE_PORT", "8000")),
                        help="port to listen on (env AIRWAVE_PORT)")
    parser.add_argument("--headless", action="store_true", help="run in the terminal without a window")
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser on start")
    parser.add_argument("--version", action="version", version=f"Airwave {APP_VERSION}")
    args = parser.parse_args()

    url = browser_url(args.host, args.port)
    if port_in_use(args.host, args.port):
        message = f"Port {args.port} is already in use. If Airwave is already running, open {url}; otherwise set AIRWAVE_PORT."
        print(message, file=sys.stderr, flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        sys.exit(1)

    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="info"))
    use_window = not args.headless and has_display()
    if use_window:
        try:
            import tkinter  # noqa: F401
        except ImportError:
            use_window = False
    if use_window:
        run_window(server, url, args.host, APP_VERSION, not args.no_browser)
    else:
        run_headless(server, url, APP_VERSION, not args.no_browser)


if __name__ == "__main__":
    main()
