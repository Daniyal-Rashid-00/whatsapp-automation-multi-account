import os
import secrets
import subprocess
import shutil
import logging
import threading
import time
import httpx
from typing import Dict, Tuple

logger = logging.getLogger(__name__)


class WAHALauncher:
    _is_launching = False
    _is_stopping = False
    _last_clean_shutdown: Dict[int, float] = {}
    _lifecycle_lock = threading.Lock()

    @staticmethod
    def is_node_available() -> bool:
        return shutil.which("node") is not None or shutil.which("npx") is not None

    @staticmethod
    def cleanup_orphaned_chrome_processes():
        """Terminates stale Chromium/Node processes specifically belonging to wa_web_engine sessions."""
        if os.name == 'nt':
            try:
                cmd = (
                    "Get-CimInstance Win32_Process | "
                    "Where-Object { ($_.Name -like 'chrome*' -and $_.CommandLine -like '*wa_web_engine\\sessions\\session-*') "
                    "-or ($_.Name -like 'node*' -and $_.CommandLine -like '*wa_web_engine*' -and $_.CommandLine -like '*server.js*') } | "
                    "Stop-Process -Force -ErrorAction SilentlyContinue"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", cmd],
                    capture_output=True,
                    timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
                )
            except Exception:
                pass

    @classmethod
    def is_waha_server_running(cls, port: int = 3000) -> bool:
        """Synchronously check if local engine is listening and healthy on port."""
        try:
            resp = httpx.get(f"http://localhost:{port}/health", timeout=1.5)
            return resp.status_code == 200
        except Exception:
            return False

    @classmethod
    def start_waha_engine(cls, port: int = 3000) -> Tuple[bool, str]:
        """
        Launches the embedded WhatsApp Web engine (wa_web_engine/server.js) natively using Node.js.
        Guards against duplicate process spawns on the same port (EADDRINUSE).
        """
        if cls.is_waha_server_running(port=port):
            return True, f"CyberSolu WhatsApp Web Engine already active on http://localhost:{port}!"

        with cls._lifecycle_lock:
            cls._last_clean_shutdown.pop(port, None)
            if cls.is_waha_server_running(port=port):
                return True, f"CyberSolu WhatsApp Web Engine already active on http://localhost:{port}!"
            if cls._is_launching:
                return True, "Gateway engine launch already in progress..."
            cls._is_launching = True

        try:
            cls.cleanup_orphaned_chrome_processes()

            if not cls.is_node_available():
                return False, "Node.js was not found on your system. Please ensure Node.js is installed."

            wa_engine_dir = os.path.join(os.path.dirname(__file__), "wa_web_engine")
            server_js = os.path.join(wa_engine_dir, "server.js")

            if not os.path.exists(server_js):
                return False, f"Embedded engine server not found at {server_js}"

            node_modules = os.path.join(wa_engine_dir, "node_modules")
            if not os.path.exists(node_modules):
                try:
                    npm_bin = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
                    res = subprocess.run([npm_bin, "install"], cwd=wa_engine_dir, capture_output=True, text=True, timeout=90, shell=(os.name == 'nt'))
                    if res.returncode != 0:
                        return False, f"Failed to install engine dependencies: {res.stderr.strip()}"
                except Exception as e:
                    return False, f"Failed to run npm install in wa_web_engine: {e}"

            env = os.environ.copy()
            env["PORT"] = str(port)
            try:
                from database import get_setting
                from vault import retrieve_secret, store_secret
                key_ref = get_setting("waha_api_key_ref", "nexus_waha_key") or "nexus_waha_key"
                api_key = (retrieve_secret(key_ref) or "").strip()
                if not api_key:
                    api_key = secrets.token_urlsafe(32)
                    store_secret(key_ref, api_key)
                env["WAHA_API_KEY"] = api_key
            except Exception:
                pass

            node_bin = shutil.which("node.exe") or shutil.which("node") or "node"

            creation_flags = 0
            if os.name == 'nt':
                creation_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

            # Persist Node/Chromium gateway logs cleanly; failed rotation never drops logging to DEVNULL
            log_path = os.path.join(wa_engine_dir, "engine.log")
            try:
                if os.path.isfile(log_path) and os.path.getsize(log_path) > 5 * 1024 * 1024:
                    prev_log = os.path.join(wa_engine_dir, "engine.prev.log")
                    if os.path.exists(prev_log):
                        os.remove(prev_log)
                    os.replace(log_path, prev_log)
            except Exception as rot_err:
                logger.warning(f"Could not rotate engine.log (continuing append): {rot_err}")
            try:
                log_handle = open(log_path, "a", encoding="utf-8", errors="replace")
            except Exception as open_err:
                logger.warning(f"Could not open engine.log for writing: {open_err}")
                log_handle = subprocess.DEVNULL

            try:
                subprocess.Popen(
                    [node_bin, "server.js"],
                    cwd=wa_engine_dir,
                    env=env,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    shell=False,
                    creationflags=creation_flags
                )
            finally:
                if hasattr(log_handle, "close"):
                    try:
                        log_handle.close()
                    except Exception:
                        pass

            for _ in range(14):
                time.sleep(0.5)
                if cls.is_waha_server_running(port=port):
                    return True, f"CyberSolu WhatsApp Web Gateway active on http://localhost:{port}!"

            return True, f"CyberSolu WhatsApp Web Gateway launched on http://localhost:{port} (initializing)..."
        except Exception as e:
            return False, f"Failed to launch node server.js: {e}"
        finally:
            cls._is_launching = False

    @staticmethod
    def _get_listening_pids(port: int) -> list:
        """Returns listening PIDs bound to the gateway port on Windows."""
        pids = []
        if os.name != 'nt':
            return pids
        try:
            res = subprocess.run(
                f"netstat -ano | findstr :{port}",
                capture_output=True,
                text=True,
                shell=True,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            for line in res.stdout.strip().splitlines():
                parts = line.split()
                if len(parts) >= 5 and "LISTENING" in parts and parts[1].endswith(f":{port}"):
                    pid = parts[-1]
                    if pid.isdigit() and pid not in pids:
                        pids.append(pid)
        except Exception:
            pass
        return pids

    @classmethod
    def stop_waha_engine(cls, port: int = 3000, shutdown_wait_sec: float = 45.0) -> bool:
        """Gracefully stops the Node/Chromium gateway so IndexedDB & async A/B backups flush cleanly."""
        with cls._lifecycle_lock:
            if cls._is_stopping:
                return True
            last_done = cls._last_clean_shutdown.get(port, 0.0)
            if last_done and (time.monotonic() - last_done) < 3.0 and not cls.is_waha_server_running(port=port):
                return True
            cls._is_stopping = True

        try:
            was_running = cls.is_waha_server_running(port=port) or bool(cls._get_listening_pids(port))

            headers = {}
            try:
                from database import get_setting
                from vault import retrieve_secret
                api_key = retrieve_secret(get_setting("waha_api_key_ref", "nexus_waha_key")) or ""
                if api_key.strip():
                    headers["X-Api-Key"] = api_key.strip()
            except Exception:
                pass

            try:
                httpx.post(f"http://localhost:{port}/api/shutdown", headers=headers, timeout=2.0)
            except Exception:
                pass

            if was_running and shutdown_wait_sec > 0:
                deadline = time.monotonic() + shutdown_wait_sec
                while time.monotonic() < deadline:
                    if not cls.is_waha_server_running(port=port) and not cls._get_listening_pids(port):
                        time.sleep(0.25)
                        return True
                    time.sleep(0.75)

            # Fallback: force-kill ONLY if graceful exit exceeded shutdown_wait_sec
            if os.name == 'nt':
                for pid in cls._get_listening_pids(port):
                    try:
                        subprocess.run(
                            f"taskkill /F /T /PID {pid}",
                            shell=True,
                            capture_output=True,
                            timeout=4,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        )
                    except Exception:
                        pass
                cls.cleanup_orphaned_chrome_processes()
            return True
        finally:
            cls._last_clean_shutdown[port] = time.monotonic()
            cls._is_stopping = False

    @classmethod
    def restart_waha_engine(cls, port: int = 3000) -> Tuple[bool, str]:
        """Restarts the WhatsApp engine cleanly."""
        cls.stop_waha_engine(port=port)
        time.sleep(1.0)
        return cls.start_waha_engine(port=port)
