"""One Telegram source, one durable delivery slot per (logical post, destination).

The inbox, scheduler and polling cursor share a SQLite transaction. Calls may
arrive on separate threads. No transaction spans a remote API request.
"""
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS source (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    chat INTEGER NOT NULL, next_id INTEGER, received REAL, epoch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS inbox (update_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS parts (
    message_id INTEGER PRIMARY KEY,
    key TEXT NOT NULL, update_id INTEGER NOT NULL, body TEXT NOT NULL, epoch INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS album ON parts(key, message_id);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL, target TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1, claimed_revision INTEGER,
    operator_skip INTEGER NOT NULL DEFAULT 0,
    remote_id TEXT, error TEXT, retry_at REAL NOT NULL,
    UNIQUE (key, target), UNIQUE (target, remote_id)
);
CREATE INDEX IF NOT EXISTS due ON jobs(status, retry_at, id);
"""
# Telegram may randomize update_id after seven days with no updates.
# Leave a day of margin for the provider's 24-hour delivery backlog.
_IDLE_RESET = 6 * 86400
_FINISH = {"pending", "published", "manual", "skipped", "unknown", "blocked", "failed"}
_REVIEW = {"unknown", "blocked", "failed", "manual"}


def _content(msg):
    # Telegram may signal edits that only change metadata (e.g. edit_date).
    return {k: v for k, v in msg.items() if k not in {
        "edit_date", "date", "chat", "author_signature", "from", "sender_chat",
        "sender_boost_count", "message_id", "media_group_id", "reply_markup",
    }}


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db

    def offset(self, *, now: float | None = None) -> int | None:
        """Pass the same clock as ingest when polling; omit it to inspect the saved cursor."""
        with self._db() as db:
            row = db.execute("SELECT next_id, received FROM source").fetchone()
            if not row or (now is not None and now - row["received"] >= _IDLE_RESET):
                return None
            return row["next_id"]

    def ingest(self, updates: list[dict], chat_id: int, targets: list[str], *,
               now: float, album_delay: float = 5) -> None:
        """Commit a complete poll result before acknowledging it with getUpdates."""
        if not updates:
            return
        with self._db(write=True) as db:
            db.execute("INSERT OR IGNORE INTO source(singleton, chat) VALUES(1, ?)", (chat_id,))
            source = db.execute("SELECT * FROM source").fetchone()
            if source["chat"] != chat_id:
                raise ValueError("use a separate database for a different source")
            offset, epoch = source["next_id"] or 0, source["epoch"]
            if source["received"] is not None and now - source["received"] >= _IDLE_RESET:
                db.execute("DELETE FROM inbox")
                offset, epoch = 0, epoch + 1
            for event in sorted(updates, key=lambda x: x["update_id"]):
                uid = event["update_id"]
                offset = max(offset, uid + 1)
                if not db.execute("INSERT OR IGNORE INTO inbox VALUES(?)", (uid,)).rowcount:
                    continue
                edit = "edited_channel_post" in event
                msg = event.get("edited_channel_post" if edit else "channel_post") or {}
                chat = msg.get("chat") or {}
                if chat.get("id") != chat_id or chat.get("type") != "channel":
                    continue
                mid = msg.get("message_id")
                if not isinstance(mid, int) or mid <= 0:
                    continue
                old = db.execute("SELECT * FROM parts WHERE message_id=?", (mid,)).fetchone()
                if edit:
                    if not old or (old["epoch"] == epoch and uid <= old["update_id"]):
                        continue
                    key = old["key"]
                    previous = json.loads(old["body"])
                    if msg.get("edit_date", now) < previous.get("edit_date", 0):
                        continue
                    db.execute("UPDATE parts SET update_id=?, body=?, epoch=? WHERE message_id=?",
                               (uid, json.dumps(msg), epoch, mid))
                    if _content(previous) == _content(msg):
                        continue
                else:
                    if old:
                        continue
                    album = msg.get("media_group_id")
                    key = f"{chat_id}:a:{album}" if album else f"{chat_id}:m:{mid}"
                    db.execute("INSERT INTO parts VALUES(?,?,?,?,?)",
                               (mid, key, uid, json.dumps(msg), epoch))

                due = now + album_delay if key.startswith(f"{chat_id}:a:") else now
                # A late album member is a revision, never a new standalone create.
                # Preserve ambiguous/blocked outcomes and the in-flight snapshot.
                changed = db.execute("""
                    UPDATE jobs SET revision=revision+1, retry_at=max(retry_at, ?),
                        attempts=CASE WHEN status='running' THEN attempts ELSE 0 END,
                        error=CASE WHEN status IN ('unknown','blocked') THEN error END,
                        status=CASE WHEN operator_skip OR status IN ('unknown','blocked','running')
                                    THEN status ELSE 'pending' END
                    WHERE key=?
                """, (due, key)).rowcount
                if not changed and not edit:
                    db.executemany("INSERT OR IGNORE INTO jobs(key,target,retry_at) VALUES(?,?,?)",
                                   [(key, target, due) for target in targets])
            db.execute("UPDATE source SET next_id=?, received=?, epoch=?", (offset, now, epoch))

    def claim(self, *, now: float) -> dict | None:
        """Return one immutable snapshot; the running marker commits before delivery."""
        with self._db(write=True) as db:
            row = db.execute("""
                SELECT * FROM jobs WHERE status='pending' AND retry_at<=?
                ORDER BY retry_at, id LIMIT 1
            """, (now,)).fetchone()
            if not row:
                return None
            db.execute("""UPDATE jobs SET status='running', attempts=attempts+1,
                          claimed_revision=revision, error=NULL WHERE id=?""", (row["id"],))
            parts = db.execute("SELECT body FROM parts WHERE key=? ORDER BY message_id", (row["key"],))
            return {
                "id": row["id"], "target": row["target"], "key": row["key"],
                "remote_id": row["remote_id"], "attempts": row["attempts"] + 1,
                "revision": row["revision"], "messages": [json.loads(p[0]) for p in parts],
            }

    def finish(self, job_id: int, status: str, *, remote_id: str | None = None,
               error: str | None = None, retry_at: float | None = None) -> None:
        if status not in _FINISH:
            raise ValueError("invalid delivery status")
        with self._db(write=True) as db:
            self._transition(db, job_id, status, remote_id, error, retry_at, operator=False)

    def resolve(self, job_id: int, outcome: str, remote_id: str | None = None) -> None:
        """Retry only after checking the destination. Never reopen confirmed jobs."""
        if outcome not in {"retry", "published", "skipped"}:
            raise ValueError("invalid resolution")
        if remote_id is not None and outcome != "published":
            raise ValueError("a remote ID is only valid for a published resolution")
        status = "pending" if outcome == "retry" else outcome
        with self._db(write=True) as db:
            self._transition(db, job_id, status, remote_id, None, None, operator=True)

    @staticmethod
    def _transition(db, job_id, status, remote_id, error, retry_at, *, operator):
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row or row["status"] not in (_REVIEW if operator else {"running"}):
            raise ValueError("job not found or invalid state transition")
        if remote_id is not None and (not remote_id.strip() or remote_id != remote_id.strip()):
            raise ValueError("invalid remote ID")
        if row["remote_id"] and remote_id and row["remote_id"] != remote_id:
            raise ValueError("cannot reassign a published remote ID")
        remote = remote_id or row["remote_id"]
        if status == "published" and not remote:
            raise ValueError("publishing requires a remote ID")
        changed = row["revision"] != row["claimed_revision"]
        attempts = 0 if changed or operator else row["attempts"]
        due = retry_at or 0
        if changed and status not in {"unknown", "blocked"} and not (operator and status == "skipped"):
            # A newer version arrived while sending. Preserve the remote ID from
            # this response so subsequent work edits rather than creates.
            status, error = "pending", None
            due = max(due, row["retry_at"])
        try:
            db.execute("""UPDATE jobs SET status=?, remote_id=?, error=?, retry_at=?,
                          attempts=?, operator_skip=? WHERE id=?""",
                       (status, remote, error, due, attempts, operator and status == "skipped", job_id))
        except sqlite3.IntegrityError:
            raise ValueError("remote ID is already mapped to a different source post") from None

    def recover(self) -> int:
        """Call at startup under the exclusive process lock, never as a timer."""
        with self._db(write=True) as db:
            return db.execute("""UPDATE jobs SET status='unknown',
                error='interrupted delivery; check destination before retry'
                WHERE status='running'""").rowcount

    def stats(self) -> dict:
        with self._db() as db:
            return dict(db.execute("SELECT status, count(*) FROM jobs GROUP BY status"))

    def jobs(self, status=None) -> list[dict]:
        with self._db() as db:
            rows = db.execute("""SELECT id,key,target,status,revision,attempts,remote_id,error,retry_at,operator_skip
                                 FROM jobs WHERE (? IS NULL OR status=?) ORDER BY id""", (status, status))
            return [dict(row) for row in rows]
