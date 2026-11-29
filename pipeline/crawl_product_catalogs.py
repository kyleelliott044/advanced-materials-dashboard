import argparse
import gzip
import hashlib
import json
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import psycopg
import requests
import urllib3
import yfinance as yf
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

try:
    import tldextract
except ImportError:
    tldextract = None

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

try:
    from ddgs import DDGS
except ImportError:
    try:
        from duckduckgo_search import DDGS
    except ImportError:
        DDGS = None

try:
    from ai_usage_logger import record_ai_usage
except ImportError:
    from pipeline.ai_usage_logger import record_ai_usage


HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}

SERPER_API_KEY = os.environ.get("SERPER_API_KEY", "")

# Verified entry points (used when seeded or --refresh is requested)
SEED_CATALOG_URLS: Dict[str, List[str]] = {
    "MMM": [
        "https://www.3m.com/3M/en_US/p/c/advanced-materials/",
    ],
    "LIN": [
        "https://www.linde-amt.com/en/atomization",
    ],
    "AI.PA": [
        "https://electronics.airliquide.com/alohatm",
        "https://electronics.airliquide.com/voltaixtm",
        "https://electronics.airliquide.com/offer-brands/our-brands/subleemtm",
    ],
    "GLW": [
        "https://www.corning.com/worldwide/en/products/advanced-optics/product-materials/optical-materials.html",
        "https://www.corning.com/worldwide/en/products/advanced-optics/product-materials/specialty-glass-and-glass-ceramics/resources.html",
    ],
    "MRK.DE": [
        "https://www.merckgroup.com/en/expertise/electronics.html",
        "https://www.merckgroup.com/en/expertise/semiconductors/offering/semiconductor-materials.html",
    ],
    "1303.TW": [
        "https://www.npc.com.tw/j2npc/enus/prodcate/Electronic%20Material",
    ],
}

PRODUCT_URL_INCLUDE_RE = re.compile(
    r"(^|/)(products?|prodcate|product-materials|materials?|chemicals?|polymers?|semiconductor|metals?|alloys?|ceramics?|coatings?|specialty|advanced|catalog|offer-brands|our-brands|gases|optical|optics|atomization|p/c)(/|$|-|_|\.|%20)",
    re.IGNORECASE,
)

TERMINAL_EXCLUDE_SEGMENT_RE = re.compile(
    r"^(investors?|ir|news|newsroom|press|press-releases?|media|careers?|jobs?|sustainability|esg|contact|contact-us|legal|privacy|cookie|cookies|login|cart|support|faq|events?|blog|stories|insights|whitepapers?|webinars?)$",
    re.IGNORECASE,
)

NON_EN_LOCALE_RE = re.compile(
    r"^(de|fr|ja|jp|zh|cn|es|pt|ko|kr|it|ru|ar|nl|sv|pl|tr)(?:[-_][a-z]{2,4})?$",
    re.IGNORECASE,
)
EN_LOCALE_RE = re.compile(
    r"^(en(?:[-_][a-z]{2})?|enus|worldwide|global|emea|americas|apac|au|us|uk)$",
    re.IGNORECASE,
)

_UMBRELLA_ADJ = (
    r"(?:advanced|specialty|functional|performance|electronic|engineered|"
    r"industrial|chemical|semiconductor|high[- ]purity|composite|critical|metallic)"
)
VAGUE_UMBRELLA_PRODUCT_RE = re.compile(
    rf"^\s*(?:[a-z0-9\-&/\s]{{0,30}}\s+)?{_UMBRELLA_ADJ}"
    rf"(?:\s*(?:,|and|&)\s*{_UMBRELLA_ADJ}|\s+{_UMBRELLA_ADJ})*\s+materials?\s*$",
    re.IGNORECASE,
)

ASSEMBLED_T3_HEAD_NOUN_RE = re.compile(
    r"\b(liquid\s+crystal\s+displays?|lcd\s+panels?|display\s+panels?|battery\s+packs?|battery\s+modules?|connectors?|o-rings?|machinery|equipment)\s*$",
    re.IGNORECASE,
)

BARE_T0_T1_NAMES_RE = re.compile(
    r"^\s*(silicon|metallurgical\s+silicon|polysilicon|lithium|cobalt|nickel|"
    r"graphite|copper|titanium|aluminum|quartz|silica|rare\s+earths?)\s*$",
    re.IGNORECASE,
)

PDF_LINK_RE = re.compile(r"\.pdf(?:$|\?)", re.IGNORECASE)
SDS_HINT_RE = re.compile(r"\b(sds|msds|psds|safety\s+data\s+sheet)\b", re.IGNORECASE)
TDS_HINT_RE = re.compile(
    r"\b(tds|technical\s+data\s+sheet|spec(?:ification)?\s+sheet|datasheet|product\s+data)\b",
    re.IGNORECASE,
)

MULTI_PART_PUBLIC_SUFFIXES = {
    "com.tw", "org.tw", "net.tw", "co.jp", "ne.jp", "or.jp",
    "co.uk", "org.uk", "ac.uk", "com.cn", "net.cn", "org.cn",
    "com.au", "com.br", "com.mx", "co.kr", "co.in", "com.sg",
}


# ---------------------------------------------------------------------------
# Domain, Locale, Robots & URL Utilities
# ---------------------------------------------------------------------------

def registrable_domain(host_or_url: str) -> str:
    raw = host_or_url.strip().lower()
    if "://" in raw:
        raw = urlparse(raw).netloc.lower()
    raw = raw.split(":")[0].removeprefix("www.")
    if not raw:
        return ""
    if tldextract is not None:
        ext = tldextract.extract(raw)
        if ext.domain and ext.suffix:
            return f"{ext.domain}.{ext.suffix}"
    parts = [p for p in raw.split(".") if p]
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_PART_PUBLIC_SUFFIXES:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return raw


def normalize_host(url: str) -> str:
    return urlparse(url).netloc.lower().split(":")[0].removeprefix("www.")


def is_allowed_host(url: str, allowed_reg_domains: Set[str]) -> bool:
    reg = registrable_domain(url)
    return bool(reg and reg in allowed_reg_domains)


def inspect_locale_and_canonical_path(url: str) -> Tuple[bool, str]:
    parsed = urlparse(url)
    segs = [s for s in parsed.path.split("/") if s]
    kept_segs: List[str] = []
    for idx, seg in enumerate(segs):
        decoded = unquote(seg)
        if NON_EN_LOCALE_RE.match(decoded):
            return False, url
        if idx <= 2 and EN_LOCALE_RE.match(decoded):
            continue
        kept_segs.append(seg.lower())
    canon = f"{parsed.scheme}://{normalize_host(url)}/{'/'.join(kept_segs)}".rstrip("/")
    return True, canon


def is_excluded_path(url: str) -> bool:
    segs = [unquote(s).lower() for s in urlparse(url).path.split("/") if s]
    if not segs:
        return False
    tail = segs[-2:]
    return any(TERMINAL_EXCLUDE_SEGMENT_RE.match(s) for s in tail)


class RobotsCache:
    def __init__(self):
        self._parsers: Dict[str, Optional[RobotFileParser]] = {}
        self._sitemaps: Dict[str, List[str]] = {}

    def _load(self, base_url: str) -> Tuple[Optional[RobotFileParser], List[str]]:
        parsed = urlparse(base_url)
        origin = f"{parsed.scheme}://{parsed.netloc.lower()}"
        if origin in self._parsers:
            return self._parsers[origin], self._sitemaps.get(origin, [])

        rp = RobotFileParser()
        sitemaps: List[str] = []
        robots_url = f"{origin}/robots.txt"
        try:
            resp = requests.get(robots_url, headers=HTTP_HEADERS, timeout=4)
            if resp.status_code == 200:
                lines = resp.text.splitlines()
                rp.parse(lines)
                for line in lines:
                    if line.lower().startswith("sitemap:"):
                        sm = line.split(":", 1)[1].strip()
                        if sm:
                            sitemaps.append(sm)
            else:
                rp = None
        except Exception:
            rp = None

        self._parsers[origin] = rp
        self._sitemaps[origin] = sitemaps
        return rp, sitemaps

    def can_fetch(self, url: str) -> bool:
        rp, _ = self._load(url)
        if rp is None:
            return True
        try:
            return rp.can_fetch(HTTP_HEADERS["User-Agent"], url)
        except Exception:
            return True

    def get_sitemaps(self, domain: str) -> List[str]:
        found: List[str] = []
        for origin in (f"https://www.{domain}", f"https://{domain}"):
            _, sms = self._load(origin)
            found.extend(sms)
        if not found:
            found = [f"https://www.{domain}/sitemap.xml", f"https://{domain}/sitemap.xml"]
        return list(dict.fromkeys(found))


# ---------------------------------------------------------------------------
# Database Helpers
# ---------------------------------------------------------------------------

def connect_db(database_url: str):
    return psycopg.connect(
        database_url,
        autocommit=True,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
    )


def ensure_schema(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS company_product_sources (
              ticker TEXT PRIMARY KEY,
              domain TEXT NOT NULL,
              catalog_urls JSONB NOT NULL DEFAULT '[]'::jsonb,
              allowed_domains JSONB NOT NULL DEFAULT '[]'::jsonb,
              last_crawled_at TIMESTAMPTZ,
              last_attempt_at TIMESTAMPTZ,
              last_status TEXT,
              last_error TEXT,
              next_retry_at TIMESTAMPTZ
            );
            """
        )
        cur.execute(
            """
            ALTER TABLE company_product_sources
              ADD COLUMN IF NOT EXISTS allowed_domains JSONB NOT NULL DEFAULT '[]'::jsonb,
              ADD COLUMN IF NOT EXISTS last_attempt_at TIMESTAMPTZ,
              ADD COLUMN IF NOT EXISTS last_status TEXT,
              ADD COLUMN IF NOT EXISTS last_error TEXT,
              ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ;
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS taxonomy_review_queue (
              id SERIAL PRIMARY KEY,
              proposed_name TEXT UNIQUE NOT NULL,
              material_group TEXT,
              sample_ticker TEXT,
              sample_product TEXT,
              sample_quote TEXT,
              seen_count INT NOT NULL DEFAULT 1,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS product_datasheets (
              id SERIAL PRIMARY KEY,
              ticker TEXT NOT NULL,
              product_name TEXT NOT NULL,
              doc_type TEXT NOT NULL CHECK (doc_type IN ('TDS', 'SDS', 'Brochure')),
              title TEXT NOT NULL,
              pdf_url TEXT NOT NULL,
              cas_numbers JSONB NOT NULL DEFAULT '[]'::jsonb,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              UNIQUE (ticker, product_name, pdf_url)
            );
            """
        )
        cur.execute(
            """
            ALTER TABLE company_material_links
            ADD COLUMN IF NOT EXISTS target_product TEXT;
            """
        )


def normalize_alias_key(raw: str) -> str:
    s = re.sub(r"\s*\([^)]*\)", " ", (raw or "").strip())
    s = s.replace(".", "").replace("&", " and ").replace("/", " and ")
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def load_material_registry(conn) -> Tuple[Dict[str, Tuple[int, str, str]], Dict[int, Tuple[str, str, str]]]:
    alias_map: Dict[str, Tuple[int, str, str]] = {}
    by_id: Dict[int, Tuple[str, str, str]] = {}
    with conn.cursor() as cur:
        cur.execute("SELECT id, canonical_name, tier, material_group FROM materials;")
        for mid, cname, tier, mgroup in cur.fetchall():
            by_id[mid] = (cname, tier, mgroup)
            alias_map[normalize_alias_key(cname)] = (mid, cname, tier)
        cur.execute(
            """
            SELECT a.alias_normalized, m.id, m.canonical_name, m.tier
            FROM material_aliases a
            JOIN materials m ON a.material_id = m.id;
            """
        )
        for alias_norm, mid, cname, tier in cur.fetchall():
            alias_map[alias_norm] = (mid, cname, tier)
    return alias_map, by_id


def resolve_existing_t2(
    raw_label: str,
    alias_map: Dict[str, Tuple[int, str, str]],
) -> Optional[Tuple[int, str, str]]:
    k = normalize_alias_key(raw_label)
    if not k or len(k) < 3:
        return None
    if k in alias_map:
        return alias_map[k]
    if k.endswith("s") and k[:-1] in alias_map:
        return alias_map[k[:-1]]
    return None


def make_collision_safe_slug(canonical_name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", canonical_name.lower()).strip("-")
    digest = hashlib.sha1(canonical_name.lower().encode("utf-8")).hexdigest()[:6]
    return f"t2-{base[:78]}-{digest}"


# ---------------------------------------------------------------------------
# Discovery & Scoped Crawling
# ---------------------------------------------------------------------------

def _get_company_domain(ticker: str) -> Optional[str]:
    try:
        website = (yf.Ticker(ticker).info or {}).get("website", "")
        if website:
            parsed = urlparse(website if "://" in website else f"https://{website}")
            return parsed.netloc.lower().split(":")[0].removeprefix("www.")
    except Exception:
        pass
    return None


def _brand_tokens(company_name: str, domain: str) -> Set[str]:
    tokens: Set[str] = set()
    reg = registrable_domain(domain)
    if reg:
        tokens.add(reg.split(".")[0])
    cleaned = re.sub(
        r"\b(inc|corp|corporation|plc|co|ltd|kgaa|ag|se|sa|nv|ab|group|holdings?|materials?|technologies|chemical)\b\.?",
        "",
        company_name.lower(),
    )
    for tok in re.findall(r"[a-z0-9]{4,}", cleaned):
        tokens.add(tok)
    return tokens


def _discover_from_sitemaps(domain: str, allowed_reg: Set[str], robots: RobotsCache) -> List[str]:
    queue = robots.get_sitemaps(domain)
    visited_sm: Set[str] = set()
    found: List[str] = []

    while queue and len(visited_sm) < 8 and len(found) < 40:
        sm_url = queue.pop(0)
        if sm_url in visited_sm or not robots.can_fetch(sm_url):
            continue
        visited_sm.add(sm_url)
        try:
            resp = requests.get(sm_url, headers=HTTP_HEADERS, timeout=8, stream=True)
            if resp.status_code != 200:
                continue
            raw_bytes = resp.raw.read(4 * 1024 * 1024, decode_content=True)
            if sm_url.lower().endswith(".gz") or raw_bytes[:2] == b"\x1f\x8b":
                try:
                    raw_bytes = gzip.decompress(raw_bytes)
                except Exception:
                    pass
            xml_text = raw_bytes.decode("utf-8", errors="ignore")
            if "<loc>" not in xml_text:
                continue

            locs = re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", xml_text, re.IGNORECASE)
            child_sitemaps = [u for u in locs if u.lower().endswith((".xml", ".xml.gz"))]
            child_sitemaps.sort(
                key=lambda u: 0 if re.search(r"product|catalog|material|chem|electr", u, re.I) else 1
            )
            for csm in child_sitemaps:
                if csm not in visited_sm and not re.search(r"news|press|blog|career|investor", csm, re.I):
                    queue.append(csm)

            for u in locs:
                if u in child_sitemaps:
                    continue
                is_en, _ = inspect_locale_and_canonical_path(u)
                path = urlparse(u).path
                if (
                    is_allowed_host(u, allowed_reg)
                    and is_en
                    and PRODUCT_URL_INCLUDE_RE.search(path)
                    and not is_excluded_path(u)
                    and not u.lower().endswith((".pdf", ".jpg", ".png", ".jpeg", ".svg"))
                ):
                    found.append(u.split("#")[0].rstrip("/"))
        except Exception as e:
            print(f"    [sitemap warning] {sm_url}: {e}", flush=True)
            continue

    return list(dict.fromkeys(found))


def _discover_from_homepage_and_satellites(
    domain: str,
    brand_toks: Set[str],
    robots: RobotsCache,
) -> Tuple[List[str], Set[str]]:
    allowed_reg = {registrable_domain(domain)}
    found: List[str] = []

    for base in (f"https://www.{domain}", f"https://{domain}"):
        if not robots.can_fetch(base):
            continue
        try:
            resp = requests.get(base, headers=HTTP_HEADERS, timeout=10, allow_redirects=True)
            if resp.status_code != 200:
                print(f"    [homepage {resp.status_code}] {base}", flush=True)
                continue
            final_base = resp.url
            allowed_reg.add(registrable_domain(final_base))
            soup = BeautifulSoup(resp.text, "html.parser")

            for a in soup.find_all("a", href=True):
                href = urljoin(final_base, a["href"]).split("#")[0].rstrip("/")
                parsed = urlparse(href)
                if parsed.scheme not in ("http", "https"):
                    continue
                link_reg = registrable_domain(href)
                host_clean = re.sub(r"[^a-z0-9]", "", parsed.netloc.lower())

                if link_reg not in allowed_reg:
                    if any(tok in host_clean for tok in brand_toks) and not is_excluded_path(href):
                        allowed_reg.add(link_reg)
                    else:
                        continue

                is_en, _ = inspect_locale_and_canonical_path(href)
                if not is_en or is_excluded_path(href):
                    continue
                label = a.get_text(" ", strip=True)
                if (
                    PRODUCT_URL_INCLUDE_RE.search(parsed.path)
                    or PRODUCT_URL_INCLUDE_RE.search(f"/{label}/")
                    or PRODUCT_URL_INCLUDE_RE.search(parsed.netloc)
                ):
                    found.append(href)
            if found:
                break
        except Exception as e:
            print(f"    [homepage error] {base}: {e}", flush=True)
            continue

    return list(dict.fromkeys(found)), allowed_reg


def _discover_from_search(company_name: str, domain: str, brand_toks: Set[str], allowed_reg: Set[str]) -> List[str]:
    clean_co = re.sub(
        r"\b(inc|corp|corporation|plc|co|ltd|kgaa|ag|se|sa|nv|ab)\b\.?",
        "",
        company_name,
        flags=re.IGNORECASE,
    ).strip()
    queries = [
        f'site:{domain} ("advanced materials" OR "electronic materials" OR "specialty" OR products)',
        f'"{clean_co}" ("advanced materials" OR "electronic materials" OR "specialty chemicals") products',
    ]
    urls: List[str] = []

    def _accept_url(link: str) -> bool:
        if not link or link.lower().endswith(".pdf"):
            return False
        is_en, _ = inspect_locale_and_canonical_path(link)
        if not is_en or is_excluded_path(link):
            return False
        if is_allowed_host(link, allowed_reg):
            return True
        host_clean = re.sub(r"[^a-z0-9]", "", urlparse(link).netloc.lower())
        if any(tok in host_clean for tok in brand_toks):
            allowed_reg.add(registrable_domain(link))
            return True
        return False

    if SERPER_API_KEY:
        for q in queries:
            try:
                resp = requests.post(
                    "https://google.serper.dev/search",
                    headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
                    json={"q": q, "num": 10},
                    timeout=12,
                )
                resp.raise_for_status()
                for item in resp.json().get("organic", []):
                    link = item.get("link", "").split("#")[0].rstrip("/")
                    if _accept_url(link):
                        urls.append(link)
                if len(urls) >= 4:
                    break
            except Exception as e:
                print(f"    [serper warning] {e}", flush=True)

    if len(urls) < 3 and DDGS is not None:
        for q in queries:
            try:
                with DDGS() as ddgs:
                    for res in ddgs.text(q, max_results=10):
                        link = (res.get("href") or "").split("#")[0].rstrip("/")
                        if _accept_url(link):
                            urls.append(link)
                if len(urls) >= 4:
                    break
                time.sleep(0.8)
            except Exception as e:
                print(f"    [ddgs warning] {e}", flush=True)

    return list(dict.fromkeys(urls))


def discover_product_hubs(
    conn,
    ticker: str,
    company_name: str,
    robots: RobotsCache,
    refresh: bool = False,
    dry_run: bool = False,
) -> Tuple[Optional[str], List[str], Set[str]]:
    if ticker in SEED_CATALOG_URLS:
        seeded = SEED_CATALOG_URLS[ticker]
        seed_domain = normalize_host(seeded[0])
        allowed_reg = {registrable_domain(u) for u in seeded}
        if not dry_run:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO company_product_sources (ticker, domain, catalog_urls, allowed_domains)
                    VALUES (%s, %s, %s::jsonb, %s::jsonb)
                    ON CONFLICT (ticker) DO UPDATE SET
                        domain = EXCLUDED.domain,
                        catalog_urls = EXCLUDED.catalog_urls,
                        allowed_domains = EXCLUDED.allowed_domains;
                    """,
                    (ticker, seed_domain, json.dumps(seeded), json.dumps(sorted(allowed_reg))),
                )
        return seed_domain, seeded, allowed_reg

    cached_domain: Optional[str] = None
    if not refresh:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT domain, catalog_urls, allowed_domains FROM company_product_sources WHERE ticker = %s;",
                (ticker,),
            )
            row = cur.fetchone()
            if row:
                cached_domain = row[0]
                if row[1] and len(row[1]) > 0:
                    allowed_reg = set(row[2] or []) | {registrable_domain(cached_domain)}
                    return cached_domain, list(row[1]), allowed_reg

    domain = cached_domain or _get_company_domain(ticker)
    if not domain:
        return None, [], set()

    brand_toks = _brand_tokens(company_name, domain)
    home_urls, allowed_reg = _discover_from_homepage_and_satellites(domain, brand_toks, robots)
    sitemap_urls = _discover_from_sitemaps(domain, allowed_reg, robots)
    urls = list(dict.fromkeys(home_urls + sitemap_urls))

    if len(urls) < 3:
        search_urls = _discover_from_search(company_name, domain, brand_toks, allowed_reg)
        urls = list(dict.fromkeys(urls + search_urls))

    def _hub_score(u: str) -> Tuple[int, int]:
        p = urlparse(u)
        segs = [s for s in p.path.strip("/").split("/") if s]
        has_kw = 0 if PRODUCT_URL_INCLUDE_RE.search(p.path) or PRODUCT_URL_INCLUDE_RE.search(p.netloc) else 1
        return (has_kw, abs(len(segs) - 2))

    urls.sort(key=_hub_score)
    top_hubs = urls[:5]

    if not dry_run:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO company_product_sources (ticker, domain, catalog_urls, allowed_domains)
                VALUES (%s, %s, %s::jsonb, %s::jsonb)
                ON CONFLICT (ticker) DO UPDATE SET
                    domain = EXCLUDED.domain,
                    catalog_urls = EXCLUDED.catalog_urls,
                    allowed_domains = EXCLUDED.allowed_domains;
                """,
                (ticker, domain, json.dumps(top_hubs), json.dumps(sorted(allowed_reg))),
            )
    return domain, top_hubs, allowed_reg


def _seed_scope_prefixes(seed_urls: List[str]) -> List[Tuple[str, str]]:
    scopes: List[Tuple[str, str]] = []
    for u in seed_urls:
        p = urlparse(u)
        host = normalize_host(u)
        segs = [s for s in p.path.split("/") if s]
        non_loc = [s for s in segs if not EN_LOCALE_RE.match(unquote(s))]
        prefix = "/" + "/".join(non_loc[:2]).lower() if non_loc else "/"
        scopes.append((host, prefix))
    return scopes


def _within_seed_scope(url: str, scopes: List[Tuple[str, str]]) -> bool:
    host = normalize_host(url)
    segs = [s for s in urlparse(url).path.split("/") if s]
    non_loc = [s for s in segs if not EN_LOCALE_RE.match(unquote(s))]
    norm_path = "/" + "/".join(non_loc).lower()
    for sc_host, sc_prefix in scopes:
        if host == sc_host and (sc_prefix == "/" or norm_path.startswith(sc_prefix)):
            return True
    return False


def _extract_pdf_links_from_soup(
    soup: BeautifulSoup,
    page_url: str,
    allowed_reg: Set[str],
) -> List[Dict[str, str]]:
    docs: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"]).split("#")[0]
        if not PDF_LINK_RE.search(href) or href in seen:
            continue
        if not is_allowed_host(href, allowed_reg):
            continue
        seen.add(href)
        anchor = re.sub(r"\s+", " ", a.get_text(" ", strip=True)) or href.rsplit("/", 1)[-1]
        combined = f"{anchor} {unquote(href)}"
        if SDS_HINT_RE.search(combined):
            doc_type = "SDS"
        elif TDS_HINT_RE.search(combined):
            doc_type = "TDS"
        else:
            doc_type = "Brochure"
        docs.append({"doc_type": doc_type, "title": anchor[:180], "pdf_url": href})
    return docs


def _extract_page_content(
    html: str,
    page_url: str,
    allowed_reg: Set[str],
    scopes: List[Tuple[str, str]],
) -> Tuple[str, List[str], List[Dict[str, str]], int]:
    soup = BeautifulSoup(html, "html.parser")
    pdf_docs = _extract_pdf_links_from_soup(soup, page_url, allowed_reg)
    child_links: List[str] = []

    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"]).split("#")[0].rstrip("/")
        if urlparse(href).scheme not in ("http", "https"):
            continue
        is_en, _ = inspect_locale_and_canonical_path(href)
        if (
            is_allowed_host(href, allowed_reg)
            and is_en
            and not is_excluded_path(href)
            and not PDF_LINK_RE.search(href)
            and not href.lower().endswith((".jpg", ".png", ".zip"))
            and _within_seed_scope(href, scopes)
        ):
            child_links.append(href)

    nav_labels: List[str] = []
    for nav_el in soup.find_all(["nav", "aside"]):
        for a in nav_el.find_all("a"):
            lbl = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if 3 <= len(lbl) <= 90 and not re.search(
                r"^(home|about|contact|careers|news|investors|login|search)$", lbl, re.I
            ):
                nav_labels.append(lbl)

    for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside", "svg"]):
        tag.decompose()

    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    blocks: List[str] = []
    for el in soup.find_all(["h1", "h2", "h3", "h4", "li", "p", "td", "span", "div"]):
        if el.name in ("div", "span") and el.find(["p", "li", "h1", "h2", "h3", "h4", "table"]):
            continue
        txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
        if 4 <= len(txt) <= 360:
            if el.name in ("h1", "h2", "h3", "h4"):
                blocks.append(f"## {txt}")
            else:
                blocks.append(txt)

    deduped_body = list(dict.fromkeys(blocks))
    body_text = "\n".join(deduped_body)
    nav_block = ""
    if nav_labels:
        nav_block = "\n[NAVIGATION / FACET CATEGORIES]: " + " | ".join(list(dict.fromkeys(nav_labels))[:40])

    full_text = f"URL: {page_url}\nTITLE: {title}{nav_block}\n{body_text}"
    return full_text[:9000], list(dict.fromkeys(child_links)), pdf_docs, len(body_text)


def _render_page_playwright(browser, url: str) -> Tuple[Optional[str], str, str]:
    """Bounded headless Chromium fallback (12s max per page, domcontentloaded)."""
    if browser is None:
        return None, url, "playwright_unavailable"
    context = None
    try:
        context = browser.new_context(
            user_agent=HTTP_HEADERS["User-Agent"],
            viewport={"width": 1366, "height": 900},
            locale="en-US",
            ignore_https_errors=True,
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        page = context.new_page()
        page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("image", "media", "font")
            else route.continue_(),
        )
        resp = page.goto(url, wait_until="domcontentloaded", timeout=12000)
        status = resp.status if resp else 0
        if status >= 400:
            return None, page.url, f"pw_http_{status}"
        page.wait_for_timeout(1500)
        return page.content(), page.url, f"pw_ok_{status}"
    except Exception as e:
        return None, url, f"pw_err:{type(e).__name__}"
    finally:
        if context:
            try:
                context.close()
            except Exception:
                pass


def _fetch_via_reader_fallback(url: str) -> Tuple[str, str]:
    """Retrieve clean page markdown via r.jina.ai when edge WAFs block direct datacenter IPs."""
    try:
        reader_url = f"https://r.jina.ai/{url}"
        resp = requests.get(
            reader_url,
            headers={
                "Accept": "text/plain",
                "User-Agent": HTTP_HEADERS["User-Agent"],
                "X-Retain-Images": "none",
            },
            timeout=(8, 15),
        )
        if (
            resp.status_code == 200
            and len(resp.text) > 350
            and "Target URL returned error 403" not in resp.text
        ):
            cleaned = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", resp.text)
            cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
            cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()[:9000]
            return f"URL: {url}\n{cleaned}", "jina_200"
    except Exception:
        pass
    return "", "jina_fail"


def _fetch_via_search_snippets(url: str) -> Tuple[str, str]:
    """
    Final fallback when both direct requests and r.jina.ai hit a 403:
    pulls indexed titles + snippets for the target path from Serper or DuckDuckGo.
    """
    parsed = urlparse(url)
    host = normalize_host(url)
    path_tokens = " ".join([unquote(s) for s in parsed.path.split("/") if s and len(s) > 2][-3:])
    query = f"site:{host} {path_tokens}".strip()
    lines: List[str] = []

    if SERPER_API_KEY:
        try:
            resp = requests.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
                json={"q": query, "num": 10},
                timeout=12,
            )
            if resp.status_code == 200:
                for item in resp.json().get("organic", []):
                    t = item.get("title", "")
                    s = item.get("snippet", "")
                    if t or s:
                        lines.append(f"## {t}\n{s}")
        except Exception:
            pass

    if len(lines) < 3 and DDGS is not None:
        try:
            with DDGS() as ddgs:
                for res in ddgs.text(query, max_results=10):
                    t = res.get("title", "")
                    s = res.get("body", "")
                    if t or s:
                        lines.append(f"## {t}\n{s}")
        except Exception:
            pass

    if lines:
        body = "\n".join(dict.fromkeys(lines))[:7000]
        return f"URL: {url}\n[SEARCH INDEX SNIPPETS]\n{body}", "search_200"
    return "", "search_fail"


def crawl_company_catalog(
    seed_urls: List[str],
    allowed_reg: Set[str],
    robots: RobotsCache,
    max_pages: int = 10,
) -> Tuple[str, Set[str], List[Dict[str, str]]]:
    scopes = _seed_scope_prefixes(seed_urls)
    visited: Set[str] = set()
    seen_canon: Set[str] = set()
    queue: List[str] = list(seed_urls)
    page_texts: List[str] = []
    all_pdfs: List[Dict[str, str]] = []

    pw_ctx = None
    browser = None
    pw_renders_used = 0
    started_at = time.monotonic()

    try:
        while queue and len(visited) < max_pages:
            if time.monotonic() - started_at > 60:
                print("    [time cap 60s reached — moving to extraction]", flush=True)
                break

            url = queue.pop(0)
            is_en, canon = inspect_locale_and_canonical_path(url)
            if not is_en or url in visited or canon in seen_canon:
                continue
            if not is_allowed_host(url, allowed_reg) or not robots.can_fetch(url):
                print(f"    [skip disallowed/robots] {url}", flush=True)
                continue

            visited.add(url)
            seen_canon.add(canon)

            html: Optional[str] = None
            final_url = url
            fetch_reason = "init"

            try:
                resp = requests.get(url, headers=HTTP_HEADERS, timeout=8, allow_redirects=True)
                final_url = resp.url
                if not is_allowed_host(final_url, allowed_reg):
                    print(f"    [redirect off-domain] {url} -> {final_url}", flush=True)
                    continue
                if resp.status_code == 200 and "text/html" in resp.headers.get("Content-Type", ""):
                    html = resp.text
                    fetch_reason = "http_200"
                else:
                    fetch_reason = f"http_{resp.status_code}"
            except requests.exceptions.SSLError:
                try:
                    resp = requests.get(
                        url, headers=HTTP_HEADERS, timeout=8, allow_redirects=True, verify=False
                    )
                    final_url = resp.url
                    if resp.status_code == 200 and "text/html" in resp.headers.get("Content-Type", ""):
                        html = resp.text
                        fetch_reason = "http_200_noverify"
                    else:
                        fetch_reason = f"http_{resp.status_code}_noverify"
                except Exception as e2:
                    fetch_reason = f"http_ssl_err:{type(e2).__name__}"
            except Exception as e:
                fetch_reason = f"http_err:{type(e).__name__}"

            cleaned = ""
            children: List[str] = []
            page_pdfs: List[Dict[str, str]] = []
            body_len = 0
            if html:
                cleaned, children, page_pdfs, body_len = _extract_page_content(
                    html, final_url, allowed_reg, scopes
                )

            if body_len < 350 and sync_playwright is not None and pw_renders_used < 3:
                if browser is None:
                    pw_ctx = sync_playwright().start()
                    browser = pw_ctx.chromium.launch(
                        headless=True,
                        args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
                    )
                pw_renders_used += 1
                pw_html, pw_final, pw_note = _render_page_playwright(browser, url)
                if pw_html and is_allowed_host(pw_final, allowed_reg):
                    final_url = pw_final
                    cleaned, children, page_pdfs, body_len = _extract_page_content(
                        pw_html, final_url, allowed_reg, scopes
                    )
                    fetch_reason = f"{fetch_reason}->{pw_note}"
                else:
                    fetch_reason = f"{fetch_reason}->{pw_note}"

            if body_len < 900:
                reader_text, reader_note = _fetch_via_reader_fallback(url)
                if len(reader_text) > 900:
                    cleaned = reader_text
                    body_len = len(reader_text)
                    fetch_reason = f"{fetch_reason}->{reader_note}"
                else:
                    snip_text, snip_note = _fetch_via_search_snippets(url)
                    if len(snip_text) > 250:
                        cleaned = snip_text
                        body_len = len(snip_text)
                        fetch_reason = f"{fetch_reason}->{reader_note}->{snip_note}"
                    else:
                        fetch_reason = f"{fetch_reason}->{reader_note}->{snip_note}"

            visited.add(final_url)
            print(f"    [{fetch_reason}] body={body_len}c | pdfs={len(page_pdfs)} | {final_url}", flush=True)

            if body_len >= 120:
                page_texts.append(cleaned)
                all_pdfs.extend(page_pdfs)
                for child in children:
                    c_en, c_canon = inspect_locale_and_canonical_path(child)
                    if c_en and child not in visited and c_canon not in seen_canon and child not in queue:
                        queue.append(child)

            time.sleep(0.2)
    finally:
        if browser:
            try:
                browser.close()
            except Exception:
                pass
        if pw_ctx:
            try:
                pw_ctx.stop()
            except Exception:
                pass

    deduped_pdfs = list({d["pdf_url"]: d for d in all_pdfs}.values())
    return "\n\n====================\n\n".join(page_texts)[:42000], visited, deduped_pdfs


# ---------------------------------------------------------------------------
# Stage 3: Two-Stage AI Pipeline (1. Extract SKUs -> 2. Classify T2)
# ---------------------------------------------------------------------------

class ExtractedCatalogItem(BaseModel):
    raw_product_name: str = Field(description="Exact product, grade, or brand line name on the webpage.")
    performance_spec: Optional[str] = Field(default=None, description="Technical specs/grades on page, or null.")
    end_demand: Optional[str] = Field(default=None, description="Downstream applications mentioned, or null.")
    source_url: str = Field(description="Exact URL header of the crawled page containing this product.")
    source_quote: str = Field(description="Verbatim 8-30 word snippet copied directly from that crawled page.")


class RawExtractionBatch(BaseModel):
    items: List[ExtractedCatalogItem] = Field(default_factory=list)


class ClassifiedCatalogItem(BaseModel):
    raw_product_name: str
    is_advanced_material: bool = Field(
        description="True ONLY for Tier-2 (T2) customer-process-qualified engineered materials (semiconductor wafers, photoresists, CMP slurries, ALD/CVD precursors & UHP gases, electronic glass fabrics, copper clad laminates, specialty silicones, fluoropolymers, structural composites/prepregs, thermal ceramics, atomized AM metal powders, thermal spray coatings, optical glass/fibers, battery cathode/anode materials, NdFeB magnets, superalloys). False for assembled T3 displays/batteries/connectors, commodity construction/packaging resins, T0/T1 raw feedstocks, or generic segment umbrellas."
    )
    canonical_material: str = Field(
        description="Exact canonical T2 name from the taxonomy list if chemically accurate, OR a specific Title Case material class name if novel (never a vague umbrella like 'Metallic Materials' or 'Advanced Materials')."
    )
    material_group: str = Field(description="Material family/group name.")
    exclusion_reason: Optional[str] = Field(default=None, description="Reason if is_advanced_material is False.")


class ClassifiedBatch(BaseModel):
    classified: List[ClassifiedCatalogItem] = Field(default_factory=list)

@dataclass
class AIRouter:
    database_url: str
    gemini_api_key: str
    groq_api_key: str
    gemini_models: List[str] = field(default_factory=list)
    groq_models: List[str] = field(
        default_factory=lambda: ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    )
    exhausted_gemini: Set[str] = field(default_factory=set)
    exhausted_groq: Set[str] = field(default_factory=set)
    gemini_calls: int = 0
    groq_calls: int = 0

    def __post_init__(self):
        self.gemini_client = None
        if not self.gemini_api_key:
            return
        self.gemini_client = genai.Client(
            api_key=self.gemini_api_key,
            http_options=types.HttpOptions(api_version="v1beta", timeout=30000),
        )
        if not self.gemini_models:
            self.gemini_models = self._discover_gemini_models()

    def _discover_gemini_models(self) -> List[str]:
        preferred_order = [
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-2.5-flash",
            "gemini-2.5-flash-lite",
        ]
        try:
            available: List[str] = []
            for m in self.gemini_client.models.list():
                name = (getattr(m, "name", "") or "").removeprefix("models/")
                methods = getattr(m, "supported_generation_methods", None) or getattr(m, "supported_actions", None) or []
                if methods and "generateContent" not in methods:
                    continue
                if any(bad in name.lower() for bad in ("tts", "live", "image", "embedding", "transcribe", "aqa")):
                    continue
                if "gemini" in name.lower():
                    available.append(name)

            ranked = [p for p in preferred_order if p in available]
            for a in available:
                if a not in ranked and ("flash" in a or "hydrogen" in a or "argon" in a):
                    ranked.append(a)
            if ranked:
                print(f"    [AI] Discovered live Gemini models: {ranked[:4]}", flush=True)
                return ranked[:4]
        except Exception as e:
            print(f"    [AI] Could not list Gemini models ({e}); using defaults.", flush=True)
        return ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]

    @staticmethod
    def _extract_json_object(raw_text: str) -> str:
        text = raw_text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            return text[start : end + 1]
        return text

    def call_structured(self, prompt: str, schema_cls):
        if self.gemini_client:
            for g_model in self.gemini_models:
                if g_model in self.exhausted_gemini:
                    continue
                print(f"    [AI] Calling Gemini ({g_model})...", flush=True)
                try:
                    self.gemini_calls += 1
                    resp = self.gemini_client.models.generate_content(
                        model=g_model,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=schema_cls,
                            temperature=0.1,
                        ),
                    )
                    tok = getattr(getattr(resp, "usage_metadata", None), "total_token_count", 0) or 0
                    record_ai_usage(self.database_url, g_model, "Google Gemini", calls_delta=1, tokens_delta=tok)
                    validated = schema_cls.model_validate_json(self._extract_json_object(resp.text))
                    return validated, g_model
                except Exception as e:
                    err = str(e)
                    print(f"    [AI warning {g_model}] {err[:180]}", flush=True)
                    if "429" in err or "RESOURCE_EXHAUSTED" in err or "404" in err or "NOT_FOUND" in err:
                        self.exhausted_gemini.add(g_model)
                    continue

        if not self.groq_api_key:
            return None, None

        schema_json = json.dumps(schema_cls.model_json_schema())
        for model_id in self.groq_models:
            if model_id in self.exhausted_groq:
                continue
            print(f"    [AI] Calling Groq ({model_id})...", flush=True)
            try:
                resp = requests.post(
                    "[https://api.groq.com/openai/v1/chat/completions](https://api.groq.com/openai/v1/chat/completions)",
                    headers={"Authorization": f"Bearer {self.groq_api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model_id,
                        "temperature": 0.1,
                        "messages": [
                            {
                                "role": "system",
                                "content": (
                                    "Output ONLY a single valid JSON object matching this JSON Schema. "
                                    "Do not include markdown fences or commentary:\n"
                                    f"{schema_json}"
                                ),
                            },
                            {"role": "user", "content": prompt[:18000]},
                        ],
                    },
                    timeout=(10, 35),
                )
                if resp.status_code in (429, 404):
                    print(f"    [groq {resp.status_code} {model_id}] {resp.text[:140]}", flush=True)
                    self.exhausted_groq.add(model_id)
                    continue
                resp.raise_for_status()
                data = resp.json()
                self.groq_calls += 1
                tok = data.get("usage", {}).get("total_tokens", 0) or 0
                record_ai_usage(self.database_url, model_id, "Groq", calls_delta=1, tokens_delta=tok)
                raw_content = data["choices"][0]["message"]["content"]
                validated = schema_cls.model_validate_json(self._extract_json_object(raw_content))
                return validated, model_id
            except Exception as e:
                print(f"    [groq warning {model_id}] {str(e)[:180]}", flush=True)
                continue
        return None, None


def _norm_quote(s: str) -> str:
    return re.sub(r"\W+", " ", (s or "").lower()).strip()


def _record_attempt(
    conn,
    ticker: str,
    status: str,
    error_msg: Optional[str] = None,
    retry_hours: int = 72,
    mark_crawled: bool = False,
):
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE company_product_sources
            SET last_attempt_at = NOW(),
                last_status = %s,
                last_error = %s,
                last_crawled_at = CASE WHEN %s THEN NOW() ELSE last_crawled_at END,
                next_retry_at = CASE WHEN %s THEN NULL ELSE NOW() + (%s || ' hours')::interval END
            WHERE ticker = %s;
            """,
            (status, error_msg, mark_crawled, mark_crawled, str(retry_hours), ticker),
        )


def run_catalog_pipeline(
    conn,
    router: AIRouter,
    force_tickers: Optional[List[str]] = None,
    dry_run: bool = False,
    refresh: bool = False,
    batch_limit: int = 10,
    max_pages: int = 10,
):
    if not dry_run:
        ensure_schema(conn)

    alias_map, by_id = load_material_registry(conn)
    t2_vocab = ", ".join(sorted([cname for cname, tier, _ in by_id.values() if tier == "T2"]))
    robots = RobotsCache()

    with conn.cursor() as cur:
        if force_tickers:
            cur.execute(
                """
                SELECT ticker, company_name, sub_sector
                FROM equities_universe
                WHERE ticker = ANY(%s)
                ORDER BY ticker ASC;
                """,
                (force_tickers,),
            )
        elif dry_run:
            cur.execute(
                """
                SELECT e.ticker, e.company_name, e.sub_sector
                FROM equities_universe e
                LEFT JOIN company_product_sources s ON s.ticker = e.ticker
                WHERE s.last_crawled_at IS NULL
                ORDER BY e.market_cap_usd DESC NULLS LAST, e.ticker ASC
                LIMIT %s;
                """,
                (batch_limit,),
            )
        else:
            cur.execute(
                """
                SELECT e.ticker, e.company_name, e.sub_sector
                FROM equities_universe e
                LEFT JOIN company_product_sources s ON s.ticker = e.ticker
                WHERE s.last_crawled_at IS NULL
                  AND (s.next_retry_at IS NULL OR s.next_retry_at <= NOW())
                ORDER BY s.last_attempt_at ASC NULLS FIRST, e.market_cap_usd DESC NULLS LAST, e.ticker ASC
                LIMIT %s;
                """,
                (batch_limit,),
            )
        targets = cur.fetchall()

    print(f"Crawling official product catalogs for {len(targets)} companies (dry_run={dry_run})...", flush=True)
    stats = Counter()

    for idx, (ticker, company_name, sub_sector) in enumerate(targets, start=1):
        print(f"\n[{idx}/{len(targets)}] {ticker} ({company_name})", flush=True)
        try:
            domain, hubs, allowed_reg = discover_product_hubs(
                conn, ticker, company_name, robots, refresh=refresh, dry_run=dry_run
            )
            if not domain or not hubs:
                print(f"  No product catalog URLs discovered (domain={domain}).", flush=True)
                stats["no_catalog"] += 1
                if not dry_run and domain:
                    _record_attempt(conn, ticker, "no_catalog", "No product URLs found", retry_hours=168)
                continue

            print(f"  Domain: {domain} | Allowed: {sorted(allowed_reg)} | Seeds: {hubs}", flush=True)
            crawled_corpus, visited_urls, pdf_docs = crawl_company_catalog(
                hubs, allowed_reg, robots, max_pages=max_pages
            )
            if len(crawled_corpus) < 250:
                print("  Crawled pages yielded insufficient product text.", flush=True)
                stats["empty_crawl"] += 1
                if not dry_run:
                    _record_attempt(conn, ticker, "empty_crawl", "Body text < 250 chars", retry_hours=72)
                continue

            # ---------------------------------------------------------------
            # STEP 1: Exhaustive SKU/Product Extraction (No Classification Yet)
            # ---------------------------------------------------------------
            extract_prompt = f"""
            Extract EVERY commercial product, chemical, gas, glass, polymer, alloy, ceramic, wafer, or composite line listed on the crawled web pages for {company_name} ({ticker}).
            - Do NOT merge distinct product lines or grades together.
            - Copy `source_url` from the exact `URL:` header above the product, and copy `source_quote` VERBATIM from the page text.

            CRAWLED PAGES:
            {crawled_corpus}
            """
            extracted_batch, ext_model = router.call_structured(extract_prompt, RawExtractionBatch)
            if not extracted_batch:
                print("  AI providers exhausted during extraction — stopping.", flush=True)
                break

            raw_items = extracted_batch.items
            print(
                f"  Step 1 extracted {len(raw_items)} raw items, {len(pdf_docs)} PDFs (model={ext_model}).",
                flush=True,
            )
            if not raw_items:
                stats["empty_extraction"] += 1
                if not dry_run:
                    _record_attempt(conn, ticker, "empty_extraction", "0 items extracted", retry_hours=72)
                continue

            # ---------------------------------------------------------------
            # STEP 2: Strict T2 Classification & Canonical Taxonomy Mapping
            # ---------------------------------------------------------------
            items_payload = json.dumps(
                [
                    {
                        "raw_product_name": it.raw_product_name,
                        "performance_spec": it.performance_spec,
                        "end_demand": it.end_demand,
                    }
                    for it in raw_items
                ],
                indent=2,
            )
            classify_prompt = f"""
            Classify each extracted product from {company_name} ({ticker}) | Sub-sector: {sub_sector}.

            DECISION RUBRIC FOR `is_advanced_material`:
            - TRUE (Tier-2 Engineered Materials): Customer-process-qualified, high-purity, or specialty performance materials:
              * Semiconductor wafers, photoresists, CMP slurries, ALD/CVD precursors & UHP electronic gases, electronic glass fabrics (PCB fiberglass cloth), copper clad laminates.
              * Specialty silicones, fluoropolymers, structural composites/prepregs, ablatives, ceramic/aerogel thermal insulation, atomized AM metal powders, thermal spray coatings, optical glass/fibers, battery cathode/anode active materials, NdFeB magnets, titanium/nickel superalloys.
            - FALSE (Exclude):
              * Assembled T3 devices/hardware: Liquid Crystal Display (LCD) panels, battery cells/packs, connectors, gaskets, O-rings, machinery.
              * Commodity construction/packaging resins (standard PVC pipe resin, POVAL/polyvinyl alcohol, cement, bulk polyethylene).
              * Unrefined T0/T1 raw feedstocks (raw silicon metal, copper ore, bulk methanol).
              * Generic segment umbrellas (`"Advanced Materials"`, `"Metallic Materials"`, `"Electronic Specialty and Advanced Materials"`).

            CANONICAL TAXONOMY MATCHING:
            - Match `canonical_material` to an EXACT entry in this T2 vocabulary ONLY when chemically accurate:
              [{t2_vocab}]
            - NEVER force an inaccurate match (e.g. Electronic Glass Fabrics != Optical Fiber; Atomized Metal Powders != Metal Matrix Composites; Coating Slurries != Structural Adhesives). If no exact match exists, provide a specific Title Case material class name.

            EXTRACTED ITEMS:
            {items_payload}
            """
            classified_batch, cls_model = router.call_structured(classify_prompt, ClassifiedBatch)
            if not classified_batch:
                print("  AI providers exhausted during classification — stopping.", flush=True)
                break

            cls_by_name = {c.raw_product_name.strip().lower(): c for c in classified_batch.classified}
            norm_corpus = _norm_quote(crawled_corpus)

            link_rows = []
            review_candidates = []

            for raw_it in raw_items:
                cls_it = cls_by_name.get(raw_it.raw_product_name.strip().lower())
                if not cls_it:
                    continue

                raw_name = raw_it.raw_product_name.strip()
                canon_label = cls_it.canonical_material.strip()

                if (
                    not cls_it.is_advanced_material
                    or not canon_label
                    or VAGUE_UMBRELLA_PRODUCT_RE.match(canon_label)
                    or VAGUE_UMBRELLA_PRODUCT_RE.match(raw_name)
                    or ASSEMBLED_T3_HEAD_NOUN_RE.search(raw_name)
                    or ASSEMBLED_T3_HEAD_NOUN_RE.search(canon_label)
                    or BARE_T0_T1_NAMES_RE.match(canon_label)
                ):
                    stats["filtered_out"] += 1
                    print(
                        f"    [FILTERED OUT] {raw_name} -> {cls_it.exclusion_reason or 'Non-T2 / Umbrella'}",
                        flush=True,
                    )
                    continue

                quote_ok = bool(raw_it.source_quote and _norm_quote(raw_it.source_quote) in norm_corpus)
                url_ok = raw_it.source_url.rstrip("/") in {u.rstrip("/") for u in visited_urls}
                if not quote_ok:
                    stats["dropped_unverified_quote"] += 1
                    print(f"    [DROPPED UNVERIFIED QUOTE] {raw_name}", flush=True)
                    continue
                confidence = "high" if (quote_ok and url_ok) else "low"

                resolved = resolve_existing_t2(canon_label, alias_map)
                if not resolved:
                    stats["queued_for_taxonomy_review"] += 1
                    print(
                        f"    [REVIEW QUEUE] {raw_name} (proposed novel T2: {canon_label} | conf={confidence})",
                        flush=True,
                    )
                    review_candidates.append((
                        canon_label,
                        cls_it.material_group or "Engineered Materials",
                        ticker,
                        raw_name[:160],
                        raw_it.source_quote[:400],
                    ))
                    continue

                mid, cname, db_tier = resolved
                if db_tier != "T2" or VAGUE_UMBRELLA_PRODUCT_RE.match(cname):
                    stats["filtered_out"] += 1
                    print(f"    [FILTERED POST-RESOLVE] {raw_name} (resolved={cname}, tier={db_tier})", flush=True)
                    continue

                clean_prod = raw_name if not VAGUE_UMBRELLA_PRODUCT_RE.match(raw_name) else cname
                source_url_clean = raw_it.source_url if url_ok else hubs[0]
                print(
                    f"    [KEPT T2] {clean_prod} -> {cname} (conf={confidence}, model={cls_model})",
                    flush=True,
                )
                link_rows.append((
                    ticker,
                    mid,
                    "sells",
                    clean_prod[:160],
                    sub_sector or "Advanced Materials",
                    raw_it.performance_spec,
                    raw_it.end_demand,
                    f"Product Catalog ({source_url_clean[:170]})",
                    raw_it.source_quote[:400],
                    confidence,
                ))

            deduped_links = list(
                {(r[0], r[1], r[2], r[3]): r for r in link_rows}.values()
            )

            if dry_run:
                stats["dry_run_kept"] += len(deduped_links)
                continue

            with conn.transaction():
                with conn.cursor() as cur:
                    if deduped_links:
                        cur.execute(
                            """
                            DELETE FROM company_material_links
                            WHERE ticker = %s
                              AND role = 'sells'
                              AND source_section LIKE 'Product Catalog%%';
                            """,
                            (ticker,),
                        )
                        cur.executemany(
                            """
                            INSERT INTO company_material_links (
                                ticker, material_id, role, product_name, business_unit,
                                performance_spec, end_demand, source_section, source_quote, confidence
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (ticker, material_id, role, COALESCE(product_name, '')) DO UPDATE SET
                                business_unit = EXCLUDED.business_unit,
                                performance_spec = COALESCE(EXCLUDED.performance_spec, company_material_links.performance_spec),
                                end_demand = COALESCE(EXCLUDED.end_demand, company_material_links.end_demand),
                                source_section = EXCLUDED.source_section,
                                source_quote = EXCLUDED.source_quote,
                                confidence = EXCLUDED.confidence,
                                updated_at = NOW();
                            """,
                            deduped_links,
                        )

                    if pdf_docs:
                        primary_prod = deduped_links[0][3] if deduped_links else (company_name[:120] + " Catalog")
                        for doc in pdf_docs[:25]:
                            cur.execute(
                                """
                                INSERT INTO product_datasheets (ticker, product_name, doc_type, title, pdf_url)
                                VALUES (%s, %s, %s, %s, %s)
                                ON CONFLICT (ticker, product_name, pdf_url) DO NOTHING;
                                """,
                                (ticker, primary_prod, doc["doc_type"], doc["title"], doc["pdf_url"]),
                            )

                    for prop_name, mgroup, tk, s_prod, s_quote in review_candidates:
                        cur.execute(
                            """
                            INSERT INTO taxonomy_review_queue (
                                proposed_name, material_group, sample_ticker, sample_product, sample_quote
                            ) VALUES (%s, %s, %s, %s, %s)
                            ON CONFLICT (proposed_name) DO UPDATE SET
                                seen_count = taxonomy_review_queue.seen_count + 1,
                                sample_ticker = EXCLUDED.sample_ticker,
                                sample_product = EXCLUDED.sample_product,
                                sample_quote = EXCLUDED.sample_quote,
                                updated_at = NOW();
                            """,
                            (prop_name, mgroup, tk, s_prod, s_quote),
                        )

                    _record_attempt(conn, ticker, "ok", None, retry_hours=720, mark_crawled=True)

            stats["saved_t2"] += len(deduped_links)
            stats["saved_pdfs"] += len(pdf_docs)

        except Exception as exc:
            stats["company_errors"] += 1
            print(f"  [COMPANY ERROR] {ticker}: {exc}", flush=True)
            if not dry_run:
                try:
                    _record_attempt(conn, ticker, "error", str(exc)[:300], retry_hours=24, mark_crawled=False)
                except Exception:
                    pass

    print(
        f"\nCatalog crawl complete (Gemini calls={router.gemini_calls}, Groq calls={router.groq_calls}). "
        f"Stats: {dict(stats)}",
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Discover and crawl official advanced materials product pages.")
    parser.add_argument("--tickers", type=str, default="", help="Comma-separated tickers (e.g. MMM,LIN,AI.PA,GLW,1303.TW).")
    parser.add_argument("--dry-run", action="store_true", help="Read-only run: logs results without writing to DB.")
    parser.add_argument("--refresh", action="store_true", help="Ignore cached hubs and re-discover URLs.")
    args = parser.parse_args()

    db_url = os.environ["DATABASE_URL"]
    router = AIRouter(
        database_url=db_url,
        gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
        groq_api_key=os.environ.get("GROQ_API_KEY", ""),
    )
    batch_limit = int(os.environ.get("CATALOG_BATCH_LIMIT", "10"))
    max_pages = int(os.environ.get("MAX_PAGES_PER_COMPANY", "10"))

    conn = connect_db(db_url)
    try:
        forced = [t.strip().upper() for t in args.tickers.split(",") if t.strip()] or None
        run_catalog_pipeline(
            conn,
            router,
            force_tickers=forced,
            dry_run=args.dry_run,
            refresh=args.refresh,
            batch_limit=batch_limit,
            max_pages=max_pages,
        )
    finally:
        if conn and not conn.closed:
            conn.close()
