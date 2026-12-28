"""Repair of text that was encoded twice (UTF-8 bytes read as Latin-1, then encoded again).

Seen in the Sextant DCSMM WFS: ``MÃ©diterranÃ©e`` instead of ``Méditerranée``, and up to three
times in the seaports WFS: ``BÃƒÂ©cancour`` for ``Bécancour``.

Also text in a single-byte code page read as Latin-1, which leaves C1 control characters
(U+0080-U+009F): DOS code page 850 in the Sextant DCE WFS (``Rivi\x8are`` for ``Rivière``,
``F\x82ra`` for ``Féra``), or Windows-1252 punctuation (``l\x92eau`` for ``l’eau``).
"""

from __future__ import annotations

import re

# Sequences produced when UTF-8 multibyte chars are decoded as Latin-1/CP1252.
_MOJIBAKE = re.compile("[ÃÂÅÆâ][\u0080-\u00bf\u2018-\u203a\u20ac\u0152\u0153\u0160\u0161\u017d\u017e\u0178\u02c6\u02dc]")


_C1 = re.compile("[\u0080-\u009f]")
_COMMON = set("éèêëàâäçîïôöùûüÉÈÊÀÂÇÎÔÙœŒæ’‘“”«»–—…€")


def looks_double_encoded(s: str) -> bool:
    return bool(s) and (bool(_MOJIBAKE.search(s)) or bool(_C1.search(s)))


def _code_page(s: str) -> str:
    """C1 characters decoded as CP850 (DOS) or CP1252 (Windows), whichever gives common French
    letters and punctuation; a tie (``\x85``: à or …) goes to CP850 between two letters."""
    best, best_score = s, -1
    for enc in ("cp850", "cp1252"):
        out = []
        score = 0
        for i, ch in enumerate(s):
            if "\u0080" <= ch <= "\u009f":
                try:
                    d = bytes([ord(ch)]).decode(enc)
                except UnicodeDecodeError:
                    d = ch
                between = 0 < i < len(s) - 1 and s[i - 1].isalpha() and s[i + 1].isalpha()
                score += 2 * (d in _COMMON) + (enc == "cp850" and between and d.isalpha()) + (enc == "cp1252" and not between and not d.isalpha())
                out.append(d)
            else:
                out.append(ch)
        if score > best_score:
            best, best_score = "".join(out), score
    return best


def fix(s: str | None, max_rounds: int = 3) -> str | None:
    """Return the repaired string, or the input unchanged when no repair is safe.

    Text encoded several times is unwound one layer per round.
    """
    for _ in range(max_rounds):
        fixed = _fix_once(s)
        if fixed == s:
            break
        s = fixed
    return s


def _fix_once(s: str | None) -> str | None:
    if not s or not looks_double_encoded(s):
        return s
    if not _MOJIBAKE.search(s):  # only C1 characters: a code page read as Latin-1
        return _code_page(s)
    for enc in ("cp1252", "latin-1"):
        try:
            fixed = s.encode(enc).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if not looks_double_encoded(fixed) or len(fixed) < len(s):
            return fixed
    return s
