"""Reader for the search results OLX.ba embeds in its pages.

The site rebuilt in late 2026 embeds them as a JSON table in which every value
is referred to by its position::

    <script id="__NUXT_DATA__">[{"data":1},{"search:…":2},{"listings":3,…},…]</script>

The previous site, whose format is still understood, used a JavaScript
expression in ``window.__NUXT__``::

    window.__NUXT__=(function(a,b,c){return {...price:a,state:b...}}(849,"used",null));

Any value that occurs more than once on the page (a common price, "used",
``false`` …) is hoisted into a function parameter, so a listing can read
``price:aq,state:m``. Those names only mean something together with the argument
list at the very end of the script; matching literals with regular expressions
silently loses every listing that contains one.

For that format this module evaluates a small, fixed subset of JavaScript
literals (objects, arrays, strings, numbers, identifiers, ``void 0``, ``!0``).
It never executes code.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from src.models.domain import AD_CREATED_KEY

logger = logging.getLogger(__name__)

__all__ = ["AdPage", "PayloadError", "SearchPage", "extract_ad_page", "extract_search_page"]

_NUXT_DATA_RE = re.compile(r'<script\b[^>]*\bid="__NUXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_MARKER = "window.__NUXT__="
_IIFE_HEAD_RE = re.compile(r"\(function\(([^)]*)\)\{")
_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*")
_NUMBER_RE = re.compile(r"-?(?:0x[0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)")
_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'', re.DOTALL)
_ESCAPE_RE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)", re.DOTALL)
_SIMPLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0", "\n": ""}


class PayloadError(ValueError):
    """The page carries a payload, but it could not be understood."""


@dataclass(frozen=True)
class SearchPage:
    """Search results decoded from one page."""

    results: list[dict[str, Any]]
    meta: dict[str, Any] = field(default_factory=dict)


def extract_search_page(html: str | None) -> SearchPage | None:
    """Decode the search results in ``html``.

    Returns ``None`` when the page has no Nuxt payload at all (a challenge page,
    an error page …) and raises :class:`PayloadError` when a payload exists but
    holds no recognisable result list. An empty result list is a valid page.
    """
    table = _NUXT_DATA_RE.search(html or "")
    if table is not None:
        return _read_nuxt_data(table.group(1))

    script = _payload_script(html or "")
    if script is None:
        return None

    try:
        search = _find_search_state(_evaluate(script))
        if search is not None:
            meta = search.get("meta")
            return SearchPage(_dicts(search["results"]), meta if isinstance(meta, dict) else {})
    except (PayloadError, IndexError, RecursionError) as exc:
        logger.debug("full payload decode failed (%s); reading the result list alone", exc)

    # The surrounding expression was not understood. The result list itself is
    # self-contained apart from hoisted names, so it can still be read.
    start = script.find("results:[")
    if start == -1:
        raise PayloadError("payload contains no search results")
    try:
        results = _Reader(script, start + len("results:"), _arguments(script)).value()
    except (PayloadError, IndexError, RecursionError) as exc:
        raise PayloadError(f"could not decode search results: {exc}") from exc
    return SearchPage(_dicts(results))


@dataclass(frozen=True)
class AdPage:
    """One ad as its own page describes it."""

    #: Characteristic name -> value, e.g. {"Model procesora": "Intel Core 5-120U"}.
    attributes: dict[str, str]
    #: Plain text, markup removed; "" when the seller wrote none.
    description: str
    #: Whether the ad is still up. (The page's ``available`` says something
    #: else: it is false on plenty of ads that are for sale.)
    for_sale: bool = True
    #: The price asked; None when the page states none, or takes bids.
    price: float | None = None


_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_END_RE = re.compile(r"(?i)</(?:p|div|li|h\d)>|<br\s*/?>")


def extract_ad_page(html: str | None) -> AdPage | None:
    """The characteristics and description of the ad on an ``/artikal/…`` page.

    Returns ``None`` when the page carries no ad payload (a challenge page,
    a removed ad, the previous site format); raises :class:`PayloadError` when
    a payload exists but holds no ad.
    """
    table = _NUXT_DATA_RE.search(html or "")
    if table is None:
        return None
    try:
        data = _resolve(json.loads(table.group(1)), 0, {})["data"]
        article = next(
            v["article"] for k, v in data.items()
            if k.startswith("article:") and isinstance(v, dict) and isinstance(v.get("article"), dict)
        )
    except StopIteration:
        raise PayloadError("payload contains no ad") from None
    except (ValueError, TypeError, LookupError, AttributeError, RecursionError) as exc:
        raise PayloadError(f"could not decode the ad: {exc!r}") from exc

    attributes: dict[str, str] = {}
    for item in article.get("attributes") or []:
        if not isinstance(item, dict):
            continue
        name, value = item.get("name"), item.get("value")
        if isinstance(name, str) and name.strip() and value not in (None, ""):
            attributes[name.strip()] = str(value).strip()
    created = article.get("createdAt")
    if isinstance(created, (int, float)) and not isinstance(created, bool) and created > 0:
        attributes[AD_CREATED_KEY] = datetime.fromtimestamp(created, timezone.utc).date().isoformat()
    return AdPage(
        attributes,
        _plain_text(article.get("description")),
        for_sale=article.get("status") in (None, "active") and article.get("visible") is not False,
        price=_asked_price(article),
    )


def _asked_price(article: dict[str, Any]) -> float | None:
    pricing = article.get("pricing")
    if not isinstance(pricing, dict) or article.get("type") not in (None, "single"):
        return None
    price = pricing.get("final")
    if pricing.get("show") is False or pricing.get("agreement") or isinstance(price, bool):
        return None
    return float(price) if isinstance(price, (int, float)) and price > 0 else None


def _plain_text(markup: Any) -> str:
    """Text of the HTML description, one line per paragraph."""
    if not isinstance(markup, str):
        return ""
    text = _TAG_RE.sub(" ", _BLOCK_END_RE.sub("\n", markup))
    text = html_lib.unescape(text).replace("\xa0", " ")
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _read_nuxt_data(text: str) -> SearchPage:
    try:
        table = json.loads(text)
        data = _resolve(table, 0, {})["data"]
        search = next(
            v for v in data.values() if isinstance(v, dict) and isinstance(v.get("listings"), list)
        )
    except StopIteration:
        raise PayloadError("payload contains no search results") from None
    except (ValueError, TypeError, LookupError, AttributeError, RecursionError) as exc:
        raise PayloadError(f"could not decode search results: {exc!r}") from exc
    meta = {"current_page": search.get("page"), "last_page": search.get("lastPage")}
    return SearchPage(_dicts(search["listings"]), meta)


def _resolve(table: list[Any], index: int, done: dict[int, Any]) -> Any:
    """Value at ``index`` of a ``__NUXT_DATA__`` table, references followed."""
    if index < 0:  # undefined, NaN …
        return None
    if index in done:
        return done[index]
    node = table[index]
    if isinstance(node, dict):
        fields = done[index] = {}
        for key, ref in node.items():
            fields[key] = _resolve(table, ref, done)
        return fields
    if isinstance(node, list) and node and isinstance(node[0], str):
        # A tagged value. ["Reactive", 5] merely wraps another one; the rest
        # (dates, maps …) carry nothing we need.
        done[index] = None
        if node[0].endswith(("Reactive", "Ref")) and isinstance(node[1], int):
            done[index] = _resolve(table, node[1], done)
        return done[index]
    if isinstance(node, list):
        items = done[index] = []
        items.extend(_resolve(table, ref, done) for ref in node)
        return items
    return node


def _payload_script(html: str) -> str | None:
    start = html.find(_MARKER)
    if start == -1:
        return None
    start += len(_MARKER)
    end = html.find("</script>", start)
    return html[start:end if end != -1 else len(html)].strip()


def _dicts(values: Any) -> list[dict[str, Any]]:
    return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []


def _evaluate(script: str) -> Any:
    head = _IIFE_HEAD_RE.match(script)
    if head is None:
        return _Reader(script, 0, {}).value()
    ret = re.compile(r"return\s*(?=[{\[])").search(script, head.end())
    if ret is None:
        raise PayloadError("payload function has no return value")
    return _Reader(script, ret.end(), _arguments(script)).value()


def _arguments(script: str) -> dict[str, Any]:
    """Map the payload function's parameter names to the values passed in."""
    head = _IIFE_HEAD_RE.match(script)
    if head is None:
        return {}
    names = [n.strip() for n in head.group(1).split(",") if n.strip()]
    pos = _skip_block(script, head.end() - 1)
    if pos is None or not script.startswith("(", pos):
        return {}
    reader = _Reader(script, pos + 1, {})
    try:
        values = reader.sequence(")")
    except (PayloadError, IndexError):
        return {}
    return dict(zip(names, values))


def _skip_block(text: str, pos: int) -> int | None:
    """Return the index just past the ``{...}`` block that opens at ``pos``."""
    depth = 0
    for m in re.compile(_STRING_RE.pattern + r"|[{}]", re.DOTALL).finditer(text, pos):
        if m.group() == "{":
            depth += 1
        elif m.group() == "}":
            depth -= 1
            if depth == 0:
                return m.end()
    return None


def _find_search_state(tree: Any) -> dict[str, Any] | None:
    """Locate the node that owns the ``results`` list."""
    if isinstance(tree, dict):
        state = tree.get("state")
        search = state.get("search") if isinstance(state, dict) else None
        if isinstance(search, dict) and isinstance(search.get("results"), list):
            return search
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if isinstance(node.get("results"), list):
                return node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


class _Reader:
    """Recursive-descent reader for JavaScript literals."""

    def __init__(self, text: str, pos: int, env: dict[str, Any]) -> None:
        self.text = text
        self.pos = pos
        self.env = env

    def value(self) -> Any:
        self._space()
        ch = self.text[self.pos]
        if ch == "{":
            return self._object()
        if ch == "[":
            self.pos += 1
            return self.sequence("]")
        if ch in "\"'":
            return self._string()
        if ch == "!":
            self.pos += 1
            return not self.value()
        m = _NUMBER_RE.match(self.text, self.pos)
        if m:
            self.pos = m.end()
            return self._number(m.group())
        m = _IDENT_RE.match(self.text, self.pos)
        if m:
            self.pos = m.end()
            return self._word(m.group())
        raise PayloadError(f"unexpected {self.text[self.pos:self.pos + 20]!r} at {self.pos}")

    def sequence(self, closing: str) -> list[Any]:
        """Read comma-separated values up to and including ``closing``."""
        out: list[Any] = []
        while True:
            self._space()
            ch = self.text[self.pos]
            if ch == closing:
                self.pos += 1
                return out
            if ch == ",":
                self.pos += 1
                continue
            out.append(self.value())

    def _object(self) -> dict[str, Any]:
        self.pos += 1
        out: dict[str, Any] = {}
        while True:
            self._space()
            ch = self.text[self.pos]
            if ch == "}":
                self.pos += 1
                return out
            if ch == ",":
                self.pos += 1
                continue
            if ch in "\"'":
                key = self._string()
            else:
                m = re.compile(r"[\w$]+").match(self.text, self.pos)
                if m is None:
                    raise PayloadError(f"bad object key at {self.pos}")
                key = m.group()
                self.pos = m.end()
            self._space()
            if self.text[self.pos] != ":":
                raise PayloadError(f"missing ':' at {self.pos}")
            self.pos += 1
            out[key] = self.value()

    def _word(self, word: str) -> Any:
        if word == "true":
            return True
        if word == "false":
            return False
        if word == "void":  # ``void 0``
            self.value()
            return None
        if word == "new":  # ``new Map([...])`` carries nothing we need
            self.value()
            return None
        # Member access and calls (``Array(3)``, ``a.b``) carry nothing we need.
        called = False
        while self.pos < len(self.text) and self.text[self.pos] in ".(":
            called = True
            if self.text[self.pos] == "(":
                self.pos += 1
                self.sequence(")")
            else:
                m = _IDENT_RE.match(self.text, self.pos + 1)
                if m is None:
                    raise PayloadError(f"bad member access at {self.pos}")
                self.pos = m.end()
        return None if called else self.env.get(word)

    def _string(self) -> str:
        m = _STRING_RE.match(self.text, self.pos)
        if m is None:
            raise PayloadError(f"unterminated string at {self.pos}")
        self.pos = m.end()
        return _unescape(m.group()[1:-1])

    @staticmethod
    def _number(raw: str) -> int | float:
        if raw.lower().startswith(("0x", "-0x")):
            return int(raw, 16)
        return float(raw) if any(c in raw for c in ".eE") else int(raw)

    def _space(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos].isspace():
            self.pos += 1
        if self.pos >= len(self.text):
            raise PayloadError("unexpected end of payload")


def _unescape(body: str) -> str:
    if "\\" not in body:
        return body

    def sub(m: re.Match[str]) -> str:
        esc = m.group(1)
        if esc.startswith("u{"):
            return chr(int(esc[2:-1], 16))
        if len(esc) > 1:  # \uXXXX / \xXX
            return chr(int(esc[1:], 16))
        return _SIMPLE_ESCAPES.get(esc, esc)

    out = _ESCAPE_RE.sub(sub, body)
    # Emoji arrive as two \uD83D\uDE00-style halves; join them into one character.
    if any("\ud800" <= ch <= "\udfff" for ch in out):
        out = out.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return out
