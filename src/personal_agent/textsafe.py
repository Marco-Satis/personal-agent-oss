"""Invisible and control characters: one definition for all untrusted text.

Text from notes, captures and plugins can carry characters a person does not
see but a model reads: bidi overrides, zero-width characters, Unicode TAG
characters (a classic way to smuggle hidden instructions), variation selectors,
fillers and private-use code points. Everything that passes untrusted text on
uses `is_invisible` or `strip_invisible` from here.
"""

from __future__ import annotations

import re
import unicodedata

# Categories that are never visible text: format, private use, surrogates, unassigned.
INVISIBLE_CATEGORIES = frozenset(("Cf", "Co", "Cs", "Cn"))
# Visible-looking categories that still render as nothing (or are ignored by people).
INVISIBLE_RANGES: tuple[tuple[int, int], ...] = (
    (0x00AD, 0x00AD),    # soft hyphen
    (0x034F, 0x034F),    # combining grapheme joiner
    (0x115F, 0x1160),    # Hangul choseong/jungseong fillers
    (0x180E, 0x180E),    # Mongolian vowel separator
    (0x200B, 0x200F),    # zero-width space/joiners, LRM, RLM
    (0x202A, 0x202E),    # bidi embeddings and overrides
    (0x2060, 0x2064),    # word joiner, invisible operators
    (0x2066, 0x2069),    # bidi isolates
    (0x3164, 0x3164),    # Hangul filler
    (0xFE00, 0xFE0F),    # variation selectors
    (0xFEFF, 0xFEFF),    # byte order mark / zero-width no-break space
    (0xFFA0, 0xFFA0),    # halfwidth Hangul filler
    (0xE0000, 0xE007F),  # TAG characters
    (0xE0100, 0xE01EF),  # variation selectors supplement
)

_SUSPECT = re.compile(r"[^\x20-\x7e]")  # printable ASCII never needs a closer look


def is_invisible(ch: str) -> bool:
    """True for a character that people do not see but a model may read."""
    if unicodedata.category(ch) in INVISIBLE_CATEGORIES:
        return True
    code = ord(ch)
    return any(low <= code <= high for low, high in INVISIBLE_RANGES)


def is_unsafe(ch: str) -> bool:
    """Invisible, a control character (category Cc, which includes newline and tab) or a Unicode line or
    paragraph separator (Zl, Zp: U+2028, U+2029; they break lines like a newline)."""
    return unicodedata.category(ch) in ("Cc", "Zl", "Zp") or is_invisible(ch)


def strip_invisible(text: str, keep: str = "") -> str:
    """Remove invisible and control characters, except the characters listed in keep."""

    def replace(match: re.Match[str]) -> str:
        ch = match.group()
        return ch if ch in keep or not is_unsafe(ch) else ""

    return _SUSPECT.sub(replace, text)


# The Router's force prefix; strip_leading lives here so the approval broker needs no router (audit F09).
FORCE_PREFIX = "!"


def strip_leading(body: str) -> str:
    """body without leading whitespace, control and invisible characters and "!" marks.

    "!" is skipped too, so a doubled force prefix ("!!/config") is still seen as a
    slash command.
    """
    index = 0
    while index < len(body) and (body[index].isspace() or body[index] == FORCE_PREFIX or is_unsafe(body[index])):
        index += 1
    return body[index:]


# --- PIN-shaped input on remote channels --------------------------------------------------------------------

_PIN_DIGITS = re.compile(r"[0-9]{6,32}")
# a plausible date with a four-digit year is no PIN ("12.03.2026"); "01.01.90" or "12.34.56" may be one
_DATE = re.compile(r"(?:0?[1-9]|[12]\d|3[01])\.(?:0?[1-9]|1[0-2])\.(?:19|20)\d{2}")
_YEAR = re.compile(r"(?:19|20)\d{2}")
_DIGIT_RUN = re.compile(r"\d+(?:[ .\-/]\d+)*")
_PIN_WORD = re.compile(r"\b(?:pin|code|passcode|tan|geheimzahl|kennwort|passwort|password)\b", re.IGNORECASE)
# Dictation splits numbers ("123 456", "1 2 3 4 5 6", "123-456"): groups joined by one separator count as one
# number (Android report F1, 01.12.2026). With a word like PIN anywhere, a number of 6+ digits is refused
# (PINs have at least 6 digits, config.validate_pin); right after the word ("PIN lautet: 4711") already 4+.
# "Code Review für PR 1234" goes through (reviews 02.12.2026). The rules never depend on the stored PIN.
_PIN_AFTER_WORD = re.compile(
    r"\b(?:pin|code|passcode|tan|geheimzahl|kennwort|passwort|password)\b(?:\s*(?:ist|lautet|is|war)\b)?"
    r"\s*[:=]?\s*(\d+(?:[ .\-/]\d+)*)", re.IGNORECASE)


def _digits(run: str) -> str:
    return re.sub(r"\D", "", run)


def looks_like_pin(text: str) -> bool:
    """A number of 6+ digits alone (also dictated in groups; a date is none), a number of 6+ digits anywhere
    in a text with a word like PIN or code, or 4+ digits right after such a word (a year is none)."""
    stripped = text.strip()
    if not _DATE.fullmatch(stripped) and _PIN_DIGITS.fullmatch(re.sub(r"[ .\-/]", "", stripped)):
        return True
    if not _PIN_WORD.search(text):
        return False
    for run in _DIGIT_RUN.findall(text):
        if not _DATE.fullmatch(run) and len(_digits(run)) >= 6:
            return True
    for match in _PIN_AFTER_WORD.finditer(text):
        digits = _digits(match.group(1))
        if len(digits) >= 4 and not _YEAR.fullmatch(digits):
            return True
    return False
