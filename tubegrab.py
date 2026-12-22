#!/usr/bin/env python3
"""
TubeGrab - multi-site video search, tag browser and download manager (18+).
Sites: Pornhub, RedTube, YouPorn, XVideos, XNXX. Runs on Termux, Linux, macOS.

Install (Termux):
    pkg update && pkg install python ffmpeg
    pip install -U yt-dlp requests beautifulsoup4 rich
    termux-setup-storage          # once, so files land in Downloads

Run:
    python tubegrab.py            # menu
    python tubegrab.py URL ...    # download straight away
    python tubegrab.py --check    # test search and tags on every site
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import quote, quote_plus, unquote, urljoin, urlparse

try:
    import requests
    import yt_dlp
    from bs4 import BeautifulSoup
    from rich.console import Console
    from rich.panel import Panel
    from rich.progress import (BarColumn, Progress, ProgressColumn, TaskProgressColumn,
                               TextColumn, TimeRemainingColumn)
    from rich.table import Table
    from rich.text import Text
    from yt_dlp.utils import DownloadCancelled
except ImportError as exc:
    sys.exit(f"Missing package: {exc.name}\n"
             "Run: pip install -U yt-dlp requests beautifulsoup4 rich")

con = Console(highlight=False)

# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------
CONF_DIR = Path(os.environ.get("TUBEGRAB_HOME", Path.home() / ".config" / "tubegrab"))
_store_lock = threading.RLock()


def default_download_dir() -> str:
    shared = Path.home() / "storage" / "downloads"      # made by termux-setup-storage
    return str((shared if shared.is_dir() else Path.home()) / "TubeGrab")


def load_json(name: str, default):
    try:
        return json.loads((CONF_DIR / name).read_text("utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        con.print(f"[yellow]{name} is unreadable; keeping a copy as {name}.bad[/]")
        try:
            os.replace(CONF_DIR / name, CONF_DIR / f"{name}.bad")
        except OSError:
            pass
        return default


def save_json(name: str, data) -> None:
    """Atomic write, so a killed Termux session can't leave half a file."""
    with _store_lock:
        CONF_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONF_DIR / f"{name}.tmp"
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), "utf-8")
        os.replace(tmp, CONF_DIR / name)


DEFAULTS = {
    "adult_confirmed": False,
    "sites": ["pornhub", "redtube", "youporn", "xvideos", "xnxx"],
    "download_dir": default_download_dir(),
    "threads": 3,               # simultaneous downloads
    "speed_limit_kbps": 2048,   # KB/s shared by ALL downloads, 0 = unlimited
    "request_delay": 1.5,       # min seconds between page requests to one site
    "max_height": 720,
    "min_minutes": 0,           # hide shorter results
    "folders": "tag",           # tag | site | site_tag | flat
    "hide_from_gallery": True,  # .nomedia in the download folder
    "favorites": [],
}


class Config(dict):
    def __init__(self):
        super().__init__(DEFAULTS)
        saved = load_json("config.json", {})
        self.update({k: v for k, v in saved.items() if k in DEFAULTS})
        self["favorites"] = list(self["favorites"])
        self["sites"] = [s for s in self["sites"] if s in SITES] or list(SITES)

    def save(self):
        save_json("config.json", dict(self))


# --------------------------------------------------------------------------
# HTTP: rotating header profiles + per-host pacing
# --------------------------------------------------------------------------
def _chrome_major() -> int:
    """Borrow the browser version yt-dlp ships, so profiles age with updates."""
    try:
        from yt_dlp.utils.networking import random_user_agent
        return int(re.search(r"Chrome/(\d+)", random_user_agent()).group(1))
    except Exception:
        return 144


class HeaderRotator:
    """Each profile is internally consistent: UA, client hints and platform agree."""
    PLATFORMS = [
        ("Windows NT 10.0; Win64; x64", "Windows"),
        ("Macintosh; Intel Mac OS X 10_15_7", "macOS"),
        ("X11; Linux x86_64", "Linux"),
    ]
    LANGS = ["en-US,en;q=0.9", "en-GB,en;q=0.9,en-US;q=0.8", "en-US,en;q=0.8"]

    def __init__(self):
        self._lock = threading.Lock()
        self._profiles = self._build()
        random.shuffle(self._profiles)
        self._cycle = itertools.cycle(self._profiles)

    def _build(self) -> list[dict]:
        out, top = [], _chrome_major()
        accept = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        for (ua_os, plat), ver in itertools.product(self.PLATFORMS, (top, top - 1)):
            base = {"Accept": accept, "Accept-Encoding": "gzip, deflate",
                    "Upgrade-Insecure-Requests": "1"}
            chrome = (f"Mozilla/5.0 ({ua_os}) AppleWebKit/537.36 (KHTML, like Gecko) "
                      f"Chrome/{ver}.0.0.0 Safari/537.36")
            brands = [("Google Chrome", chrome)]
            if plat == "Windows":
                brands.append(("Microsoft Edge", f"{chrome} Edg/{ver}.0.0.0"))
            for brand, ua in brands:
                out.append({**base, "User-Agent": ua,
                            "sec-ch-ua": f'"{brand}";v="{ver}", "Chromium";v="{ver}", '
                                         '"Not_A Brand";v="24"',
                            "sec-ch-ua-mobile": "?0",
                            "sec-ch-ua-platform": f'"{plat}"'})
            ff_os = ua_os.replace("10_15_7", "10.15")
            out.append({**base, "User-Agent":
                        f"Mozilla/5.0 ({ff_os}; rv:{ver}.0) Gecko/20100101 Firefox/{ver}.0"})
        return out

    def next(self) -> dict:
        with self._lock:
            profile = dict(next(self._cycle))
        profile["Accept-Language"] = random.choice(self.LANGS)
        return profile


class HostPacer:
    """Minimum jittered gap between page requests to the same host."""
    def __init__(self, cfg: Config):
        self.cfg, self._next, self._lock = cfg, {}, threading.Lock()

    def wait(self, host: str):
        gap = float(self.cfg["request_delay"]) * random.uniform(0.8, 1.5)
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next.get(host, 0))
            self._next[host] = start + gap
        time.sleep(max(0, start - now))


class SiteError(Exception):
    pass


WALL_RE = re.compile(
    r"verify (?:your|you) age|age[- ]verification (?:law|required)|"
    r"not (?:currently )?available in your (?:country|state|region|location)|"
    r"disable access to our website|unavailable in your", re.I)


class Http:
    def __init__(self, cfg: Config):
        self.cfg, self.headers, self.pacer = cfg, HeaderRotator(), HostPacer(cfg)
        self._local = threading.local()

    @property
    def session(self) -> requests.Session:
        if not hasattr(self._local, "s"):
            self._local.s = requests.Session()
        return self._local.s

    def get(self, url: str, cookies: dict | None = None, tries: int = 3) -> requests.Response:
        host = urlparse(url).netloc
        for attempt in range(1, tries + 1):
            self.pacer.wait(host)
            try:
                r = self.session.get(url, headers=self.headers.next(),
                                     cookies=cookies, timeout=(10, 30))
            except requests.RequestException as e:
                if attempt == tries:
                    raise SiteError(f"{host}: {type(e).__name__}") from e
                time.sleep(2 ** attempt)
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < tries:
                retry_after = r.headers.get("Retry-After", "")
                time.sleep(min(int(retry_after), 60) if retry_after.isdigit() else 3 * 2 ** attempt)
                continue
            if r.status_code in (404, 410):
                raise SiteError(f"{host}: page not found")
            if r.status_code in (403, 451):
                raise SiteError(f"{host} refused access ({r.status_code}); it may be "
                                "restricted in your region or by your network")
            if not r.ok:
                raise SiteError(f"{host}: HTTP {r.status_code}")
            return r
        raise SiteError(f"{host}: no response")


# --------------------------------------------------------------------------
# Models and parsing helpers
# --------------------------------------------------------------------------
@dataclass
class Video:
    site: str
    vid: str
    url: str
    title: str
    duration: int = 0
    views: str = ""
    tag: str = ""                       # the tag/search it was found under
    tags: list = field(default_factory=list)

    @property
    def uid(self) -> str:
        return f"{self.site}:{self.vid}"

    @property
    def length(self) -> str:
        if not self.duration:
            return "-"
        h, rest = divmod(self.duration, 3600)
        m, s = divmod(rest, 60)
        return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


CLOCK_RE = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,3}):([0-5]\d)(?![\d:])")
WORDS_RE = re.compile(r"(?:(\d+)\s*h(?:ours?|rs?)?\b)?\s*(?:(\d+)\s*min(?:utes?|s)?\b)?"
                      r"\s*(?:(\d+)\s*sec(?:onds?|s)?\b)?", re.I)
BADGE_RE = re.compile(r"(?:HD|SD|4K|8K|VR|\d{3,4}p|[\d.,]+\s?[KMB]?(?:\s*views)?|[\d.,]+\s?%|\W+)", re.I)
VIEWS_RE = re.compile(r"(\d[\d.,]*\s?[KMB]?)\s*views", re.I)


def parse_duration(text) -> int:
    text = str(text or "")
    m = CLOCK_RE.search(text)
    if m:
        h, mi, s = (int(x or 0) for x in m.groups())
        return h * 3600 + mi * 60 + s
    for m in WORDS_RE.finditer(text):
        if any(m.groups()):
            h, mi, s = (int(x or 0) for x in m.groups())
            return h * 3600 + mi * 60 + s
    return 0


def clean(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def tag_key(name: str) -> str:
    return re.sub(r"[\W_]+", " ", clean(name).lower()).strip()


def safe_folder(name: str) -> str:
    name = clean(re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(name))).strip(" .")
    return name[:60].strip(" .") or "untagged"


def soup_of(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


# --------------------------------------------------------------------------
# Sites
# --------------------------------------------------------------------------
class Site:
    """
    Results are found by the *shape of video links*, not CSS class names, so
    ordinary redesigns don't break parsing. Override the URL builders per site.
    """
    key = name = base = short = ""
    color = "white"
    cookies: dict = {}
    video_re = tag_re = watch_tag_re = re.compile(r"$^")
    tag_pages: tuple = ()
    scopes: tuple = ()                  # optional result containers, tried first

    # --- URLs
    def search_url(self, query: str, page: int) -> str:
        raise NotImplementedError

    def tag_url(self, url: str, page: int) -> str:
        if page == 1:
            return url
        return f"{url}{'&' if '?' in url else '?'}page={page}"

    def api_search(self, http: Http, query: str, page: int) -> list[Video]:
        return []

    # --- Actions
    def search(self, http: Http, query: str, page: int = 1) -> list[Video]:
        try:
            found = self.api_search(http, query, page)
            if found:
                return found
        except (SiteError, ValueError, KeyError, TypeError, AttributeError):
            pass                        # fall through to the normal page
        return self._listing(http, self.search_url(query, page))

    def browse(self, http: Http, name: str, url: str | None, page: int = 1) -> list[Video]:
        if url:
            try:
                found = self._listing(http, self.tag_url(url, page))
                if found or page > 1:
                    return found
            except SiteError as e:
                if "not found" not in str(e) or page > 1:
                    raise
        return self.search(http, name, page)

    def _listing(self, http: Http, url: str) -> list[Video]:
        html = http.get(url, self.cookies).text
        found = self.parse_videos(html)
        if not found and WALL_RE.search(soup_of(html).get_text(" ")):
            raise SiteError(f"{self.name} is showing an age-verification or region wall "
                            "instead of results")
        return found

    def match_video(self, href: str) -> str | None:
        """Return the video id if href is a watch page on this site."""
        url = urlparse(urljoin(self.base, href or ""))
        if not self.owns(url.netloc):
            return None
        m = self.video_re.search(url.path + (f"?{url.query}" if url.query else ""))
        return next((g for g in m.groups() if g), None) if m else None

    def owns(self, netloc: str) -> bool:
        root = urlparse(self.base).netloc.removeprefix("www.")
        netloc = netloc.lower()
        return netloc == root or netloc.endswith("." + root)

    def parse_videos(self, html: str) -> list[Video]:
        soup = soup_of(html)
        for scope in self.scopes:
            box = soup.select_one(scope)
            if box and (found := self._parse_box(box)):
                return found
        return self._parse_box(soup)

    def _parse_box(self, box) -> list[Video]:
        links, seen_under = {}, {}
        for a in box.find_all("a", href=True):
            vid = self.match_video(a["href"])
            if not vid:
                continue
            links.setdefault(vid, []).append(a)
            for parent in itertools.islice(a.parents, 8):
                seen_under.setdefault(id(parent), set()).add(vid)
        out = []
        for vid, anchors in links.items():
            # Card = biggest ancestor that contains links to this video only.
            card = anchors[0]
            for parent in itertools.islice(anchors[0].parents, 8):
                if len(seen_under[id(parent)]) > 1 or parent.name in ("body", "html", "[document]"):
                    break
                card = parent
            title = self._title(anchors, card)
            if not title:
                continue
            text = card.get_text(" ")
            views = VIEWS_RE.search(text)
            href = anchors[0]["href"].replace("/THUMBNUM/", "/")
            # Read the length outside the title, which may itself contain "10 min".
            out.append(Video(self.key, vid, urljoin(self.base, href), title,
                             parse_duration(clean(text).replace(title, " ")),
                             clean(views.group(1)) if views else ""))
        return out

    @staticmethod
    def _title(anchors, card) -> str:
        for a in anchors:
            for attr in ("title", "data-title", "data-video-title"):
                if clean(a.get(attr)):
                    return clean(a[attr])
        texts = []
        for a in anchors:
            t = clean(" ".join(s for s in a.stripped_strings
                               if not (CLOCK_RE.fullmatch(s) or WORDS_RE.fullmatch(s)
                                       or BADGE_RE.fullmatch(s))))
            if len(t) > 1:
                texts.append(t)
        if texts:
            return max(texts, key=len)
        img = card.find("img", alt=True)
        return clean(img["alt"]) if img else ""

    def tags(self, http: Http) -> dict[str, str]:
        """{display name: url} from the site's own tag / category index."""
        found, error = {}, None
        for path in self.tag_pages:
            try:
                html = http.get(urljoin(self.base, path), self.cookies).text
            except SiteError as e:
                error = e
                continue
            for a in soup_of(html).find_all("a", href=True):
                url = urlparse(urljoin(self.base, a["href"]))
                rel = url.path + (f"?{url.query}" if url.query else "")
                m = self.tag_re.search(rel)
                if not m or not self.owns(url.netloc):
                    continue
                img = a.find("img", alt=True)
                label = (clean(a.get_text(" ")) or clean(a.get("title"))
                         or clean(img["alt"] if img else "")
                         or re.sub(r"[-_+]+", " ", unquote(m.group(m.lastindex or 0))))
                label = re.sub(r"\s+\(?[\d.,]+\s?[KMB]?\)?(?:\s+videos?)?$", "", label, flags=re.I)
                if BADGE_RE.fullmatch(label):       # link text was only a video count
                    label = re.sub(r"[-_+]+", " ", unquote(m.group(m.lastindex or 0)))
                if 1 < len(label) <= 40 and tag_key(label) and not label.isdigit():
                    found.setdefault(label, urljoin(self.base, rel))
        if not found and error:
            raise error
        return found

    def watch_tags(self, http: Http, url: str) -> list[str]:
        """Tags printed on a video's own page (for sites yt-dlp gives none for)."""
        soup = soup_of(http.get(url, self.cookies).text)
        out = []
        for a in soup.select('[class*="tag" i] a[href]'):
            if self.watch_tag_re.search(a["href"]):
                name = clean(a.get_text(" "))
                if 1 < len(name) <= 40 and name.lower() not in map(str.lower, out):
                    out.append(name)
        return out


class Pornhub(Site):
    key, name, short, color = "pornhub", "Pornhub", "PH", "dark_orange"
    base = "https://www.pornhub.com"
    cookies = {"age_verified": "1", "accessAgeDisclaimerPH": "1", "platform": "pc"}
    video_re = re.compile(r"/view_video\.php\?(?:.*&)?viewkey=([\da-z]+)")
    tag_re = re.compile(r"^/(?:video\?c=(\d+)$|categories/([\w-]+)$)")
    watch_tag_re = re.compile(r"/video/search\?search=|/video\?c=|/categories/")
    tag_pages = ("/categories",)
    scopes = ("#videoSearchResult", "#videoCategory")

    def search_url(self, q, page):
        return f"{self.base}/video/search?search={quote_plus(q)}&page={page}"

    def api_search(self, http, q, page):
        data = http.get(f"{self.base}/webmasters/search?search={quote_plus(q)}"
                        f"&page={page}&thumbsize=medium", self.cookies, tries=1).json()
        return [Video(self.key, self.match_video(v["url"]) or str(v["video_id"]), v["url"],
                      clean(v["title"]), parse_duration(v.get("duration")),
                      str(v.get("views") or ""),
                      tags=[t["tag_name"] for t in v.get("tags") or [] if t.get("tag_name")])
                for v in data.get("videos") or []]


class RedTube(Site):
    key, name, short, color = "redtube", "RedTube", "RT", "red"
    base = "https://www.redtube.com"
    cookies = {"age_verified": "1", "accessAgeDisclaimerRT": "1"}
    video_re = re.compile(r"^/(\d{4,})(?:$|\?)")
    tag_re = re.compile(r"^/redtube/([\w%+-]+)/?$")
    watch_tag_re = re.compile(r"/redtube/|\?search=")
    tag_pages = ("/categories",)

    def search_url(self, q, page):
        return f"{self.base}/?search={quote_plus(q)}&page={page}"

    def api_search(self, http, q, page):
        data = http.get("https://api.redtube.com/?data=redtube.Videos.searchVideos&output=json"
                        f"&search={quote_plus(q)}&page={page}", tries=1).json()
        out = []
        for row in data.get("videos") or []:
            v = row.get("video", row)
            out.append(Video(self.key, str(v["video_id"]), f"{self.base}/{v['video_id']}",
                             clean(v["title"]), parse_duration(v.get("duration")),
                             str(v.get("views") or ""),
                             tags=[t["tag_name"] for t in v.get("tags") or []
                                   if isinstance(t, dict) and t.get("tag_name")]))
        return out


class YouPorn(Site):
    key, name, short, color = "youporn", "YouPorn", "YP", "magenta"
    base = "https://www.youporn.com"
    cookies = {"age_verified": "1", "accessAgeDisclaimerYP": "1"}
    video_re = re.compile(r"^/watch/(\d+)")
    tag_re = re.compile(r"^/category/(?:\d+/)?([\w%+-]+)/?$")
    watch_tag_re = re.compile(r"/category/|/porntags/|/search/")
    tag_pages = ("/categories/",)

    def search_url(self, q, page):
        return f"{self.base}/search/?query={quote_plus(q)}&page={page}"


class XVideos(Site):
    key, name, short, color = "xvideos", "XVideos", "XV", "bright_red"
    base = "https://www.xvideos.com"
    video_re = re.compile(r"^/video(?:\.([\da-z]+)|(\d+))/")
    tag_re = re.compile(r"^/tags/([^/?#]+)/?$")
    watch_tag_re = re.compile(r"/tags/")
    tag_pages = ("/tags",)

    def search_url(self, q, page):          # site counts pages from 0
        return f"{self.base}/?k={quote_plus(q)}" + (f"&p={page - 1}" if page > 1 else "")

    def tag_url(self, url, page):
        return url if page == 1 else f"{url.rstrip('/')}/{page - 1}"


class XNXX(Site):
    key, name, short, color = "xnxx", "XNXX", "XN", "blue"
    base = "https://www.xnxx.com"
    video_re = re.compile(r"^/video(?:-([\da-z]+)|(\d+))/")
    tag_re = re.compile(r"^/(?:search|tags)/([^/?#]+)/?$")
    watch_tag_re = re.compile(r"/search/|/tags/")
    tag_pages = ("/tags",)

    def search_url(self, q, page):          # site counts pages from 0
        return f"{self.base}/search/{quote(q.replace(' ', '+'), safe='+')}" + (
            f"/{page - 1}" if page > 1 else "")

    def tag_url(self, url, page):
        return url if page == 1 else f"{url.rstrip('/')}/{page - 1}"


SITES: dict[str, Site] = {s.key: s for s in
                          (Pornhub(), RedTube(), YouPorn(), XVideos(), XNXX())}


def site_for(url: str) -> Site | None:
    netloc = urlparse(url).netloc
    return next((s for s in SITES.values() if s.owns(netloc)), None)


# --------------------------------------------------------------------------
# Catalog: multi-site search and merged tag index
# --------------------------------------------------------------------------
STARTER_TAGS = ["amateur", "anal", "asian", "bbw", "big ass", "big tits", "blonde", "blowjob",
                "brunette", "compilation", "cosplay", "couple", "creampie", "ebony", "fetish",
                "gay", "handjob", "hardcore", "interracial", "latina", "lesbian", "massage",
                "masturbation", "mature", "milf", "orgasm", "pov", "public", "redhead",
                "romantic", "solo", "squirt", "threesome", "toys", "trans", "vintage"]
TAG_CACHE_DAYS = 7


class Catalog:
    def __init__(self, cfg: Config, http: Http):
        self.cfg, self.http = cfg, http
        self.cache = load_json("tags.json", {})

    def _each_site(self, fn) -> tuple[list, list[str]]:
        keys, results, errors = self.cfg["sites"], [], []
        with ThreadPoolExecutor(len(keys)) as pool:
            jobs = [(k, pool.submit(fn, SITES[k])) for k in keys]
            for key, job in jobs:
                try:
                    results.append((key, job.result()))
                except SiteError as e:
                    errors.append(str(e))
                except Exception as e:      # one broken site must not sink the rest
                    errors.append(f"{SITES[key].name}: {type(e).__name__}: {e}")
        return results, errors

    def _merge(self, results, label: str) -> list[Video]:
        """Interleave sites so page one isn't all from a single site."""
        floor, seen, out = self.cfg["min_minutes"] * 60, set(), []
        for row in itertools.zip_longest(*(videos for _, videos in results)):
            for v in row:
                if v and v.uid not in seen and not (v.duration and v.duration < floor):
                    seen.add(v.uid)
                    v.tag = label
                    out.append(v)
        return out

    def search(self, query: str, page: int):
        res, err = self._each_site(lambda s: s.search(self.http, query, page))
        return self._merge(res, query), err

    def browse(self, tag: str, page: int):
        key = tag_key(tag)

        def one(site: Site):
            known = self.cache.get(site.key, {}).get("tags", {})
            url = next((u for n, u in known.items() if tag_key(n) == key), None)
            return site.browse(self.http, tag, url, page)
        res, err = self._each_site(one)
        return self._merge(res, tag), err

    def refresh_tags(self, force=False) -> list[str]:
        def one(site: Site):
            old = self.cache.get(site.key)
            if old and not force and time.time() - old["at"] < TAG_CACHE_DAYS * 86400:
                return None
            return site.tags(self.http)
        res, err = self._each_site(one)
        for key, tags in res:
            if tags:
                self.cache[key] = {"at": time.time(), "tags": tags}
            elif tags is not None:
                err.append(f"{SITES[key].name}: no tags found; using search instead")
        save_json("tags.json", self.cache)
        return err

    def all_tags(self) -> list[tuple[str, list[str]]]:
        """[(name, [site short codes])]: favorites, then most widely shared."""
        merged: dict[str, tuple[str, list[str]]] = {}
        for key in self.cfg["sites"]:
            for name in self.cache.get(key, {}).get("tags", {}):
                _, sites = merged.setdefault(tag_key(name), (name.lower(), []))
                if SITES[key].short not in sites:
                    sites.append(SITES[key].short)
        for name in STARTER_TAGS + self.cfg["favorites"]:
            merged.setdefault(tag_key(name), (name, []))
        favs = {tag_key(f) for f in self.cfg["favorites"]}
        return [v for k, v in sorted(merged.items(), key=lambda kv: (
            kv[0] not in favs, -len(kv[1][1]), kv[1][0]))]


# --------------------------------------------------------------------------
# Downloads
# --------------------------------------------------------------------------
class SpeedLimiter:
    """One bandwidth budget shared by every download thread."""
    def __init__(self, kbps: float):
        self.rate = max(0.0, kbps) * 1024
        self._free_at, self._lock = 0.0, threading.Lock()

    def spend(self, nbytes: int, cancel: threading.Event):
        if not self.rate or nbytes <= 0:
            return
        with self._lock:
            now = time.monotonic()
            self._free_at = max(now, self._free_at) + nbytes / self.rate
            delay = self._free_at - now
        cancel.wait(delay)


class QuietLogger:
    def debug(self, msg): pass
    info = warning = debug
    def error(self, msg): pass


def short_error(e: Exception) -> str:
    text = re.sub(r"\x1b\[[\d;]*m", "", str(e))
    text = re.sub(r"^ERROR:\s*|\[[\w:+]+\]\s*", "", text)
    return clean(text.split("; please report")[0])[:160] or type(e).__name__


PERMANENT_RE = re.compile(r"removed|disabled|deleted|private|premium|not available|unavailable|"
                          r"404|410|geo|region|country|unsupported url", re.I)


class SpeedColumn(ProgressColumn):
    def render(self, task):
        speed = task.finished_speed or task.speed
        return Text(human(speed) + "/s" if speed else "", style="cyan")


def human(n: float) -> str:
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{n:.0f}{unit}" if unit in "BK" else f"{n:.1f}{unit}"
        n /= 1024


class Downloader:
    def __init__(self, cfg: Config, http: Http):
        self.cfg, self.http = cfg, http
        self.library: dict = load_json("library.json", {})
        self.queue: list[Video] = [Video(**v) for v in load_json("queue.json", [])]
        self.cancel = threading.Event()
        self.has_ffmpeg = bool(shutil.which("ffmpeg"))

    # --- queue
    def save_queue(self):
        save_json("queue.json", [asdict(v) for v in self.queue])

    def have(self, v: Video) -> bool:
        entry = self.library.get(v.uid)
        return bool(entry and Path(entry["file"]).exists())

    def add(self, videos: list[Video]) -> tuple[int, int]:
        queued, added, skipped = {v.uid for v in self.queue}, 0, 0
        for v in videos:
            if v.uid in queued or self.have(v):
                skipped += 1
                continue
            self.queue.append(v)
            queued.add(v.uid)
            added += 1
        self.save_queue()
        return added, skipped

    # --- one job
    def _folder(self, v: Video) -> Path:
        root = Path(self.cfg["download_dir"]).expanduser()
        tag = safe_folder((v.tag or (v.tags[0] if v.tags else "untagged")).lower())
        site = SITES[v.site].name
        return {"tag": root / tag, "site": root / site,
                "site_tag": root / site / tag}.get(self.cfg["folders"], root)

    def _options(self, hook) -> dict:
        h = int(self.cfg["max_height"])
        fmt = f"b[height<=?{h}]"
        if self.has_ffmpeg:
            fmt += f"/bv*[height<=?{h}]+ba"
        return {
            "quiet": True, "no_warnings": True, "noprogress": True, "logger": QuietLogger(),
            "format": fmt + "/w/b",
            "format_sort": [f"res:{h}", "proto:https"],
            "outtmpl": {"default": "%(title).90B [%(id)s].%(ext)s"},
            "windowsfilenames": True,       # Android shared storage rejects : ? * etc.
            "noplaylist": True, "continuedl": True, "overwrites": False,
            "retries": 5, "fragment_retries": 8, "socket_timeout": 30,
            "buffersize": 64 * 1024, "noresizebuffer": True,   # small, steady blocks
            "hls_prefer_native": True, "cachedir": str(CONF_DIR / "ytdlp"),
            "http_headers": self.http.headers.next(),   # one profile for the whole job
            "progress_hooks": [hook],
        }

    def _fill_tags(self, v: Video, info: dict):
        names = [*v.tags, *(info.get("tags") or []), *(info.get("categories") or [])]
        if not names and v.site in SITES:
            try:
                names = SITES[v.site].watch_tags(self.http, v.url)
            except SiteError:
                pass
        unique = {tag_key(n): clean(n).lower() for n in names if n and tag_key(n)}
        v.tags = list(unique.values())[:40]

    def _run_one(self, v: Video, progress: Progress, task, limiter: SpeedLimiter) -> str:
        last = {}

        def hook(d):
            if self.cancel.is_set():
                raise DownloadCancelled("stopped")
            if d["status"] == "downloading":
                done = d.get("downloaded_bytes") or 0
                name = d.get("filename")
                # First report includes bytes resumed from disk, so it costs nothing.
                delta = done - last.get(name, done)
                last[name] = done
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                progress.update(task, completed=done, total=total)
                limiter.spend(delta, self.cancel)
                if self.cancel.is_set():
                    raise DownloadCancelled("stopped")

        for attempt in (1, 2, 3):
            if self.cancel.is_set():
                raise DownloadCancelled("stopped")
            try:
                with yt_dlp.YoutubeDL(self._options(hook)) as ydl:
                    self.http.pacer.wait(urlparse(v.url).netloc)
                    raw = ydl.extract_info(v.url, download=False, process=False)
                    if not v.title or v.title == v.url:
                        v.title = clean(raw.get("title")) or v.vid
                        progress.update(task, name=v.title)
                    self._fill_tags(v, raw)
                    folder = self._folder(v)
                    folder.mkdir(parents=True, exist_ok=True)
                    if shutil.disk_usage(folder).free < 300 * 1024 ** 2:
                        raise OSError("less than 300 MB of storage left")
                    ydl.params["paths"] = {"home": str(folder)}
                    info = ydl.process_ie_result(raw, download=True)
                    files = info.get("requested_downloads") or [{}]
                    path = files[0].get("filepath") or ydl.prepare_filename(info)
                if not Path(path).exists():
                    raise OSError("finished, but the file is missing")
                return path
            except (DownloadCancelled, KeyboardInterrupt):
                raise
            except Exception as e:
                # A fresh attempt re-reads the page: signed media links expire.
                if attempt == 3 or isinstance(e, OSError) or PERMANENT_RE.search(str(e)):
                    raise
                progress.update(task, name=f"retry {attempt}: {v.title}")
                self.cancel.wait(4 * attempt)
                progress.update(task, name=v.title)

    # --- whole queue
    def run(self):
        if not self.queue:
            con.print("[yellow]Queue is empty.[/]")
            return
        root = Path(self.cfg["download_dir"]).expanduser()
        try:
            root.mkdir(parents=True, exist_ok=True)
            if self.cfg["hide_from_gallery"]:
                (root / ".nomedia").touch()
        except OSError as e:
            con.print(f"[red]Can't write to {root}: {e.strerror}.[/] "
                      "On Termux run termux-setup-storage, or change the folder in Settings.")
            return

        self.cancel.clear()
        limiter = SpeedLimiter(self.cfg["speed_limit_kbps"])
        jobs, failed, saved = list(self.queue), [], 0
        wide = con.width >= 76
        columns = [TextColumn("{task.fields[name]}", markup=False,
                              table_column=_column(ratio=3 if wide else 2)),
                   BarColumn(bar_width=None, table_column=_column(ratio=2)),
                   TaskProgressColumn(), SpeedColumn()]
        if wide:
            columns.append(TimeRemainingColumn(compact=True))
        cap = self.cfg["speed_limit_kbps"]
        con.print(f"[dim]{len(jobs)} videos, {self.cfg['threads']} at a time, "
                  f"{f'{cap} KB/s total' if cap else 'no speed cap'}. Ctrl+C pauses.[/]")
        _wake_lock(True)
        try:
            with Progress(*columns, console=con, expand=True) as progress, \
                    ThreadPoolExecutor(int(self.cfg["threads"])) as pool:
                overall = progress.add_task("", name="All", total=len(jobs))

                def work(v: Video):
                    task = progress.add_task("", name=v.title or v.url, total=None)
                    try:
                        return self._run_one(v, progress, task, limiter)
                    finally:
                        progress.remove_task(task)

                pending = {pool.submit(work, v): v for v in jobs}
                while pending:
                    try:
                        finished, _ = wait(pending, timeout=0.3, return_when=FIRST_COMPLETED)
                    except KeyboardInterrupt:
                        self.cancel.set()
                        progress.console.print("[yellow]Pausing...[/]")
                        continue
                    for job in finished:
                        v = pending.pop(job)
                        try:
                            path = job.result()
                        except DownloadCancelled:
                            continue
                        except Exception as e:
                            failed.append(v)
                            progress.console.print(Text.assemble(
                                ("x ", "red"), v.title, (f"  {short_error(e)}", "dim")))
                        else:
                            saved += 1
                            self._record(v, path)
                            progress.console.print(Text.assemble(("+ ", "green"), v.title))
                        progress.advance(overall)
        finally:
            _wake_lock(False)
            self.save_queue()
        paused = len(self.queue) - len(failed)
        con.print(f"[bold]{saved} saved[/], {len(failed)} failed"
                  + (f", {paused} paused" if paused else "") + f"\n[dim]{root}[/]")
        if self.queue:
            con.print("[dim]Unfinished videos stay in the queue and resume where they stopped.[/]")

    def _record(self, v: Video, path: str):
        with _store_lock:
            self.library[v.uid] = {**asdict(v), "file": str(path), "at": int(time.time())}
            self.queue = [q for q in self.queue if q.uid != v.uid]
            save_json("library.json", self.library)
            self.save_queue()

    def expand_url(self, url: str) -> list[Video]:
        """A watch page gives one video; a channel/model/playlist page gives many."""
        site = site_for(url)
        if not site:
            raise SiteError("Not a supported site")
        vid = site.match_video(url)
        if vid:
            return [Video(site.key, vid, url, "")]
        opts = {"quiet": True, "no_warnings": True, "logger": QuietLogger(),
                "extract_flat": True, "playlistend": 100,
                "http_headers": self.http.headers.next()}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as e:
            raise SiteError(short_error(e)) from e
        out = []
        for e in info.get("entries") or []:
            link = e.get("url") or e.get("webpage_url") or ""
            vid = site.match_video(link)
            if vid:
                out.append(Video(site.key, vid, urljoin(site.base, link),
                                 clean(e.get("title")), int(e.get("duration") or 0),
                                 tag=clean(info.get("title"))))
        if not out:
            raise SiteError("No videos found at that link")
        return out


def _column(ratio):
    from rich.table import Column
    return Column(ratio=ratio, no_wrap=True, overflow="ellipsis")


def _wake_lock(on: bool):
    """Stop Android from suspending Termux mid-download."""
    cmd = shutil.which("termux-wake-lock" if on else "termux-wake-unlock")
    if cmd:
        subprocess.run([cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


# --------------------------------------------------------------------------
# Menus
# --------------------------------------------------------------------------
def pick_numbers(text: str, count: int) -> list[int]:
    """'1,3-5 8' -> [0, 2, 3, 4, 7]. Raises ValueError on anything else."""
    out = []
    for part in re.split(r"[,\s]+", text.strip()):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise ValueError(part)
        a, b = int(m[1]), int(m[2] or m[1])
        if not 1 <= a <= b <= count:
            raise ValueError(part)
        out += range(a - 1, b)
    return list(dict.fromkeys(out))


class App:
    PAGE = 12

    def __init__(self):
        self.cfg = Config()
        self.http = Http(self.cfg)
        self.catalog = Catalog(self.cfg, self.http)
        self.dl = Downloader(self.cfg, self.http)

    @staticmethod
    def ask(prompt: str) -> str:
        return con.input(f"[bold cyan]{prompt}[/] ").strip()

    @staticmethod
    def show_errors(errors):
        for e in errors:
            con.print(Text(f"! {e}", style="yellow"))

    def confirm_adult(self):
        if self.cfg["adult_confirmed"]:
            return
        con.print(Panel("This tool searches adult sites. Continue only if you are 18 or "
                        "older, or of legal age where you live.", title="18+"))
        if self.ask("I am of legal age (yes/no):").lower() not in ("y", "yes"):
            sys.exit("Bye.")
        self.cfg["adult_confirmed"] = True
        self.cfg.save()

    def main(self):
        self.confirm_adult()
        if not self.dl.has_ffmpeg:
            con.print("[yellow]ffmpeg not found: some videos may fail. pkg install ffmpeg[/]")
        actions = {"1": self.search, "2": self.browse_tags, "3": self.add_urls,
                   "4": self.show_queue, "5": self.show_library, "6": self.choose_sites,
                   "7": self.settings, "8": self.check}
        while True:
            on = " ".join(SITES[k].short for k in self.cfg["sites"])
            con.print(Panel(
                "[bold]1[/] Search\n[bold]2[/] Browse tags\n[bold]3[/] Add by link\n"
                f"[bold]4[/] Queue ({len(self.dl.queue)})\n"
                f"[bold]5[/] Library ({len(self.dl.library)})\n"
                f"[bold]6[/] Sites: {on}\n[bold]7[/] Settings\n[bold]8[/] Check sites\n"
                "[bold]0[/] Quit", title="[bold magenta]TubeGrab[/]", width=min(con.width, 44)))
            try:
                choice = self.ask(">")
                if choice in ("0", "q"):
                    return
                if choice in actions:
                    actions[choice]()
            except KeyboardInterrupt:
                con.print("\n[dim]Back to menu[/]")

    # --- finding videos
    def search(self):
        query = self.ask("Search for:")
        if query:
            self.results(query, lambda page: self.catalog.search(query, page))

    def open_tag(self, tag: str):
        self.results(f"#{tag}", lambda page: self.catalog.browse(tag, page))

    def results(self, heading: str, fetch):
        page, videos = 1, None
        while True:
            if videos is None:
                with con.status(f"Loading page {page}..."):
                    videos, errors = fetch(page)
                self.show_errors(errors)
                if not videos:
                    con.print("[yellow]No results.[/]")
                    if page == 1:
                        return
                    page, videos = page - 1, None
                    continue
                self._video_table(f"{heading} - page {page}", videos)
            con.print("[dim]1,3-5 queue | a all | t2 tags of 2 | n/p page | l list | "
                      f"d download ({len(self.dl.queue)}) | b back[/]")
            cmd = self.ask(">").lower()
            if cmd in ("b", ""):
                return
            if cmd == "n":
                page, videos = page + 1, None
            elif cmd == "p":
                if page > 1:
                    page, videos = page - 1, None
            elif cmd == "l":
                self._video_table(f"{heading} - page {page}", videos)
            elif cmd == "d":
                self.dl.run()
            elif re.fullmatch(r"t\s*\d+", cmd) and 1 <= int(cmd[1:]) <= len(videos):
                self.video_tags(videos[int(cmd[1:]) - 1])
            else:
                try:
                    chosen = videos if cmd == "a" else [
                        videos[i] for i in pick_numbers(cmd, len(videos))]
                except ValueError as e:
                    con.print(Text(f"Didn't understand '{e}'", style="yellow"))
                    continue
                added, skipped = self.dl.add(chosen)
                con.print(f"[green]{added} queued[/]" + (
                    f", {skipped} already queued or saved" if skipped else ""))

    def _video_table(self, title: str, videos: list[Video]):
        wide = con.width >= 76
        table = Table(title=Text(title), expand=True, box=None, padding=(0, 1, 0, 0))
        table.add_column("#", justify="right", style="dim", no_wrap=True)
        table.add_column("", no_wrap=True)
        table.add_column("Title", ratio=1)
        table.add_column("Time", justify="right", no_wrap=True)
        if wide:
            table.add_column("Views", justify="right", no_wrap=True)
        for i, v in enumerate(videos, 1):
            site = SITES[v.site]
            mark = " (saved)" if self.dl.have(v) else ""
            row = [str(i), Text(site.short, style=site.color),
                   Text.assemble(v.title or v.url, (mark, "green")), v.length]
            table.add_row(*row, *([v.views] if wide else []))
        con.print(table)

    def video_tags(self, v: Video):
        if not v.tags:
            with con.status("Reading tags..."):
                try:
                    v.tags = SITES[v.site].watch_tags(self.http, v.url)
                except SiteError as e:
                    self.show_errors([str(e)])
        if not v.tags:
            con.print("[yellow]This video lists no tags.[/]")
            return
        for i, t in enumerate(v.tags, 1):
            con.print(Text.assemble((f"{i:>3} ", "dim"), t))
        pick = self.ask("Open tag number (Enter = back):")
        if pick.isdigit() and 1 <= int(pick) <= len(v.tags):
            self.open_tag(v.tags[int(pick) - 1])

    def browse_tags(self):
        with con.status("Loading tags..."):
            self.show_errors(self.catalog.refresh_tags())
        needle, page = "", 0
        while True:
            favs = {tag_key(f) for f in self.cfg["favorites"]}
            tags = [t for t in self.catalog.all_tags() if needle in tag_key(t[0])]
            pages = max(1, -(-len(tags) // self.PAGE))
            page %= pages
            con.print(f"\n[bold]Tags[/] {page + 1}/{pages} ({len(tags)})"
                      + (f" matching '{needle}'" if needle else ""))
            for i, (name, sites) in enumerate(
                    tags[page * self.PAGE:(page + 1) * self.PAGE], page * self.PAGE + 1):
                star = ("* ", "yellow") if tag_key(name) in favs else "  "
                con.print(Text.assemble((f"{i:>4} ", "dim"), star, name,
                                        (f"  {' '.join(sites)}", "dim")))
            con.print("[dim]number open | word filter | n/p page | f3 favorite | "
                      "x clear | r refresh | b back[/]")
            cmd = self.ask(">").lower()
            if cmd in ("b", ""):
                return
            fav = re.fullmatch(r"f\s*(\d+)", cmd)
            if cmd == "n":
                page += 1
            elif cmd == "p":
                page -= 1
            elif cmd == "x":
                needle, page = "", 0
            elif cmd == "r":
                with con.status("Refreshing tags..."):
                    self.show_errors(self.catalog.refresh_tags(force=True))
            elif fav and 1 <= int(fav[1]) <= len(tags):
                name = tags[int(fav[1]) - 1][0]
                if tag_key(name) in favs:
                    self.cfg["favorites"] = [f for f in self.cfg["favorites"]
                                             if tag_key(f) != tag_key(name)]
                else:
                    self.cfg["favorites"].append(name)
                self.cfg.save()
            elif cmd.isdigit():
                if 1 <= int(cmd) <= len(tags):
                    self.open_tag(tags[int(cmd) - 1][0])
            else:
                needle, page = tag_key(cmd), 0
                if not any(needle in tag_key(t[0]) for t in self.catalog.all_tags()):
                    needle = ""
                    if self.ask(f"No tag '{cmd}'. Open it anyway? (y/n)").lower() == "y":
                        self.open_tag(cmd)

    def add_urls(self):
        text = self.ask("Paste one or more links:")
        videos = self._expand(text.split())
        if videos:
            added, skipped = self.dl.add(videos)
            con.print(f"[green]{added} queued[/], {skipped} skipped")
            if added and self.ask("Download now? (y/n)").lower() == "y":
                self.dl.run()

    def _expand(self, urls: list[str]) -> list[Video]:
        out = []
        for url in urls:
            url = url if "://" in url else f"https://{url}"
            try:
                with con.status("Reading link..."):
                    out += self.dl.expand_url(url)
            except SiteError as e:
                self.show_errors([f"{url}: {e}"])
        return out

    # --- queue / library
    def show_queue(self):
        while self.dl.queue:
            self._video_table("Queue", self.dl.queue)
            con.print("[dim]d download | r2 or r1-4 remove | c clear | b back[/]")
            cmd = self.ask(">").lower()
            if cmd in ("b", ""):
                return
            if cmd == "d":
                self.dl.run()
            elif cmd == "c":
                self.dl.queue.clear()
                self.dl.save_queue()
            elif cmd.startswith("r"):
                try:
                    drop = set(pick_numbers(cmd[1:], len(self.dl.queue)))
                except ValueError:
                    continue
                self.dl.queue = [v for i, v in enumerate(self.dl.queue) if i not in drop]
                self.dl.save_queue()
        con.print("[yellow]Queue is empty.[/]")

    def show_library(self):
        items = [e for e in self.dl.library.values() if Path(e["file"]).exists()]
        if not items:
            con.print("[yellow]Nothing downloaded yet.[/]")
            return
        by_tag: dict[str, list] = {}
        for e in items:
            for t in {tag_key(x) for x in [e.get("tag"), *e.get("tags", [])] if x} or {"untagged"}:
                by_tag.setdefault(t, []).append(e)
        ranked = sorted(by_tag.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:60]
        for i, (tag, group) in enumerate(ranked, 1):
            con.print(Text.assemble((f"{i:>3} ", "dim"), tag, (f"  {len(group)}", "cyan")))
        pick = self.ask("Tag number, or Enter for all:")
        if pick.isdigit() and 1 <= int(pick) <= len(ranked):
            items = ranked[int(pick) - 1][1]
        for i, e in enumerate(items, 1):
            con.print(Text.assemble((f"{i:>3} ", "dim"), e["title"]))
        pick = self.ask("Play number (Enter = back):")
        if pick.isdigit() and 1 <= int(pick) <= len(items):
            opener = shutil.which("termux-open") or shutil.which("xdg-open") or shutil.which("open")
            path = items[int(pick) - 1]["file"]
            if opener:
                subprocess.run([opener, path], check=False)
            else:
                con.print(Text(path))

    # --- configuration
    def choose_sites(self):
        for i, s in enumerate(SITES.values(), 1):
            mark = "[green]on [/]" if s.key in self.cfg["sites"] else "[red]off[/]"
            con.print(f"{i} {mark} {s.name}")
        text = self.ask("Numbers to toggle (Enter = back):")
        if not text:
            return
        try:
            flip = {list(SITES)[i] for i in pick_numbers(text, len(SITES))}
        except ValueError:
            return
        chosen = [k for k in SITES if (k in self.cfg["sites"]) != (k in flip)]
        if not chosen:
            con.print("[yellow]Keep at least one site on.[/]")
            return
        self.cfg["sites"] = chosen
        self.cfg.save()

    def settings(self):
        rows = [("threads", "Downloads at once (1-8)", 1, 8),
                ("speed_limit_kbps", "Total speed cap, KB/s (0 = off)", 0, 10 ** 6),
                ("request_delay", "Seconds between page requests", 0.5, 60),
                ("max_height", "Max quality (240-2160)", 240, 2160),
                ("min_minutes", "Hide videos shorter than (min)", 0, 600),
                ("folders", "Folders: tag, site, site_tag, flat", None, None),
                ("hide_from_gallery", "Hide from phone gallery (yes/no)", None, None),
                ("download_dir", "Download folder", None, None)]
        while True:
            for i, (key, label, *_ ) in enumerate(rows, 1):
                val = self.cfg[key]
                val = ("yes" if val else "no") if isinstance(val, bool) else val
                con.print(Text.assemble((f"{i} ", "bold"), f"{label}: ", (str(val), "cyan")))
            pick = self.ask("Change number (Enter = back):")
            if not (pick.isdigit() and 1 <= int(pick) <= len(rows)):
                return
            key, label, low, high = rows[int(pick) - 1]
            value = self.ask(f"{label}:")
            if not value:
                continue
            if low is not None:
                try:
                    number = float(value) if key == "request_delay" else int(value)
                except ValueError:
                    number = None
                if number is None or not low <= number <= high:
                    con.print(f"[yellow]Enter a number from {low} to {high}.[/]")
                    continue
                self.cfg[key] = number
            elif key == "folders":
                if value not in ("tag", "site", "site_tag", "flat"):
                    con.print("[yellow]Choose tag, site, site_tag or flat.[/]")
                    continue
                self.cfg[key] = value
            elif key == "hide_from_gallery":
                self.cfg[key] = value.lower() in ("y", "yes")
                if not self.cfg[key]:
                    (Path(self.cfg["download_dir"]).expanduser() / ".nomedia").unlink(missing_ok=True)
            else:
                self.cfg[key] = str(Path(value).expanduser())
            self.cfg.save()

    def check(self) -> bool:
        """Live test of search, tags and media extraction for each enabled site."""
        all_ok = True
        for key in self.cfg["sites"]:
            site, line = SITES[key], []
            videos = []
            with con.status(f"Checking {site.name}..."):
                for label, call in (("search", lambda: site.search(self.http, "couple")),
                                    ("tags", lambda: site.tags(self.http))):
                    try:
                        found = call()
                        if label == "search":
                            videos = found
                        line.append((label, len(found), "" if found else "nothing parsed"))
                    except Exception as e:
                        line.append((label, 0, short_error(e)))
                if videos:
                    try:
                        with yt_dlp.YoutubeDL({"quiet": True, "logger": QuietLogger(),
                                               "http_headers": self.http.headers.next()}) as ydl:
                            info = ydl.extract_info(videos[0].url, download=False, process=False)
                        n = len(info.get("formats") or [])
                        line.append(("formats", n, "" if n else "none"))
                    except Exception as e:
                        line.append(("formats", 0, short_error(e)))
            con.print(f"[bold]{site.name}[/]")
            for label, n, err in line:
                all_ok &= n > 0
                con.print(Text.assemble(("  ok   " if n else "  FAIL ", "green" if n else "red"),
                                        f"{label}: {n}", (f"  {err}", "yellow")))
        return all_ok


def main():
    ap = argparse.ArgumentParser(description="Multi-site adult video search and downloader")
    ap.add_argument("urls", nargs="*", help="links to download right away")
    ap.add_argument("--check", action="store_true", help="test every enabled site and exit")
    args = ap.parse_args()
    app = App()
    try:
        if args.check:
            app.confirm_adult()
            sys.exit(0 if app.check() else 1)
        if args.urls:
            app.confirm_adult()
            videos = app._expand(args.urls)
            if videos:
                app.dl.add(videos)
                app.dl.run()
            return
        app.main()
    except (KeyboardInterrupt, EOFError):
        con.print("\nBye.")


if __name__ == "__main__":
    main()
