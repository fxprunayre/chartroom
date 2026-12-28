"""Classification of the online resources of imported records (PLAN.md §6.5)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

FORMAT_PRIORITY = ["gpkg", "fgb", "geojson", "shp", "csv", "xlsx", "geotiff"]


@dataclass
class Link:
    protocol: str
    href: str
    name: str = ""
    description: str = ""
    function: str = ""
    kind: str = "doc"
    fmt: str | None = None
    selected: bool = False
    extra: dict = field(default_factory=dict)


def _fmt(text: str) -> str | None:
    t = text.lower()
    for key, pats in {
        "gpkg": [r"\.gpkg\b", r"gpkg\.zip", r"geopackage"],
        "fgb": [r"\.fgb\b", r"flatgeobuf"],
        "geojson": [r"\.geojson\b", r"geo\+json"],
        "shp": [r"\.shp\b", r"shp\.zip", r"-shp\.zip", r"shapefile"],
        "csv": [r"\.csv\b"],
        "xlsx": [r"\.xlsx?\b"],
        "geotiff": [r"\.tiff?\b", r"geotiff"],
    }.items():
        if any(re.search(p, t) for p in pats):
            return key
    return None


def classify(link: Link) -> Link:
    p, href, fn = link.protocol.upper(), link.href, link.function.lower()
    if href.startswith("file:"):
        link.kind = "internal"  # server-side path of the source catalogue: unusable
    elif "WFS" in p or "WEB FEATURE SERVICE" in p:
        link.kind = "wfs"
    elif "WMTS" in p:
        link.kind = "wmts"
    elif "WMS" in p or "WEB MAP SERVICE" in p:
        link.kind = "wms"
    elif p == "WWW:STAC":
        link.kind = "stac"
    elif p == "DOI" or "doi.org/" in href:
        link.kind = "doi"
    elif any(k in p for k in ("OPENDAP", "WCS", "ESRI:REST", "WPS")):
        link.kind = "later"
    elif "DOWNLOAD" in p or fn == "download" or p in ("FILE", "COPYFILE") or "/attachments/" in href:
        link.kind = "download"
    link.fmt = _fmt(f"{href} {link.name} {link.description}") if link.kind == "download" else None
    return link


# words that say nothing about which dataset a link holds
_GENERIC = {"data", "donnees", "dataset", "download", "telechargement", "telecharger", "link", "lien", "file", "fichier",
            "https", "http", "www", "html", "version", "format", "zip", "with", "from", "pour", "avec", "dans", "les", "des",
            "the", "and", "for"}


def _words(text: str) -> set[str]:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return {w for w in re.split(r"[^a-z0-9]+", t) if len(w) >= 4 and not w.isdigit() and w not in _GENERIC}


def looks_like(link: Link, title: str, record_id: str | None = None) -> bool:
    """Whether a download plausibly holds the record's own data: a word of the title (4 letters or more,
    not a number) appears in the link's name, description or URL, or a word of the link in the title.
    GEBCO 2020 (``7b032e0a…``) lists GEBCO's download pages, which have no file format, and two IBCSO
    background maps as GeoTIFF zips: without this check the importer would publish those as the grid.
    A URL holding the record's own identifier is the record's own file (SEANOE ``…/119166/data/133310.xlsx``
    for ``seanoe:119166``, Sextant ``…/records/<uuid>/attachments/…``), whatever the file is called."""
    if record_id and record_id.split(":")[-1].lower() in (link.href or "").lower():
        return True
    norm = lambda x: unicodedata.normalize("NFKD", x or "").encode("ascii", "ignore").decode().lower()
    text, head = norm(f"{link.name} {link.description} {link.href}"), norm(title)
    return any(w in text for w in _words(title)) or any(w in head for w in _words(f"{link.name} {link.description} {link.href}"))


def choose_data_source(links: list[Link], layer: str | None = None, title: str | None = None,
                       refused: list | None = None, record_id: str | None = None) -> Link | None:
    """A file download is preferred to a WFS (complete, faster); then format priority.

    A source entered by hand (``extra["by_hand"]``) is taken as is. With ``title``, a download that
    shares no word with it is not taken (``looks_like``): it goes to ``refused`` and the next
    candidate is tried, so the importer never publishes another product's file as the record's data.

    ``layer`` picks WFS layers by name; "A,B" asks for several layers of one service, which
    are stacked into one table (one dataset published as several layers, e.g. one per sea
    basin). A WFS link whose own name lists several layers is taken whole, for the same reason.
    """
    by_hand = [l for l in links if l.extra.get("by_hand")]
    if by_hand:
        by_hand[0].selected = True
        return by_hand[0]
    downloads = [l for l in links if l.kind == "download" and l.fmt]
    if title:
        for l in [l for l in downloads if not looks_like(l, title, record_id)]:
            downloads.remove(l)
            if refused is not None:
                refused.append(l)
    if downloads and not layer:
        best = min(downloads, key=lambda l: FORMAT_PRIORITY.index(l.fmt))
        best.selected = True
        return best
    wfs = [l for l in links if l.kind == "wfs" and l.name]
    if layer:
        wanted = [x.strip() for x in layer.split(",") if x.strip()]
        offered = {(l.href, n.strip()): l for l in wfs for n in l.name.split(",")}
        hrefs = {h for h, n in offered if n in wanted}
        for href in hrefs:
            if all((href, n) in offered for n in wanted):
                for n in wanted:
                    offered[(href, n)].selected = True
                base = offered[(href, wanted[0])]
                return Link(protocol=base.protocol, href=href, name=",".join(wanted), description=base.description,
                            function=base.function, kind="wfs", selected=True)
        return None
    if wfs:
        wfs[0].selected = True
        return wfs[0]
    return None
