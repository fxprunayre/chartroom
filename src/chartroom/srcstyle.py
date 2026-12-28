"""Styles of the source record's WMS layers, reused to colour the vector tiles.

A WMS returns a layer's style as SLD (``GetStyles``). When its rules are the plain kind a
categorised map uses, one ``column = value`` filter and one colour each, they become the same
classes ``tiles.classify`` produces, so the tiles look like the map users know from the source
portal (Sextant's EUNIS habitats: grey rock, yellow sands, brown coarse sediments…).

The SLD is read rule by rule with regular expressions rather than as XML: MapServer cuts long
filters short (``</ogc:PropertyIsEq</ogc:Filter>``), which leaves the document malformed while
every value and colour is still there.
"""

from __future__ import annotations

import hashlib
import html
import re
from urllib.parse import quote

import duckdb

from . import http

SLD = "application/vnd.ogc.sld+xml"
MIN_COVERAGE = 0.5  # share of the filled rows the rules must colour, or the style is not for this table

_RULE = re.compile(r"<(?:\w+:)?Rule\b[^>]*>(.*?)</(?:\w+:)?Rule>", re.S)
_NAME = re.compile(r"<(?:\w+:)?Name>(.*?)</(?:\w+:)?Name>", re.S)
_EQUAL = re.compile(r"PropertyIsEqualTo\b[^>]*>\s*<(?:\w+:)?PropertyName>(.*?)</(?:\w+:)?PropertyName>\s*"
                    r"<(?:\w+:)?Literal>(.*?)</(?:\w+:)?Literal>", re.S)
_OTHER_FILTER = re.compile(r"PropertyIs(?!Eq)[A-Za-z]+|<(?:\w+:)?(?:Or|And|Not)\b|<(?:\w+:)?ElseFilter")
_PARAM = re.compile(r"<(?:\w+:)?(?:Css|Svg)Parameter\s+name=\"(fill|stroke)\"\s*>\s*(#[0-9A-Fa-f]{6})\s*<", re.S)


def getstyles_url(href: str, layer: str) -> str:
    return f"{href}{'&' if '?' in href else '?'}SERVICE=WMS&VERSION=1.1.1&REQUEST=GetStyles&LAYERS={quote(layer)}"


def fetch(href: str, layer: str, refresh: bool = False) -> str | None:
    """The layer's SLD, cached under var/cache/http (``refresh`` at import), or None."""
    url = getstyles_url(href, layer)
    try:
        data = http.get_bytes(url, cache_key="sld/" + hashlib.sha1(url.encode()).hexdigest()[:20] + ".sld", refresh=refresh)
    except Exception:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    return text if "StyledLayerDescriptor" in text and "<" in text else None


def parse(text: str) -> list[dict]:
    """[{name, property, value, color, simple}] per rule; ``simple``: one equality filter, nothing else."""
    rules = []
    for body in _RULE.findall(text):
        name = _NAME.search(body)
        eq = _EQUAL.findall(body)
        params = dict(_PARAM.findall(body))
        rules.append({"name": html.unescape(name.group(1).strip()) if name else None,
                      "property": html.unescape(eq[0][0].strip()) if eq else None,
                      "value": html.unescape(eq[0][1]) if eq else None,
                      "color": (params.get("fill") or params.get("stroke") or "").lower() or None,
                      "simple": len(eq) == 1 and not _OTHER_FILTER.search(body)})
    return rules


def _norm(v: str) -> str:
    return re.sub(r"\s+", " ", v).strip().lower()


_CODE = re.compile(r"^\s*([A-Za-z]{0,3}\d+(?:\.\d+)*)\s*:\s")


def _code(v: str) -> str | None:
    """The code before "CODE : label" (EUNIS), to match a value whose label is spelled differently."""
    m = _CODE.match(v)
    return m.group(1).upper() if m else None


def classes(sources: list[dict], data_files: list, dropped: list[str]) -> dict | None:
    """Classes for ``tiles.style`` from the SLDs of ``sources`` ([{href, layer, sld}]), or None when
    their rules are not one-column categories, the column is not in the data, or they colour less
    than half the rows. Values keep the source's order (its legend); rules for values the table
    does not hold are left out; a value matches ignoring case and spaces, or by its leading code."""
    rules = [r for src in sources for r in parse(src["sld"])]
    usable = [r for r in rules if r["simple"] and r["color"]]
    if not usable or len(usable) < 0.8 * len(rules) or len({r["property"] for r in usable}) != 1:
        return None
    prop = usable[0]["property"]
    con = duckdb.connect()
    files = ", ".join(f"'{f}'" for f in data_files)
    cols = [c for (c,) in con.execute(f"SELECT column_name FROM (DESCRIBE SELECT * FROM read_parquet([{files}], union_by_name => true))").fetchall()]
    column = next((c for c in cols if c == prop), None) or next((c for c in cols if c.lower() == prop.lower()), None)
    if not column or column in dropped:
        con.close()
        return None
    counts = dict(con.execute(f'SELECT "{column}"::VARCHAR, count(*) FROM read_parquet([{files}], union_by_name => true) '
                              f'WHERE "{column}" IS NOT NULL GROUP BY 1').fetchall())
    total = con.execute(f"SELECT count(*) FROM read_parquet([{files}], union_by_name => true)").fetchone()[0]
    con.close()
    by_norm, by_code = {}, {}
    for v in counts:
        by_norm.setdefault(_norm(v), []).append(v)
        if _code(v):
            by_code.setdefault(_code(v), []).append(v)
    values, seen, used = [], set(), 0
    for r in usable:  # the value, ignoring case and spaces, or with the same leading code
        hits = ([r["value"]] if r["value"] in counts else []) + by_norm.get(_norm(r["value"]), []) \
            + by_code.get(_code(r["value"]) or "", [])  # every spelling of the code ("fine sand", "fine sands")
        used += bool(hits)
        for v in hits:
            if v not in seen:
                seen.add(v)
                values.append({"value": v, "rows": counts[v], "color": r["color"]})
    if len(sources) > 1:  # rules of several layers (Atlantic, Mediterranean): one legend in value order
        values.sort(key=lambda v: (_code(v["value"]) or "~", v["value"].lower()))
    filled = sum(counts.values())
    matched = sum(v["rows"] for v in values)
    if not filled or matched < MIN_COVERAGE * filled:
        return None
    return {"column": column, "kind": "source", "values": values, "other": filled - matched, "rows": total,
            "rules": len(rules), "unused_rules": len(usable) - used,
            "layers": [s["layer"] for s in sources]}
