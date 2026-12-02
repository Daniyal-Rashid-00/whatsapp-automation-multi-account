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

def auto_start_engine():
    w_url = get_setting("waha_url", "http://localhost:3000")
    try:
        parsed = urlparse(w_url)
        port = parsed.port or 3000
    except Exception:
        port = 3000
    success, msg = WAHALauncher.start_waha_engine(port=port)
    logging.info(f"Auto-Start Engine: {msg}")


def kickstart_all_sessions():
    """
    After the engine boots, syncs enabled sessions and requests sequential startup
    for every linked account in the DB. The Node engine handles 1-by-1 HDD serialization.
    """
    import time
    time.sleep(1.5)

    w_url = get_setting("waha_url", "http://localhost:3000").rstrip("/")
    try:
        parsed = urlparse(w_url)
        port = parsed.port or 3000
    except Exception:
        port = 3000

    if not WAHALauncher.is_waha_server_running(port=port):
        WAHALauncher.start_waha_engine(port=port)
        time.sleep(1.5)

    try:
        from waha_client import WAHAClient
        accounts = get_all_accounts()
        started = WAHAClient().start_enabled_sessions_sync(accounts, require_linked=True)
        logging.info(f"Auto-kickstart completed: triggered {started} linked session(s) via sequential engine queue.")
    except Exception as e:
        logging.warning(f"Auto-kickstart sequence error: {e}")

def main():
    # 1. Initialize SQLite database and WAL mode (also runs sync_session_folders_to_db ONCE)
    init_db()
    logging.info("SQLite Database initialized with WAL mode.")

    # 2. Start Webhook Gateway Server
    start_webhook_background_thread()

    # 3. Start Durable Queue Consumer Loop (Event-Driven & Parallel, tuned for 4C/4T CPU)
    processor = DurableQueueProcessor(max_concurrent_workers=2)
    set_message_enqueued_callback(processor.notify_new_message)
    start_queue_worker_thread(processor)

    # 4. Auto-start WhatsApp Engine in background (non-blocking for instant GUI launch)
    threading.Thread(target=auto_start_engine, daemon=True).start()

    # 5. Kickstart all previously-linked sessions in background (non-blocking)
    threading.Thread(target=kickstart_all_sessions, daemon=True).start()

    # 6. Launch PyQt6 Desktop Application
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    def _on_app_exit():
        try:
            w_url = get_setting("waha_url", "http://localhost:3000")
            port = int(w_url.rstrip("/").split(":")[-1])
        except Exception:
            port = 3000
        WAHALauncher.stop_waha_engine(port=port)

    app.aboutToQuit.connect(_on_app_exit)

    window = MainWindow(queue_processor=processor)
    window.show()

    sys.exit(app.exec())

if __name__ == "__main__":
    main()
