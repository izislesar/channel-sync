import unittest

from channel_sync.formatting import render


def span(kind, offset, length, **fields):
    return dict(type=kind, offset=offset, length=length, **fields)


class FormattingTests(unittest.TestCase):
    def test_literal_html_is_text_and_paragraphs_survive(self):
        source = "2 < 3 & 4 > 1\n\n<b>literal</b>"
        self.assertEqual(render(source, [], "plain"), source)
        self.assertEqual(
            render(source, [], "max"),
            "2 &lt; 3 &amp; 4 &gt; 1\n\n&lt;b&gt;literal&lt;/b&gt;",
        )

    def test_utf16_offsets_include_astral_characters_and_custom_emoji(self):
        source = "🚀 A❤️🙂Б!"
        entities = [
            span("italic", 6, 2),
            span("custom_emoji", 6, 2, custom_emoji_id="999"),
            span("bold", 3, 6),
        ]
        self.assertEqual(render(source, entities, "max"), "🚀 <b>A❤️<i>🙂</i>Б</b>!")
        self.assertEqual(render(source, entities, "plain"), source)

    def test_adjacent_styles_and_nested_ranges_are_order_independent(self):
        entities = [
            span("underline", 0, 1),
            span("strikethrough", 1, 1),
            span("bold", 0, 1),
            span("blockquote", 0, 2),
        ]
        expected = "<blockquote><b><u>A</u></b><s>B</s></blockquote>!"
        for order in (entities, entities[::-1]):
            self.assertEqual(render("AB!", order, "max"), expected)

    def test_code_uses_max_tags_without_injecting_language_attributes(self):
        entities = [span("code", 0, 1), span("pre", 2, 3, language='a"b')]
        self.assertEqual(render("a\n<\nb", entities, "max"), "<code>a</code>\n<pre>&lt;\nb</pre>")

    def test_visible_mentions_and_hashtags_do_not_leak_telegram_metadata(self):
        entities = [
            span("text_mention", 0, 3, user={"id": 777}),
            span("hashtag", 4, 4),
            span("url", 9, 17),
        ]
        source = "Bob #tag https://a.test/ok"
        for target in ("plain", "max"):
            self.assertEqual(render(source, entities, target), source)

    def test_disallows_surrogate_splits_and_invalid_ranges(self):
        for start, length in ((-1, 1), (0, 1), (1, 1), (0, 0), (0, 4), (2, -1), (True, 1), (0, 2.0)):
            with self.subTest(start=start, length=length), self.assertRaises(ValueError):
                render("😄x", [span("bold", start, length)], "max")

    def test_disallows_crossing_spans_even_in_plain_text(self):
        entities = [span("bold", 0, 2), span("italic", 1, 2)]
        for target in ("plain", "max"):
            with self.assertRaises(ValueError):
                render("abc", entities, target)

    def test_missing_metadata_and_invalid_target_fail(self):
        for entities in ([{}], [None], [span("", 0, 1)], None):
            with self.assertRaises(ValueError):
                render("a", entities, "max")
        with self.assertRaises(ValueError):
            render("a", [], "unknown")

    def test_unknown_entities_are_not_silently_exposed(self):
        for kind in ("spoiler ", "SPOILER", "unknown_hidden_text"):
            with self.assertRaises(ValueError):
                render("secret", [span(kind, 0, 6)], "plain")

    def test_rejects_lone_surrogate_even_without_entities(self):
        with self.assertRaises(ValueError):
            render("x\ud800", [], "max")

    def test_expandable_quote_is_a_plain_block_quote_in_max(self):
        entities = [span("expandable_blockquote", 0, 2)]
        self.assertEqual(render("ok", entities, "max"), "<blockquote>ok</blockquote>")

    def test_never_reveals_spoilers_in_output_or_errors(self):
        for target in ("plain", "max"):
            with self.assertRaises(ValueError) as raised:
                render("secret", [span("spoiler", 0, 6)], target)
            self.assertNotIn("secret", str(raised.exception))

    def test_links_survive_as_escaped_html_or_visible_plain_destinations(self):
        source = "📌 A&B.\n\nСайт!"
        entities = [
            span("text_link", 3, 3, url='https://a.test/?x=1&y="2"'),
            span("bold", 3, 1),
            span("text_link", 9, 4, url="http://b.test"),
        ]
        self.assertEqual(
            render(source, entities, "plain"),
            '📌 A&B (https://a.test/?x=1&y="2").\n\nСайт (http://b.test)!',
        )
        self.assertEqual(
            render(source, entities, "max"),
            '📌 <a href="https://a.test/?x=1&amp;y=&quot;2&quot;"><b>A</b>&amp;B</a>.\n\n'
            '<a href="http://b.test">Сайт</a>!',
        )

    def test_does_not_repeat_an_already_visible_link(self):
        url = "https://a.test"
        entities = [span("text_link", 0, len(url), url=url)]
        self.assertEqual(render(url, entities, "plain"), url)

    def test_rejects_unsafe_hidden_links(self):
        bad = (
            None, 42, "", "//example.com", "javascript:alert(1)", "data:text/html,test",
            "tg://user?id=1", "https:///empty", "https://[broken", "https://a.test:99999/",
            "https://a.test\nx", "https://a.test\\@example.com", "https://a.test/\x00",
            "https://user:pass@a.test", "https://a.test/path with spaces",
        )
        for url in bad:
            for target in ("plain", "max"):
                with self.subTest(target=target, url=url), self.assertRaises(ValueError):
                    render("click", [span("text_link", 0, 5, url=url)], target)

    def test_rejects_recursively_nested_links(self):
        entities = [
            span("text_link", 0, 3, url="https://a.test"),
            span("bold", 0, 2),
            span("text_link", 1, 1, url="https://b.test"),
        ]
        for target in ("plain", "max"):
            with self.assertRaises(ValueError):
                render("abc", entities, target)
