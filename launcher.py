"""
NAVAL-SEM Desktop Launcher
Starts the FastAPI backend on a free port, then opens the UI in a native
pywebview window (or falls back to the system browser if unavailable).
Packaged by PyInstaller into a single .exe.
"""

import os
import sys
import threading
import time
import webbrowser
import socket
import logging
from pathlib import Path


# ── Log file setup ────────────────────────────────────────────────────────────
def setup_logging():
    """Write logs to platform-appropriate app data directory."""
    try:
        if sys.platform == "win32":
            base = Path(os.environ.get("APPDATA", Path.home()))
        elif sys.platform == "darwin":
            base = Path.home() / "Library" / "Application Support"
        else:
            base = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
        log_dir = base / "NAVAL-SEM"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "naval_sem.log"

        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            handlers=[
                logging.FileHandler(log_file, encoding="utf-8"),
            ]
        )
        logging.info("NAVAL-SEM starting up")
        logging.info(f"Log file: {log_file}")
        logging.info(f"Python: {sys.version}")
        logging.info(f"Frozen: {getattr(sys, 'frozen', False)}")
        return log_file
    except Exception:
        # If logging setup fails, fall back to silent mode
        logging.basicConfig(level=logging.WARNING)
        return None


# ── Resolve base path ────────────────────────────────────────────────────────
def resource_path(relative: str) -> str:
    if getattr(sys, "_MEIPASS", None):
        return os.path.join(sys._MEIPASS, relative)
    return os.path.join(os.path.abspath(os.path.dirname(__file__)), relative)


# ── Single-instance lock ─────────────────────────────────────────────────────
# Held open for the life of the process; the OS releases it automatically if we
# crash, so a stale lock file can never wedge the app shut.
#
# Without this, launching the app twice started two servers that both raced for
# port 8765, both windows ended up pointing at whichever one won, and closing
# either window killed the shared server -- leaving the other windows showing
# "server offline" with every API call failing, including the update check.
_LOCK_FH = None


def acquire_single_instance_lock(lock_path: Path) -> bool:
    """True if this process is the only instance; False if one already runs."""
    global _LOCK_FH
    try:
        fh = open(lock_path, "w")
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _LOCK_FH = fh          # keep the handle alive; closing it frees the lock
        return True
    except OSError:
        return False
    except Exception:
        # Locking unavailable for some reason -- never block startup over it.
        return True


# ── Acquire a TCP port ───────────────────────────────────────────────────────
# The socket is HELD until uvicorn is about to bind. The previous version bound
# a probe socket, closed it, and returned the number -- and uvicorn only bound
# for real about three seconds later, so anything launched inside that window
# saw the same port as free and picked it too.
_PORT_HOLD = None


def acquire_port(start: int = 8765) -> int:
    global _PORT_HOLD
    for port in range(start, start + 100):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            _PORT_HOLD = s
            return port
        except OSError:
            s.close()
            continue
    raise RuntimeError("No free port found in range 8765-8865")


def release_port_hold():
    """Free the reservation microseconds before uvicorn takes the port."""
    global _PORT_HOLD
    if _PORT_HOLD is not None:
        try:
            _PORT_HOLD.close()
        except OSError as exc:
            # Closing a socket can only really fail if the OS already reclaimed
            # it, which is harmless here -- uvicorn is about to bind the port
            # either way. Worth a line rather than nothing: if this ever does
            # fire, the bind failing a moment later would otherwise look
            # inexplicable.
            logging.debug(f"port hold already released ({exc})")
        _PORT_HOLD = None


# ── Start FastAPI/Uvicorn in a daemon thread ──────────────────────────────────
def start_server(port: int):
    import uvicorn
    os.environ["NAVAL_SEM_STATIC"] = resource_path("static")
    os.environ["NAVAL_SEM_PORT"] = str(port)
    release_port_hold()          # hand the reservation over to uvicorn
    logging.info(f"Starting uvicorn on port {port}")
    try:
        uvicorn.run(
            "app.main:app",
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            log_config=None,  # disable uvicorn log config — avoids isatty() crash with console=False
        )
    except Exception as e:
        logging.error(f"Server crashed: {e}", exc_info=True)


# ── Wait until server accepts connections ─────────────────────────────────────
def wait_for_server(port: int, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                logging.info(f"Server ready on port {port}")
                return True
        except OSError:
            time.sleep(0.15)
    logging.error(f"Server did not start within {timeout}s")
    return False


# ── Native Save As dialog for pywebview (WebView2) ───────────────────────────
class JsApi:
    """
    Exposed to JavaScript as window.pywebview.api
    Provides a native Save As dialog for file downloads that WebView2
    cannot handle via the standard blob/click browser pattern.
    """
    _fh = None

    def begin_save(self, filename: str) -> bool:
        # Open the native Save As dialog first; data follows via write_chunk.
        import webview
        try:
            res = webview.windows[0].create_file_dialog(
                webview.FileDialog.SAVE, save_filename=filename)
            if not res:
                return False
            path = res[0] if isinstance(res, (list, tuple)) else res
            self._fh = open(path, "wb")
            logging.warning(f"[window-js] begin_save: {path}")
            return True
        except Exception as e:
            logging.error(f"JsApi.begin_save error: {e}", exc_info=True)
            self._fh = None
            return False

    def write_chunk(self, b64: str) -> bool:
        import base64
        try:
            if self._fh is None:
                return False
            self._fh.write(base64.b64decode(b64))
            return True
        except Exception as e:
            logging.error(f"JsApi.write_chunk error: {e}", exc_info=True)
            return False

    def end_save(self) -> bool:
        try:
            if self._fh is not None:
                self._fh.close()
            logging.warning("[window-js] end_save: file closed")
            return True
        except Exception as e:
            logging.error(f"JsApi.end_save error: {e}", exc_info=True)
            return False
        finally:
            self._fh = None

    def log_js(self, msg: str) -> None:
        """Diagnostic: page script errors and key clicks land in naval_sem.log."""
        logging.warning(f"[window-js] {msg}")

    def save_file(self, data_b64: str, filename: str) -> bool:
        import base64
        try:
            import webview
            data = base64.b64decode(data_b64)
            save_path = webview.windows[0].create_file_dialog(
                webview.FileDialog.SAVE,
                save_filename=filename,
            )
            if save_path:
                # pywebview returns a tuple on some versions
                path = save_path[0] if isinstance(save_path, (list, tuple)) else save_path
                with open(path, 'wb') as f:
                    f.write(data)
                return True
            return False
        except Exception as e:
            logging.error(f"JsApi.save_file error: {e}", exc_info=True)
            return False



def open_ui(url: str):
    # Try pywebview first (native desktop window)
    try:
        import webview
        logging.info("Opening pywebview window")
        webview.create_window(
            "NAVAL-SEM",
            url,
            width=1200,
            height=820,
            resizable=True,
            min_size=(900, 600),
            js_api=JsApi(),
        )
        webview.start()
        logging.info("pywebview window closed — exiting")
        return
    except ImportError:
        logging.warning("pywebview not available — falling back to browser")
    except Exception as e:
        logging.warning(f"pywebview failed ({e}) — falling back to browser")

    # Fallback: open in system browser
    logging.info(f"Opening browser at {url}")
    webbrowser.open(url)
    _keep_alive()


def _keep_alive():
    """Keep process alive in browser-fallback mode without console input."""
    stop = threading.Event()

    def _watch():
        while threading.active_count() > 1:
            time.sleep(1)
        stop.set()

    threading.Thread(target=_watch, daemon=True).start()
    stop.wait()


# ── Entry point ───────────────────────────────────────────────────────────────
def _selftest() -> int:
    # Packaged-app smoke test: run the built binary with --selftest. It opens no window and no port.
    # Module names are looked up from this table instead of being written as import statements, on
    # purpose: PyInstaller bundles only what it can see statically, and this test must report what is
    # really in the shipped build, not pull extra modules into it.
    import importlib

    mods = {
        "docx": "docx",
        "export_docx": "app.export_docx",
        "export_pdf": "app.export_pdf",
        "certifi": "certifi",
        "mpl": "matplotlib",
        "plt": "matplotlib.pyplot",
        "openpyxl": "openpyxl",
        "xlrd": "xlrd",
        "pyreadstat": "pyreadstat",
        "ots": "opentimestamps",
    }

    def load(key):
        return importlib.import_module(mods[key])

    results = []
    failed = 0

    def check(name, fn):
        nonlocal failed
        try:
            fn()
            results.append(f"ok    {name}")
        except Exception as e:
            failed += 1
            results.append(f"FAIL  {name}: {type(e).__name__}: {e}")

    def _docx():
        load("docx").Document()  # loads the bundled default template

    def _export_docx_module():
        load("export_docx")

    def _pdf():
        data = load("export_pdf").generate_pdf({"snap": {"runId": "selftest", "ts": "selftest"}})
        if data[:5] != b"%PDF-":
            raise RuntimeError("output is not a PDF")

    def _certifi():
        if not Path(load("certifi").where()).is_file():
            raise RuntimeError("cacert.pem missing")

    def _matplotlib():
        load("mpl").use("Agg")
        plt = load("plt")
        plt.figure()
        plt.close("all")

    def _misc():
        for k in ("openpyxl", "xlrd", "pyreadstat", "ots"):
            load(k)

    check("python-docx + template", _docx)
    check("app.export_docx module", _export_docx_module)
    check("PDF export (reportlab + fonts)", _pdf)
    check("certifi CA bundle", _certifi)
    check("matplotlib Agg backend", _matplotlib)
    check("openpyxl / xlrd / pyreadstat / opentimestamps", _misc)

    out = "\n".join(results)
    print(out)
    try:
        Path("selftest.txt").write_text(out + "\n", encoding="utf-8")
    except Exception:  # nosec B110 - best-effort diagnostic file; output was already printed
        pass
    return 1 if failed else 0


def main():
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    log_file = setup_logging()

    try:
        if log_file is not None:
            if not acquire_single_instance_lock(Path(log_file).parent / "naval_sem.lock"):
                logging.info(
                    "Another NAVAL-SEM instance is already running -- exiting. "
                    "Use the window that is already open."
                )
                return

        port = acquire_port()
        logging.info(f"Using port {port}")

        server_thread = threading.Thread(
            target=start_server, args=(port,), daemon=True
        )
        server_thread.start()

        if not wait_for_server(port, timeout=240):  # cold start on old/slow-disk Macs can exceed 60s
            logging.error("Server failed to start — opening browser anyway")
            webbrowser.open(f"http://127.0.0.1:{port}")
            _keep_alive()
            return

        url = f"http://127.0.0.1:{port}"
        open_ui(url)

    except Exception as e:
        logging.critical(f"Fatal error: {e}", exc_info=True)


if __name__ == "__main__":
    main()
