"""Faults an ad admits to: "baterija neispravna", "touchpad ne radi",
"za dijelove".

Sellers tick "used" for a laptop with a dead battery as for a perfect one, and
tell the truth in the description. :func:`find_faults` reads it. What it finds
lowers the condition score (:mod:`src.services.condition`) and is shown on the
ad's page in the seller's own words. One ad for several laptops ("lot") is no
fault, but its specs and price may be those of different ones. Pure functions, no I/O.
"""

from __future__ import annotations

import re
import unicodedata

__all__ = ["FAULT_KINDS", "find_faults"]

_SCREEN = r"(?:ekran|displ[ea]j|display|lcd)\w*"
_BROKEN = r"(?:ostecen|polomljen|slomljen|razbijen|napuk|puk(?:nut|ao|la|lo))\w*"
_NOT_WORKING = r"(?:ne rad[ie]\b(?! problem)|neisprav\w+|crk(?:la|ao|lo)\b|u kvaru)"
#: "je", "(touchpad)", "uopste": what may stand between a part and its fault.
_GAP = r"\W{1,3}(?:\([^)]{0,20}\)\W{0,3})?(?:(?!bez\b|nema\b|nije\b|nova\b)\w+\W{1,3}){0,2}?"

#: Kind of fault -> how sellers put it. Matched without diacritics, in lower case.
_PATTERNS: dict[str, str] = {
    # It does not work, or is sold for parts.
    "dead": (
        r"\bza dij?elove\b|\bu dij?elovima\b|\bne pali\b|\bne reaguje na palj|\bne ukljucuje se\b"
        rf"|\bmaticna(?: ploca)?{_GAP}{_NOT_WORKING}|\blaptop(?: je)? neisprav\w+|\bneispravan laptop\b"
        r"|\|\s*ne radi\b(?!\s*(?:se|na|za))|\bbios lock|\bicloud (?:lock|zakljuc)|\bzakljucan (?:bios|icloud)"
    ),
    "screen": (
        rf"\b{_BROKEN}[ ,]+{_SCREEN}|\b{_SCREEN}{_GAP}{_BROKEN}|\b{_SCREEN}{_GAP}{_NOT_WORKING}"
        rf"|\b(?:linij[ae]|crt[ae]|flek[ae]|mrtv\w+ piksel\w*)\W+(?:na|po|preko)\W+{_SCREEN}"
    ),
    "battery": (
        rf"\bbaterij\w*{_GAP}(?:neisprav\w+|slab[ao]?\b|oslab\w+|los[ae]\b|mrtva|crkla|ne drzi|ne radi|za zamjenu"
        r"|vrlo kratko|potrosena|istrosena)"
        r"|\b(?:slab|los|neisprav|mrtv|istrosen)\w* bater\w*|\b(?:bez|nema|nemam) bater\w*"
        r"|\bbaterij\w*\s*[-:]+\s*nema\b"
        r"|\bbaterij\w*\W+(?:(?!najmanje|minimalno|garanc)[a-z]+\W+){0,2}?[1-5]?\d\s?min"
    ),
    "part": (
        r"\b(?:touch\s?pad|track\s?pad|touch(?:screen)?|tastatur\w*|tipk[ae]\w*|kamer\w*|zvucni\w*|zvuk|mikrofon"
        rf"|wi-?fi|bluetooth|usb\w*|hdmi|citac\w*|ventilator){_GAP}{_NOT_WORKING}"
    ),
    "charger": (
        r"(?<!radi )\b(?:bez|nema|nemam|fali|nedostaje) (?:original\w* )?punjac\w*\b"
        r"(?!\W+(?:\w+\W+)?(?:moze|radi|drzi|traje|izdrzi))"
        r"|\bpunjac\w*\W+(?:\w+\W+)?(?:neisprav\w+|ne radi|pokvar\w+)|\bpokvari\w+ (?:se )?punjac"
    ),
    "body": (
        r"\b(?:fal[ei]|nedostaj[ue])\w*\W+(?:\w+\W+){0,2}?(?:tipk|kapic|sraf|gumic|poklop|plastik|dugm)\w*"
        rf"|\b(?:baglam|sark|sarnir|kucist|plastik|poklop)\w*{_GAP}(?:{_BROKEN}|labav\w*|fali)"
        rf"|\b{_BROKEN}\W+(?:\w+\W+)?(?:baglam|sark|sarnir|kucist|plastik|poklop)\w*"
    ),
    "lot": (
        r"^\s*[2-9]\s?x\s|^laptopi\s+[2-9]\s?kom|\b(?:samo|iskljucivo) u kompletu\b"
        r"|\bprodajem (?:dva|tri|cetiri|pet|sest) (?:\w+ )?laptopa\b"
    ),
}
FAULT_KINDS = tuple(_PATTERNS)
_FAULT_RES = {kind: re.compile(rx) for kind, rx in _PATTERNS.items()}
#: "bez", "nema" and the like shortly before turn a fault into its opposite.
_DENIED_RE = re.compile(r"\b(?:bez|nema|nikakv\w*|nije|osim)\b[^.|\n!]{0,25}$")
_SENTENCE_END = re.compile(r"[.|\n!;•●✓✔🔋]|\s-\s|\s\*\s")
_QUOTE_LENGTH = 90


def _plain(text: str) -> str:
    """Lower case, without diacritics, and as long as ``text``."""
    out = []
    for ch in text.lower().replace("đ", "d"):
        base = unicodedata.normalize("NFD", ch)[0]
        out.append(base if len(base) == 1 else " ")
    return "".join(out)


def _quote(text: str, start: int, end: int) -> str:
    """The seller's sentence around ``text[start:end]``, cut to a readable length."""
    before = [m.end() for m in _SENTENCE_END.finditer(text, max(0, start - _QUOTE_LENGTH), start)]
    after = _SENTENCE_END.search(text, end)
    left = before[-1] if before else max(0, start - 30)
    right = min(after.start() if after else len(text), left + _QUOTE_LENGTH)
    words = re.sub(r"[.!]?\s*\n\s*|[.!]\s+", ", ", text[left:max(right, end)])  # one sentence, as reasons are
    return re.sub(r"\s+", " ", words).strip(" ,-:|*")


def find_faults(title: str, description: str | None) -> dict[str, str]:
    """Kind of fault (:data:`FAULT_KINDS`) -> the ad's words for it."""
    text = f"{title or ''} | {description or ''}"
    if len(text.lower()) != len(text):  # a letter that grows in lower case: keep positions in step
        text = "".join(c if len(c.lower()) == 1 else " " for c in text)
    plain = _plain(text)
    found: dict[str, str] = {}
    for kind, rx in _FAULT_RES.items():
        for m in rx.finditer(plain):
            if not _DENIED_RE.search(plain[max(0, m.start() - 40):m.start()]):
                found[kind] = _quote(text, m.start(), m.end())
                break
    return found
