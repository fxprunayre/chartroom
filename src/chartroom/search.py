"""Search on metadata and on data (PLAN.md §6.3, S5).

Two parts:

- ``value_index``: written into the lake before freeze (``idx.value_index``), so that
  "which datasets contain this value" is also a SQL query on the public lake. One row per
  distinct short text value of each lake table, matched to vocabulary concepts when possible.
- ``build``: a static Pagefind index (``public/pagefind/``), one record per resource. Its
  content is the metadata, the tag labels (with their ancestors: a cruise brings its ship)
  and the data values; its filters are the facets. Each record points to a resource page
  ``public/r/<id>.html`` that links to the browser, the record, the SQL console and the source.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import shutil
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote, urlparse

import duckdb

from . import derive, lake, overviews, site
from .config import Settings

MAX_DISTINCT = 20000     # columns with more distinct values are identifiers or measures: not indexed
MAX_VALUE_LEN = 200
MAX_VALUES_PER_RESOURCE = 60000
LANGUAGE = "fr"          # Pagefind splits its index by language; the content is mostly French


def _text(ml, prefer=("en", "fr", "und")) -> str:
    if ml is None:
        return ""
    if isinstance(ml, str):
        try:
            ml = json.loads(ml)
        except ValueError:
            return ml
    if isinstance(ml, str):
        return ml
    for k in prefer:
        if ml.get(k):
            return ml[k]
    return next((v for v in ml.values() if v), "")


# ── value index (in the lake) ─────────────────────────────────────────────────

# names of people (annotators, operators …) stay in the data as published, out of the search index
PERSONAL = re.compile(r"(first|last|given|family|sur|user|author|operator|observer|annotator)[_ ]?name|^(firstname|lastname|"
                      r"surname|user|user_id|author|operator|observer|annotator|email|e-mail)$", re.I)

def value_index(con: duckdb.DuckDBPyConnection) -> int:
    """Rebuild idx.value_index, written to the lake only when its content changed.

    It is built in a temporary table first: rewriting an unchanged index at each release only
    added files to the lake's history (213 files for 6 in use).
    """
    con.execute("CREATE SCHEMA IF NOT EXISTS lk.idx")
    con.execute("""CREATE OR REPLACE TEMP TABLE _vi (
        resource_id VARCHAR, lake_table VARCHAR, "column" VARCHAR, value VARCHAR, value_norm VARCHAR,
        n_rows BIGINT, concept_uri VARCHAR)""")
    for rid, table, _ in lake.resource_tables(con):
        ns, tbl = table.split(".", 1)
        qt = f"lk.{lake.quote_ident(ns)}.{lake.quote_ident(tbl)}"
        budget = MAX_VALUES_PER_RESOURCE
        for name, ctype in lake.rows(con, f"SELECT column_name, column_type FROM (DESCRIBE {qt})"):
            if ctype != "VARCHAR" or budget <= 0 or PERSONAL.search(name):
                continue
            qc = lake.quote_ident(name)
            n = lake.rows(con, f"SELECT approx_count_distinct({qc}) FROM {qt}")[0][0] or 0
            if n == 0 or n > MAX_DISTINCT:
                continue
            con.execute(f"""
                INSERT INTO _vi
                SELECT ?, ?, ?, v, lower(strip_accents(v)), n, NULL FROM (
                    SELECT trim({qc}) AS v, count(*) AS n FROM {qt}
                    WHERE {qc} IS NOT NULL AND length(trim({qc})) BETWEEN 1 AND {MAX_VALUE_LEN}
                      -- numbers kept as text (coordinates) and links say nothing to a text search
                      AND TRY_CAST(replace(trim({qc}), ',', '.') AS DOUBLE) IS NULL
                      AND NOT regexp_matches(trim({qc}), '^(https?|ftp)://')
                    GROUP BY 1 ORDER BY n DESC LIMIT {budget})""", [rid, table, name])
            budget -= n
    # values that are a concept's notation or label (e.g. a sea area name, a ship code)
    con.execute("""
        UPDATE _vi v SET concept_uri = m.uri FROM (
            SELECT DISTINCT ON (k) k, uri FROM (
                SELECT lower(strip_accents(notation)) AS k, uri FROM lk.vocab.concepts WHERE notation IS NOT NULL
                UNION ALL
                SELECT lower(strip_accents(unnest(json_extract_string(pref_label, '$.*')))), uri FROM lk.vocab.concepts)
            WHERE length(k) > 2 ORDER BY k, uri) m
        WHERE v.value_norm = m.k""")
    exists = lake.rows(con, "SELECT count(*) FROM duckdb_tables() WHERE database_name = 'lk' AND schema_name = 'idx' "
                            "AND table_name = 'value_index'")[0][0]
    if not exists or lake.rows(con, "SELECT count(*) FROM ((FROM _vi EXCEPT ALL FROM lk.idx.value_index) "
                                    "UNION ALL (FROM lk.idx.value_index EXCEPT ALL FROM _vi))")[0][0]:
        con.execute("CREATE OR REPLACE TABLE lk.idx.value_index AS FROM _vi ORDER BY resource_id, \"column\", value")
    n = lake.rows(con, "SELECT count(*) FROM _vi")[0][0]
    con.execute("DROP TABLE _vi")
    return n


# ── facets ────────────────────────────────────────────────────────────────────

def facets(con: duckdb.DuckDBPyConnection) -> dict[str, dict[str, list[str]]]:
    """resource id → filter name → values."""
    out: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    def add(sql: str, name: str, params=()):
        for rid, val in lake.rows(con, sql, list(params)):
            if val:
                out[rid][name].add(val)

    add("SELECT id, type FROM lk.meta.resources", "type")
    add("SELECT r.id, coalesce(n.title->>'$.en', n.title->>'$.fr', upper(replace(r.namespace, '_', ' '))) "
        "FROM lk.meta.resources r LEFT JOIN lk.meta.namespaces n ON n.id = r.namespace", "group")
    add("SELECT id, publisher FROM lk.meta.resources", "publisher")
    add("SELECT id, CASE WHEN lake_table IS NULL AND id NOT IN (SELECT resource_id FROM lk.meta.rasters "
        "UNION ALL SELECT resource_id FROM lk.meta.pointclouds) "
        "THEN 'metadata only' ELSE 'with data' END FROM lk.meta.resources", "data")
    add("SELECT resource_id, 'raster' FROM lk.meta.rasters", "format")
    add("SELECT resource_id, 'point cloud' FROM lk.meta.pointclouds", "format")
    add("SELECT r.id, CASE WHEN bool_or(c.type = 'geometry') THEN 'vector' ELSE 'table' END FROM lk.meta.resources r "
        "JOIN lk.meta.columns c ON c.resource_id = r.id WHERE r.lake_table IS NOT NULL GROUP BY r.id", "format")
    add("SELECT DISTINCT resource_id, 'raster series' FROM lk.meta.rasters WHERE item_id IS NOT NULL", "format")
    add("SELECT resource_id, 'several tables' FROM lk.meta.tables GROUP BY 1 HAVING count(*) > 1", "format")
    add("""SELECT DISTINCT m.resource_id, coalesce(c.title->>'$.en', c.title->>'$.fr', c.title->>'$.und', c.id)
           FROM lk.meta.membership m JOIN lk.meta.catalogue_closure cc ON cc.catalogue_id = m.catalogue_id
           JOIN lk.meta.catalogues c ON c.id = cc.ancestor_id""", "catalogue")
    label = "coalesce(c.pref_label->>'$.en', c.pref_label->>'$.fr', c.pref_label->>'$.und', t.label)"
    for scheme, name in (("iho-sea-areas", "sea area"), ("msfd-subregions", "MSFD subregion"), ("cruises", "cruise")):
        add(f"""SELECT t.resource_id, {label} FROM lk.meta.tags t LEFT JOIN lk.vocab.concepts c ON c.uri = t.concept_uri
                WHERE t.scheme = ? AND t.source <> 'suggested'""", name, [scheme])
    # ships: tagged directly, or through a cruise (concept closure), never from a suggestion
    add("""SELECT DISTINCT t.resource_id, coalesce(s.pref_label->>'$.en', s.pref_label->>'$.fr', s.pref_label->>'$.und')
           FROM lk.meta.tags t JOIN lk.vocab.concept_closure cl ON cl.uri = t.concept_uri
           JOIN lk.vocab.concepts s ON s.uri = cl.ancestor AND s.scheme_id = 'fleet' AND len(s.broader) > 0
           WHERE t.source <> 'suggested'""", "ship")
    return {rid: {k: sorted(v) for k, v in f.items()} for rid, f in out.items()}


# ── records + pages ───────────────────────────────────────────────────────────

def _content_data(con) -> dict[str, dict]:
    """Everything _content needs that is not in meta.resources, for every resource at once
    (one query per table instead of five per resource)."""
    q = lambda sql: lake.by_resource(con, sql)
    return {
        # tag labels, with every label of their ancestors (a cruise brings its ship, a ship its category)
        "ancestors": q("""SELECT DISTINCT t.resource_id, unnest(json_extract_string(c.pref_label, '$.*')) AS label
                          FROM lk.meta.tags t JOIN lk.vocab.concept_closure cl ON cl.uri = t.concept_uri
                          JOIN lk.vocab.concepts c ON c.uri = cl.ancestor
                          WHERE t.source <> 'suggested' ORDER BY 1, 2"""),
        "labels": q("""SELECT DISTINCT resource_id, label FROM lk.meta.tags
                       WHERE source <> 'suggested' AND label IS NOT NULL ORDER BY 1, 2"""),
        "columns": q("SELECT resource_id, name, coalesce(description, '') AS description FROM lk.meta.columns ORDER BY resource_id, rowid"),
        "values": q('SELECT resource_id, "column", value FROM lk.idx.value_index ORDER BY resource_id, "column", n_rows DESC, value'),
        "copc": q("SELECT resource_id, href FROM lk.meta.pointclouds ORDER BY resource_id, href"),
    }


def _content(data: dict[str, dict], r: dict) -> tuple[str, list[str]]:
    """Searchable text of one resource, and its data values (for the page)."""
    rid = r["id"]
    parts = [_text(r["title"]), _text(r["title"], ("fr", "en", "und")), _text(r["description"]),
             " ".join(r["keywords"] or []), r["publisher"] or ""]
    if r["lineage"]:
        parts.append(_text(r["lineage"]))
    parts += [x["label"] for x in data["ancestors"].get(rid, []) if x["label"]]
    parts += [x["label"] for x in data["labels"].get(rid, [])]
    cols = [(x["name"], x["description"]) for x in data["columns"].get(rid, [])]
    if cols:
        parts.append("Columns: " + ", ".join(f"{n} {d}".strip() for n, d in cols))
    rows = [(x["column"], x["value"]) for x in data["values"].get(rid, [])]
    values = [f"{c}: {v}" for c, v in rows]
    if rows:
        by_col: dict[str, list[str]] = defaultdict(list)
        for c, v in rows:
            by_col[c].append(v)
        parts.append("Data values. " + " ".join(f"{c}: {' · '.join(vs)}." for c, vs in by_col.items()))
    return "\n".join(p for p in parts if p), values


def browser_href(s: Settings, coll: Path) -> str:
    return f"{s.base_url}browser/#/{coll.relative_to(s.stac).as_posix()}"


def images(s: Settings, r: dict, coll: Path | None) -> list[tuple[str, str]]:
    """(url, caption) for the source record's overviews, then the thumbnail drawn from the data."""
    out = [(o["url"], o["title"] or "Overview from the source record")
           for o in overviews.resolve(s, r, coll.parent if coll else None)]
    if coll and (coll.parent / "thumbnail.png").exists():
        out.append((f"{s.base_url}stac/{coll.parent.relative_to(s.stac).as_posix()}/thumbnail.png", "Drawn from the data"))
    return out


def table_sql(table: str, geom: str | None) -> str:
    """The first rows of a lake table; its geometry left out (a polygon layer's can weigh megabytes)."""
    ns, tb = table.split(".", 1)
    if not geom:
        return f'SELECT * FROM cat."{ns}"."{tb}" LIMIT 100'
    return (f'-- geometry left out: ST_AsText({geom}) or ST_GeometryType({geom}) to see it\n'
            f'SELECT * EXCLUDE ("{geom}") FROM cat."{ns}"."{tb}" LIMIT 100')


FACET_LABELS = {"type": "Type", "data": "Data", "format": "Format", "ship": "Ship", "cruise": "Cruise", "sea area": "Sea area",
                "MSFD subregion": "MSFD subregion", "catalogue": "Catalogues", "group": "Group", "publisher": "Publisher"}


def page(s: Settings, r: dict, f: dict[str, list[str]], coll: Path | None, values: list[str], via: str | None,
         imgs: list[tuple[str, str]], tables: list[tuple[str, str | None]] = (), related: list[dict] = (),
         colls: list[Path] = (), copcs: list[str] = (), geoms: dict[str, str | None] | None = None) -> str:
    e = html.escape
    title = _text(r["title"])
    primary, links = [], []
    if coll:
        primary.append(f"<a class='btn' href='{e(browser_href(s, coll))}'>Open in the browser</a>")
    if coll and r["lake_table"]:
        q = table_sql(r["lake_table"], (geoms or {}).get(r["lake_table"]))
        primary.append(f"<a class='btn' href='../sql.html?q={quote(q)}'>Query in SQL</a>")
    for u in copcs:  # the copc.io viewer reads the COPC from this server by range request
        primary.append(f"<a class='btn' href='https://viewer.copc.io/?copc={quote(u, safe=':/')}'>View the point cloud</a>")
    links.append(f"<a class='btn-outline' href='../records/items/{lake.path_id(r['id'])}.json'>Record (OGC API Records)</a>")
    if via:
        links.append(f"<a class='btn-outline' href='{e(via)}'>Source record</a>")
    order = [k for k in FACET_LABELS if k in f] + sorted(k for k in f if k not in FACET_LABELS)
    facts = "".join(f"<dt class='text-slate-500'>{e(FACET_LABELS.get(k, k.capitalize()))}</dt>"
                    f"<dd class='flex flex-wrap gap-1'>{''.join(f'<span class=tag>{e(v)}</span>' for v in sorted(f[k]))}</dd>"
                    for k in order)
    sections = []
    if len(tables) > 1:
        items = "".join(f"<tr><td><code>{e(t)}</code></td><td>{e(ttl or '')}</td>"
                        f"<td><a href='../sql.html?q={quote(table_sql(t, (geoms or {}).get(t)))}'>SQL</a></td></tr>"
                        for t, ttl in tables)
        sections.append(f"<h2 class='section-title'>Tables</h2><div class='table-wrap'><table><thead><tr><th>Lake table</th>"
                        f"<th>Content</th><th></th></tr></thead><tbody>{items}</tbody></table></div>")
    if len(colls) > 1 and len(tables) <= 1:  # e.g. a DEM and its point cloud
        items = "".join(f"<li><a href='{e(browser_href(s, c))}'>{e(json.loads(c.read_text()).get('title') or c.parent.name)}</a></li>"
                        for c in colls if c.exists())
        sections.append(f"<h2 class='section-title'>Collections</h2><ul class='list-disc space-y-1 pl-5'>{items}</ul>")
    if related:
        items = []
        for x in related:
            if x["known"]:
                a = f"<a href='{lake.path_id(x['target'])}.html'>{e(x['title'] or x['target'])}</a>"
            elif x["doi"]:
                a = f"<a href='https://doi.org/{e(x['target'])}'>doi:{e(x['target'])}</a>"
            elif via:
                a = f"<a href='{e(via.rsplit('/', 1)[0] + '/' + x['target'])}'>{e(x['target'])}</a> <span class='text-slate-400'>(source catalogue)</span>"
            else:
                a = e(x["target"])
            items.append(f"<li><span class='text-slate-500'>{e(x['label'])}:</span> {a}</li>")
        sections.append(f"<h2 class='section-title'>Related</h2><ul class='space-y-1'>{''.join(items)}</ul>")
    if values:
        shown = values[:200]
        sections.append(
            f"<details class='mt-10 rounded-xl border border-slate-200 px-4 py-3'><summary class='cursor-pointer font-semibold text-brand-900'>"
            f"Values found in the data <span class='badge-grey'>{len(values)}</span></summary><ul class='mt-3 columns-2 gap-6 text-sm sm:columns-3'>"
            + "".join(f"<li class='break-words'>{e(v)}</li>" for v in shown) + ("<li>…</li>" if len(values) > len(shown) else "")
            + "</ul></details>")
    thumbs = "".join(f"<figure><a href='{e(u)}'><img class='w-full rounded-xl border border-slate-200 bg-slate-50' src='{e(u)}' alt='' "
                     f"loading='lazy'></a><figcaption class='mt-1.5 text-xs text-slate-500'>{e(c)}</figcaption></figure>" for u, c in imgs)
    badges = "".join(f"<span class='badge'>{e(t)}</span>" for t in f.get("type", [])) + \
             "".join(f"<span class='badge-grey'>{e(t)}</span>" for t in f.get("format", []))
    body = f"""<nav class='mb-4 text-sm text-slate-500' aria-label='Breadcrumb'><a class='text-slate-500' href='../index.html'>Home</a>
<span class='mx-1.5 text-slate-300'>/</span><a class='text-slate-500' href='../search.html'>Search</a></nav>
<div class='grid items-start gap-10 lg:grid-cols-[minmax(0,1fr)_18rem]'><div>
<h1 class='text-3xl leading-tight'>{e(title)}</h1>
<div class='mt-3 flex flex-wrap items-center gap-2 text-sm text-slate-500'>{badges}<span>{e(r['publisher'] or '')}</span>
<code class='text-xs text-slate-500'>{e(r['id'])}</code></div>
<div class='mt-5 flex flex-wrap gap-2'>{''.join(primary)}{''.join(links)}</div>
<div class='prose prose-slate mt-6 max-w-none whitespace-pre-line'>{e(_text(r['description']))}</div>
<dl class='mt-8 grid grid-cols-[max-content_1fr] gap-x-6 gap-y-2 text-sm'>{facts}</dl>
{''.join(sections)}</div>
<aside class='flex flex-col gap-5'>{thumbs}</aside></div>"""
    return site.layout(s, title, body, active="search", prefix="../", lang=LANGUAGE)


class _NoPollDelay:
    """asyncio as seen by the Pagefind service module, without its fixed delay: pagefind 1.6.0's Python wrapper
    sleeps 0.1 s before reading each answer of its index process (readuntil already waits for data), which made
    the index cost 0.1 s per record: 55 s for 523 records, ~30 min for Sextant."""

    def __getattr__(self, name):
        return getattr(asyncio, name)

    @staticmethod
    async def sleep(delay, result=None):
        return await asyncio.sleep(0, result)


async def _write_index(records: list[dict], out: Path) -> None:
    import pagefind.service as pf_service
    shutil.rmtree(out, ignore_errors=True)
    pf_service.asyncio = _NoPollDelay()
    try:
        await _add_all(records, out)
    finally:
        pf_service.asyncio = asyncio


async def _add_all(records: list[dict], out: Path) -> None:
    from pagefind.index import IndexConfig, PagefindIndex
    async with PagefindIndex(IndexConfig(output_path=str(out))) as index:
        # sent in batches without waiting for each answer: one at a time, the round trips to the Pagefind
        # process were 62 s for 523 records
        for i in range(0, len(records), 200):
            await asyncio.gather(*(index.add_custom_record(**rec) for rec in records[i:i + 200]))
        await index.write_files()


def build(con: duckdb.DuckDBPyConnection, s: Settings, coll_paths: dict[str, list[Path]], via: dict[str, str]) -> int:
    fs = facets(con)
    pages = s.public / "r"
    shutil.rmtree(pages, ignore_errors=True)
    pages.mkdir(parents=True)
    records = []
    all_tables = lake.resource_tables(con)
    geoms = {t: derive.geometry_column(con, t) for _, t, _ in all_tables}
    data = _content_data(con)
    related = lake.related_all(con)
    for r in lake.dicts(con, "SELECT * FROM lk.meta.resources ORDER BY id"):
        content, values = _content(data, r)
        f = fs.get(r["id"], {})
        coll = (coll_paths.get(r["id"]) or [None])[0]
        imgs = images(s, r, coll)
        tables = [(t, ttl) for rid, t, ttl in all_tables if rid == r["id"]]
        copcs = [f"{s.base_url}stac/{x['href']}" for x in data["copc"].get(r["id"], [])]
        (pages / f"{lake.path_id(r['id'])}.html").write_text(page(s, r, f, coll, values, via.get(r["id"]), imgs, tables,
                                                    related.get(r["id"], []), coll_paths.get(r["id"]) or [], copcs, geoms))
        abstract = " ".join(_text(r["description"]).split())
        meta = {"title": _text(r["title"]), "type": r["type"] or "",
                "description": abstract[:260] + ("…" if len(abstract) > 260 else "")}
        if imgs:  # the authors' overview first, else the one drawn from the data
            meta["image"] = imgs[0][0]
        records.append({"url": f"/r/{lake.path_id(r['id'])}.html", "content": content, "language": LANGUAGE,
                        "meta": meta, "filters": f, "sort": {"title": meta["title"].casefold()}})
    asyncio.run(_write_index(records, s.public / "pagefind"))
    return len(records)


def write_pages(s: Settings) -> None:
    site.write_assets(s)
    site.render_static(s, "search.html")


# ── browser ───────────────────────────────────────────────────────────────────

def site_bar(s: Settings) -> str:
    """The site's own header (``site.header``) above the Portolan browser, with "Browser" as the current
    page. The browser keeps its own interface and has no header option: the app mounts on <body> and
    replaces its content, so a script puts the header before the app's root, and again if the app
    redraws. The header lives in a shadow root with the site's stylesheet, so Tailwind and the
    browser's Bootstrap never see each other. The browser's own logo and title are hidden (the site
    header carries them); its tools (sidebar, favourites, catalogue, language) stay."""
    inner = ("<style>:host{display:block;min-height:3.5rem;position:relative;z-index:30}</style>"
             "<link rel='stylesheet' href='../assets/site.css'>" + site.header(s, active="browser", prefix="../"))
    hide = ("#stac-browser > header .site .title { display: none !important; }"
            " #stac-browser > header .site .user { margin-left: auto; }")
    # in <head>: the app replaces <body>'s content when it mounts, a <style> there would go with it
    return ("<script>(() => { const html = " + json.dumps(inner) + ";\n"
            "const css = document.createElement('style'); css.textContent = " + json.dumps(hide) + "; document.head.append(css);\n"
            "const put = () => { const app = document.getElementById('stac-browser');\n"
            "  if (!app || document.getElementById('site-header-host')) return;\n"
            "  const host = document.createElement('div'); host.id = 'site-header-host';\n"
            "  host.attachShadow({ mode: 'open' }).innerHTML = html; app.before(host); };\n"
            "new MutationObserver(put).observe(document.body, { childList: true }); put(); })();</script>")


def browser(s: Settings, log=print) -> bool:
    dist = s.browser_dist_path
    out = s.public / "browser"
    if (dist / "index.html").exists():
        shutil.rmtree(out, ignore_errors=True)
        shutil.copytree(dist, out, ignore=shutil.ignore_patterns("CNAME", "mockServiceWorker.js", "*.map"))
    elif (out / "index.html").exists():
        # no build here (a server given a copy of public/): configure the installed browser again, for this
        # base URL, so a copy built for another address still works
        log(f"  browser: no build at {dist}; reconfiguring the installed one")
    else:
        log(f"  browser: no build at {dist} (DYNAMIC_CONFIG=true pnpm build in portolan-browser); skipped")
        return False
    # The LERC decoder (emscripten) asks for assets/lerc-wasm.wasm while the build ships it hashed
    # (lerc-wasm-<hash>.wasm): LERC-compressed COGs would not draw. Serve each hashed wasm under its plain name too.
    for w in (out / "assets").glob("*-*.wasm"):
        plain = w.with_name(re.sub(r"-[A-Za-z0-9_]{6,}\.wasm$", ".wasm", w.name))
        if plain != w and not plain.exists():
            shutil.copy2(w, plain)
    cfg = {
        "catalogUrl": f"{s.base_url}stac/catalog.json",
        "catalogTitle": s.host_name,
        "allowExternalAccess": False,
        "historyMode": "hash",
        "pathPrefix": f"{urlparse(s.base_url).path}browser/",
        "catalogImage": f"{s.base_url}browser/portolan-logo.svg",
        "registryUrl": None,
        "footerLinks": [{"label": "Search", "url": f"{s.base_url}search.html"},
                        {"label": "SQL console", "url": f"{s.base_url}sql.html"},
                        {"label": "Portals", "url": f"{s.base_url}views/index.json"}],
    }
    # turn on runtime configuration (portolan-browser docs/options.md): uncomment the <!--RC … RC-->
    # block of the DYNAMIC_CONFIG build, and point its <base> at where the browser is served
    index = out / "index.html"
    page_html = index.read_text().replace("<!--RC", "").replace("RC-->", "")
    page_html = re.sub(r'<base href="[^"]*" id="stac-browser-base">',
                       f'<base href="{urlparse(s.base_url).path}browser/" id="stac-browser-base">', page_html)
    page_html = page_html.replace('href="/portolan-logo.svg"', 'href="portolan-logo.svg"')
    page_html = re.sub(r'<script>\(\(\) => \{ const html = "<style>:host.*?</script>', "", page_html, flags=re.S)  # an earlier bar
    page_html = page_html.replace("</body>", site_bar(s) + "</body>", 1)
    index.write_text(page_html)
    (out / "runtime-config.js").write_text("window.STAC_BROWSER_CONFIG = " + json.dumps(cfg, indent=2) + ";\n")
    log(f"  browser: {out} (catalog {cfg['catalogUrl']})")
    return True
