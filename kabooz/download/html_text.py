# kabooz/download/html_text.py
"""
HTML → plain-text normalisation for Qobuz editorial content.

Qobuz returns album descriptions as HTML fragments (<p>, <br>, and
entities like &amp;). Files written to disk should be plain text so
that description.txt opens cleanly in any editor and greps cleanly.

The parser is deliberately minimal: it does not try to preserve
formatting, list structure, or tables. The goal is "readable lines of
text", not "faithful HTML rendering".
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser


class _HTMLToText(HTMLParser):
    """Structural text extraction. Drops script/style content, converts
    block-level tags to newlines, preserves inline text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style"):
            self._skip_depth += 1
        elif tag in ("p", "div", "br"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip_depth:
            self._skip_depth -= 1
        elif tag in ("p", "div"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)


def normalize_to_plain(text: str) -> str:
    """
    Convert a Qobuz editorial description to clean plain text.

    Strips HTML tags, unescapes entities, collapses runs of blank lines
    to a single paragraph break, trims leading and trailing whitespace,
    and ensures a single trailing newline when non-empty.
    """
    if not text:
        return ""
    parser = _HTMLToText()
    parser.feed(text)
    parser.close()
    plain = "".join(parser._parts)
    # convert_charrefs=True already unescapes, but a double-escaped
    # fragment would still show &amp;lt; — one more pass is cheap.
    plain = html.unescape(plain)
    plain = re.sub(r"\n{3,}", "\n\n", plain)
    plain = plain.strip()
    if plain:
        plain += "\n"
    return plain
