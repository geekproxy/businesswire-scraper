"""
Businesswire scraper.

Pipeline (one pass = one CLI invocation):
  1. Fetch businesswire's official MRSS feed (latest ~50 releases) via curl_cffi
     with chrome131 impersonation over a sticky-US residential proxy. The feed
     lives on feed.businesswire.com (separate subdomain, also Akamai-protected).
  2. For each item: extract release_id from URL, drop dupes already in SQLite,
     match its title+description against the configured query list. An item
     passes if at least one query is a case-insensitive substring of either.
  3. Stage 1: Patchright (Chromium stealth) opens businesswire homepage over
     the same sticky proxy, simulates real motion, visits one of the new
     releases, harvests Akamai cookies (_abck, ak_bmsc, bm_sv).
  4. Stage 2: curl_cffi with impersonate=chrome131 + transferred cookies +
     same sticky proxy downloads each new release page in parallel.
  5. Save: articles/YYYY/MM/DD/{release_id}.html + .json, insert into SQLite.

Backfill mode:  ./venv/bin/python3 scraper.py --backfill 2026-05-04
  Pulls the S3-hosted daily sitemap for that date, filters URLs to ones whose
  slug matches any query, then runs the same Patchright→curl_cffi pipeline.
  Useful if the live MRSS window (~5–10 hours) missed something.

Run:  ./venv/bin/python3 scraper.py
"""
from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from pathlib import Path

import feedparser
import requests as plain_requests
import yaml
from bs4 import BeautifulSoup
from curl_cffi import requests as ccffi
from patchright.async_api import async_playwright


ROOT = Path(__file__).resolve().parent
RELEASE_ID_RE = re.compile(r"/news/home/(\d+)/")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

@dataclass
class Config:
    queries: list[str]
    proxy_host: str
    proxy_rotating_port: int
    proxy_sticky_ports: list[int]
    proxy_health_timeout: float
    proxy_health_url: str
    proxy_user: str
    proxy_pass: str
    proxy_country: str
    mrss_url: str
    sitemap_index: str
    english_only: bool
    article_concurrency: int
    page_timeout_ms: int
    challenge_wait_ms: int
    max_retries: int
    articles_dir: Path
    db_path: Path
    log_path: Path

    @classmethod
    def load(cls, path: Path) -> "Config":
        # Light .env loader — only KEY=VALUE lines, no quoting tricks. Optional.
        env_path = path.parent / ".env"
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())

        raw = yaml.safe_load(path.read_text())
        port_range = raw["proxy"].get("sticky_port_range")
        if port_range:
            lo, hi = int(port_range[0]), int(port_range[1])
            sticky_ports = list(range(lo, hi + 1))
        else:
            # legacy single-port configs
            sticky_ports = [int(raw["proxy"].get("sticky_port", 10000))]

        proxy_user = os.environ.get("BW_PROXY_USERNAME") or raw["proxy"]["username"]
        proxy_pass = os.environ.get("BW_PROXY_PASSWORD") or raw["proxy"]["password"]
        if not proxy_user or proxy_user == "YOUR_PROXY_USERNAME":
            raise RuntimeError("Proxy username is not configured. "
                               "Set BW_PROXY_USERNAME env var or fill proxy.username in config.yaml.")
        if not proxy_pass or proxy_pass == "YOUR_PROXY_PASSWORD":
            raise RuntimeError("Proxy password is not configured. "
                               "Set BW_PROXY_PASSWORD env var or fill proxy.password in config.yaml.")

        return cls(
            queries=raw["queries"],
            proxy_host=raw["proxy"]["host"],
            proxy_rotating_port=raw["proxy"]["rotating_port"],
            proxy_sticky_ports=sticky_ports,
            proxy_health_timeout=float(raw["proxy"].get("health_check_timeout", 8)),
            proxy_health_url=raw["proxy"].get("health_check_url",
                                              "https://www.businesswire.com/"),
            proxy_user=proxy_user,
            proxy_pass=proxy_pass,
            proxy_country=raw["proxy"].get("country", "") or "",
            mrss_url=raw["source"]["mrss_url"],
            sitemap_index=raw["source"]["sitemap_index"],
            english_only=bool(raw["source"].get("english_only", True)),
            article_concurrency=raw["runtime"]["article_concurrency"],
            page_timeout_ms=raw["runtime"]["page_timeout_ms"],
            challenge_wait_ms=raw["runtime"]["challenge_wait_ms"],
            max_retries=raw["runtime"]["max_retries"],
            articles_dir=ROOT / raw["storage"]["articles_dir"],
            db_path=ROOT / raw["storage"]["db_path"],
            log_path=ROOT / raw["storage"]["log_path"],
        )

    def proxy_username(self) -> str:
        return f"{self.proxy_user}__cr.{self.proxy_country}" if self.proxy_country else self.proxy_user

    def sticky_proxy_url(self, port: int) -> str:
        return f"http://{self.proxy_username()}:{self.proxy_pass}@{self.proxy_host}:{port}"

    def rotating_proxy_url(self) -> str:
        return f"http://{self.proxy_username()}:{self.proxy_pass}@{self.proxy_host}:{self.proxy_rotating_port}"

    def patchright_proxy(self, port: int) -> dict:
        return {
            "server": f"http://{self.proxy_host}:{port}",
            "username": self.proxy_username(),
            "password": self.proxy_pass,
        }


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #

class Storage:
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS articles (
        release_id   TEXT PRIMARY KEY,
        url          TEXT NOT NULL,
        title        TEXT,
        published_at TEXT,
        first_seen_at TEXT NOT NULL,
        html_path    TEXT,
        size_bytes   INTEGER
    );
    CREATE TABLE IF NOT EXISTS query_hits (
        query        TEXT NOT NULL,
        release_id   TEXT NOT NULL,
        seen_at      TEXT NOT NULL,
        PRIMARY KEY (query, release_id)
    );
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path)
        self._conn.executescript(self.SCHEMA)
        self._conn.commit()

    def known_ids(self, ids: list[str]) -> set[str]:
        if not ids:
            return set()
        marks = ",".join(["?"] * len(ids))
        rows = self._conn.execute(
            f"SELECT release_id FROM articles WHERE release_id IN ({marks})", ids
        ).fetchall()
        return {r[0] for r in rows}

    def save_article(self, release_id, url, title, published_at, html_path, size_bytes):
        self._conn.execute(
            "INSERT OR IGNORE INTO articles "
            "(release_id, url, title, published_at, first_seen_at, html_path, size_bytes) "
            "VALUES (?,?,?,?,?,?,?)",
            (release_id, url, title, published_at, _now_iso(), html_path, size_bytes),
        )
        self._conn.commit()

    def record_hit(self, query: str, release_id: str):
        self._conn.execute(
            "INSERT OR IGNORE INTO query_hits (query, release_id, seen_at) VALUES (?,?,?)",
            (query, release_id, _now_iso()),
        )
        self._conn.commit()

    def close(self):
        self._conn.close()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# MRSS feed
# --------------------------------------------------------------------------- #

@dataclass
class FeedItem:
    release_id: str
    url: str
    title: str
    description: str
    pub_date: str | None


def _clean_release_url(raw_url: str) -> str:
    """Strip the ?feedref=... tracking parameter and normalise to https."""
    u = raw_url.replace("http://", "https://", 1)
    return u.split("?")[0]


def fetch_mrss(cfg: Config, log: logging.Logger) -> list[FeedItem]:
    """
    One HTTP GET to feed.businesswire.com via rotating-US residential + chrome131.
    Residential pools sometimes hand out a 'cold' IP — retry with a fresh rotation
    on timeout/5xx. Sticky port is reserved for warmup+download where session
    continuity matters; the feed is fine with rotation.
    """
    proxy = cfg.rotating_proxy_url()
    last_err = None
    for attempt in range(1, cfg.max_retries + 1):
        try:
            r = ccffi.get(
                cfg.mrss_url,
                impersonate="chrome131",
                proxies={"http": proxy, "https": proxy},
                timeout=45,
                headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"},
            )
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            log.warning("MRSS attempt %d: %s", attempt, last_err)
            time.sleep(2.0 * attempt)
            continue
        if r.status_code != 200 or len(r.text) < 1000:
            last_err = f"HTTP {r.status_code}, body {len(r.text)}b"
            log.warning("MRSS attempt %d: %s", attempt, last_err)
            time.sleep(2.0 * attempt)
            continue
        feed = feedparser.parse(r.text)
        break
    else:
        raise RuntimeError(f"MRSS fetch failed after {cfg.max_retries} attempts: {last_err}")
    items: list[FeedItem] = []
    for entry in feed.entries:
        link = entry.get("link", "")
        if not link:
            continue
        url = _clean_release_url(link)
        rid_match = RELEASE_ID_RE.search(url)
        if not rid_match:
            continue
        if cfg.english_only and "/en/" not in url:
            continue
        items.append(FeedItem(
            release_id=rid_match.group(1),
            url=url,
            title=entry.get("title", "") or "",
            description=entry.get("description", "") or "",
            pub_date=entry.get("published", None),
        ))
    log.info("MRSS: %d items (english_only=%s)", len(items), cfg.english_only)
    return items


def match_queries(item: FeedItem, queries: list[str]) -> list[str]:
    """Return every query that appears (case-insensitive) in title or description."""
    haystack = f"{item.title}\n{item.description}".lower()
    return [q for q in queries if q.lower() in haystack]


# --------------------------------------------------------------------------- #
# S3 daily sitemap (backfill mode)
# --------------------------------------------------------------------------- #

def fetch_daily_sitemap(cfg: Config, date_iso: str, log: logging.Logger) -> list[str]:
    """
    Resolve the sitemap-index, find the entry whose <loc> matches the date,
    download and decompress, return all release URLs in it.
    """
    log.info("backfill: loading sitemap index from %s", cfg.sitemap_index)
    r = plain_requests.get(cfg.sitemap_index, timeout=30)
    r.raise_for_status()
    locs = re.findall(r"<loc>([^<]+\.xml\.gz)</loc>", r.text)
    target = next((l for l in locs if date_iso in l), None)
    if not target:
        log.error("backfill: no sitemap for %s in index", date_iso)
        return []
    log.info("backfill: downloading %s", target)
    r2 = plain_requests.get(target, timeout=60, headers={"Accept-Encoding": "identity"})
    r2.raise_for_status()
    body = r2.content
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    xml = body.decode("utf-8", errors="replace")
    urls = re.findall(r"<loc>(https?://www\.businesswire\.com/news/home/\d+/[^<]+)</loc>", xml)
    if cfg.english_only:
        urls = [u for u in urls if "/en/" in u]
    urls = [_clean_release_url(u) for u in urls]
    log.info("backfill: %d release URLs in %s sitemap (en filter=%s)",
             len(urls), date_iso, cfg.english_only)
    return urls


# --------------------------------------------------------------------------- #
# Sticky session health probe
# --------------------------------------------------------------------------- #

def pick_healthy_sticky_port(cfg: Config, log: logging.Logger) -> int | None:
    """
    Residential pools sometimes hand out a slow / Akamai-tarpitted IP on a
    sticky session. Different ports on Geekproxy are different sessions, so
    we walk the configured port range and return the first one whose IP
    responds to a homepage GET within the health timeout.
    """
    for port in cfg.proxy_sticky_ports:
        proxy = cfg.sticky_proxy_url(port)
        t0 = time.time()
        try:
            r = ccffi.get(
                cfg.proxy_health_url,
                impersonate="chrome131",
                proxies={"http": proxy, "https": proxy},
                timeout=cfg.proxy_health_timeout,
                headers={"Accept-Language": "en-US,en;q=0.9"},
            )
        except Exception as e:
            log.info("sticky probe port %d: %s (%.1fs)", port,
                     type(e).__name__, time.time() - t0)
            continue
        elapsed = time.time() - t0
        if r.status_code == 200 and len(r.text) > 50000:
            log.info("sticky probe port %d: HTTP 200 %d bytes (%.1fs) — picked",
                     port, len(r.text), elapsed)
            return port
        log.info("sticky probe port %d: HTTP %d, %d bytes (%.1fs) — skip",
                 port, r.status_code, len(r.text), elapsed)
    log.error("sticky probe: no healthy port in pool %s", cfg.proxy_sticky_ports)
    return None


# --------------------------------------------------------------------------- #
# Akamai cookie warmup via Patchright
# --------------------------------------------------------------------------- #

UA_CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


async def warmup_cookies(cfg: Config, sticky_port: int,
                         sample_release_url: str | None,
                         log: logging.Logger) -> list[dict]:
    """
    Patchright over sticky-US residential: open homepage, simulate motion,
    open one real release page. Returns collected cookies (Playwright dict format).
    The sticky port is chosen upstream via pick_healthy_sticky_port().
    """
    log.info("warmup: launching Patchright on sticky port %d", sticky_port)
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            channel="chromium",
            args=["--no-sandbox"],
        )
        try:
            context = await browser.new_context(
                proxy=cfg.patchright_proxy(sticky_port),
                user_agent=UA_CHROME,
                viewport={"width": 1366, "height": 900},
                locale="en-US",
                timezone_id="America/New_York",
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            page = await context.new_page()
            await page.goto(
                "https://www.businesswire.com/",
                wait_until="domcontentloaded",
                timeout=cfg.page_timeout_ms,
            )
            await page.wait_for_timeout(cfg.challenge_wait_ms)
            try:
                await page.mouse.move(120, 200)
                await page.mouse.move(400, 350, steps=12)
                await page.mouse.wheel(0, 600)
                await page.wait_for_timeout(1500)
                await page.mouse.wheel(0, -300)
                await page.wait_for_timeout(1500)
            except Exception as e:
                log.debug("warmup motion: %s", e)

            if sample_release_url:
                try:
                    await page.goto(
                        sample_release_url,
                        wait_until="domcontentloaded",
                        timeout=cfg.page_timeout_ms,
                    )
                    await page.wait_for_timeout(5000)
                except Exception as e:
                    log.warning("warmup release visit failed: %s", e)

            cookies = await context.cookies()
            akamai = [c["name"] for c in cookies if c["name"] in
                      {"_abck", "bm_sz", "ak_bmsc", "bm_sv", "bm_so", "bm_s"}]
            log.info("warmup: %d cookies (Akamai: %s)", len(cookies), akamai)
            return cookies
        finally:
            await browser.close()


# --------------------------------------------------------------------------- #
# Bulk download via curl_cffi with transferred cookies
# --------------------------------------------------------------------------- #

class DownloadError(Exception): ...


def make_session(cfg: Config, sticky_port: int,
                 cookies: list[dict]) -> ccffi.Session:
    proxy = cfg.sticky_proxy_url(sticky_port)
    s = ccffi.Session(
        impersonate="chrome131",
        timeout=30,
        proxies={"http": proxy, "https": proxy},
    )
    for c in cookies:
        if c.get("domain", "").endswith("businesswire.com"):
            s.cookies.set(c["name"], c["value"], domain=c.get("domain"))
    return s


def fetch_release(session: ccffi.Session, url: str, cfg: Config,
                  log: logging.Logger) -> str:
    """Fetch a release page. Raise DownloadError on failure or Akamai challenge."""
    headers = {
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.businesswire.com/",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-User": "?1",
        "Sec-Fetch-Dest": "document",
        "Upgrade-Insecure-Requests": "1",
    }
    last_err = None
    for attempt in range(1, cfg.max_retries + 1):
        try:
            r = session.get(url, headers=headers, allow_redirects=True)
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            log.warning("attempt %d %s: %s", attempt, url, last_err)
            time.sleep(1.5 * attempt)
            continue

        if r.status_code != 200:
            last_err = f"HTTP {r.status_code}"
            log.warning("attempt %d %s: %s", attempt, url, last_err)
            time.sleep(1.5 * attempt)
            continue

        if len(r.text) < 5000 or "sec-bc-text-container" in r.text or "Page Unavailable" in r.text:
            last_err = "Akamai challenge / page unavailable"
            log.warning("attempt %d %s: %s (size %d)", attempt, url, last_err, len(r.text))
            time.sleep(2.0 * attempt)
            continue

        return r.text

    raise DownloadError(f"{url}: {last_err}")


# --------------------------------------------------------------------------- #
# Metadata extraction
# --------------------------------------------------------------------------- #

def parse_metadata(html: str, url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    og_title = soup.find("meta", property="og:title")
    title = og_title.get("content") if og_title else None
    if not title and soup.title:
        title = soup.title.get_text(strip=True)
    desc_tag = soup.find("meta", attrs={"name": "description"})
    description = desc_tag.get("content") if desc_tag else None
    pub_tag = (soup.find("meta", attrs={"name": "DC.date.issued"})
               or soup.find("meta", property="article:published_time"))
    published = pub_tag.get("content") if pub_tag else None
    return {
        "url": url,
        "title": unescape(title) if title else None,
        "description": unescape(description) if description else None,
        "published": published,
    }


# --------------------------------------------------------------------------- #
# Pass orchestration
# --------------------------------------------------------------------------- #

def setup_logging(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("bw")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)
    return log


def article_paths(cfg: Config, release_id: str, pub_iso: str | None) -> tuple[Path, Path]:
    """Place files under articles/YYYY/MM/DD/ where date comes from published or today."""
    d = None
    if pub_iso:
        for fmt in (
            "%Y-%m-%dT%H:%M:%S%z",       # ISO with tz
            "%Y-%m-%dT%H:%M:%SZ",        # ISO UTC
            "%a, %d %b %Y %H:%M:%S UT",  # RFC822 used by MRSS
            "%a, %d %b %Y %H:%M:%S GMT", # RFC822 GMT
            "%a, %d %b %Y %H:%M:%S %Z",  # RFC822 generic
            "%a, %d %b %Y %H:%M:%S %z",  # RFC822 numeric tz
        ):
            try:
                d = datetime.strptime(pub_iso, fmt).date()
                break
            except (ValueError, TypeError):
                continue
    if d is None:
        d = datetime.utcnow().date()
    folder = cfg.articles_dir / f"{d:%Y/%m/%d}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{release_id}.html", folder / f"{release_id}.json"


def collect_new_from_mrss(cfg: Config, storage: Storage, log: logging.Logger
                          ) -> list[tuple[FeedItem, list[str]]]:
    """
    Fetch MRSS feed, filter by queries, drop releases already in DB.
    Returns list of (item, matched_queries).
    """
    items = fetch_mrss(cfg, log)
    matched: list[tuple[FeedItem, list[str]]] = []
    for it in items:
        hits = match_queries(it, cfg.queries)
        if hits:
            matched.append((it, hits))

    log.info("filter: %d items matched at least one query", len(matched))
    if not matched:
        return []

    # record hits (regardless of dedup, so we know which queries surfaced what)
    for it, hits in matched:
        for q in hits:
            storage.record_hit(q, it.release_id)

    known = storage.known_ids([it.release_id for it, _ in matched])
    new = [(it, hits) for it, hits in matched if it.release_id not in known]
    log.info("dedup: %d matched, %d already known, %d new",
             len(matched), len(matched) - len(new), len(new))
    return new


def download_pool(cfg: Config, session: ccffi.Session,
                  targets: list[tuple[str, str]], log: logging.Logger
                  ) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """
    Download given (release_id, url) pairs in parallel via threadpool.
    Returns (ok, failed) lists of (release_id, url, html_or_error).
    """
    ok: list[tuple[str, str, str]] = []
    failed: list[tuple[str, str, str]] = []
    with ThreadPoolExecutor(max_workers=cfg.article_concurrency) as ex:
        futures = {ex.submit(fetch_release, session, url, cfg, log): (rid, url)
                   for rid, url in targets}
        for fut, (rid, url) in futures.items():
            try:
                html = fut.result()
                ok.append((rid, url, html))
            except Exception as e:
                failed.append((rid, url, str(e)))
                log.warning("download failed for %s: %s", rid, e)
    return ok, failed


async def run_pass(cfg: Config, log: logging.Logger):
    storage = Storage(cfg.db_path)
    try:
        new = collect_new_from_mrss(cfg, storage, log)
        if not new:
            log.info("nothing new this pass")
            return

        items_by_rid = {it.release_id: it for it, _ in new}
        hits_by_rid = {it.release_id: hits for it, hits in new}
        targets = [(rid, it.url) for rid, it in items_by_rid.items()]

        sticky_port = pick_healthy_sticky_port(cfg, log)
        if sticky_port is None:
            log.error("no healthy sticky port — aborting pass")
            return

        cookies = await warmup_cookies(cfg, sticky_port, targets[0][1], log)
        if not any(c["name"] in {"_abck", "ak_bmsc", "bm_sv"} for c in cookies):
            log.error("warmup did not yield Akamai cookies — aborting")
            return

        session = make_session(cfg, sticky_port, cookies)
        ok, failed = download_pool(cfg, session, targets, log)

        # one re-warmup with a fresh sticky port if many failures
        if failed and len(failed) >= max(2, len(targets) // 2):
            log.warning("many failures (%d/%d) — re-probing sticky and re-warming",
                        len(failed), len(targets))
            sticky_port2 = pick_healthy_sticky_port(cfg, log)
            if sticky_port2 is not None:
                cookies = await warmup_cookies(cfg, sticky_port2, failed[0][1], log)
                session = make_session(cfg, sticky_port2, cookies)
                ok2, failed = download_pool(cfg, session, [(rid, url) for rid, url, _ in failed], log)
                ok.extend(ok2)

        # persist
        for rid, url, html in ok:
            it = items_by_rid[rid]
            meta = parse_metadata(html, url)
            html_path, json_path = article_paths(cfg, rid, meta.get("published") or it.pub_date)
            html_path.write_text(html, encoding="utf-8")
            meta_out = {
                "release_id": rid,
                "url": url,
                "title": meta.get("title") or it.title,
                "description": meta.get("description") or it.description,
                "published": meta.get("published") or it.pub_date,
                "matched_queries": hits_by_rid.get(rid, []),
                "first_seen_at": _now_iso(),
            }
            json_path.write_text(json.dumps(meta_out, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
            storage.save_article(rid, url, meta_out["title"], meta_out["published"],
                                 str(html_path.relative_to(ROOT)), len(html))
            log.info("saved %s | %s | matched=%s", rid,
                     (meta_out["title"] or "")[:70], hits_by_rid.get(rid, []))

        log.info("pass done: %d new saved, %d still failed", len(ok), len(failed))
    finally:
        storage.close()


async def run_backfill(cfg: Config, date_iso: str, log: logging.Logger):
    """Pull yesterday's (or any past) full sitemap, filter, download."""
    storage = Storage(cfg.db_path)
    try:
        urls = fetch_daily_sitemap(cfg, date_iso, log)
        if not urls:
            return

        # For sitemap items we only have a URL, so match by the slug portion of the URL.
        # /news/home/{id}/en/Some-Slug-With-Words → check each word against queries.
        def url_slug_words(u: str) -> str:
            slug = u.rsplit("/en/", 1)[-1].replace("-", " ").replace("/", " ")
            return urllib.parse.unquote(slug).lower()

        matched: list[tuple[str, str, list[str]]] = []  # (rid, url, hits)
        for u in urls:
            rid_m = RELEASE_ID_RE.search(u)
            if not rid_m:
                continue
            rid = rid_m.group(1)
            slug_text = url_slug_words(u)
            hits = [q for q in cfg.queries if q.lower() in slug_text]
            if hits:
                matched.append((rid, u, hits))

        log.info("backfill: %d sitemap URLs matched queries by slug", len(matched))
        if not matched:
            return

        for _, rid, _ in [(None, m[0], None) for m in matched]:
            pass  # placeholder, not used

        for rid, _, hits in matched:
            for q in hits:
                storage.record_hit(q, rid)

        known = storage.known_ids([rid for rid, _, _ in matched])
        new = [(rid, u, hits) for rid, u, hits in matched if rid not in known]
        log.info("backfill dedup: %d new releases", len(new))
        if not new:
            return

        sticky_port = pick_healthy_sticky_port(cfg, log)
        if sticky_port is None:
            log.error("no healthy sticky port — aborting backfill")
            return
        cookies = await warmup_cookies(cfg, sticky_port, new[0][1], log)
        if not any(c["name"] in {"_abck", "ak_bmsc", "bm_sv"} for c in cookies):
            log.error("warmup did not yield Akamai cookies — aborting backfill")
            return
        session = make_session(cfg, sticky_port, cookies)
        ok, failed = download_pool(cfg, session, [(rid, u) for rid, u, _ in new], log)

        hits_by_rid = {rid: hits for rid, _, hits in new}
        for rid, url, html in ok:
            meta = parse_metadata(html, url)
            html_path, json_path = article_paths(cfg, rid, meta.get("published"))
            html_path.write_text(html, encoding="utf-8")
            meta_out = {
                "release_id": rid,
                "url": url,
                "title": meta.get("title"),
                "description": meta.get("description"),
                "published": meta.get("published"),
                "matched_queries": hits_by_rid.get(rid, []),
                "first_seen_at": _now_iso(),
                "source": f"backfill {date_iso}",
            }
            json_path.write_text(json.dumps(meta_out, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
            storage.save_article(rid, url, meta_out["title"], meta_out["published"],
                                 str(html_path.relative_to(ROOT)), len(html))
            log.info("backfill saved %s | %s", rid, (meta_out["title"] or "")[:70])
        log.info("backfill done: %d saved, %d failed", len(ok), len(failed))
    finally:
        storage.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backfill", metavar="YYYY-MM-DD",
                        help="Backfill from S3 daily sitemap instead of the live MRSS feed.")
    args = parser.parse_args()

    cfg = Config.load(ROOT / "config.yaml")
    log = setup_logging(cfg.log_path)
    started = time.time()
    log.info("=" * 60)
    if args.backfill:
        log.info("BACKFILL pass for %s, %d queries, sticky-%s proxy",
                 args.backfill, len(cfg.queries), cfg.proxy_country or "rotating")
        try:
            asyncio.run(run_backfill(cfg, args.backfill, log))
        except Exception as e:
            log.exception("backfill crashed: %s", e)
    else:
        log.info("LIVE pass via MRSS, %d queries, sticky-%s proxy",
                 len(cfg.queries), cfg.proxy_country or "rotating")
        try:
            asyncio.run(run_pass(cfg, log))
        except Exception as e:
            log.exception("pass crashed: %s", e)
    log.info("pass elapsed %.1fs", time.time() - started)


if __name__ == "__main__":
    main()
