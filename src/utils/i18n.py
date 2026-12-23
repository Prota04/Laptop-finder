"""The language the user reads: the dashboard, the alerts and the digest.

The code is written in English. ``_("Score for {profile}", profile=name)``
gives a text in the chosen language with its values filled in;
:mod:`src.utils.serbian` holds the translations, and a text without one is
shown in English. The language is one setting for the whole app (``language``
in config.json), kept here once: :func:`use` sets it when a config is loaded.

What the app stores (why a deal got its score, which ads a CPU was taken
from) stays in English, so changing the language does not touch the database.
:func:`stored_text` translates it when it is shown. Logs stay in English too.
"""

from __future__ import annotations

import re
from datetime import datetime
from functools import lru_cache
from typing import Any

from .serbian import PLURALS, STORED, TEXTS

__all__ = [
    "LANGUAGES",
    "date_text",
    "html_lang",
    "language",
    "number",
    "plural",
    "sentences",
    "stored_text",
    "use",
]

#: The languages to choose from, each by its own name.
LANGUAGES = {"en": "English", "sr": "Srpski"}
_HTML_LANG = {"en": "en", "sr": "sr-Latn"}

_language = "en"


def use(code: str | None) -> None:
    """Show texts in ``code``; English when it is not a known language."""
    global _language
    _language = code if code in LANGUAGES else "en"


def language() -> str:
    return _language


def html_lang() -> str:
    """The chosen language as the ``lang`` attribute names it."""
    return _HTML_LANG[_language]


def _(text: str, **values: Any) -> str:
    """``text`` in the chosen language, its ``{name}`` parts filled in."""
    if _language == "sr":
        text = TEXTS.get(text, text)
    return text.format(**values) if values else text


def _serbian_form(n: int) -> int:
    """Which plural form goes with ``n``: 0 (1, 21), 1 (2-4, 22-24) or 2 (0, 5-20)."""
    last, tens = abs(n) % 10, abs(n) % 100
    if last == 1 and tens != 11:
        return 0
    return 1 if 2 <= last <= 4 and not 12 <= tens <= 14 else 2


def plural(n: int, one: str, other: str, **values: Any) -> str:
    """``one`` or ``other`` by ``n``, which also fills ``{n}``."""
    forms = PLURALS.get(other) if _language == "sr" else None
    text = forms[_serbian_form(n)] if forms else one if n == 1 else other
    return text.format(n=n, **values)


def number(value: float) -> str:
    """A whole number with its thousands apart: '1,500'. In Serbian '1 500':
    a point would read as a decimal one next to a score like 81.2."""
    text = f"{value:,.0f}"
    return text if _language == "en" else text.replace(",", "\u00a0")


def date_text(moment: datetime) -> str:
    """'Monday 15 December', 'ponedjeljak, 15. decembra'."""
    return _(
        "{weekday} {day} {month}",
        weekday=_(f"{moment:%A}"), day=moment.day, month=_(f"{moment:%B}"),
    )


# --------------------------------------------------------------------------- #
# Stored English
# --------------------------------------------------------------------------- #

_SENTENCE_END = re.compile(r"(?<=[.!])\s+(?=[A-Z0-9])")


def sentences(text: str | None) -> list[str]:
    """The sentences of a stored explanation, which joins them with spaces."""
    return [s for s in _SENTENCE_END.split((text or "").strip()) if s]


def _pattern(template: str) -> re.Pattern[str]:
    """What matches a text made from ``template``, each ``{name}`` a group (``{n}`` a count)."""
    parts = re.split(r"\{(\w+)\}", template)
    return re.compile("".join(
        (r"(?P<n>\d+)" if part == "n" else f"(?P<{part}>.+?)") if i % 2 else re.escape(part)
        for i, part in enumerate(parts)
    ))


_STORED = [(_pattern(template), serbian) for template, serbian in STORED.items()]


@lru_cache(maxsize=4096)
def _serbian(text: str) -> str:
    """A stored text in Serbian, its parts too; as it is when none matches."""
    for pattern, translation in _STORED:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        parts = match.groupdict()
        if isinstance(translation, tuple):
            translation = translation[_serbian_form(int(parts["n"]))]
        return translation.format(**{name: _serbian(part) for name, part in parts.items()})
    return text


def stored_text(text: str | None) -> str:
    """An explanation, or a phrase of one, in the chosen language."""
    if _language == "en":
        return text or ""
    return " ".join(_serbian(sentence) for sentence in sentences(text))
