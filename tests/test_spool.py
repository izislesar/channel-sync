import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from channel_sync.spool import export


class SpoolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.root = self.work / "out"
        self.video = self.work / "private-token.MP4"
        self.video.write_bytes(b"video")

    def test_operator_package(self):
        caption = "\n " + "Я" * 130 + "\nТекст ☀️\n"
        source = "https://t.me/channel/123"
        path = export(self.root, "rutube", "abc", caption, [self.video], source_url=source)
        self.assertEqual(path.parent, self.root / "rutube")
        self.assertEqual((path / "text.txt").read_text(encoding="utf-8"), caption)
        data = json.loads((path / "metadata.json").read_bytes())
        self.assertEqual(data["target"], "rutube")
        self.assertEqual(data["title"], "Я" * 100)
        self.assertEqual(data["body"], caption)
        self.assertEqual(data["source_url"], source)
        self.assertEqual(data["media"], ["001.mp4"])
        self.assertEqual((path / "001.mp4").read_bytes(), b"video")
        self.assertFalse(path.stat().st_mode & 0o077)

    def test_isolated_targets_and_repeat_without_original(self):
        first = export(self.root, "vk", "7", "Пост", [self.video])
        other = export(self.root, "rutube", "7", "", [self.video])
        self.assertNotEqual(first, other)
        self.assertTrue(json.loads((other / "metadata.json").read_bytes())["title"])
        self.video.unlink()
        self.assertEqual(export(self.root, "vk", "7", "Пост", [self.video]), first)
        self.assertEqual((first / "001.mp4").read_bytes(), b"video")
        self.assertEqual(list(first.parent.iterdir()), [first])

    def test_untrusted_fields_do_not_leak_or_escape(self):
        item = self.work / "private-token.exe"
        item.write_bytes(b"data")
        path = export(self.root, "vk", "../../private-token", "Пост", [self.video, item],
                      source_url="https://t.me/channel/1?token=private-token")
        self.assertEqual(path.parent, self.root / "vk")
        self.assertNotIn("private-token", str(path))
        data = (path / "metadata.json").read_text(encoding="utf-8")
        self.assertNotIn("private-token", data)
        self.assertEqual(json.loads(data)["media"], ["001.mp4", "002.bin"])
        with self.assertRaises(ValueError):
            export(self.root, "../vk", "abc", "Пост", [])

    def test_failure_leaves_no_partial_package(self):
        with self.assertRaises(OSError):
            export(self.root, "vk", "1", "Пост", [self.video, self.work / "missing"])
        self.assertEqual(list((self.root / "vk").iterdir()), [])
        with patch("channel_sync.spool.os.fsync", side_effect=OSError):
            with self.assertRaises(OSError):
                export(self.root, "vk", "1", "Пост", [self.video])
        self.assertEqual(list((self.root / "vk").iterdir()), [])

    def test_rejects_symlinked_destination_and_input(self):
        self.root.mkdir()
        (self.root / "vk").symlink_to(self.work)
        with self.assertRaises((ValueError, OSError)):
            export(self.root, "vk", "abc", "Пост", [])
        link = self.work / "link.mp4"
        link.symlink_to(self.video)
        with self.assertRaises((ValueError, OSError)):
            export(self.root, "rutube", "abc", "Пост", [link])

    def test_concurrent_duplicate(self):
        def write(_):
            return export(self.root, "vk", "same", "текст", [self.video])

        with ThreadPoolExecutor(max_workers=6) as pool:
            paths = set(pool.map(write, range(16)))
        self.assertEqual(len(paths), 1)
        self.assertEqual(set((self.root / "vk").iterdir()), paths)
        self.assertEqual((paths.pop() / "001.mp4").read_bytes(), b"video")


if __name__ == "__main__":
    unittest.main()
