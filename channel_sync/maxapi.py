"""Small MAX Bot API client. Only the durable queue decides when to retry."""

from __future__ import annotations

import http.client
import json
import mimetypes
import os
import re
import secrets
import ssl
from contextlib import closing
from itertools import chain
from pathlib import Path
from urllib.parse import urlencode, urlsplit

# Only accept HTTPS upload endpoints on MAX's documented CDN domains. No redirects.
_UPLOAD_HOST = re.compile(r"(?:[a-z0-9-]+\.)+(?:oneme\.ru|okcdn\.ru|max\.ru)(?::443)?", re.ASCII | re.I)
_RESPONSE_LIMIT = 1024 * 1024


class DeliveryError(Exception):
    """Sanitized failure. 'unknown' requires reconciliation before resending."""

    def __init__(self, kind: str, message: str = "MAX delivery error", retry_after: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


def _request(method, url, body, headers, *, creating=False) -> dict:
    # A transport error after POST /messages can mean the post was already
    # published. Repeating an upload or updating the same mid is safe instead.
    uncertain = "unknown" if creating else "retry"
    try:
        dest = urlsplit(url)
        path = dest.path or "/"
        if dest.query:
            path += "?" + dest.query
        with closing(http.client.HTTPSConnection(dest.hostname, dest.port, timeout=90)) as conn:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            status = response.status
            if status in (401, 403):
                raise DeliveryError("blocked", "MAX authentication or permission denied")
            if status == 429:
                value = response.getheader("Retry-After") or ""
                delay = int(value) if re.fullmatch(r"[0-9]{1,9}", value) else None
                raise DeliveryError("retry", "MAX rate limit", delay)
            if 300 <= status < 400:
                raise DeliveryError("blocked", "Unexpected MAX redirect")
            raw = response.read(_RESPONSE_LIMIT + 1)
    except ssl.SSLCertVerificationError:
        raise DeliveryError("blocked", "MAX TLS certificate verification failed") from None
    except (OSError, http.client.HTTPException, ValueError):
        # Exception messages may contain the signed URL or Authorization header.
        raise DeliveryError(uncertain, "MAX connection failed") from None

    if len(raw) > _RESPONSE_LIMIT:
        raise DeliveryError(uncertain, "Oversized MAX response")
    if status == 200 and raw.strip() == b"<retval>1</retval>":
        return {"retval": 1}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None
    code = data.get("code") if isinstance(data, dict) else None
    if code == "attachment.not.ready":
        raise DeliveryError("retry", "MAX attachment still processing")
    if status >= 500 or status == 408:
        raise DeliveryError(uncertain, "MAX server error")
    if code == "chat.denied":
        raise DeliveryError("blocked", "MAX channel permission denied")
    if status >= 400 or code or (isinstance(data, dict) and data.get("success") is False):
        raise DeliveryError("failed", f"MAX request rejected (HTTP {status})")
    if not isinstance(data, dict):
        raise DeliveryError(uncertain, "Invalid MAX response")
    return data


def _upload_file(url: str, path: Path) -> dict:
    try:
        dest = urlsplit(url) if isinstance(url, str) else None
    except ValueError:
        dest = None
    if (not dest or dest.scheme != "https" or not _UPLOAD_HOST.fullmatch(dest.netloc)
            or dest.fragment or not url.isascii() or any(ord(c) <= 32 for c in url)):
        raise DeliveryError("blocked", "Untrusted MAX upload URL")

    boundary = secrets.token_hex(24)
    name = re.sub(r'[^A-Za-z0-9_.-]', '_', path.name)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    start = (
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="data"; filename="{name}"\r\n'
        f'Content-Type: {mime}\r\n\r\n'
    ).encode()
    end = f"\r\n--{boundary}--\r\n".encode()
    try:
        with path.open("rb") as src:
            length = len(start) + os.fstat(src.fileno()).st_size + len(end)
            # Signed URL authorizes this upload. Never forward the bot secret.
            headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
                       "Content-Length": str(length)}
            body = chain([start], iter(lambda: src.read(128 * 1024), b""), [end])
            return _request("POST", url, body, headers)
    except OSError:
        raise DeliveryError("failed", "Cannot read staged media") from None


class MaxAPI:
    def __init__(self, token: str, chat_id: int, *, base="https://platform-api2.max.ru"):
        if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/?", base):
            raise ValueError("MAX base must be an HTTPS origin")
        if not token or not token.isascii() or not token.isprintable():
            raise ValueError("Invalid MAX bot token")
        if type(chat_id) is not int or not chat_id or not -(2**63) <= chat_id < 2**63:
            raise ValueError("Invalid MAX channel ID")
        self._base = base.rstrip("/")
        self._auth = {"Authorization": token}
        self._chat_id = chat_id

    def check_channel(self) -> None:
        """Reject group chats, dialogs, mismatches and inactive memberships."""
        data = _request("GET", f"{self._base}/chats/{self._chat_id}", None, self._auth)
        if (type(data.get("chat_id")) is not int or data["chat_id"] != self._chat_id
                or data.get("type") != "channel" or data.get("status") != "active"):
            raise DeliveryError("blocked", "MAX destination is not the expected active channel")

    def check_post(self, mid: str) -> None:
        """Check an operator-supplied ID before binding future edits to it."""
        if not isinstance(mid, str) or not re.fullmatch(r"(?:mid\.)?[A-Za-z0-9_-]+", mid):
            raise DeliveryError("blocked", "Invalid MAX message ID")
        data = _request("GET", f"{self._base}/messages/{mid}", None, self._auth)
        recipient = data.get("recipient")
        body = data.get("body")
        if (not isinstance(recipient, dict) or type(recipient.get("chat_id")) is not int
                or recipient["chat_id"] != self._chat_id or recipient.get("chat_type") != "channel"
                or recipient.get("post_id") is not None
                or not isinstance(body, dict) or body.get("mid") != mid):
            raise DeliveryError("blocked", "MAX post does not match the expected channel and ID")

    def upload(self, kind: str, path: Path) -> dict:
        if kind not in ("image", "video", "audio", "file"):
            raise DeliveryError("failed", "Unsupported MAX media type")
        init = _request("POST", f"{self._base}/uploads?type={kind}", None, self._auth)
        result = _upload_file(init.get("url"), path)
        # Each upload type has a different token source in MAX's API.
        if kind in ("video", "audio"):
            if result.get("retval") not in (1, "1"):
                raise DeliveryError("retry", "MAX media upload incomplete")
            token = init.get("token")
        elif kind == "image":
            photos = result.get("photos")
            photo = next(iter(photos.values())) if isinstance(photos, dict) and len(photos) == 1 else None
            token = photo.get("token") if isinstance(photo, dict) else None
        else:
            token = result.get("token")
        if not isinstance(token, str) or not token:
            raise DeliveryError("retry", "Missing MAX media token")
        return {"type": kind, "payload": {"token": token}}

    def _send(self, html, attachments, mid=None):
        creating = mid is None
        params = {"chat_id": self._chat_id} if creating else {"message_id": mid}
        url = f"{self._base}/messages?{urlencode(params)}"
        body = json.dumps({"text": html, "format": "html", "attachments": attachments},
                          ensure_ascii=False).encode("utf-8")
        headers = {**self._auth, "Content-Type": "application/json"}
        data = _request("POST" if creating else "PUT", url, body, headers, creating=creating)
        if not creating:
            if data.get("success") is not True:
                raise DeliveryError("retry", "Unconfirmed MAX edit")
            return mid
        try:
            new_mid = data["message"]["body"]["mid"]
        except (KeyError, TypeError):
            new_mid = None
        if not isinstance(new_mid, str) or not new_mid:
            raise DeliveryError("unknown", "Unconfirmed MAX publication")
        return new_mid

    def publish(self, html: str, attachments: list[dict]) -> str:
        return self._send(html, attachments)

    def edit(self, mid: str, html: str, attachments: list[dict]) -> str:
        if not mid:
            raise DeliveryError("failed", "Missing MAX post identifier")
        return self._send(html, attachments, mid)
