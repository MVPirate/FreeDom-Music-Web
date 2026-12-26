"""Public search cards only. No account cookies, track extraction or audio."""
import asyncio
import hashlib
import re
import threading
import time
from collections import OrderedDict
from urllib.parse import quote, urlsplit

from web_stage.metadata_search import AuthorizedMetadataSource, MetadataError, validate_row


def card(provider, sid, title, artist, duration):
    return validate_row(provider, dict(source_id=sid, title=title, artists=[artist],
                                       duration_ms=duration, explicit=None))


def hitmo_rows(html):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for link in soup.select("a.track__info-l[href], .track a[href], a.muzmo-track__title[href]")[:150]:
        try:
            url = urlsplit(link["href"])
            if url.netloc not in ("", "hitmo.co") or url.scheme not in ("", "https"):
                continue
            path = url.path.rstrip("/")
            if not re.fullmatch(r"/track/[^/]+", path):
                continue
            node = link.find_parent(class_=["track", "muzmo-track"]) or link
            artist = node.select_one(".track__desc,.track__artist,.muzmo-track__artist").get_text(" ",strip=True)
            title = node.select_one(".track__title,.muzmo-track__title").get_text(" ",strip=True)
            title = re.sub(rf"^{re.escape(artist)}\s+[-–—]\s+", "", title, count=1, flags=re.I)
            stamp = node.select_one(".track__fulltime,.track__time,.track__duration,.short-track__time")
            clock = re.fullmatch(r"(\d+):([0-5]\d)",stamp.get_text(strip=True)) if stamp else None
            ms = (int(clock[1])*60 + int(clock[2]))*1000 if clock else None
            sid = "hitmo:"+path.lower() if re.fullmatch(r"/track/[A-Za-z0-9_-]{1,140}",path) else "hitmo:slug:"+hashlib.sha256(path.encode()).hexdigest()
            yield card("hitmo",sid,title,artist,ms or None)
        except (ValueError,AttributeError,MetadataError):
            continue


def hitmo(q):
    import requests
    with requests.get("https://hitmo.co/muzyka/"+quote(q,safe=""), stream=True,
                      timeout=(2,4),allow_redirects=False) as r:
        if r.status_code != 200 or "text/html" not in r.headers.get("Content-Type",""):
            raise ValueError("catalog unavailable")
        body = bytearray()
        for block in r.iter_content(65536):
            body.extend(block)
            if len(body)>3000000:
                raise ValueError("catalog size")
    return list(hitmo_rows(body.decode("utf8",errors="replace")))


class Quiet:
    def debug(self,*args): pass
    warning = error = debug


def soundcloud_rows(entries):
    for item in entries:
        if not isinstance(item,dict):
            continue
        page = item.get("webpage_url") or item.get("permalink_url") or ""
        match = re.fullmatch(r"https://(?:www\.)?soundcloud\.com/([a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+)/?",page)
        if not match:
            continue
        duration = item.get("duration")
        ms = round(duration*1000) if type(duration) in (float,int) and 0<duration<=86400 else None
        try:
            yield card("soundcloud","sc:"+match[1].lower(),item.get("title"),
                       item.get("artist") or item.get("uploader"),ms)
        except MetadataError:
            continue


def soundcloud(q):
    from yt_dlp import YoutubeDL
    with YoutubeDL(dict(quiet=True,logger=Quiet(),extract_flat=True,skip_download=True,
                        cachedir=False,socket_timeout=3,retries=0,extractor_retries=0)) as y:
        result = y.extract_info("scsearch50:"+q,download=False)
        return list(soundcloud_rows(result.get("entries") or []))


def live_source(offline, lookup=None):
    provider = offline.provider
    lookup = lookup or {"soundcloud":soundcloud,"hitmo":hitmo}[provider]
    cache = OrderedDict()
    slots = threading.BoundedSemaphore(2)

    def bounded(q):
        if not slots.acquire(False):
            raise RuntimeError("busy")
        try:
            return lookup(q)
        finally:
            slots.release()

    async def fetch(q,offset,limit):
        key = hashlib.sha256(q.encode()).digest()
        entry = cache.get(key)
        if not entry or time.monotonic() >= entry[0]:
            saved, _ = await offline.fetch(q,0,600)
            try:
                fresh = await asyncio.wait_for(asyncio.to_thread(bounded,q),8)
            except Exception:
                if not saved:
                    raise
                fresh = []
            # Preserve exact local bindings when a provider also returns the same card.
            by_id = {r["source_id"]:dict(r,source_origin="authorized_export") for r in saved}
            for r in fresh:
                by_id.setdefault(r["source_id"],dict(r,source_origin="metadata_api"))
            entry = (time.monotonic()+(60 if fresh else 5),list(by_id.values())[:600])
            cache[key] = entry
            if len(cache)>64:
                cache.popitem(last=False)
        rows = entry[1]
        return rows[offset:offset+limit],offset+limit<len(rows)

    revision = hashlib.sha256(("live1:"+offline.revision).encode()).hexdigest()
    source = AuthorizedMetadataSource(provider,revision,fetch,approved=True)
    source.live_catalog = True
    return source
