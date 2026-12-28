"""Import of GeoNetwork 4.x records (PLAN.md §6.5), e.g. Sextant.

Mapping source: the search-index document (Q11), one mapper for ISO 19139, ISO 19115-3 and
Dublin Core. The native XML is kept unchanged in ``meta.source_records`` (D12).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from urllib.parse import quote

import duckdb
import httpx

from . import ingest, lake, overviews, srcstyle, vocab
from .config import SETTINGS
from .http import get_bytes, get_json, post_json
from .links import Link, choose_data_source, classify

MAPPER_VERSION = "gn4.4-index/0.5"  # bump when the mapping changes: records are mapped again
PSEUDO_GROUPS = {"INTERNET", "INTRANET", "GUEST", "SAMPLE", "ALL"}
LANGS = {"langfre": "fr", "langeng": "en", "langspa": "es", "langger": "de", "langita": "it", "langpor": "pt"}
PRIVATE_FIELDS = {"userinfo", "owner", "ownerName"}  # personal data of editors: never stored
GROUP_LANGS = {"fre": "fr", "eng": "en", "spa": "es", "ger": "de", "ita": "it", "por": "pt"}


class GeoNetwork:
    def __init__(self, url: str):
        self.url = url.rstrip("/")
        self.api = f"{self.url}/srv/api"
        self.catalog_id = re.sub(r"^https?://", "", self.url)
        self._groups: dict[str, dict] = {}
        self._sources: list[dict] | None = None
        self._groups_by_name: dict[str, dict] | None = None

    def index_docs(self, uuids: list[str]) -> dict[str, dict]:
        """uuid → search-index document, 100 records per request; records not found are left out."""
        out = {}
        for i in range(0, len(uuids), 100):
            chunk = uuids[i:i + 100]
            r = post_json(f"{self.api}/search/records/_search", {"size": len(chunk), "query": {"ids": {"values": chunk}}})
            for h in r["hits"]["hits"]:
                out[h["_source"].get("uuid") or h["_id"]] = h["_source"]
        return out

    def index_doc(self, uuid: str) -> dict | None:
        return self.index_docs([uuid]).get(uuid)

    def xml(self, uuid: str) -> str:
        # identifiers may hold a slash (ifremer.fr/98803): encoded, or the API answers 404
        return get_bytes(f"{self.api}/records/{quote(uuid, safe='')}/formatters/xml",
                         headers={"Accept": "application/xml"}).decode("utf-8")

    def children(self, uuid: str) -> list[str]:
        r = post_json(f"{self.api}/search/records/_search",
                      {"size": 500, "_source": ["uuid"], "query": {"term": {"parentUuid": uuid}}})
        return [h["_source"]["uuid"] for h in r["hits"]["hits"]]

    def group(self, gid: str) -> dict:
        if gid not in self._groups:
            try:
                self._groups[gid] = get_json(f"{self.api}/groups/{gid}", cache_key=f"gn/{self.catalog_id}/groups/{gid}.json")
            except Exception:
                self._groups[gid] = {"name": f"group_{gid}", "label": {}}
        return self._groups[gid]

    def groups_by_name(self) -> dict[str, dict]:
        """group name (as in groupPublished) → group, from one request (labels per language, description)."""
        if self._groups_by_name is None:
            try:
                gs = get_json(f"{self.api}/groups", cache_key=f"gn/{self.catalog_id}/groups.json")
            except Exception:
                gs = []
            self._groups_by_name = {g["name"]: g for g in gs if g.get("name")}
        return self._groups_by_name

    def subportals(self) -> dict[str, dict]:
        """groupPublished name → subportal, for the subportals filtered on one group."""
        if self._sources is None:
            self._sources = get_json(f"{self.api}/sources", cache_key=f"gn/{self.catalog_id}/sources.json")
        out = {}
        for s in self._sources:
            m = re.fullmatch(r"\s*\+groupPublished:(\S+)\s*", s.get("filter") or "")
            if s.get("type") == "subportal" and m:
                out[m.group(1)] = s
        return out


def namespace_row(gn: "GeoNetwork", namespace: str, group: dict, gid: str) -> dict:
    """The owning group's labels (title per language, description, website); no e-mail."""
    title = {GROUP_LANGS[k]: v.strip() for k, v in (group.get("label") or {}).items() if k in GROUP_LANGS and v and v.strip()}
    desc = (group.get("description") or "").strip()
    return {"id": namespace, "title": title or None, "description": {"und": desc} if desc else None,
            "website": (group.get("website") or "").strip() or None, "source_catalog": gn.url, "source_id": gid}


def view_row(gn: "GeoNetwork", g: str) -> dict:
    """A view (meta.catalogues row) for the records published to group ``g``: a portal when a subportal
    filters on that group, else a catalogue. Title and description are the group's (the subportal's own
    label is only its identifier on Sextant); no e-mail."""
    sp = gn.subportals().get(g, {})
    group = gn.groups_by_name().get(g, {})
    title = {GROUP_LANGS[k]: v.strip() for k, v in (group.get("label") or {}).items() if k in GROUP_LANGS and v and v.strip()}
    if not title:
        title = {LANGS.get("lang" + k, k): v for k, v in (sp.get("label") or {}).items() if v} or {"und": g}
    desc = (group.get("description") or "").strip()
    return {"id": f"{gn.catalog_id}/{g}", "parent_ids": [], "primary_parent": None, "kind": "portal" if sp else "catalogue",
            "title": title, "description": {"und": desc} if desc and desc not in title.values() else None,
            # a logo only when the source declares one (Sextant's sources/<id>/logo is a placeholder otherwise)
            "branding": {"logo": f"{gn.api}/sources/{sp['uuid']}/logo"} if sp.get("uuid") and sp.get("logo") else None,
            "rule": None, "source_catalog": gn.url, "source_filter": sp.get("filter") or f"+groupPublished:{g}",
            "generated_by": None, "concept_uris": []}


def refresh_views(con, gn: "GeoNetwork", log=print) -> int:
    """Bring the titles, descriptions, kinds and logos of this source's views up to date (two requests)."""
    rows = lake.dicts(con, "SELECT id, kind, title, description, branding FROM lk.meta.catalogues WHERE source_catalog = ?", [gn.url])
    norm = lambda v: json.loads(v) if isinstance(v, str) and v[:1] in "{[" else v
    n = 0
    for r in rows:
        new = view_row(gn, r["id"].split("/")[-1])
        if any(norm(r[k]) != new[k] for k in ("kind", "title", "description", "branding")):
            con.execute("UPDATE lk.meta.catalogues SET kind = ?, title = ?, description = ?, branding = ? WHERE id = ?",
                        [new["kind"], json.dumps(new["title"], ensure_ascii=False),
                         json.dumps(new["description"], ensure_ascii=False) if new["description"] else None,
                         json.dumps(new["branding"]) if new["branding"] else None, r["id"]])
            n += 1
    if n:
        log(f"  views: {n} of {len(rows)} updated from the source's groups")
    return n


def _changed_namespaces(con, rows: list[dict]) -> list[dict]:
    """The namespace rows that differ from the lake's (only those are written)."""
    if not rows:
        return []
    have = {r["id"]: r for r in lake.dicts(con, "SELECT * FROM lk.meta.namespaces WHERE list_contains(?, id)", [[r["id"] for r in rows]])}
    norm = lambda v: json.loads(v) if isinstance(v, str) and v[:1] in "{[" else v
    out = []
    for r in {r["id"]: r for r in rows}.values():
        h = have.get(r["id"])
        if h is None or any(norm(h.get(k)) != r[k] for k in r):
            out.append(r)
    return out


# ── mapping ───────────────────────────────────────────────────────────────────

def ml(obj) -> dict | None:
    """GeoNetwork multilingual object → {lang: text}."""
    if not obj:
        return None
    if isinstance(obj, list):
        obj = obj[0]
    out = {LANGS[k]: v for k, v in obj.items() if k in LANGS and v}
    if not out and obj.get("default"):
        out["und"] = obj["default"]
    return out


def first_text(obj) -> str | None:
    if not obj:
        return None
    if isinstance(obj, list):
        return "; ".join(filter(None, (o.get("default") for o in obj))) or None
    return obj.get("default")


def bbox_of(geoms) -> tuple | None:
    xs, ys = [], []

    def walk(c):
        if isinstance(c[0], (int, float)):
            xs.append(c[0]); ys.append(c[1])
        else:
            for x in c:
                walk(x)
    for g in geoms if isinstance(geoms, list) else [geoms]:
        if g and g.get("coordinates"):
            walk(g["coordinates"])
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def ts(s: str | None):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def links_of(doc: dict) -> list[Link]:
    out = []
    for l in doc.get("link", []):
        href = first_text(l.get("urlObject")) or ""
        if not href:
            continue
        out.append(classify(Link(protocol=l.get("protocol") or "", href=href, name=first_text(l.get("nameObject")) or "",
                                 description=first_text(l.get("descriptionObject")) or "", function=l.get("function") or "")))
    return out


# When the record has no point of contact, the producer is taken from the other contacts, in this order
PRODUCER_ROLES = ("originator", "owner", "author", "principalInvestigator", "resourceProvider", "publisher", "custodian")


def _producer(doc: dict, contacts: list[dict]) -> str | None:
    poc = first_text(doc.get("pointOfContactOrgForResourceObject")) or first_text(doc.get("pointOfContactOrgObject"))
    if poc:
        return poc
    for role in PRODUCER_ROLES:
        org = next((c["organisation"] for c in contacts if c["role"] == role and c["organisation"]), None)
        if org:
            return org
    return None


_dead_hosts: set[str] = set()  # image hosts that timed out or refused the connection: not asked again in this run


def _fetch_image(url: str) -> bytes | None:
    """An overview image, only to check it and record its size and checksum: a short timeout, so one
    slow host does not hold a batch (a record's image once took 60 s to fail)."""
    host = httpx.URL(url).host
    if host in _dead_hosts:
        return None
    try:
        return get_bytes(url, timeout=httpx.Timeout(10, connect=5))
    except (httpx.TimeoutException, httpx.ConnectError):
        _dead_hosts.add(host)
        return None
    except Exception:
        return None


def map_resource(doc: dict, namespace: str, overview_items: list[dict] | None = None) -> dict:
    bbox = bbox_of(doc.get("geom") or [])
    contacts = [{"organisation": first_text(c.get("organisationObject")), "role": c.get("role"),
                 "email": c.get("email") or None, "website": c.get("website") or None}
                for c in doc.get("contactForResource", [])]
    trange = (doc.get("resourceTemporalDateRange") or [{}])[0]
    rtype = (doc.get("resourceType") or ["dataset"])[0]
    return {
        "id": doc["uuid"], "uri": f"{SETTINGS.id_base}{doc['uuid']}", "type": rtype, "subtype": None,
        "title": ml(doc.get("resourceTitleObject")), "description": ml(doc.get("resourceAbstractObject")),
        "keywords": sorted({t.get("default") for t in doc.get("tag", []) if t.get("default")}),
        "license": first_text(doc.get("licenseObject")),
        "access_rights": first_text(doc.get("MD_LegalConstraintsOtherConstraintsObject")),
        "publisher": _producer(doc, contacts),
        "contacts": contacts,
        "xmin": bbox[0] if bbox else None, "ymin": bbox[1] if bbox else None,
        "xmax": bbox[2] if bbox else None, "ymax": bbox[3] if bbox else None,
        "crs": (doc.get("coordinateSystem") or [None])[0],
        "temporal_start": ts(trange.get("gte")), "temporal_end": ts(trange.get("lte")),
        "modified": ts(doc.get("changeDate")), "namespace": namespace, "lake_table": None,
        "lineage": ml(doc.get("lineageObject")),
        "profile": {"documentStandard": doc.get("documentStandard"), "format": doc.get("format"),
                    "resourceIdentifier": doc.get("resourceIdentifier"), "overview": doc.get("overview"),
                    "overviews": overview_items if overview_items is not None else overviews.normalize(doc.get("overview"), _fetch_image),
                    "inspireThemeUri": doc.get("inspireThemeUri")},
    }


def thesaurus_tags(doc: dict) -> list[dict]:
    tags = []
    for th_key, th in (doc.get("allKeywords") or {}).items():
        for kw in th.get("keywords", []):
            uri = kw.get("key") or kw.get("link")
            if uri and uri.startswith("http"):
                tags.append({"concept_uri": uri, "label": kw.get("default"), "scheme": th_key, "source": "harvested", "confidence": 1.0})
    return tags


def cruise_and_ship_tags(con: duckdb.DuckDBPyConnection, doc: dict, platforms: dict[str, str] | None = None) -> list[dict]:
    text = json.dumps({k: doc.get(k) for k in ("link", "resourceIdentifier", "resourceAbstractObject", "lineageObject", "processSteps",
                                               "agg_associated")},
                      ensure_ascii=False)
    tags = []
    for doi in sorted(set(vocab.CRUISE_DOI.findall(text))):
        uri = vocab.resolve_cruise(con, doi)
        if uri:
            tags.append({"concept_uri": uri, "label": doi, "scheme": "cruises", "source": "resolved", "confidence": 1.0})
    # ship names in the text: ambiguous, only suggested for review
    prose = " ".join(filter(None, [first_text(doc.get(k)) for k in ("resourceTitleObject", "resourceAbstractObject", "lineageObject")]))
    norm = " " + vocab.norm_label(prose) + " "
    for label, uri in (platforms if platforms is not None else vocab.platform_index(con)).items():
        if len(label) >= 5 and f" {label} " in norm:
            tags.append({"concept_uri": uri, "label": label, "scheme": "fleet", "source": "suggested", "confidence": 0.3})
    return tags


# ── import ────────────────────────────────────────────────────────────────────

def _previous(con: duckdb.DuckDBPyConnection, uuids: list[str]) -> dict[str, dict]:
    """What the lake holds of these records: last import's checksum, mapper, change date, profile, data."""
    return {r["id"]: r for r in lake.dicts(con, """
        SELECT r.id, s.sha256, s.mapper_version, s.source_change_date, r.lake_table, r.profile,
               r.lake_table IS NOT NULL OR r.id IN (SELECT resource_id FROM lk.meta.rasters)
                 OR r.id IN (SELECT resource_id FROM lk.meta.pointclouds) AS has_data
        FROM lk.meta.resources r LEFT JOIN lk.meta.source_records s ON s.resource_id = r.id
        WHERE list_contains(?, r.id)""", [uuids])}


def _same_date(prev: dict | None, doc: dict, force: bool) -> bool:
    """Unchanged without reading the XML: same change date in the index, same mapper (``force``: never)."""
    return (not force and prev is not None and prev["mapper_version"] == MAPPER_VERSION
            and prev["source_change_date"] is not None and prev["source_change_date"] == ts(doc.get("changeDate")))


def _same_xml(prev: dict | None, sha: str, force: bool) -> bool:
    return not force and prev is not None and prev["sha256"] == sha and prev["mapper_version"] == MAPPER_VERSION


def _fetch_extras(doc: dict, links: list[Link], prev: dict | None, *, force: bool, styles: bool) -> list[dict]:
    """Network work of a changed record, run in a worker thread: overview images not seen before (size,
    checksum) and, for records with data, the WMS layers' styles (SLD) the release turns into map styles."""
    profile = prev and prev.get("profile")
    profile = json.loads(profile) if isinstance(profile, str) else (profile or {})
    items = overviews.normalize(doc.get("overview"), _fetch_image, known=None if force else profile.get("overviews"))
    if styles:  # read again at each import, so a style changed in the source is seen; the release reuses them
        for l in links:
            if l.kind == "wms" and l.name:
                srcstyle.fetch(l.href, l.name, refresh=True)
    return items


def _record_rows(con: duckdb.DuckDBPyConnection, gn: GeoNetwork, doc: dict, xml: str, sha: str, namespace: str,
                 links: list[Link], overview_items: list[dict], prev: dict | None, platforms: dict[str, str]) -> dict:
    """Every lake row of one record (not written yet), plus a summary for the log."""
    uuid = doc["uuid"]
    res = map_resource(doc, namespace, overview_items)
    if prev and prev["lake_table"]:
        res["lake_table"] = prev["lake_table"]
    tags = thesaurus_tags(doc) + cruise_and_ship_tags(con, doc, platforms)
    groups = [g for g in doc.get("groupPublished", []) if g.upper() not in PSEUDO_GROUPS]
    refs = doc.get("agg_associated") or []
    refs = [refs] if isinstance(refs, str) else refs
    catalogues = []
    for g in groups:
        catalogues.append(view_row(gn, g))
    by_kind = {k: sum(1 for l in links if l.kind == k) for k in sorted({l.kind for l in links})}
    return {
        "uuid": uuid,
        "resources": [res],
        "distributions": [{"resource_id": uuid, "kind": l.kind, "protocol": l.protocol, "href": l.href,
                           "name": l.name, "description": l.description, "function": l.function,
                           "layer": l.name if l.kind in ("wfs", "wms", "wmts") else None,
                           "selected": l.selected} for l in links],
        "tags": [{"resource_id": uuid, **t} for t in tags],
        # parent series, then cross-references: sibling records (UUIDs) and cited works (DOIs)
        "relations": ([{"src": uuid, "rel": "isPartOf", "dst": doc["parentUuid"]}] if doc.get("parentUuid") else [])
                     + [{"src": uuid, "rel": "crossReference", "dst": d} for d in sorted(set(refs)) if d != uuid],
        "membership": [{"catalogue_id": c["id"], "resource_id": uuid, "source": "harvested"} for c in catalogues],
        "catalogues": catalogues,
        "source_records": [{
            "resource_id": uuid, "source_catalog": gn.url, "source_uuid": uuid,
            "standard": doc.get("documentStandard"), "xml": xml, "index_doc": doc,
            "source_change_date": ts(doc.get("changeDate")), "sha256": sha,
            "fetched_at": datetime.now(timezone.utc).replace(tzinfo=None), "mapper_version": MAPPER_VERSION}],
        "summary": {"tags": len(tags), "links": by_kind,
                    "log": f"  metadata: {first_text(doc.get('resourceTitleObject'))!r} → {namespace} "
                           f"({len(links)} links {by_kind}, {len(tags)} tags, portals {groups})"},
    }


def _write(con: duckdb.DuckDBPyConnection, recs: list[dict], ns_rows: list[dict],
           touched: list[tuple[str, datetime | None]] = ()) -> None:
    """Write records in one transaction (one lake snapshot), with the namespaces that changed.
    ``touched``: records whose XML did not change, only their change date is updated."""
    ns_rows = _changed_namespaces(con, ns_rows)
    if not recs and not ns_rows and not touched:
        return  # nothing changed: no snapshot
    ids = [r["uuid"] for r in recs]
    with lake.transaction(con):
        if ns_rows:
            con.execute("DELETE FROM lk.meta.namespaces WHERE list_contains(?, id)", [[r["id"] for r in ns_rows]])
            lake.insert(con, "meta.namespaces", ns_rows)
        for uuid, changed in touched:
            con.execute("UPDATE lk.meta.source_records SET source_change_date = ? WHERE resource_id = ?", [changed, uuid])
        if not ids:
            return
        con.execute("DELETE FROM lk.meta.resources WHERE list_contains(?, id)", [ids])
        for t in ("distributions", "tags", "source_records"):
            con.execute(f"DELETE FROM lk.meta.{t} WHERE list_contains(?, resource_id)", [ids])
        con.execute("DELETE FROM lk.meta.relations WHERE list_contains(?, src)", [ids])
        con.execute("DELETE FROM lk.meta.membership WHERE list_contains(?, resource_id) AND source = 'harvested'", [ids])
        for t in ("resources", "distributions", "tags", "relations", "membership", "source_records"):
            lake.insert(con, f"meta.{t}", [row for r in recs for row in r[t]])
        cats = {c["id"]: c for r in recs for c in r["catalogues"]}
        if cats:
            have = {x[0] for x in lake.rows(con, "SELECT id FROM lk.meta.catalogues WHERE list_contains(?, id)", [list(cats)])}
            lake.insert(con, "meta.catalogues", [c for cid, c in cats.items() if cid not in have])


def import_metadata(con: duckdb.DuckDBPyConnection, gn: GeoNetwork, uuids: list[str], *, force: bool = False,
                    workers: int = 4, batch: int = 100, log=print, on_result=None) -> list[dict]:
    """Import many records, metadata only (scale tests, harvests).

    Per batch of ``batch`` records: one search request for their index documents; a record whose
    change date and mapper are unchanged stops there (no XML request). The others' XML, new overview
    images and (records with data) WMS styles are fetched by ``workers`` threads, and the whole batch
    is written in one transaction, so one lake snapshot. ``force``: fetch and map everything again.
    """
    results: list[dict] = []
    platforms = vocab.platform_index(con)
    nbatches = (len(uuids) + batch - 1) // batch
    for b in range(nbatches):
        chunk = uuids[b * batch:(b + 1) * batch]
        t0 = time.monotonic()
        out: dict[str, dict] = {}
        docs = gn.index_docs(chunk)
        prev = _previous(con, chunk)
        ns_rows, todo = [], []
        for uuid in chunk:
            doc = docs.get(uuid)
            if doc is None:
                out[uuid] = {"uuid": uuid, "skipped": "not found"}
                continue
            doc = {k: v for k, v in doc.items() if k not in PRIVATE_FIELDS}
            gid = str(doc.get("groupOwner"))
            owner = gn.group(gid)
            namespace = ingest.slug(owner.get("name") or f"group_{gid}", 40)
            ns_rows.append(namespace_row(gn, namespace, owner, gid))
            if _same_date(prev.get(uuid), doc, force):
                out[uuid] = {"uuid": uuid, "namespace": namespace, "unchanged": True}
            else:
                todo.append((uuid, doc, namespace, links_of(doc)))

        def fetch(item):
            uuid, doc, namespace, links = item
            xml = gn.xml(uuid)
            sha = hashlib.sha256(xml.encode()).hexdigest()
            p = prev.get(uuid)
            if _same_xml(p, sha, force):
                return item, xml, sha, None
            return item, xml, sha, _fetch_extras(doc, links, p, force=force, styles=bool(p and p["has_data"]))

        fetched, touched = [], []
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for item, fut in [(it, ex.submit(fetch, it)) for it in todo]:
                try:
                    fetched.append(fut.result())
                except Exception as e:
                    out[item[0]] = {"uuid": item[0], "error": f"{type(e).__name__}: {e}"}
        recs = []
        for (uuid, doc, namespace, links), xml, sha, items in fetched:
            if items is None:  # new change date, same XML
                touched.append((uuid, ts(doc.get("changeDate"))))
                out[uuid] = {"uuid": uuid, "namespace": namespace, "unchanged": True}
                continue
            try:
                rec = _record_rows(con, gn, doc, xml, sha, namespace, links, items, prev.get(uuid), platforms)
            except Exception as e:
                out[uuid] = {"uuid": uuid, "error": f"{type(e).__name__}: {e}"}
                continue
            recs.append(rec)
            out[uuid] = {"uuid": uuid, "namespace": namespace, "unchanged": False,
                         "tags": rec["summary"]["tags"], "links": rec["summary"]["links"]}
        try:
            _write(con, recs, ns_rows, touched)
        except Exception as e:  # find the record at fault: write them one by one
            log(f"  batch write failed ({type(e).__name__}: {e}); writing its records one by one")
            _write(con, [], ns_rows, touched)
            for rec in recs:
                try:
                    _write(con, [rec], [])
                except Exception as e1:
                    out[rec["uuid"]] = {"uuid": rec["uuid"], "error": f"{type(e1).__name__}: {e1}"}
        for rec in recs:
            if "error" not in out[rec["uuid"]]:
                log(rec["summary"]["log"])
        secs = time.monotonic() - t0
        n = {k: sum(1 for r in out.values() if cond(r)) for k, cond in (
            ("written", lambda r: r.get("unchanged") is False), ("unchanged", lambda r: r.get("unchanged") is True),
            ("not found", lambda r: "skipped" in r), ("failed", lambda r: "error" in r))}
        for r in out.values():
            if "error" in r:
                log(f"  FAILED {r['uuid']}: {r['error']}")
        log(f"batch {b + 1}/{nbatches}: {len(chunk)} records in {secs:.1f} s — "
            + ", ".join(f"{v} {k}" for k, v in n.items() if v))
        for uuid in chunk:
            r = out[uuid] | {"batch": b + 1, "batch_seconds": round(secs, 3)}
            results.append(r)
            if on_result:
                on_result(r)
    missing = lake.rows(con, """
        SELECT count(DISTINCT dst) FROM lk.meta.relations
        WHERE rel = 'isPartOf' AND list_contains(?, src) AND dst NOT IN (SELECT id FROM lk.meta.resources)""", [uuids])[0][0]
    if missing:
        log(f"{missing} parent series not imported yet (import them to complete the series)")
    return results


def import_record(con: duckdb.DuckDBPyConnection, gn: GeoNetwork, uuid: str, *, with_data: bool = False,
                  with_children: bool = False, depth: int = 1, layer: str | None = None,
                  data_source: str | None = None, select: str | None = None, force: bool = False, log=print) -> dict:
    doc = gn.index_doc(uuid)
    if doc is None:
        log(f"  {uuid}: not found (or not public) in {gn.url}: skipped")
        return {"uuid": uuid, "skipped": "not found"}
    doc = {k: v for k, v in doc.items() if k not in PRIVATE_FIELDS}
    prev = _previous(con, [uuid]).get(uuid)
    owner = gn.group(str(doc.get("groupOwner")))
    namespace = ingest.slug(owner.get("name") or f"group_{doc.get('groupOwner')}", 40)
    ns_row = namespace_row(gn, namespace, owner, str(doc.get("groupOwner")))
    links = links_of(doc)
    if data_source:  # data source entered by hand (landing-page-only records): URL#layer
        href, _, lyr = data_source.partition("#")
        links.append(classify(Link(protocol="OGC:WFS" if lyr else "WWW:DOWNLOAD", href=href, name=lyr, function="download",
                                   extra={"by_hand": True})))
    refused: list[Link] = []  # downloads not taken: nothing in their name says they hold this record's data
    if with_data and select:  # several download links, picked by a regex on their name, URL or description
        picked = [l for l in links if l.kind == "download" and re.search(select, f"{l.name} {l.href} {l.description}", re.I)]
        for l in picked:
            l.selected = True
        chosen = Link(protocol="selection", href=picked[0].href, name=f"{len(picked)} files", kind="download",
                      extra={"links": picked}) if picked else None
    else:
        chosen = choose_data_source(links, layer, first_text(doc.get("resourceTitleObject")), refused, uuid) if with_data else None
    unchanged = _same_date(prev, doc, force)
    touched = []
    if not unchanged:
        xml = gn.xml(uuid)
        sha = hashlib.sha256(xml.encode()).hexdigest()
        unchanged = _same_xml(prev, sha, force)
        if unchanged:
            touched.append((uuid, ts(doc.get("changeDate"))))
    result = {"uuid": uuid, "namespace": namespace, "unchanged": unchanged, "data_source": asdict(chosen) if chosen else None}

    if not unchanged:
        items = _fetch_extras(doc, links, prev, force=force, styles=with_data or bool(prev and prev["has_data"]))
        rec = _record_rows(con, gn, doc, xml, sha, namespace, links, items, prev, vocab.platform_index(con))
        _write(con, [rec], [ns_row])
        result["tags"] = rec["summary"]["tags"]
        result["links"] = rec["summary"]["links"]
        log(rec["summary"]["log"])
    else:
        _write(con, [], [ns_row], touched)
        log(f"  metadata unchanged ({uuid})")

    if with_data:
        for l in refused:
            log(f"  data: not taken: {l.name or l.href} ({l.href}): no word of the title in its name or URL, "
                f"so it may be another product's file; if it is this record's data, pass --data-source {l.href}")
        if chosen is None:
            log("  data: no usable data source (landing pages only?) — use --data-source URL#layer")
        else:
            existing = lake.rows(con, "SELECT split_part(lake_table, '.', 2) FROM lk.meta.resources WHERE id = ? AND lake_table IS NOT NULL "
                                      "UNION ALL SELECT collection FROM lk.meta.rasters WHERE resource_id = ? "
                                      "UNION ALL SELECT regexp_replace(collection, '_points$', '') FROM lk.meta.pointclouds "
                                      "WHERE resource_id = ?", [uuid, uuid, uuid])
            table = existing[0][0] if existing else _free_table(con, namespace, ingest.slug(first_text(doc.get("resourceTitleObject")) or uuid))
            log(f"  data: {chosen.kind} {chosen.href} {chosen.name or ''} → {namespace}.{table}")
            md = lake.rows(con, "SELECT xmin, ymin, xmax, ymax FROM lk.meta.resources WHERE id = ?", [uuid])
            # the record's reference system, also when labelled ("Lambert 93 (EPSG:2154)")
            srs = next((f"EPSG:{m[1]}" for c in (doc.get("coordinateSystem") or [])
                        if (m := re.search(r"EPSG:\s*(\d+)", str(c)))), None)
            if chosen.protocol == "selection":
                picked = chosen.extra["links"]
                # a raster series keeps its collection name, tables are named <title>_<kind of file>
                base = table if _is_raster_link(picked[0]) else ingest.short_base(first_text(doc.get("resourceTitleObject")) or uuid)
                rep = ingest.ingest_files(con, uuid, picked, namespace, base, srs,
                                          free_name=lambda b: _free_table(con, namespace, b), log=log)
                con.execute("UPDATE lk.meta.distributions SET selected = list_contains(?, href) WHERE resource_id = ?",
                            [[l.href for l in picked], uuid])
            else:
                rep = ingest.ingest_link(con, uuid, chosen, namespace, table, expected_bbox=md[0] if md else None, srs=srs)
                con.execute("UPDATE lk.meta.distributions SET selected = (href = ? AND coalesce(name, '') = ?) WHERE resource_id = ?",
                            [chosen.href, chosen.name or "", uuid])
            result["data"] = {"lake_table": rep.get("lake_table"), "rows": rep["rows"], "text_repairs": rep["text_repairs"],
                              "axis_swapped": rep["axis_swapped"], "raster": rep.get("collection"),
                              "pointcloud": (rep.get("pointcloud") or {}).get("collection")}
            if rep.get("pointcloud"):
                d = rep["pointcloud"]
                log(f"  data: point cloud, {d['count']:,} points from {d['files']} files, {d['crs']} → COPC {d['collection']}")
            if rep.get("items"):
                log(f"  data: raster series, {rep['items']} items ({', '.join(rep['dates'])}) → {rep['collection']}")
            elif rep.get("tables"):
                log(f"  data: {len(rep['tables'])} tables, {rep['rows']} rows")
            elif rep.get("raster"):
                d = rep["raster"]
                log(f"  data: raster {d['width']}×{d['height']}, {len(d['bands'])} band(s), {d['crs']}, "
                    f"{d['resolution']:g} m → COG {rep['collection']}")
            elif not rep.get("pointcloud"):
                log(f"  data: {rep['rows']} rows, text repairs {rep['text_repairs'] or 'none'}"
                    f"{', axis order fixed (lat/lon → lon/lat)' if rep['axis_swapped'] else ''}")

    if with_children and depth > 0:
        result["children"] = [import_record(con, gn, c, with_data=with_data, with_children=True, depth=depth - 1, force=force, log=log)
                              for c in gn.children(uuid)]
    if doc.get("parentUuid") and not lake.rows(con, "SELECT 1 FROM lk.meta.resources WHERE id = ?", [doc["parentUuid"]]):
        log(f"  parent {doc['parentUuid']} not imported yet (import it to complete the series)")
    return result


def _is_raster_link(link: Link) -> bool:
    return bool(re.search(r"\.(tiff?|asc|jp2|img|nc)\b", f"{link.href} {link.name}", re.I))


def _free_table(con: duckdb.DuckDBPyConnection, namespace: str, base: str) -> str:
    name, i = base, 2
    # table names are unique across namespaces: the table name is also the STAC collection id
    while lake.rows(con, "SELECT 1 FROM lk.meta.resources WHERE split_part(lake_table, '.', 2) = ? "
                         "UNION ALL SELECT 1 FROM lk.meta.rasters WHERE collection = ? "
                         "UNION ALL SELECT 1 FROM lk.meta.pointclouds WHERE collection = ?", [name, name, name]):
        name, i = f"{base}_{i}", i + 1
    return name
