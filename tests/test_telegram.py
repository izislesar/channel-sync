"""Protocol tests against a loopback-only fake Bot API; no Telegram account needed."""

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from queue import Queue

from channel_sync.telegram import Telegram, TelegramError


TOKEN = "123:secret_Test"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.respond(json.loads(body))

    def do_GET(self):
        self.respond(None)

    def respond(self, payload):
        self.server.requests.append((self.path, payload))
        status, body, headers = self.server.replies.get_nowait()
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


class TelegramTests(unittest.TestCase):
    def setUp(self):
        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.requests = server.requests = []
        self.replies = server.replies = Queue()
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.tg = Telegram(TOKEN, self.base)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dest = self.root / "media.bin"

    def ok(self, result):
        self.replies.put((200, json.dumps({"ok": True, "result": result}).encode(), {}))

    def test_long_poll_acknowledges_only_supplied_offset(self):
        batch = [{"update_id": 41, "channel_post": {"message_id": 1}}]
        self.ok(batch)
        self.ok([])
        self.assertEqual(self.tg.updates(None), batch)
        self.assertEqual(self.tg.updates(42), [])
        path, params = self.requests[0]
        self.assertEqual(path, f"/bot{TOKEN}/getUpdates")
        self.assertNotIn("offset", params)
        self.assertGreater(params["timeout"], 0)
        self.assertCountEqual(params["allowed_updates"], ["channel_post", "edited_channel_post"])
        self.assertEqual(self.requests[1], (path, dict(params, offset=42)))
        with self.assertRaises(ValueError):
            self.tg.updates(-1)

    def test_does_not_remove_existing_webhook(self):
        self.ok({"url": ""})
        self.assertIsNone(self.tg.check_no_webhook())
        self.ok({"url": "https://example.invalid/" + TOKEN})
        with self.assertRaisesRegex(TelegramError, "webhook") as err:
            self.tg.check_no_webhook()
        self.assertNotIn(TOKEN, str(err.exception))
        self.assertEqual(self.requests, [(f"/bot{TOKEN}/getWebhookInfo", {})] * 2)

    def test_bad_reply_cannot_acknowledge_malformed_batch(self):
        for result in ({}, [1], [{"update_id": True}], [{"update_id": 20}, {}]):
            self.ok(result)
            with self.assertRaises(TelegramError):
                self.tg.updates(None)
        self.ok({})
        with self.assertRaises(TelegramError):
            self.tg.check_no_webhook()

    def test_redacts_api_errors_but_preserves_retry_hint(self):
        reply = {"ok": False, "error_code": 429, "description": TOKEN,
                 "parameters": {"retry_after": 15}}
        self.replies.put((429, json.dumps(reply).encode(), {}))
        with self.assertRaises(TelegramError) as err:
            self.tg.updates(None)
        self.assertEqual(err.exception.code, 429)
        self.assertEqual(err.exception.retry_after, 15)
        self.assertNotIn(TOKEN, str(err.exception))

    def test_does_not_follow_redirects(self):
        self.replies.put((302, TOKEN.encode(), {"Location": self.base + "/trap"}))
        self.ok([])
        with self.assertRaises(TelegramError) as err:
            self.tg.updates(None)
        self.assertNotIn(TOKEN, str(err.exception))
        self.assertEqual(len(self.requests), 1)


    def test_downloads_media_with_getfile_then_atomically_replaces(self):
        self.dest.write_bytes(b"old")
        self.ok({"file_path": "photos/photo_7.jpg", "file_size": 5})
        self.replies.put((200, b"photo", {"Content-Length": "5"}))
        self.assertIsNone(self.tg.download("abc", self.dest))
        self.assertEqual(self.requests, [
            (f"/bot{TOKEN}/getFile", {"file_id": "abc"}),
            (f"/file/bot{TOKEN}/photos/photo_7.jpg", None),
        ])
        self.assertEqual(self.dest.read_bytes(), b"photo")
        self.assertEqual(list(self.root.iterdir()), [self.dest])

    def test_size_cap_is_enforced_even_without_known_size(self):
        tg = Telegram(TOKEN, self.base, max_bytes=4)
        self.dest.write_bytes(b"old")
        self.ok({"file_path": "photos/x"})
        self.replies.put((200, b"large", {}))
        with self.assertRaises(TelegramError):
            tg.download("abc", self.dest)
        self.assertEqual(self.dest.read_bytes(), b"old")
        self.assertEqual(list(self.root.iterdir()), [self.dest])

    def test_truncated_or_redirected_file_never_overwrites_or_leaks(self):
        self.dest.write_bytes(b"old")
        for status, headers in ((200, {"Content-Length": "100"}), (302, {"Location": "/leak"}),
                                (404, {}), (200, {})):
            self.ok({"file_path": "photos/x", "file_size": 50})
            self.replies.put((status, TOKEN.encode(), headers))
            with self.assertRaises(TelegramError) as err:
                self.tg.download("abc", self.dest)
            self.assertNotIn(TOKEN, str(err.exception))
            self.assertEqual(self.dest.read_bytes(), b"old")
            self.assertEqual(list(self.root.iterdir()), [self.dest])
        self.assertEqual(len(self.requests), 8)

    def test_cloud_limit_has_an_actionable_error(self):
        self.ok({"file_path": "videos/x", "file_size": 20 * 1024**2 + 1})
        error = {"ok": False, "error_code": 400, "description": "Bad Request: file is too big"}
        self.replies.put((400, json.dumps(error).encode(), {}))
        for _ in range(2):
            with self.assertRaisesRegex(TelegramError, "20 MB.*local"):
                self.tg.download("abc", self.dest)
        self.assertFalse(self.dest.exists())

    def test_never_uses_untrusted_urls_or_local_paths_in_cloud_mode(self):
        for path in (str(self.root / "private"), "../private", "https://example.invalid/x",
                     "//example.invalid", "media/../private", ""):
            self.ok({"file_path": path})
            with self.assertRaises(TelegramError):
                self.tg.download("abc", self.dest)
        self.assertFalse(self.dest.exists())

    def test_local_server_reads_only_regular_files_beneath_root(self):
        store = self.root / "mounted"
        video = store / TOKEN / "videos" / "sample.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"hello")
        tg = Telegram(TOKEN, self.base, local_root=store, max_bytes=5)
        self.ok({"file_path": str(video)})
        tg.download("abc", self.dest)
        self.assertEqual(self.dest.read_bytes(), b"hello")
        self.assertEqual(len(self.requests), 1)
        private = self.root / "private"
        private.write_bytes(b"foo")
        (store / "link").symlink_to(self.root, target_is_directory=True)
        (store / "file-link").symlink_to(private)
        for path in (private, store / ".." / "private", store / "link" / "private",
                     store / "file-link", video.parent):
            self.ok({"file_path": str(path)})
            with self.assertRaises(TelegramError) as err:
                tg.download("abc", self.dest)
            self.assertNotIn(TOKEN, str(err.exception))
            self.assertEqual(self.dest.read_bytes(), b"hello")
        video.write_bytes(b"toolarge")
        self.ok({"file_path": str(video)})
        with self.assertRaises(TelegramError):
            tg.download("abc", self.dest)
        self.assertEqual(self.dest.read_bytes(), b"hello")

    def test_ceiling_is_configured_separately_from_cloud_limit_and_read_only(self):
        cap = 300 * 1024**2
        tg = Telegram(TOKEN, self.base, max_bytes=cap)
        self.assertEqual(tg.max_bytes, cap)
        with self.assertRaises(AttributeError):
            tg.max_bytes = 3

    def test_misconfigured_mount_cannot_expose_entire_filesystem(self):
        with self.assertRaises(ValueError):
            Telegram(TOKEN, self.base, local_root=Path("/"))

    def test_malformed_base_never_exposes_secrets_in_errors(self):
        for base in ("http://api.telegram.org", "https://api.telegram.org:" + TOKEN,
                     "https://[" + TOKEN + "]", "https://user:pass@example.com"):
            with self.assertRaises(ValueError) as err:
                Telegram(TOKEN, base)
            self.assertNotIn(TOKEN, str(err.exception))

    def test_oversized_download_reports_permanent_failure(self):
        self.ok({"file_path": "videos/x", "file_size": 1024})
        with self.assertRaises(TelegramError) as err:
            Telegram(TOKEN, self.base, max_bytes=100).download("abc", self.dest)
        self.assertEqual(err.exception.code, 413)
