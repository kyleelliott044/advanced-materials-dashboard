import argparse
import json
import os
import re
import time
from collections import Counter
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse

import psycopg
import requests
import yfinance as yf
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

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

DATABASE_URL = os.environ["DATABASE_URL"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
SERPER_API_KEY = os.environ.get("SERPER_API_KEY", "")
BATCH_LIMIT = int(os.environ.get("CATALOG_BATCH_LIMIT", "15"))
MAX_PAGES_PER_COMPANY = int(os.environ.get("MAX_PAGES_PER_COMPANY", "14"))

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
}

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
        "https://www.corning.com/au/en/products/advanced-optics/resources/product-information.html",
        "https://www.corning.com/emea/en/products/advanced-optics/product-materials/specialty-glass-and-glass-ceramics/resources.html",
    ],
    "1303.TW": [
        "https://www.npc.com.tw/j2npc/enus/prodcate/Electronic%20Material",
    ],
}

PRODUCT_URL_INCLUDE_RE = re.compile(
    r"(^|/)(products?|prodcate|product-materials|materials?|solutions?|chemicals?|polymers?|semiconductor|electronics?|metals?|alloys?|ceramics?|coatings?|specialty|advanced|portfolio|catalog|offerings?|offer-brands|our-brands|business|gases|optical|optics|glass|display|atomization|p/c|expertise)(/|$|-|_|\.|\?|%20)",
    re.IGNORECASE,
)

PRODUCT_URL_EXCLUDE_RE = re.compile(
    r"/(investor|ir|news|press|media|career|jobs?|about|sustainability|esg|contact|legal|privacy|cookie|login|cart|support|faq|events?|blog|stories|insights|whitepaper|webinar)(/|$|-|_)",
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

# Reject assembled T3 devices/panels/modules that slip through product pages
ASSEMBLED_T3_RE = re.compile(
    r"\b(liquid\s+crystal\s+display|lcd\s+panel|display\s+panel|battery\s+pack|battery\s+module|connector|sensor|transceiver|gasket|o-ring|seal|machinery|equipment)\b",
    re.IGNORECASE,
)

BARE_T0_T1_NAMES_RE = re.compile(
    r"^\s*(silicon|metallurgical\s+silicon|polysilicon|lithium|cobalt|nickel|"
    r"graphite|copper|titanium|aluminum|quartz|silica|rare\s+earths?)\s*$",
    re.IGNORECASE,
)

GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
GROQ_MODELS = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
exhausted_gemini_models: Set[str] = set()
exhausted_groq_models: Set[str] = set()
gemini_calls_used = 0
groq_calls_used = 0

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


# ---------------------------------------------------------------------------
# Database Helpers
# ---------------------------------------------------------------------------

def connect_db():
    return psycopg.connect(
        DATABASE_URL,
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
              last_crawled_at TIMESTAMPTZ
            );
            """
        )
        cur.execute(
            """
            ALTER TABLE company_material_links
            ADD COLUMN IF NOT EXISTS target_product TEXT;
            """
        )
    conn.commit()
    return conn


def normalize_alias_key(raw: str) -> str:
    s = re.sub(r"\s*\([^)]*\)?", " ", (raw or "").strip())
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


def mint_or_get_t2_material(
    conn,
    alias_map: Dict[str, Tuple[int, str, str]],
    by_id: Dict[int, Tuple[str, str, str]],
    canonical_name: str,
    material_group: str,
) -> Optional[Tuple[int, str, str]]:
    k = normalize_alias_key(canonical_name)
    if not k or len(k) < 3:
        return None
    if k in alias_map:
        return alias_map[k]
    if k.endswith("s") and k[:-1] in alias_map:
        return alias_map[k[:-1]]

    clean_name = re.sub(r"\s+", " ", canonical_name.strip())
    slug = f"t2-{re.sub(r'[^a-z0-9]+', '-', clean_name.lower()).strip('-')}"[:90]
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO materials (slug, canonical_name, tier, material_group)
            VALUES (%s, %s, 'T2', %s)
            ON CONFLICT (canonical_name) DO UPDATE SET
                canonical_name = EXCLUDED.canonical_name
            RETURNING id, canonical_name, tier;
            """,
            (slug, clean_name, material_group or "Engineered Materials"),
        )
        row = cur.fetchone()
        if not row:
            return None
        mid, cname, tier = row
        cur.execute(
            """
            INSERT INTO material_aliases (alias_normalized, material_id)
            VALUES (%s, %s)
            ON CONFLICT (alias_normalized) DO NOTHING;
            """,
            (k, mid),
        )
    conn.commit()
    alias_map[k] = (mid, cname, tier)
    by_id[mid] = (cname, tier, material_group or "Engineered Materials")
    return (mid, cname, tier)


# ---------------------------------------------------------------------------
# Stage 1 & 2: Product Hub Discovery + Requests & Playwright Fallback Scraper
# ---------------------------------------------------------------------------

def _get_company_domain(ticker: str) -> Optional[str]:
    try:
        website = (yf.Ticker(ticker).info or {}).get("website", "")
        if website:
            parsed = urlparse(website if "://" in website else f"https://{website}")
            host = parsed.netloc.lower()
            return host[4:] if host.startswith("www.") else host
    except Exception:
        pass
    return None


def _allowed_domains(primary_domain: str, seed_urls: Optional[List[str]] = None) -> Set[str]:
    domains = {primary_domain.lower().lstrip("www.")}
    for u in seed_urls or []:
        host = urlparse(u).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if host:
            domains.add(host)
            parts = host.split(".")
            if len(parts) > 2:
                domains.add(".".join(parts[-2:]))
    return domains


def _matches_allowed_domain(url: str, allowed_domains: Set[str]) -> bool:
    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return any(host == d or host.endswith(f".{d}") for d in allowed_domains)


def _is_english_or_neutral_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    non_en = re.search(r"/(de|fr|ja|jp|zh|cn|es|pt|ko|kr|it|ru|ar|nl|sv|pl|tr)(-[a-z]{2})?(/|$)", path)
    return non_en is None


def _discover_from_robots_and_sitemaps(domain: str) -> List[str]:
    allowed = _allowed_domains(domain)
    sitemap_urls: List[str] = []
    for base in (f"https://www.{domain}", f"https://{domain}"):
        try:
            r = requests.get(f"{base}/robots.txt", headers=HTTP_HEADERS, timeout=10)
            if r.status_code == 200 and "sitemap:" in r.text.lower():
                for line in r.text.splitlines():
                    if line.lower().startswith("sitemap:"):
                        sm = line.split(":", 1)[1].strip()
                        if sm:
                            sitemap_urls.append(sm)
                if sitemap_urls:
                    break
        except Exception:
            continue

    if not sitemap_urls:
        sitemap_urls = [f"https://www.{domain}/sitemap.xml", f"https://{domain}/sitemap.xml"]

    found: List[str] = []
    visited_sm: Set[str] = set()
    queue = list(dict.fromkeys(sitemap_urls))

    while queue and len(visited_sm) < 8 and len(found) < 40:
        sm_url = queue.pop(0)
        if sm_url in visited_sm:
            continue
        visited_sm.add(sm_url)
        try:
            resp = requests.get(sm_url, headers=HTTP_HEADERS, timeout=12)
            if resp.status_code != 200 or "<loc>" not in resp.text:
                continue
            locs = re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", resp.text, re.IGNORECASE)
            for u in locs:
                low = u.lower()
                if low.endswith(".xml") or "sitemap" in low:
                    if any(k in low for k in ("product", "en", "us", "page", "index", "sitemap")) and u not in visited_sm:
                        queue.append(u)
                    continue
                path = urlparse(u).path
                if (
                    _matches_allowed_domain(u, allowed)
                    and _is_english_or_neutral_url(u)
                    and PRODUCT_URL_INCLUDE_RE.search(path)
                    and not PRODUCT_URL_EXCLUDE_RE.search(path)
                    and not low.endswith((".pdf", ".jpg", ".png", ".jpeg", ".svg"))
                ):
                    found.append(u.split("#")[0].rstrip("/"))
        except Exception:
            continue

    return list(dict.fromkeys(found))


def _discover_from_homepage(domain: str) -> List[str]:
    allowed = _allowed_domains(domain)
    found: List[str] = []
    for base in (f"https://www.{domain}", f"https://{domain}"):
        try:
            resp = requests.get(base, headers=HTTP_HEADERS, timeout=15, allow_redirects=True)
            if resp.status_code != 200:
                continue
            final_base = resp.url
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = urljoin(final_base, a["href"]).split("#")[0].rstrip("/")
                parsed = urlparse(href)
                path = parsed.path
                sub_host = parsed.netloc.lower()
                label = a.get_text(" ", strip=True)
                if (
                    _matches_allowed_domain(href, allowed)
                    and _is_english_or_neutral_url(href)
                    and not PRODUCT_URL_EXCLUDE_RE.search(path)
                    and (
                        PRODUCT_URL_INCLUDE_RE.search(path)
                        or PRODUCT_URL_INCLUDE_RE.search(f"/{label}/")
                        or PRODUCT_URL_INCLUDE_RE.search(sub_host)
                    )
                ):
                    found.append(href)
            if found:
                break
        except Exception:
            continue
    return list(dict.fromkeys(found))


def _discover_from_search(company_name: str, domain: str) -> List[str]:
    allowed = _allowed_domains(domain)
    clean_co = re.sub(
        r"\b(inc|corp|corporation|plc|co|ltd|kgaa|ag|se|sa|nv|ab)\b\.?",
        "",
        company_name,
        flags=re.IGNORECASE,
    ).strip()
    brand_token = re.sub(r"[^a-z0-9]", "", clean_co.split()[0].lower()) if clean_co else ""

    queries = [
        f'site:{domain} ("advanced materials" OR "electronic materials" OR "specialty" OR products)',
        f'"{clean_co}" ("advanced materials" OR "electronic materials" OR "specialty chemicals") products',
    ]
    urls: List[str] = []

    def _accept_search_url(link: str) -> bool:
        if not link or link.lower().endswith(".pdf"):
            return False
        parsed = urlparse(link)
        if PRODUCT_URL_EXCLUDE_RE.search(parsed.path) or not _is_english_or_neutral_url(link):
            return False
        if _matches_allowed_domain(link, allowed):
            return True
        host_clean = re.sub(r"[^a-z0-9]", "", parsed.netloc.lower())
        return bool(brand_token and len(brand_token) >= 4 and brand_token in host_clean)

    if SERPER_API_KEY:
        for q in queries:
            try:
                resp = requests.post(
                    "https://google.serper.dev/search",
                    headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
                    json={"q": q, "num": 10},
                    timeout=15,
                )
                resp.raise_for_status()
                for item in resp.json().get("organic", []):
                    link = item.get("link", "").split("#")[0].rstrip("/")
                    if _accept_search_url(link):
                        urls.append(link)
                if len(urls) >= 4:
                    break
            except Exception:
                continue

    if len(urls) < 3 and DDGS is not None:
        for q in queries:
            try:
                with DDGS() as ddgs:
                    for res in ddgs.text(q, max_results=10):
                        link = (res.get("href") or "").split("#")[0].rstrip("/")
                        if _accept_search_url(link):
                            urls.append(link)
                if len(urls) >= 4:
                    break
                time.sleep(1.0)
            except Exception:
                continue

    return list(dict.fromkeys(urls))


def discover_product_hubs(conn, ticker: str, company_name: str) -> Tuple[Optional[str], List[str]]:
    if ticker in SEED_CATALOG_URLS:
        seeded = SEED_CATALOG_URLS[ticker]
        seed_domain = urlparse(seeded[0]).netloc.lower().lstrip("www.")
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO company_product_sources (ticker, domain, catalog_urls, last_crawled_at)
                VALUES (%s, %s, %s::jsonb, NULL)
                ON CONFLICT (ticker) DO UPDATE SET
                    domain = EXCLUDED.domain,
                    catalog_urls = EXCLUDED.catalog_urls;
                """,
                (ticker, seed_domain, json.dumps(seeded)),
            )
        conn.commit()
        return seed_domain, seeded

    with conn.cursor() as cur:
        cur.execute(
            "SELECT domain, catalog_urls FROM company_product_sources WHERE ticker = %s;",
            (ticker,),
        )
        row = cur.fetchone()
        if row and row[1] and len(row[1]) > 0:
            return row[0], list(row[1])

    domain = (row[0] if row and row[0] else None) or _get_company_domain(ticker)
    if not domain:
        return None, []

    urls = _discover_from_robots_and_sitemaps(domain)
    if len(urls) < 3:
        urls = list(dict.fromkeys(urls + _discover_from_homepage(domain)))
    if len(urls) < 3:
        urls = list(dict.fromkeys(urls + _discover_from_search(company_name, domain)))

    def _hub_score(u: str) -> Tuple[int, int]:
        p = urlparse(u)
        segs = [s for s in p.path.strip("/").split("/") if s]
        has_kw = 0 if PRODUCT_URL_INCLUDE_RE.search(p.path) or PRODUCT_URL_INCLUDE_RE.search(p.netloc) else 1
        depth_penalty = abs(len(segs) - 2)
        return (has_kw, depth_penalty)

    urls.sort(key=_hub_score)
    top_hubs = urls[:20]

    if top_hubs:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO company_product_sources (ticker, domain, catalog_urls, last_crawled_at)
                VALUES (%s, %s, %s::jsonb, NULL)
                ON CONFLICT (ticker) DO UPDATE SET
                    domain = EXCLUDED.domain,
                    catalog_urls = EXCLUDED.catalog_urls;
                """,
                (ticker, domain, json.dumps(top_hubs)),
            )
        conn.commit()
    return domain, top_hubs


def _clean_product_html(html: str, page_url: str, allowed_domains: Set[str]) -> Tuple[str, List[str]]:
    soup = BeautifulSoup(html, "html.parser")
    child_links: List[str] = []

    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"]).split("#")[0].rstrip("/")
        path = urlparse(href).path
        if (
            _matches_allowed_domain(href, allowed_domains)
            and _is_english_or_neutral_url(href)
            and PRODUCT_URL_INCLUDE_RE.search(path)
            and not PRODUCT_URL_EXCLUDE_RE.search(path)
            and not href.lower().endswith((".pdf", ".jpg", ".png", ".zip"))
        ):
            child_links.append(href)

    for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside", "svg"]):
        tag.decompose()

    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    blocks: List[str] = []
    for el in soup.find_all(["h1", "h2", "h3", "h4", "li", "p", "td", "span", "div"]):
        # Avoid dumping huge container divs; target leaf-level text blocks
        if el.name in ("div", "span") and el.find(["p", "li", "h1", "h2", "h3", "h4", "table"]):
            continue
        txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
        if 4 <= len(txt) <= 320:
            if el.name in ("h1", "h2", "h3", "h4"):
                blocks.append(f"## {txt}")
            else:
                blocks.append(txt)

    deduped = list(dict.fromkeys(blocks))
    clean_text = f"URL: {page_url}\nTITLE: {title}\n" + "\n".join(deduped)
    return clean_text[:5000], list(dict.fromkeys(child_links))


def _fetch_with_playwright(urls: List[str], allowed_domains: Set[str]) -> str:
    """Headless Chromium fallback for Akamai/Cloudflare-protected or JS-rendered product catalogs."""
    if sync_playwright is None:
        return ""
    page_texts: List[str] = []
    visited: Set[str] = set()
    queue = list(urls)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=HTTP_HEADERS["User-Agent"],
                viewport={"width": 1366, "height": 900},
                locale="en-US",
            )
            page = context.new_page()
            while queue and len(visited) < min(MAX_PAGES_PER_COMPANY, 8):
                url = queue.pop(0)
                if url in visited:
                    continue
                visited.add(url)
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(2500)
                    html = page.content()
                    cleaned, children = _clean_product_html(html, page.url, allowed_domains)
                    if len(cleaned) > 220:
                        page_texts.append(cleaned)
                    for child in children[:6]:
                        if child not in visited and child not in queue:
                            queue.append(child)
                except Exception:
                    continue
            browser.close()
    except Exception as e:
        print(f"  Playwright fallback warning: {e}", flush=True)

    return "\n\n====================\n\n".join(page_texts)[:26000]


def crawl_company_catalog(domain: str, seed_urls: List[str]) -> str:
    allowed = _allowed_domains(domain, seed_urls)
    visited: Set[str] = set()
    queue: List[str] = list(seed_urls)
    page_texts: List[str] = []

    while queue and len(visited) < MAX_PAGES_PER_COMPANY:
        url = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        try:
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=14, allow_redirects=True)
            if resp.status_code != 200 or "text/html" not in resp.headers.get("Content-Type", ""):
                continue
            cleaned, children = _clean_product_html(resp.text, resp.url, allowed)
            if len(cleaned) > 220:
                page_texts.append(cleaned)
            for child in children:
                if child not in visited and child not in queue:
                    queue.append(child)
            time.sleep(0.35)
        except Exception:
            continue

    corpus = "\n\n====================\n\n".join(page_texts)[:26000]
    if len(corpus) < 350:
        print("  Static HTTP blocked or JS-rendered — trying headless Chromium fallback...", flush=True)
        corpus = _fetch_with_playwright(seed_urls, allowed)
    return corpus


# ---------------------------------------------------------------------------
# Stage 3: Pydantic Schemas & Two-Step Extraction + Filtering
# ---------------------------------------------------------------------------

class DiscoveredCatalogProduct(BaseModel):
    raw_product_name: str = Field(
        description="Commercial product name, chemical/material grade, or brand line listed on the webpage."
    )
    canonical_material: str = Field(
        description="Matched canonical T2 material name from the provided taxonomy list, or a specific Title Case material chemistry/alloy/polymer class if novel (e.g. 'Additive Manufacturing Metal Powders', 'Thermal Spray and Protective Coatings', 'Electronic Glass Fabrics', 'ALD and CVD Precursor Gases'). Never force an unrelated canonical name."
    )
    material_group: str = Field(
        description="Material family/group (e.g. 'Wafers and substrates', 'Semiconductor chemicals', 'Fluoropolymers', 'Battery', 'Specialty alloys', 'Technical ceramics', 'Aerospace and industrial')."
    )
    is_advanced_material: bool = Field(
        description="True ONLY if this is an engineered, high-purity, or customer-process-qualified advanced material (T2): semiconductor wafers, photoresists, CMP slurries, ALD/CVD precursors & electronic gases, electronic glass fabrics, copper clad laminates, specialty silicones, fluoropolymers, structural composites/prepregs, thermal/ablative ceramics, atomized metal powders, thermal spray coatings, optical glass/fibers, battery active materials, NdFeB magnets, or superalloys. False for assembled LCD display panels, battery cells/packs, mechanical hardware, raw ores (T0), commodity construction resins, or generic umbrellas."
    )
    exclusion_reason: Optional[str] = Field(
        default=None,
        description="If is_advanced_material is False, briefly state why (e.g., 'Assembled T3 display panel', 'Commodity construction resin', 'Generic segment umbrella').",
    )
    performance_spec: Optional[str] = Field(
        default=None,
        description="Key technical spec or grade property from the product page (e.g., '99.9999% purity', 'Low Dk/Df dielectric', '300mm epitaxial'), or null.",
    )
    end_demand: Optional[str] = Field(
        default=None,
        description="Target downstream applications mentioned on the page (e.g., 'Semiconductors, AI Servers', 'EV Batteries, Aerospace').",
    )
    source_url: str = Field(description="Exact URL from the crawled pages where this product was found.")
    source_quote: str = Field(description="Verbatim snippet from the crawled product page naming this product.")


class CatalogAuditBatch(BaseModel):
    all_products_found: List[DiscoveredCatalogProduct] = Field(default_factory=list)


def _call_ai(prompt: str, schema) -> Optional[dict]:
    global gemini_calls_used, groq_calls_used

    if gemini_client:
        for g_model in GEMINI_MODELS:
            if g_model in exhausted_gemini_models:
                continue
            try:
                gemini_calls_used += 1
                resp = gemini_client.models.generate_content(
                    model=g_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.1,
                    ),
                )
                tok = getattr(getattr(resp, "usage_metadata", None), "total_token_count", 0) or 0
                record_ai_usage(DATABASE_URL, g_model, "Google Gemini", calls_delta=1, tokens_delta=tok)
                return json.loads(resp.text)
            except Exception as e:
                err = str(e)
                if "429" in err or "RESOURCE_EXHAUSTED" in err or "404" in err:
                    exhausted_gemini_models.add(g_model)
                    continue
                exhausted_gemini_models.add(g_model)

    if not GROQ_API_KEY:
        return None

    schema_json = json.dumps(schema.model_json_schema())
    for model_id in GROQ_MODELS:
        if model_id in exhausted_groq_models:
            continue
        try:
            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                json={
                    "model": model_id,
                    "response_format": {"type": "json_object"},
                    "temperature": 0.1,
                    "messages": [
                        {
                            "role": "system",
                            "content": f"Return ONLY valid JSON matching this schema:\n{schema_json}",
                        },
                        {"role": "user", "content": prompt[:18000]},
                    ],
                },
                timeout=50,
            )
            if resp.status_code in (429, 404):
                exhausted_groq_models.add(model_id)
                continue
            resp.raise_for_status()
            data = resp.json()
            groq_calls_used += 1
            tok = data.get("usage", {}).get("total_tokens", 0) or 0
            record_ai_usage(DATABASE_URL, model_id, "Groq", calls_delta=1, tokens_delta=tok)
            time.sleep(2)
            return json.loads(data["choices"][0]["message"]["content"])
        except Exception:
            continue
    return None


def run_catalog_pipeline(conn, force_tickers: Optional[List[str]] = None, dry_run: bool = False):
    conn = ensure_schema(conn)
    alias_map, by_id = load_material_registry(conn)
    t2_vocab = ", ".join(sorted([cname for cname, tier, _ in by_id.values() if tier == "T2"]))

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
        else:
            cur.execute(
                """
                SELECT e.ticker, e.company_name, e.sub_sector
                FROM equities_universe e
                LEFT JOIN company_product_sources s ON s.ticker = e.ticker
                WHERE s.last_crawled_at IS NULL
                ORDER BY e.market_cap_usd DESC NULLS LAST, e.ticker ASC
                LIMIT %s;
                """,
                (BATCH_LIMIT,),
            )
        targets = cur.fetchall()

    print(f"Crawling official product catalogs for {len(targets)} companies...", flush=True)
    stats = Counter()

    for idx, (ticker, company_name, sub_sector) in enumerate(targets, start=1):
        print(f"\n[{idx}/{len(targets)}] {ticker} ({company_name})", flush=True)
        domain, hubs = discover_product_hubs(conn, ticker, company_name)
        if not domain or not hubs:
            print(f"  No product catalog URLs discovered (domain={domain}).", flush=True)
            stats["no_catalog"] += 1
            continue

        print(f"  Domain: {domain} | Seed hubs: {len(hubs)} (top: {hubs[0]})", flush=True)
        crawled_corpus = crawl_company_catalog(domain, hubs)
        if len(crawled_corpus) < 250:
            print("  Crawled pages yielded insufficient product text.", flush=True)
            stats["empty_crawl"] += 1
            continue

        prompt = f"""
        You are an institutional advanced materials analyst auditing the official product catalog pages of {company_name} ({ticker}) | Sub-sector: {sub_sector}.

        TASK — TWO-STEP CATALOG AUDIT:
        1. Scan ALL crawled pages below and list EVERY commercial product, chemical, gas, glass, polymer, alloy, ceramic, wafer, or composite line that {company_name} sells (`all_products_found`).
        2. For each product, strictly evaluate `is_advanced_material`:
           - Set `is_advanced_material = true` ONLY if it is a **Tier-2 (T2) engineered advanced material**—customer-process-qualified, high-purity, or specialty performance material:
             * Semiconductor wafers, photoresists, CMP slurries, ALD/CVD precursors & ultra-high-purity electronic gases (NF3, SiH4, WF6, HBr, noble gases), specialty silicones, fluoropolymers.
             * Structural composites, prepregs, ablatives, high-temperature ceramic/aerogel thermal insulation, additive manufacturing metal powders, thermal spray coatings, lightning-strike metallic mesh.
             * Electronic glass fabrics (woven fiberglass cloth for PCBs), specialty optical glass/fibers, cathode/anode battery materials, NdFeB magnets, titanium/nickel superalloys, copper clad laminates.
           - Set `is_advanced_material = false` for:
             * Assembled downstream devices/components (T3): Liquid Crystal Display (LCD) panels, battery cells/packs, connectors, sensors, gaskets, O-rings, seals, machinery.
             * Commodity construction, infrastructure, or bulk packaging materials (standard PVC pipe resin, POVAL/polyvinyl alcohol, cement, commodity polyethylene) unless explicitly high-purity electronic/battery grade.
             * Raw ores/metals or unrefined feedstocks (T0/T1 like raw silicon metal, copper ore, bulk methanol).
             * Generic category headers (`"Advanced Materials"`, `"Electronic Specialty and Advanced Materials"`).
        3. Match `canonical_material` to an EXACT name from this T2 taxonomy list ONLY when chemically accurate:
           [{t2_vocab}]
           CRITICAL: NEVER force an inaccurate match (e.g., do NOT map Electronic Glass Fabrics to Optical Fiber, do NOT map Metal Powders to Metal Matrix Composites, do NOT map Coating Slurries to Structural Adhesives). When no exact match exists in the list, mint a clean, accurate Title Case canonical class name (e.g., `"Electronic Glass Fabrics"`, `"Additive Manufacturing Metal Powders"`, `"Thermal Spray and Protective Coatings"`).
        4. Emit ONE entry per canonical material class (combine multiple grades or end-markets into `end_demand` and `performance_spec`).

        CRAWLED PRODUCT CATALOG PAGES:
        {crawled_corpus}
        """

        parsed = _call_ai(prompt, CatalogAuditBatch)
        if not parsed:
            print("  AI providers exhausted — stopping.", flush=True)
            break

        all_items = parsed.get("all_products_found", [])
        kept_by_mid: Dict[int, dict] = {}

        print(f"  Total catalog items scanned: {len(all_items)}", flush=True)
        for item in all_items:
            raw_name = (item.get("raw_product_name") or "").strip()
            canon_label = (item.get("canonical_material") or "").strip()
            is_adv = bool(item.get("is_advanced_material"))

            if (
                not is_adv
                or not canon_label
                or VAGUE_UMBRELLA_PRODUCT_RE.match(canon_label)
                or VAGUE_UMBRELLA_PRODUCT_RE.match(raw_name)
                or ASSEMBLED_T3_RE.search(raw_name)
                or ASSEMBLED_T3_RE.search(canon_label)
                or BARE_T0_T1_NAMES_RE.match(canon_label)
            ):
                stats["filtered_out"] += 1
                print(
                    f"    [FILTERED OUT] {raw_name or canon_label} -> {item.get('exclusion_reason') or 'Non-T2 / T3 Assembly / Umbrella'}",
                    flush=True,
                )
                continue

            resolved = mint_or_get_t2_material(
                conn,
                alias_map,
                by_id,
                canon_label,
                item.get("material_group") or "Engineered Materials",
            )
            if not resolved:
                continue

            mid, cname, db_tier = resolved
            if db_tier != "T2":
                stats["filtered_out"] += 1
                continue

            clean_prod = raw_name if raw_name and not VAGUE_UMBRELLA_PRODUCT_RE.match(raw_name) else cname
            print(f"    [KEPT T2] {clean_prod} (canonical: {cname})", flush=True)

            if mid not in kept_by_mid:
                kept_by_mid[mid] = {
                    "canonical_name": cname,
                    "product_name": clean_prod[:160],
                    "performance_spec": item.get("performance_spec"),
                    "end_demand": item.get("end_demand"),
                    "source_url": (item.get("source_url") or hubs[0])[:200],
                    "source_quote": (item.get("source_quote") or clean_prod)[:400],
                }
            else:
                existing_ed = kept_by_mid[mid].get("end_demand") or ""
                new_ed = item.get("end_demand") or ""
                if new_ed and new_ed.lower() not in existing_ed.lower():
                    kept_by_mid[mid]["end_demand"] = f"{existing_ed}, {new_ed}".strip(", ")[:240]

        if dry_run:
            stats["dry_run_kept"] += len(kept_by_mid)
            continue

        link_rows = [
            (
                ticker,
                mid,
                "sells",
                meta["product_name"],
                sub_sector or "Advanced Materials",
                meta["performance_spec"],
                meta["end_demand"],
                f"Product Catalog ({meta['source_url']})",
                meta["source_quote"],
                "high",
            )
            for mid, meta in kept_by_mid.items()
        ]

        with conn.cursor() as cur:
            if link_rows:
                cur.execute("DELETE FROM company_material_links WHERE ticker = %s AND role = 'sells';", (ticker,))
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
                        confidence = 'high',
                        updated_at = NOW();
                    """,
                    link_rows,
                )
            cur.execute(
                "UPDATE company_product_sources SET last_crawled_at = NOW() WHERE ticker = %s;",
                (ticker,),
            )
        conn.commit()
        stats["saved_t2"] += len(link_rows)

    print(
        f"\nCatalog crawl complete (Gemini calls={gemini_calls_used}, Groq calls={groq_calls_used}). "
        f"Stats: {dict(stats)}",
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Discover and crawl official advanced materials product pages.")
    parser.add_argument("--tickers", type=str, default="", help="Comma-separated tickers (e.g., MMM,LIN,AI.PA,GLW,1303.TW).")
    parser.add_argument("--dry-run", action="store_true", help="Print discovered & filtered products without writing to DB.")
    args = parser.parse_args()

    conn = connect_db()
    try:
        forced = [t.strip().upper() for t in args.tickers.split(",") if t.strip()] or None
        run_catalog_pipeline(conn, force_tickers=forced, dry_run=args.dry_run)
    finally:
        if conn and not conn.closed:
            conn.close()
