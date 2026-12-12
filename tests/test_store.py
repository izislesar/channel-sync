"""Contract tests using a real SQLite file and a deterministic scheduler clock."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from channel_sync.store import Store


CHAT = -1001234567890


def update(uid, mid=1, text="открытие", *, album=None, edit=False, chat=CHAT):
    msg = {"chat": {"type": "channel", "id": chat}, "message_id": mid, "text": text}
    if album:
        msg["media_group_id"] = album
    if edit:
        msg["edit_date"] = uid
    return {"update_id": uid, "edited_channel_post" if edit else "channel_post": msg}


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "nested" / "state.sqlite"
        self.store = Store(self.path)

    def put(self, *batch, now=10, targets=("max",)):
        self.store.ingest(list(batch), CHAT, list(targets), now=now)

    def test_ingest_cursor_and_deliveries_are_durable_and_filtered(self):
        self.assertIsNone(self.store.offset())
        self.put(update(3), update(4, chat=-1009), {"update_id": 5, "message": {}},
                 targets=("max", "vk", "max"))
        db = Store(self.path)
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        self.assertEqual(db.offset(), 6)
        self.assertEqual(db.stats(), {"pending": 2})
        self.assertEqual({j["target"] for j in db.jobs()}, {"max", "vk"})
        self.assertNotIn("открытие", str(db.jobs()))
        self.assertEqual(db.claim(now=10)["messages"], [update(3)["channel_post"]])

    def test_invalid_batch_rolls_back_both_cursor_and_post(self):
        self.put({"update_id": 2})
        with self.assertRaises((ValueError, KeyError, TypeError)):
            self.put(update(3), update(4, mid=2, text=object()))
        self.assertEqual(self.store.offset(), 3)
        self.assertEqual(self.store.jobs(), [])
        self.put(update(3))
        self.assertIsNotNone(self.store.claim(now=10))

    def test_single_source_database_cannot_be_rebound(self):
        self.put(update(1))
        with self.assertRaises(ValueError):
            self.store.ingest([update(2, chat=-99)], -99, ["max"], now=20)
        self.assertEqual(self.store.offset(), 2)

    def test_replays_never_reactivate_or_expand_deliveries(self):
        self.put(update(20))
        j = self.store.claim(now=10)
        self.store.finish(j["id"], "published", remote_id="mx1")
        self.put(update(20), update(21), update(22, edit=True), targets=("max", "vk"))
        self.assertEqual(self.store.stats(), {"published": 1})
        self.assertEqual(self.store.offset(), 23)
        self.put(update(20))
        self.assertEqual(self.store.offset(), 23)
        self.put(update(23, mid=2))
        self.assertIsNone(self.store.claim(now=10)["remote_id"])

    def test_unseen_edit_ignored_known_edit_updates_remote_only(self):
        self.put(update(10, edit=True))
        self.assertIsNone(self.store.claim(now=100))
        self.put(update(11, mid=2))
        j = self.store.claim(now=10)
        self.store.finish(j["id"], "published", remote_id="mx2")
        self.put(update(12, 2, "правка", edit=True), targets=("max", "vk"))
        edited = self.store.claim(now=10)
        self.assertEqual(edited["remote_id"], "mx2")
        self.assertEqual(edited["key"], j["key"])
        self.assertEqual(edited["messages"][0]["text"], "правка")
        self.assertEqual(edited["attempts"], 1)
        self.store.finish(edited["id"], "published")
        self.put(update(12, 2, "правка", edit=True), update(13, 2, "правка", edit=True))
        self.assertEqual(self.store.jobs("published")[0]["remote_id"], "mx2")
        self.assertIsNone(self.store.claim(now=11))

    def test_album_quiet_period_sorting_late_and_duplicate_members(self):
        self.put(update(5, 9, album="a"))
        self.put(update(6, 8, album="a"), now=14)
        self.put(update(6, 8, album="a"), now=17)
        db = Store(self.path)
        self.assertIsNone(db.claim(now=18.99))
        j = db.claim(now=19)
        self.assertEqual([m["message_id"] for m in j["messages"]], [8, 9])
        db.finish(j["id"], "published", remote_id="mid")
        self.put(update(7, 10, album="a"), now=20)
        late = db.claim(now=25)
        self.assertEqual(late["remote_id"], "mid")
        self.assertEqual(len(late["messages"]), 3)
        self.assertEqual(len(db.jobs()), 1)

    def test_retry_uses_the_same_remote_and_does_not_hold_other_destinations(self):
        self.put(update(1), targets=("max", "vk"))
        j = self.store.claim(now=10)
        self.assertEqual(j["attempts"], 1)
        self.store.finish(j["id"], "pending", retry_at=30, remote_id="known")
        other = self.store.claim(now=11)
        self.assertNotEqual(other["target"], j["target"])
        self.store.finish(other["id"], "manual")
        self.assertIsNone(self.store.claim(now=29))
        retried = self.store.claim(now=30)
        self.assertEqual(retried["attempts"], 2)
        self.assertEqual(retried["remote_id"], "known")

    def test_concurrent_claim_is_exclusive(self):
        self.put(update(42))
        with ThreadPoolExecutor(2) as workers:
            claims = list(workers.map(lambda _: self.store.claim(now=10), range(2)))
        self.assertEqual(sum(j is not None for j in claims), 1)
        self.assertEqual(self.store.stats(), {"running": 1})

    def test_crash_and_new_revision_require_operator_when_outcome_unknown(self):
        self.put(update(1))
        j = self.store.claim(now=10)
        db = Store(self.path)
        self.assertEqual(db.recover(), 1)
        self.assertEqual(db.recover(), 0)
        self.put(update(2, text="новое", edit=True))
        self.assertIsNone(db.claim(now=100))
        self.assertEqual(db.stats(), {"unknown": 1})
        with self.assertRaises(ValueError):
            db.resolve(j["id"], "published")
        db.resolve(j["id"], "retry")
        self.assertEqual(db.claim(now=100)["messages"][0]["text"], "новое")
        db.finish(j["id"], "unknown")
        db.resolve(j["id"], "published", "confirmed")
        self.assertEqual(db.jobs("published")[0]["remote_id"], "confirmed")
        with self.assertRaises(ValueError):
            db.resolve(j["id"], "retry")

    def test_invalid_transitions_do_not_corrupt_a_job(self):
        self.put(update(4))
        job_id = self.store.jobs()[0]["id"]
        with self.assertRaises(ValueError):
            self.store.finish(job_id, "skipped")
        self.store.claim(now=10)
        for status in ("published", "nonsense", "running"):
            with self.assertRaises(ValueError):
                self.store.finish(job_id, status)
        self.store.finish(job_id, "blocked", error="denied")
        self.assertEqual(self.store.jobs("blocked")[0]["error"], "denied")
        self.store.resolve(job_id, "skipped")
        self.assertIsNone(self.store.claim(now=100))

    def test_edit_arriving_during_send_is_not_lost_or_recreated(self):
        self.put(update(1))
        job = self.store.claim(now=10)
        self.put(update(2, text="edit", edit=True), now=11)
        self.assertIsNone(self.store.claim(now=12))
        self.store.finish(job["id"], "published", remote_id="sent")
        change = self.store.claim(now=13)
        self.assertEqual(change["remote_id"], "sent")
        self.assertEqual(change["messages"][0]["text"], "edit")

    def test_operator_skip_seals_unknown_even_for_late_album_and_edit(self):
        self.put(update(1, album="a"))
        j = self.store.claim(now=15)
        self.store.finish(j["id"], "unknown")
        self.store.resolve(j["id"], "skipped")
        self.put(update(2, text="another", album="a", edit=True),
                 update(3, mid=2, album="a"), now=20)
        db = Store(self.path)
        self.assertIsNone(db.claim(now=30))
        self.assertEqual(db.stats(), {"skipped": 1})

    def test_nonapplicable_automatic_skip_can_become_applicable(self):
        self.put(update(1))
        j = self.store.claim(now=10)
        self.store.finish(j["id"], "skipped")
        self.put(update(2, text="added video", edit=True))
        self.assertGreater(self.store.claim(now=10)["revision"], j["revision"])

    def test_idle_cursor_reset_allows_lower_reused_ids_and_edits(self):
        self.put(update(101, 2), update(500), now=10)
        self.put(now=3 * 86400)
        db = Store(self.path)
        self.assertEqual(db.offset(now=86400), 501)
        day7 = 7 * 86400
        self.assertIsNone(db.offset(now=day7))
        self.put(update(101, text="restart", edit=True), now=day7)
        self.assertEqual(db.offset(now=day7 + 1), 102)
        snapshots = [db.claim(now=day7)["messages"][0] for _ in range(2)]
        self.assertEqual({m["message_id"]: m["text"] for m in snapshots},
                         {2: "открытие", 1: "restart"})

    def test_old_edit_date_cannot_overwrite_a_newer_edit(self):
        late = update(10, text="stale", edit=True)
        late["edited_channel_post"]["edit_date"] = 2
        self.put(update(1), update(8, text="current", edit=True), late)
        self.assertEqual(self.store.claim(now=10)["messages"][0]["text"], "current")
