"""Tolerant text matching for evidence checks.

PDF text and model quotes rarely agree byte for byte: line breaks split
words ("re-\\nquired"), smart quotes replace straight ones, ligatures and
non-breaking spaces appear, and a model may drop a trailing full stop.
Comparing only letters and digits after Unicode folding keeps the check
strict about *content* while ignoring that layout noise.
"""

from __future__ import annotations

import re
import unicodedata

_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)


def fold_text(text: str | None) -> str:
    """Letters and digits only, NFKC-folded and lower-cased."""
    if not text:
        return ""
    return _NON_WORD.sub("", unicodedata.normalize("NFKC", text).casefold())


def quote_in_text(quote: str | None, text: str | None, *, min_chars: int = 8) -> bool:
    """True when ``quote`` occurs in ``text`` ignoring layout noise."""
    needle = fold_text(quote)
    if len(needle) < min_chars:
        return False
    return needle in fold_text(text)
