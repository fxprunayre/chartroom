"""HTTP access with a generic User-Agent, throttling and an optional on-disk cache.

Safe to call from several threads: one connection pool is shared (keep-alive, so no new TLS
handshake per request), at most ``PER_HOST`` requests run at once on a host, and two requests to
the same host start at least ``MIN_INTERVAL`` seconds apart (at most 10 a second).
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from .config import SETTINGS

MIN_INTERVAL = 0.1  # seconds between the starts of two requests to the same host
PER_HOST = 4  # requests in flight at once on one host

_lock = threading.Lock()
_next_start: dict[str, float] = {}
_slots: dict[str, threading.BoundedSemaphore] = {}
_shared: httpx.Client | None = None


def _client() -> httpx.Client:
    global _shared
    with _lock:
        if _shared is None:
            _shared = httpx.Client(headers={"User-Agent": SETTINGS.user_agent}, timeout=httpx.Timeout(60, read=300),
                                   follow_redirects=True, limits=httpx.Limits(max_connections=32, max_keepalive_connections=16))
        return _shared


def _host_slot(url: str) -> threading.BoundedSemaphore:
    """Wait for this host's turn (MIN_INTERVAL after the previous start); the caller holds the slot."""
    host = httpx.URL(url).host
    with _lock:
        slot = _slots.setdefault(host, threading.BoundedSemaphore(PER_HOST))
    slot.acquire()
    with _lock:
        now = time.monotonic()
        start = max(now, _next_start.get(host, 0.0))
        _next_start[host] = start + MIN_INTERVAL
    if start > now:
        time.sleep(start - now)
    return slot


def _cache_path(key: str) -> Path:
    p = SETTINGS.cache / "http" / key
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def request(method: str, url: str, *, cache_key: str | None = None, refresh: bool = False, **kw: Any) -> bytes:
    if cache_key:
        p = _cache_path(cache_key)
        if p.exists() and not refresh:
            return p.read_bytes()
    slot = _host_slot(url)
    try:
        r = _client().request(method, url, **kw)
        r.raise_for_status()
        data = r.content
    finally:
        slot.release()
    if cache_key:
        _cache_path(cache_key).write_bytes(data)
    return data


def get_bytes(url: str, **kw: Any) -> bytes:
    return request("GET", url, **kw)


def get_json(url: str, **kw: Any) -> Any:
    return json.loads(request("GET", url, headers={"Accept": "application/json"}, **kw))


def post_json(url: str, body: Any, **kw: Any) -> Any:
    return json.loads(request("POST", url, json=body, headers={"Accept": "application/json"}, **kw))


def download(url: str, dest: Path, *, refresh: bool = False) -> Path:
    """Stream a URL to a file (kept as a cache: reused unless ``refresh``)."""
    if dest.exists() and not refresh:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    slot = _host_slot(url)
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with _client().stream("GET", url) as r:
            r.raise_for_status()
            with tmp.open("wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
    finally:
        slot.release()
    tmp.rename(dest)
    return dest


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
