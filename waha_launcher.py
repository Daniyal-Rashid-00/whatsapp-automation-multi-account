import os
import subprocess
import shutil
import logging
import time
import httpx
from typing import Tuple

logger = logging.getLogger(__name__)


class WAHALauncher:
    _is_launching = False

    @staticmethod
    def is_node_available() -> bool:
        return shutil.which("node") is not None or shutil.which("npx") is not None

    @staticmethod
    def cleanup_orphaned_chrome_processes():
        """Terminates any stale/orphaned Chromium and Node processes left behind by previous app sessions to free leaked RAM."""
        if os.name == 'nt':
            try:
                cmd = (
                    "Get-CimInstance Win32_Process | "
                    "Where-Object { ($_.Name -like 'chrome*' -or $_.Name -like 'node*') -and ($_.CommandLine -like '*wa_web_engine*' -or $_.CommandLine -like '*sessions*session-*') } | "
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
        Launches the embedded Baileys WhatsApp engine (wa_engine/server.js) natively using Node.js.
        Guards against duplicate process spawns on the same port (EADDRINUSE).
        """
        # 1. Check if engine is already running on this port
        if cls.is_waha_server_running(port=port):
            return True, f"CyberSolu Baileys WhatsApp Gateway already active on http://localhost:{port}!"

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

            # Install dependencies if node_modules missing
            node_modules = os.path.join(wa_engine_dir, "node_modules")
            if not os.path.exists(node_modules):
                try:
                    npm_bin = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
                    res = subprocess.run([npm_bin, "install"], cwd=wa_engine_dir, capture_output=True, text=True, timeout=90, shell=(os.name == 'nt'))
                    if res.returncode != 0:
                        return False, f"Failed to install engine dependencies: {res.stderr.strip()}"
                except Exception as e:
                    return False, f"Failed to run npm install in wa_engine: {e}"

            # Launch node server.js in background
            env = os.environ.copy()
            env["PORT"] = str(port)
            node_bin = shutil.which("node.exe") or shutil.which("node") or "node"

            # Launch process with Windows detachment flags at normal priority
            # to guarantee visible Chromium GUI windows remain responsive during live chatting
            creation_flags = 0
            if os.name == 'nt':
                creation_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

            subprocess.Popen(
                [node_bin, "server.js"],
                cwd=wa_engine_dir,
                env=env,
                shell=False,
                creationflags=creation_flags
            )

            # Poll for health check up to 5 seconds
            for _ in range(10):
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
    def stop_waha_engine(cls, port: int = 3000, shutdown_wait_sec: float = 10.0) -> bool:
        """Gracefully stops the Node/Chromium gateway so IndexedDB and cold backups flush before any fallback kill."""
        was_running = cls.is_waha_server_running(port=port) or bool(cls._get_listening_pids(port))

        # 1. Request graceful shutdown (allows server.js to destroy browsers & write A/B cold snapshots)
        try:
            httpx.post(f"http://localhost:{port}/api/shutdown", timeout=2.0)
        except Exception:
            pass

        # 2. Poll until server exits cleanly before falling back to forced termination
        if was_running and shutdown_wait_sec > 0:
            deadline = time.monotonic() + shutdown_wait_sec
            while time.monotonic() < deadline:
                if not cls._get_listening_pids(port) and not cls.is_waha_server_running(port=port):
                    # Brief pause for any final Chromium child exit handles to clear
                    time.sleep(0.25)
                    return True
                time.sleep(0.25)

        # 3. Fallback: kill only hung/orphaned processes if graceful shutdown timed out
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

    @classmethod
    def restart_waha_engine(cls, port: int = 3000) -> Tuple[bool, str]:
        """Restarts the WhatsApp engine cleanly."""
        cls.stop_waha_engine(port=port)
        time.sleep(1.0)
        return cls.start_waha_engine(port=port)
