import sys
import os
import asyncio
import threading
import logging
from urllib.parse import urlparse
from PyQt6.QtWidgets import QApplication

from database import init_db, get_setting, get_all_accounts
from webhook_server import run_webhook_server, set_message_enqueued_callback
from queue_processor import DurableQueueProcessor
from main_window import MainWindow
from waha_launcher import WAHALauncher

# Configure logging format
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)

def start_webhook_background_thread():
    t = threading.Thread(target=run_webhook_server, kwargs={"host": "127.0.0.1", "port": 8000}, daemon=True)
    t.start()
    logging.info("FastAPI Webhook Server background thread started on http://127.0.0.1:8000")

def start_queue_worker_thread(processor: DurableQueueProcessor):
    def run_loop():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(processor.start_worker_loop())

    t = threading.Thread(target=run_loop, daemon=True)
    t.start()
    logging.info("Durable Queue Processor worker thread started.")

def startup_engine_and_sessions():
    """
    Sequenced startup pipeline (eliminates engine-boot vs kickstart race):
    1. Sync any offline session folders/backups to SQLite asynchronously.
    2. Start WhatsApp Web engine (when autostart_engine=1) and wait for /health.
    3. Push enabled-session allowlist & trigger linked session launches sequentially.
    """
    import time
    try:
        from database import sync_session_folders_to_db
        sync_session_folders_to_db()
    except Exception as e:
        logging.warning(f"Session folder sync error: {e}")

    w_url = get_setting("waha_url", "http://localhost:3000").rstrip("/")
    try:
        parsed = urlparse(w_url)
        port = parsed.port or 3000
    except Exception:
        port = 3000

    autostart = get_setting("autostart_engine", "1") == "1"
    if autostart or WAHALauncher.is_waha_server_running(port=port):
        if not WAHALauncher.is_waha_server_running(port=port):
            success, msg = WAHALauncher.start_waha_engine(port=port)
            logging.info(f"Auto-Start Engine: {msg}")
            for _ in range(16):
                if WAHALauncher.is_waha_server_running(port=port):
                    break
                time.sleep(0.5)

        if WAHALauncher.is_waha_server_running(port=port):
            try:
                from waha_client import WAHAClient
                accounts = get_all_accounts()
                started = WAHAClient().start_enabled_sessions_sync(accounts, require_linked=True)
                logging.info(f"Auto-kickstart completed: triggered {started} linked session(s).")
            except Exception as e:
                logging.warning(f"Auto-kickstart sequence error: {e}")

def main():
    # 1. Initialize SQLite database schema & WAL mode
    init_db()
    logging.info("SQLite Database initialized with WAL mode.")

    # 2. Start Webhook Gateway Server
    start_webhook_background_thread()

    # 3. Start Durable Queue Consumer Loop
    processor = DurableQueueProcessor(max_concurrent_workers=4)
    set_message_enqueued_callback(processor.notify_new_message)
    start_queue_worker_thread(processor)

    # 4. Coordinated background startup for session sync + engine + linked accounts
    threading.Thread(target=startup_engine_and_sessions, daemon=True).start()

    # 5. Launch PyQt6 Desktop Application
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    def _on_app_exit():
        try:
            processor.stop()
        except Exception:
            pass
        try:
            w_url = get_setting("waha_url", "http://localhost:3000")
            port = urlparse(w_url).port or 3000
        except Exception:
            port = 3000
        WAHALauncher.stop_waha_engine(port=port)

    app.aboutToQuit.connect(_on_app_exit)

    window = MainWindow(queue_processor=processor)
    window.show()

    sys.exit(app.exec())

if __name__ == "__main__":
    main()
