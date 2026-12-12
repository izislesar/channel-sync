"""Render Telegram message or caption entities for plain text and MAX HTML."""

from html import escape
from urllib.parse import urlsplit

_TAGS = {
    "blockquote": "blockquote",
    "expandable_blockquote": "blockquote",
    "bold": "b",
    "italic": "i",
    "strikethrough": "s",
    "underline": "u",
    "code": "code",
    "pre": "pre",
}
_SUPPORTED = _TAGS.keys() | {
    "mention", "hashtag", "cashtag", "bot_command", "url", "email",
    "phone_number", "bank_card_number", "ton_address", "text_mention",
    "custom_emoji", "date_time", "text_link",
}


def _link_url(url):
    if not isinstance(url, str) or not url.isprintable() or " " in url or "\\" in url:
        raise ValueError("Invalid Telegram link")
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError
        if parsed.username is not None or parsed.port == 0:
            raise ValueError
    except ValueError:
        # Parser errors can contain private URL fragments; do not log those.
        raise ValueError("Invalid Telegram HTTP(S) link") from None
    return url


def _spans(text, entities):
    # Only valid UTF-16 boundaries are keys; no offset can bisect an emoji.
    positions = {0: 0}
    units = 0
    for index, char in enumerate(text, 1):
        if 0xD800 <= ord(char) <= 0xDFFF:
            raise ValueError("Unpaired surrogate in Telegram text")
        units += 2 if ord(char) > 0xFFFF else 1
        positions[units] = index

    spans = []
    for entity in entities:
        if not isinstance(entity, dict):
            raise ValueError("Invalid Telegram entity")
        kind = entity.get("type")
        if kind == "spoiler":
            raise ValueError("Cannot safely mirror Telegram spoilers")
        if not isinstance(kind, str) or kind not in _SUPPORTED:
            raise ValueError("Unknown Telegram entity type")
        start, size = entity.get("offset"), entity.get("length")
        if type(start) is not int or type(size) is not int or size <= 0:
            raise ValueError("Invalid Telegram entity range")
        if start not in positions or start + size not in positions:
            raise ValueError("Invalid Telegram UTF-16 boundary")
        spans.append((positions[start], positions[start + size], kind, entity))

    # At equal starts the outermost span opens first. Break ties by type.
    return sorted(spans, key=lambda span: (span[0], -span[1], span[2]))


def render(text: str, entities: list[dict], target: str) -> str:
    """Keep fallback text for Telegram-only metadata such as custom emoji."""
    if target not in ("plain", "max"):
        raise ValueError("Unsupported formatting target")
    if not isinstance(text, str) or not isinstance(entities, list):
        raise ValueError("Expected text and a list of Telegram entities")

    out = []
    stack = []
    cursor = 0
    link_end = 0

    def copy_until(end):
        nonlocal cursor
        part = text[cursor:end]
        out.append(escape(part, quote=False) if target == "max" else part)
        cursor = end

    def close_until(limit):
        while stack and stack[-1][0] <= limit:
            end, closing = stack.pop()
            copy_until(end)
            out.append(closing)

    for start, end, kind, entity in _spans(text, entities):
        close_until(start)
        if stack and end > stack[-1][0]:
            raise ValueError("Telegram entities cross instead of nesting")
        copy_until(start)
        closing = ""
        if kind == "text_link":
            if start < link_end:
                raise ValueError("Nested Telegram links")
            link_end = end
            url = _link_url(entity.get("url"))
            if target == "max":
                out.append(f'<a href="{escape(url, quote=True)}">')
                closing = "</a>"
            elif text[start:end] != url:
                closing = f" ({url})"
        elif target == "max" and kind in _TAGS:
            tag = _TAGS[kind]
            out.append(f"<{tag}>")
            closing = f"</{tag}>"
        stack.append((end, closing))
    close_until(len(text))
    copy_until(len(text))
    return "".join(out)
