import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPDATE = {
    "update_id": 25,
    "channel_post": {"message_id": 12, "chat": {"type": "channel", "id": -10012},
                     "text": "Полный тест без публикации"},
}

class FixtureAPI(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.respond(body)
    def do_GET(self):
        self.respond({})
    def respond(self, body):
        method = self.path.rsplit("/", 1)[-1]
        if method=="getWebhookInfo":
            result = {"url": ""}
        elif method=="getUpdates":
            if body.get("offset") not in (None, 0):
                self.server.offsets.append(body["offset"])
                time.sleep(0.04)
                result = []
            else:
                result = [UPDATE]
        else:
            self.send_error(404)
            return
        data = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

class CLITests(unittest.TestCase):
    def test_ingest_cursor_and_offline_vk_package(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            server=ThreadingHTTPServer(("127.0.0.1",0), FixtureAPI)
            server.offsets=[]
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            base=[sys.executable,"-m","channel_sync.app","--data",str(root)]
            env={**os.environ,"TG_CHANNEL_ID":"-10012","TG_BOT_TOKEN":"123:fixture",
                 "TG_API_BASE":f"http://127.0.0.1:{server.server_port}","SYNC_TARGETS":"vk"}
            proc=subprocess.Popen(base+["run","--live"],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                deadline=time.monotonic()+8
                while time.monotonic()<deadline and proc.poll() is None:
                    if list(root.glob("export/vk/*/metadata.json")) and server.offsets:
                        break
                    time.sleep(0.05)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    out,err=proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    raise
                server.shutdown()
                server.server_close()
            self.assertEqual(proc.returncode,0,err.decode(errors="replace"))
            self.assertIn(26,server.offsets,err.decode(errors="replace"))
            packs=list(root.glob("export/vk/*/text.txt"))
            self.assertEqual(len(packs),1)
            self.assertEqual(packs[0].read_text().strip(),"Полный тест без публикации")
            status=subprocess.check_output(base+["status"],text=True)
            self.assertEqual(json.loads(status)["jobs"]["manual"],1)
