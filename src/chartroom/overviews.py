"""Graphic overviews listed by the source record, kept beside the generated thumbnail.

They are referenced, not copied: the href stays the source's URL. Only an image embedded in the
record (a data: URI with no URL beside it) is written out as a file, since there is nothing to link to.
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import re
from pathlib import Path

from . import lake
from .config import Settings

DATA_URI = re.compile(r"data:(image/[\w.+-]+)?(;base64)?,\s*(.*)", re.S)
EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp", "image/svg+xml": ".svg"}
FILE_NAME = re.compile(r"^[\w .()-]+\.(png|jpe?g|gif|webp|svg|tiff?)$", re.I)


def media_type(href: str) -> str | None:
    t = mimetypes.guess_type(href.split("?")[0].lower())[0]
    return t if t and t.startswith("image/") else None


def normalize(raw: list[dict] | None, fetch=lambda url: None, known: list[dict] | None = None) -> list[dict]:
    """GeoNetwork index ``overview`` → [{href, type, title, size?, sha256?}].

    ``fetch(url)`` returns the image bytes or None. Each image is fetched once at import, to check
    the link and record its size and checksum (Portolan asks for them); http is upgraded to https
    when the https URL answers. The image itself is not kept. ``known``: the items of the previous
    import; an image URL found there with its size is not fetched again.
    """
    seen = {}
    for k in known or []:
        if k.get("href") and k.get("size") is not None:
            seen[k["href"]] = k
            if k["href"].startswith("https://"):
                seen.setdefault("http://" + k["href"][8:], k)  # an http link upgraded last time
    out = []
    for o in raw or []:
        href = (o.get("url") or "").strip() or (o.get("data") or "").strip()
        if not href:
            continue
        m = DATA_URI.match(href)
        body = None
        if not m and href in seen:
            k = seen[href]
            name = (o.get("nameObject") or {}).get("default") or ""
            out.append({"href": k["href"], "type": media_type(k["href"]) or "image/png",
                        "title": None if not name or FILE_NAME.match(name) else name, "size": k["size"], "sha256": k.get("sha256")})
            continue
        if m and m.group(2):
            body = base64.b64decode(m.group(3))
        elif href.startswith("http://") and (body := fetch("https://" + href[7:])) is not None:
            href = "https://" + href[7:]
        elif not m:
            body = fetch(href)
        name = (o.get("nameObject") or {}).get("default") or ""
        item = {"href": href, "type": (m.group(1) if m else media_type(href)) or "image/png",
                "title": None if not name or FILE_NAME.match(name) else name}
        if body is not None:
            item |= {"size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        out.append(item)
    return out


def resolve(s: Settings, r: dict, folder: Path | None) -> list[dict]:
    """The resource's source overviews: [{key, url, path, type, title}].

    ``url`` is what a web page uses; ``path`` is set for an embedded image written out as a file
    (in the collection folder, or under public/overviews for a record without data).
    """
    profile = json.loads(r["profile"]) if isinstance(r.get("profile"), str) else (r.get("profile") or {})
    items = profile.get("overviews")
    if items is None:  # records mapped before overviews were normalized at import
        items = normalize(profile.get("overview"))
    out = []
    for i, o in enumerate(items):
        key = "overview" if len(items) == 1 else f"overview-{i + 1}"
        m = DATA_URI.match(o["href"])
        path = None
        if m:
            if not m.group(2):
                continue
            path = (folder / "source" if folder else s.public / "overviews" / lake.path_id(r["id"])) / f"{key}{EXT.get(o['type'], '.png')}"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(m.group(3)))
            url = f"{s.base_url}{path.relative_to(s.public).as_posix()}"
        else:
            url = o["href"]
        out.append({"key": key, "url": url, "path": path, "type": o["type"], "title": o.get("title"),
                    "size": o.get("size"), "sha256": o.get("sha256")})
    return out
