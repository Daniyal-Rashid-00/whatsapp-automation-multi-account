import base64
import os
import logging
import httpx
from typing import Dict, Any, Optional, List
from database import get_setting, get_ignored_labels_config
from vault import retrieve_secret

logger = logging.getLogger(__name__)

class WAHAClient:
    def __init__(self):
        pass

    def _get_headers(self) -> Dict[str, str]:
        key_ref = get_setting("waha_api_key_ref", "nexus_waha_key")
        api_key = retrieve_secret(key_ref) or ""
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["X-Api-Key"] = api_key
        return headers

    def _get_base_url(self) -> str:
        url = get_setting("waha_url", "http://localhost:3000").rstrip("/")
        if not url.startswith("http://") and not url.startswith("https://"):
            url = f"http://{url}"
        return url

    async def start_session(self, session: str = "default") -> bool:
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/start"
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(url, json={"session": session}, headers=self._get_headers())
                return resp.status_code == 200
        except Exception as e:
            logger.error(f"Failed to start session {session} at {url}: {e}")
            return False

    def sync_enabled_sessions_sync(self, enabled_sessions: List[str]) -> bool:
        """Informs the Node gateway which session names are currently enabled in SQLite."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/enabled"
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(url, json={"sessions": list(enabled_sessions)}, headers=self._get_headers())
                return resp.status_code == 200
        except Exception as e:
            logger.debug(f"Enabled sessions sync skipped ({url}): {e}")
            return False

    def repair_session_sync(self, session: str = "default", rollback: bool = False) -> Dict[str, Any]:
        """Requests live LevelDB repair / A/B backup rollback from the Node gateway."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/repair"
        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(
                    url,
                    json={"session": session, "rollback": bool(rollback)},
                    headers=self._get_headers(),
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
        started = 0
        for sname in eligible:
            try:
                with httpx.Client(timeout=25.0) as client:
                    resp = client.post(
                        f"{base_url}/api/sessions/start",
                        json={"session": sname, "scan_qr": False},
                        headers=self._get_headers(),
                    )
                    if resp.status_code == 200:
                        started += 1
            except Exception as e:
                logger.warning(f"Failed to start session [{sname}]: {e}")
        return started

    async def logout_session(self, session: str = "default") -> bool:
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/logout"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, json={"session": session}, headers=self._get_headers())
                return resp.status_code == 200
        except Exception as e:
            logger.error(f"Failed to logout session {session} at {url}: {e}")
            return False

    async def delete_session(self, session: str = "default") -> bool:
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/{session}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.delete(url, headers=self._get_headers())
                return resp.status_code == 200
        except Exception as e:
            logger.error(f"Failed to delete session {session} at {url}: {e}")
            return False

    async def reload_session(self, session: str = "default") -> bool:
        """Reloads the active WhatsApp Web browser tab to purge JS heap without logging out."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions/reload"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, json={"session": session}, headers=self._get_headers())
                return resp.status_code == 200
        except Exception as e:
            logger.error(f"Failed to reload tab for session {session} at {url}: {e}")
            return False

    async def send_text(self, chat_id: str, text: str, session: str = "default") -> bool:
        import asyncio
        base_url = self._get_base_url()
        url = f"{base_url}/api/sendText"
        payload = {
            "chatId": chat_id,
            "text": text,
            "session": session
        }
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(url, json=payload, headers=self._get_headers())
                    if resp.status_code in (200, 201):
                        logger.info(f"Successfully sent reply to {chat_id} via session [{session}]")
                        return True
                    logger.error(f"WAHA sendText failed to {url}: Status {resp.status_code} - {resp.text}")
                    return False
            except Exception as e:
                if attempt == 0:
                    await asyncio.sleep(2.0)
                else:
                    logger.error(f"WAHA sendText exception connecting to {url}: {e}")
                    return False
        return False

    async def send_file(self, chat_id: str, local_path: str, mime_type: str, filename: str, caption: str = "", session: str = "default", phone: str = "") -> bool:
        import asyncio
        base_url = self._get_base_url()
        url = f"{base_url}/api/sendFile"
        
        if not os.path.exists(local_path):
            logger.error(f"File not found for send_file: {local_path}")
            return False

        payload = {
            "chatId": chat_id,
            "filePath": local_path,
            "caption": caption,
            "session": session,
            "phone": phone
        }

        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    resp = await client.post(url, json=payload, headers=self._get_headers())
                    if resp.status_code in (200, 201):
                        logger.info(f"Successfully sent file attachment {filename} to {chat_id} via session [{session}]")
                        return True
                    logger.error(f"WAHA sendFile failed to {url}: Status {resp.status_code} - {resp.text}")
                    return False
            except Exception as e:
                if attempt == 0:
                    await asyncio.sleep(2.0)
                else:
                    logger.error(f"WAHA sendFile exception connecting to {url}: {e}")
                    return False
        return False

    async def get_all_sessions(self) -> List[Dict[str, Any]]:
        base_url = self._get_base_url()
        url = f"{base_url}/api/sessions"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(url, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                return []
        except Exception:
            return []

    async def get_unread_messages(self, session: str = "all", max_hours: float = 24.0) -> List[Dict[str, Any]]:
        """
        Fetches unread customer messages across active WhatsApp sessions within max_hours.
        """
        base_url = self._get_base_url()
        url = f"{base_url}/api/unread-messages?session={session}&maxHours={max_hours}"
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(url, headers=self._get_headers())
                if resp.status_code == 200:
                    data = resp.json()
                    return data.get("messages", [])
                logger.warning(f"Failed to fetch unread messages: {resp.status_code} - {resp.text}")
                return []
        except Exception as e:
            logger.error(f"Exception fetching unread messages from {url}: {e}")
            return []

    def _build_ignored_labels_payload(
        self,
        enabled: Optional[bool] = None,
        labels: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        db_enabled, db_labels = get_ignored_labels_config()
        return {
            "enabled": db_enabled if enabled is None else bool(enabled),
            "labels": db_labels if labels is None else [str(x).strip() for x in labels if str(x).strip()],
        }

    def sync_ignored_labels_sync(
        self,
        enabled: Optional[bool] = None,
        labels: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """Synchronously pushes ignored WhatsApp label configuration to the Node gateway."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/ignored-labels"
        payload = self._build_ignored_labels_payload(enabled=enabled, labels=labels)
        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.post(url, json=payload, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                return {"success": False, "error": f"HTTP {resp.status_code}"}
        except Exception as e:
            logger.debug(f"Ignored labels sync skipped/offline ({url}): {e}")
            return {"success": False, "error": str(e)}

    async def sync_ignored_labels(
        self,
        enabled: Optional[bool] = None,
        labels: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """Asynchronously pushes ignored WhatsApp label configuration to the Node gateway."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/ignored-labels"
        payload = self._build_ignored_labels_payload(enabled=enabled, labels=labels)
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(url, json=payload, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                return {"success": False, "error": f"HTTP {resp.status_code}"}
        except Exception as e:
            logger.debug(f"Ignored labels async sync skipped/offline ({url}): {e}")
            return {"success": False, "error": str(e)}

    def get_labels_sync(self, session: str = "default") -> List[Dict[str, Any]]:
        """Fetches WhatsApp Business labels for a connected session synchronously."""
        base_url = self._get_base_url()
        url = f"{base_url}/api/labels?session={session}"
        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.get(url, headers=self._get_headers())
                if resp.status_code == 200:
                    data = resp.json()
                    return data if isinstance(data, list) else []
        except Exception as e:
            logger.debug(f"Could not fetch labels for [{session}]: {e}")
        return []
