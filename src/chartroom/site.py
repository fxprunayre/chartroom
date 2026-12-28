"""The website around the catalogue (home, search, SQL console, resource pages): one header, one
footer, one stylesheet. The Portolan browser keeps its own interface.

Styles are Tailwind CSS 4 (web/site.css is the source): the standalone CLI (``scripts/tools.sh``
puts it in var/tools) compiles them at release, keeping only the classes the templates use, into
web/dist/site.css (kept in the repository, used as is when the CLI is missing) and
public/assets/site.css. Static pages (web/search.html, web/sql.html) carry ``<!--HEAD-->``,
``<!--HEADER:x-->`` and ``<!--FOOTER-->`` markers, filled here; generated pages call ``layout``.
"""

from __future__ import annotations

import html
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

from .config import Settings

WEB = Path(__file__).parent / "web"
NAV = [("search", "search.html", "Search"), ("browser", "browser/", "Browser"), ("sql", "sql.html", "SQL"),
       ("portals", "portals.html", "Portals"), ("access", "access.html", "Data access")]
LOGO = ("<svg viewBox='0 0 32 32' aria-hidden='true'><rect width='32' height='32' rx='8' fill='#4163cc'/>"
        "<path d='M6 19c3-3 5-3 8 0s5 3 8 0 4-2 4-2' fill='none' stroke='#fff' stroke-width='2.2' stroke-linecap='round'/>"
        "<path d='M6 13c3-3 5-3 8 0s5 3 8 0 4-2 4-2' fill='none' stroke='#b9c8f5' stroke-width='2.2' stroke-linecap='round'/></svg>")


FAVICON = "data:image/svg+xml," + quote(LOGO.replace("aria-hidden='true'", "xmlns='http://www.w3.org/2000/svg'"))


def head(title: str, prefix: str = "") -> str:
    return (f"<meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>{html.escape(title)}</title><link rel='icon' href='{FAVICON}'>"
            f"<link rel='stylesheet' href='{prefix}assets/site.css'>")


def header(s: Settings, active: str = "", prefix: str = "") -> str:
    items = "".join(f"<a class='nav-link' href='{prefix}{href}'{' aria-current=page' if key == active else ''}>{label}</a>"
                    for key, href, label in NAV)
    return (f"<header class='site-header'><nav aria-label='Site'><a class='brand' href='{prefix}index.html'>{LOGO}"
            f"<span>{html.escape(s.host_name)}</span></a><div class='ml-auto flex items-center gap-1'>{items}</div></nav></header>")


def footer(prefix: str = "") -> str:
    links = [("stac/catalog.json", "STAC"), ("records/catalog.json", "OGC API Records"), ("views/index.json", "Views"),
             ("_lake/current.ducklake", "DuckLake")]
    return ("<footer class='site-footer'><div class='container-page flex flex-wrap items-center justify-between gap-3 py-5'>"
            "<span>Static files: a frozen DuckLake, a Portolan STAC catalogue and OGC API Records. Metadata from Sextant (Ifremer).</span>"
            "<span class='flex flex-wrap gap-4'>" + "".join(f"<a href='{prefix}{h}'>{t}</a>" for h, t in links)
            + "</span></div></footer>")


def layout(s: Settings, title: str, body: str, active: str = "", prefix: str = "", lang: str = "en",
           before_main: str = "") -> str:
    """A whole page: ``before_main`` goes between the header and the main column (the home page's hero)."""
    return (f"<!DOCTYPE html><html lang='{lang}'><head>{head(title, prefix)}</head><body>"
            f"{header(s, active, prefix)}{before_main}<main class='container-page flex-1 py-8'>{body}</main>"
            f"{footer(prefix)}</body></html>\n")


def render_static(s: Settings, name: str) -> None:
    """web/<name> → public/<name>, markers replaced."""
    text = (WEB / name).read_text().replace("<!--SITE-->", s.host_name)
    for key, _, _ in NAV:
        text = text.replace(f"<!--HEADER:{key}-->", header(s, key))
    title = text.split("<title>", 1)[1].split("</title>", 1)[0] if "<title>" in text else s.host_name
    text = text.replace("<!--HEAD-->", head(title).replace(f"<title>{html.escape(title)}</title>", ""))
    text = text.replace("<!--FOOTER-->", footer())
    (s.public / name).write_text(text)


def tailwind() -> str | None:
    for p in (os.environ.get("CHARTROOM_TAILWIND"), str(Path(__file__).parents[2] / "var" / "tools" / "tailwindcss")):
        if p and Path(p).is_file():
            return p
    return shutil.which("tailwindcss")


def write_assets(s: Settings, log=print) -> None:
    """Compile the stylesheet (when the Tailwind CLI is there) and publish it."""
    dist = WEB / "dist" / "site.css"
    if cli := tailwind():
        dist.parent.mkdir(exist_ok=True)
        subprocess.run([cli, "-i", str(WEB / "site.css"), "-o", str(dist), "--minify"], check=True,
                       capture_output=True, text=True)
    elif not dist.exists():
        raise RuntimeError("no Tailwind CLI and no web/dist/site.css: run scripts/tools.sh")
    else:
        log("  styles: Tailwind CLI not found, using the last compiled web/dist/site.css")
    out = s.public / "assets"
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dist, out / "site.css")
    (s.public / "site.css").unlink(missing_ok=True)  # the old single stylesheet
