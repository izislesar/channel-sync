import unittest
from channel_sync.app import extract, source_link, known_source

class AppTests(unittest.TestCase):
    def test_album_order_has_captions_and_largest_photo(self):
        msgs = [
            {"message_id": 11, "caption":"второй","video":{"file_id":"video","file_name":"x.mp4"}},
            {"message_id": 10, "caption":"первый","photo":[{"file_id":"small","width":1,"height":1},{"file_id":"big","width":2,"height":2}]},
        ]
        parts, media = extract(msgs)
        self.assertEqual([x[0] for x in parts], ["первый","второй"])
        self.assertEqual([(x[0],x[1]) for x in media], [("image","big"),("video","video")])

    def test_protected_and_forwarded_items_require_review(self):
        for field in ("has_protected_content", "forward_origin"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                extract([{"message_id":1,"text":"content",field:True}])

    def test_media_spoiler_is_not_exposed(self):
        with self.assertRaises(ValueError):
            extract([{"message_id":1, "has_media_spoiler":True,
                      "photo":[{"file_id":"fixture","width":5,"height":5}]}])

    def test_source_links_only_for_safe_public_username(self):
        self.assertEqual(source_link([{"message_id":9,"chat":{"username":"valid_name"}}]),"https://t.me/valid_name/9")
        self.assertIsNone(source_link([{"message_id":9,"chat":{"username":"evil/x"}}]))

    def test_preview_does_not_infer_a_channel(self):
        self.assertFalse(known_source({"channel_post":{"chat":{"type":"channel","id":-1009}}},-1008))
        self.assertTrue(known_source({"channel_post":{"chat":{"type":"channel","id":-1009}}},-1009))
