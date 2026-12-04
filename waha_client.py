import asyncio
import base64
import logging
import os
from typing import Dict, Any, Optional, List

import httpx

from database import get_setting, get_ignored_labels_config
from vault import retrieve_secret

logger = logging.getLogger(__name__)


class WAHAClient:
    """Pooled HTTP client wrapper for communicating with the local Node WhatsApp Web Engine."""

    def __init__(self):
        self._sync_client: Optional[httpx.Client] = None
        self._async_client: Optional[httpx.AsyncClient] = None
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_headers(self) -> Dict[str, str]:
        key_ref = get_setting("waha_api_key_ref", "nexus_waha_key")
        api_key = retrieve_secret(key_ref) or ""
        headers = {"Content-Type": "application/json"}
        if api_key.strip():
            headers["X-Api-Key"] = api_key.strip()
        return headers

    def _get_base_url(self) -> str:
        url = get_setting("waha_url", "http://localhost:3000").rstrip("/")
        if not url.startswith("http://") and not url.startswith("https://"):
            url = f"http://{url}"
        return url

    def _get_sync_client(self, timeout: float = 25.0) -> httpx.Client:
        if self._sync_client is None or getattr(self._sync_client, "is_closed", False):
            self._sync_client = httpx.Client(
                timeout=timeout,
                limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            )
        return self._sync_client

    def _get_async_client(self, timeout: float = 25.0) -> httpx.AsyncClient:
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if (
            self._async_client is None
            or getattr(self._async_client, "is_closed", False)
            or (self._async_loop is not None and current_loop is not None and self._async_loop is not current_loop)
        ):
            self._async_client = httpx.AsyncClient(
                timeout=timeout,
                limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            )
            self._async_loop = current_loop
        return self._async_client

    async def start_session(self, session: str = "default") -> bool:
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/start"
        try:
            client = self._get_async_client()
            resp = await client.post(url, json={"session": session}, headers=self._get_headers(), timeout=25.0)
            return resp.status_code == 200
        except Exception as e:
            logger.error(f"Failed to start session {session} at {url}: {e}")
            return False

    def sync_enabled_sessions_sync(self, enabled_sessions: List[str]) -> bool:
        """Informs the Node gateway which session names are currently enabled in SQLite."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/enabled"
        try:
            client = self._get_sync_client()
            resp = client.post(url, json={"sessions": list(enabled_sessions)}, headers=self._get_headers(), timeout=5.0)
            return resp.status_code == 200
        except Exception as e:
            logger.debug(f"Enabled sessions sync skipped ({url}): {e}")
            return False

    def repair_session_sync(self, session: str = "default", rollback: bool = False) -> Dict[str, Any]:
        """Requests live LevelDB repair / A/B backup rollback from the Node gateway."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/repair"
        try:
            client = self._get_sync_client()
            resp = client.post(
                url,
                json={"session": session, "rollback": bool(rollback)},
                headers=self._get_headers(),
                timeout=30.0,
            )
            if resp.status_code == 200:
                return resp.json()
            return {"status": "ERROR", "error": f"HTTP {resp.status_code}"}
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}

    def start_enabled_sessions_sync(
        self,
        accounts: List[Dict[str, Any]],
        require_linked: bool = False,
    ) -> int:
        """Syncs labels & enabled session filter, then triggers sequential startup for eligible accounts."""
        self.sync_ignored_labels_sync()
        eligible = []
        for acc in accounts:
            if acc.get("is_enabled", 1) != 1:
                continue
            if require_linked and not acc.get("phone_number", ""):
                continue
            eligible.append(acc["session_name"])

        self.sync_enabled_sessions_sync(eligible)
        base_url = self._get_base_url()
        client = self._get_sync_client()
        started = 0
        for sname in eligible:
            try:
                resp = client.post(
                    f"{base_url}/api/sessions/start",
                    json={"session": sname, "scan_qr": False},
                    headers=self._get_headers(),
                    timeout=25.0,
                )
                if resp.status_code == 200:
                    started += 1
            except Exception as e:
                logger.warning(f"Failed to start session [{sname}]: {e}")
        return started

    def get_sessions_sync(self) -> List[Dict[str, Any]]:
        """Fetches live session states from the local Node gateway."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions"
        try:
            client = self._get_sync_client()
            resp = client.get(url, headers=self._get_headers(), timeout=5.0)
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, list) else []
        except Exception as e:
            logger.debug(f"Live session list fetch skipped ({url}): {e}")
        return []

    async def send_text(self, chat_id: str, text: str, session: str = "default") -> bool:
        base_url = self._get_base_url()
        url = f"{base_url}/api/sendText"
        payload = {
            "chatId": chat_id,
            "text": text,
            "session": session,
        }
        try:
            client = self._get_async_client()
            resp = await client.post(url, json=payload, headers=self._get_headers(), timeout=20.0)
            if resp.status_code in (200, 201):
                logger.info(f"Text sent to {chat_id} via session [{session}]")
                return True
            logger.error(f"Gateway sendText failed [{resp.status_code}]: {resp.text}")
            return False
        except Exception as e:
            logger.error(f"Exception during send_text via {url}: {e}")
            return False

    async def send_file(
        self,
        chat_id: str,
        local_path: str,
        mime_type: str,
        filename: str,
        caption: str = "",
        session: str = "default",
        phone: str = "",
    ) -> bool:
        if not os.path.exists(local_path):
            logger.error(f"Attachment file missing on disk: {local_path}")
            return False

        base_url = self._get_base_url()
        url = f"{base_url}/api/sendFile"

        with open(local_path, "rb") as f:
            b64_data = base64.b64encode(f.read()).decode("utf-8")

        payload = {
            "chatId": chat_id,
            "file": {
                "mimetype": mime_type,
                "filename": filename,
                "data": b64_data,
            },
            "caption": caption,
            "session": session,
        }
        if phone:
            payload["phone"] = phone

        try:
            client = self._get_async_client()
            resp = await client.post(url, json=payload, headers=self._get_headers(), timeout=60.0)
            if resp.status_code in (200, 201):
                logger.info(f"Media '{filename}' sent to {chat_id} via session [{session}]")
                return True
            logger.error(f"Gateway sendFile failed [{resp.status_code}]: {resp.text}")
            return False
        except Exception as e:
            logger.error(f"Exception during send_file via {url}: {e}")
            return False

    async def get_session_status(self, session: str = "default") -> str:
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions"
        try:
            client = self._get_async_client()
            resp = await client.get(url, headers=self._get_headers(), timeout=10.0)
            if resp.status_code == 200:
                sessions = resp.json()
                for s in sessions:
                    if isinstance(s, dict) and (s.get("name") == session or s.get("session") == session):
                        return s.get("status", "UNKNOWN")
            return "STOPPED"
        except Exception:
            return "UNKNOWN"

    async def get_unread_messages(self, session: str = "all", max_hours: float = 0.0) -> List[Dict[str, Any]]:
        base_url = self._get_base_url()
        url = f"{base_url}/api/unread-messages"
        params = {"session": session, "maxHours": str(max_hours)}
        try:
            client = self._get_async_client()
            resp = await client.get(url, params=params, headers=self._get_headers(), timeout=30.0)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("success"):
                    return data.get("messages", [])
            return []
        except Exception as e:
            logger.error(f"Error fetching unread messages from {url}: {e}")
            return []

    def reload_session_sync(self, session: str = "default") -> bool:
        """Synchronously reloads the active WhatsApp Web tab for the given session."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/reload"
        try:
            client = self._get_sync_client()
            resp = client.post(url, json={"session": session}, headers=self._get_headers(), timeout=15.0)
            return resp.status_code == 200
        except Exception as e:
            logger.error(f"Error reloading session [{session}]: {e}")
            return False

    async def reload_session(self, session: str = "default") -> bool:
        """Asynchronously reloads the active WhatsApp Web tab for the given session."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/reload"
        try:
            client = self._get_async_client()
            resp = await client.post(url, json={"session": session}, headers=self._get_headers(), timeout=15.0)
            return resp.status_code == 200
        except Exception as e:
            logger.error(f"Error reloading session [{session}]: {e}")
            return False

    def _build_ignored_labels_payload(
        self,
        enabled: Optional[bool] = None,
        labels: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        db_enabled, db_labels = get_ignored_labels_config()
        return {
            "enabled": db_enabled if enabled is None else bool(enabled),
            "labels": db_labels if labels is None else [str(x).strip() for x in labels if str(x).strip()],
        }

    def sync_ignored_labels_sync(
        self,
        enabled: Optional[bool] = None,
        labels: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        base_url = self._get_base_url()
        url = f"{base_url}/api/ignored-labels"
        payload = self._build_ignored_labels_payload(enabled=enabled, labels=labels)
        try:
            client = self._get_sync_client()
            resp = client.post(url, json=payload, headers=self._get_headers(), timeout=8.0)
            if resp.status_code == 200:
                return resp.json()
            return {"success": False, "error": f"HTTP {resp.status_code}"}
        except Exception as e:
            logger.debug(f"Ignored labels sync skipped/offline ({url}): {e}")
            return {"success": False, "error": str(e)}

    async def sync_ignored_labels(
        self,
        enabled: Optional[bool] = None,
        labels: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        base_url = self._get_base_url()
        url = f"{base_url}/api/ignored-labels"
        payload = self._build_ignored_labels_payload(enabled=enabled, labels=labels)
        try:
            client = self._get_async_client()
            resp = await client.post(url, json=payload, headers=self._get_headers(), timeout=8.0)
            if resp.status_code == 200:
                return resp.json()
            return {"success": False, "error": f"HTTP {resp.status_code}"}
        except Exception as e:
            logger.debug(f"Ignored labels async sync skipped/offline ({url}): {e}")
            return {"success": False, "error": str(e)}

    def get_labels_sync(self, session: str = "default") -> List[Dict[str, Any]]:
        base_url = self._get_base_url()
        url = f"{base_url}/api/labels?session={session}"
        try:
            client = self._get_sync_client()
            resp = client.get(url, headers=self._get_headers(), timeout=8.0)
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, list) else []
        except Exception as e:
            logger.debug(f"Could not fetch labels for [{session}]: {e}")
        return []
