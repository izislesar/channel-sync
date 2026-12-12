"""Read-only Telegram Bot API client. Offset persistence belongs to the caller."""

import http.client
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit


_CLOUD_LIMIT = 20 * 1024**2
_JSON_LIMIT = 32 * 1024**2
_TOO_LARGE = "Telegram cloud download limit is 20 MB; use a local Bot API server (--local)."


class TelegramError(RuntimeError):
    """Safe to log: no remote descriptions, token-bearing URLs or file paths."""

    def __init__(self, message: str, code: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token: str, api_base: str = "https://api.telegram.org",
                 local_root: Path | None = None, max_bytes: int = 2_000 * 1024**2):
        if not re.fullmatch(r"[a-zA-Z0-9_:-]+", token):
            raise ValueError("Invalid Telegram token")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("Invalid Telegram media limit")
        try:
            base = urlsplit(api_base)
            self._port = base.port
        except ValueError:
            raise ValueError("Invalid Telegram API base URL") from None
        if (not base.hostname or base.username is not None or base.query or base.fragment
                or base.scheme not in {"https", "http"}):
            raise ValueError("Invalid Telegram API base URL")
        if (base.scheme == "http" and base.hostname not in {"127.0.0.1", "::1", "localhost"}
                and (local_root is None or base.hostname == "api.telegram.org")):
            raise ValueError("Use HTTPS except for a trusted local Bot API server")
        self._base = base
        self._bot = f"bot{token}"
        if local_root is not None:
            try:
                local_root = local_root.resolve(strict=True)
                if local_root == local_root.parent or not local_root.is_dir():
                    raise ValueError
            except (OSError, ValueError, RuntimeError):
                raise ValueError("Use a dedicated mounted Telegram directory") from None
        self._root = local_root
        self._max_bytes = max_bytes

    @property
    def max_bytes(self) -> int:
        """Operator's configured limit; cloud downloads also have a 20 MB ceiling."""
        return self._max_bytes

    @contextmanager
    def _request(self, path: str, payload: dict | None = None):
        # A fresh http.client connection never follows redirects or forwards secrets.
        cls = http.client.HTTPSConnection if self._base.scheme == "https" else http.client.HTTPConnection
        conn = cls(self._base.hostname, self._port, timeout=60)
        try:
            target = self._base.path.rstrip("/") + "/" + path
            if payload is None:
                conn.request("GET", target)
            else:
                conn.request("POST", target, json.dumps(payload).encode(),
                             {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                if 300 <= response.status < 400:
                    raise TelegramError("Telegram redirect refused", response.status)
                yield response
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise TelegramError("Telegram request failed or response is invalid") from None
        finally:
            conn.close()

    def _call(self, method: str, **payload):
        with self._request(f"{self._bot}/{method}", payload) as response:
            status = response.status
            data = response.read(_JSON_LIMIT + 1)
            if len(data) > _JSON_LIMIT:
                raise TelegramError("Telegram response too large", status)
            try:
                reply = json.loads(data)
            except ValueError:
                raise TelegramError(f"Invalid Telegram response (HTTP {status})", status) from None
        if not isinstance(reply, dict):
            raise TelegramError("Invalid Telegram response")
        if status != 200 or reply.get("ok") is not True:
            code = reply.get("error_code")
            if type(code) is not int or not 400 <= code <= 599:
                code = status
            args = reply.get("parameters")
            retry = args.get("retry_after") if isinstance(args, dict) else None
            if type(retry) is not int or retry < 0:
                retry = None
            if method == "getFile" and (code == 413 or "too big" in str(reply.get("description")).lower()):
                raise TelegramError(_TOO_LARGE, code)
            hint = " (check for another poller or webhook)" if code == 409 else ""
            raise TelegramError(f"Telegram {method} failed ({code}){hint}", code, retry)
        return reply.get("result")

    def check_no_webhook(self) -> None:
        result = self._call("getWebhookInfo")
        if not isinstance(result, dict) or not isinstance(result.get("url"), str):
            raise TelegramError("Invalid Telegram webhook status")
        if result["url"]:
            raise TelegramError("Telegram webhook already configured; use a dedicated bot")

    def updates(self, offset: int | None) -> list[dict]:
        params = dict(timeout=30, limit=100, allowed_updates=["channel_post", "edited_channel_post"])
        if offset is not None:
            if type(offset) is not int or offset < 0:
                raise ValueError("Refusing invalid Telegram offset")
            params["offset"] = offset
        batch = self._call("getUpdates", **params)
        if not isinstance(batch, list) or not all(
            isinstance(u, dict) and type(u.get("update_id")) is int and u["update_id"] >= 0
            for u in batch
        ):
            raise TelegramError("Invalid Telegram updates")
        return batch

    def _check_size(self, size: int) -> None:
        if self._root is None and size > _CLOUD_LIMIT:
            raise TelegramError(_TOO_LARGE, 413)
        if size > self._max_bytes:
            raise TelegramError("Telegram file exceeds configured download limit", 413)

    @contextmanager
    def _source(self, path: str):
        if self._root is not None:
            # --local returns absolute paths inside a read-only Linux mount.
            # Walk with openat and O_NOFOLLOW to avoid symlink swaps during validation.
            parts = Path(path).relative_to(self._root).parts
            if not parts or ".." in parts:
                raise TelegramError("Disallowed Telegram local path")
            flags = os.O_RDONLY | os.O_NOFOLLOW
            with ExitStack() as stack:
                directory = os.open(self._root, flags | os.O_DIRECTORY)
                stack.callback(os.close, directory)
                for part in parts[:-1]:
                    directory = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
                    stack.callback(os.close, directory)
                fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory)
                stack.callback(os.close, fd)
                details = os.fstat(fd)
                if not stat.S_ISREG(details.st_mode):
                    raise TelegramError("Expected a regular Telegram media file")
                with os.fdopen(fd, "rb", closefd=False) as source:
                    yield source, details.st_size
            return

        if any(part in {"", ".", ".."} for part in path.split("/")) or ":" in path or "\\" in path:
            raise TelegramError("Invalid Telegram cloud file path; check local server settings")
        with self._request(f"file/{self._bot}/{quote(path)}") as source:
            if source.status != 200:
                raise TelegramError(f"Telegram download failed ({source.status})", source.status)
            yield source, source.length

    def download(self, file_id: str, dest: Path) -> None:
        """Stream to a private sibling file; publish only after a complete transfer."""
        info = self._call("getFile", file_id=file_id)
        if not isinstance(info, dict) or not isinstance(info.get("file_path"), str):
            raise TelegramError("Invalid Telegram file metadata")
        expected = info.get("file_size")
        if expected is not None:
            if type(expected) is not int or expected < 0:
                raise TelegramError("Invalid Telegram file size")
            self._check_size(expected)
        tmp = None
        try:
            with self._source(info["file_path"]) as (source, length):
                if length is not None:
                    self._check_size(length)
                    if expected is not None and expected != length:
                        raise TelegramError("Telegram file length mismatch")
                    expected = length
                with NamedTemporaryFile(dir=dest.parent, delete=False) as output:
                    tmp = Path(output.name)
                    size = 0
                    while chunk := source.read(256 * 1024):
                        size += len(chunk)
                        self._check_size(size)
                        output.write(chunk)
                    if expected is not None and size != expected:
                        raise TelegramError("Incomplete Telegram file")
                    output.flush()
                    os.fsync(output.fileno())
            tmp.replace(dest)
            tmp = None
        except (OSError, ValueError):
            raise TelegramError("Telegram media unavailable; check local mount and destination") from None
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
