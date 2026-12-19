import os
import re
import sys
import json
import time
import traceback
from datetime import date
from typing import List, Optional
from urllib.parse import urlparse

import psycopg
import requests
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DATABASE_URL = os.environ["DATABASE_URL"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "")
BRAVE_API_KEY = os.environ.get("BRAVE_API_KEY", "")
# KEENABLE_API_KEY is read by the keenable SDK itself; it works keyless without it.

BATCH_LIMIT = int(os.environ.get("BATCH_LIMIT", "15"))
RETRY_DAYS = int(os.environ.get("RETRY_DAYS", "30"))
TARGET_TICKER = (os.environ.get("TARGET_TICKER") or "").strip().upper()

SEARCH_TIMEOUT = 20
SNIPPET_CHARS = 800            # per-result snippet cap
TASK_SNIPPET_BUDGET = int(os.environ.get("TASK_SNIPPET_BUDGET", "6000"))  # per product/input
MAX_PRODUCTS_PER_TICKER = int(os.environ.get("MAX_PRODUCTS_PER_TICKER", "9"))
MAX_INPUTS_PER_TICKER = int(os.environ.get("MAX_INPUTS_PER_TICKER", "3"))
MAX_COUNTERPARTIES_PER_TASK = int(os.environ.get("MAX_COUNTERPARTIES_PER_TASK", "8"))
LLM_CALL_DELAY = float(os.environ.get("LLM_CALL_DELAY", "3.0"))  # seconds between LLM calls

# Sites that publish templated, modeled or unverified supplier/customer maps.
# A judgement call: override with BLOCKED_DOMAINS="a.com,b.com" (empty string = block nothing).
BLOCKED_DOMAINS = [
    d.strip().lower()
    for d in os.environ.get(
        "BLOCKED_DOMAINS",
        "makesureiknowit.com,titanstockanalysis.com,wafergraph.com,aimap.space",
    ).split(",")
    if d.strip()
]


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name, "")
    items = [x.strip() for x in raw.split(",") if x.strip()]
    return items or default


# Model IDs are unverified defaults. Override via env without a code change,
# and confirm them against each provider's /models endpoint.
GROQ_MODELS = _env_list(
    "GROQ_MODELS",
    ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"],
)
GEMINI_MODELS = _env_list(
    "GEMINI_MODELS",
    ["gemini-3.5-flash-lite", "gemini-3.8-flash"],
)

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
class Counterparty(BaseModel):
    """What the LLM returns for one product line / input."""
    counterparty_name: str = Field(
        description="Company name as written in the snippets."
    )
    evidence_summary: str = Field(
        description="One factual sentence from the snippets showing why this company qualifies."
    )
    source_url: Optional[str] = Field(
        default=None,
        description="Supporting URL copied verbatim from a URL line in the SEARCH SNIPPETS, or null.",
    )
    is_primary: bool = Field(
        default=False,
        description="True only if the snippets call it a leading, top or primary player for this item.",
    )


class CounterpartyResult(BaseModel):
    counterparties: List[Counterparty] = Field(default_factory=list)


class DiscoveredLink(BaseModel):
    """Internal record after sanitizing; direction and material come from OUR data, not the LLM."""
    counterparty_name: str
    direction: str
    material_or_product: str
    evidence_summary: str = ""
    source_url: Optional[str] = None
    is_primary: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _norm_name(name: str) -> str:
    cleaned = re.sub(
        r"\b(ag|se|sa|nv|inc|corp|corporation|co|ltd|limited|plc|gmbh|kgaa|holdings?|group|industries)\b",
        "",
        (name or "").lower(),
    )
    return re.sub(r"[^a-z0-9]", "", cleaned)


_SUFFIX_RE = re.compile(
    r"[\s,]+(?:co\.?,?\s*ltd\.?|ltd\.?|inc\.?|corp\.?|corporation|co\.?|company|"
    r"limited|plc|ag|se|sa|nv|gmbh|kgaa|llc)\s*$",
    re.IGNORECASE,
)


def _display_name(name: str) -> str:
    """Strip trailing legal suffixes so 'Sumitomo Bakelite Co., Ltd.' and 'Sumitomo Bakelite' agree."""
    out = (name or "").strip()
    for _ in range(2):
        stripped = _SUFFIX_RE.sub("", out).strip(" ,.")
        if len(stripped) < 2:
            break
        out = stripped
    return out[:140]


def _is_blocked(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in BLOCKED_DOMAINS)


def _described_as_affiliate(name: str, context_lower: str) -> bool:
    """True if the snippets call this company a subsidiary / affiliate / wholly-owned unit."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    key = next((w for w in words if len(w) >= 4), "")
    if not key:
        return False
    kw = r"(?:subsidiar\w*|wholly[- ]owned|100%[- ]owned|affiliate\w*)"
    k = re.escape(key)
    pat = rf"{k}[^.\n]{{0,80}}{kw}|{kw}[^.\n]{{0,80}}{k}"
    return re.search(pat, context_lower) is not None


def connect_db():
    return psycopg.connect(
        DATABASE_URL,
        autocommit=True,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
    )


# ---------------------------------------------------------------------------
# Schema management
# ---------------------------------------------------------------------------
def ensure_columns(conn):
    with conn.cursor() as cur:
        cur.execute("""
            ALTER TABLE equity_supply_chain
              ADD COLUMN IF NOT EXISTS source_tier TEXT DEFAULT 'sec_filing',
              ADD COLUMN IF NOT EXISTS source_url TEXT,
              ADD COLUMN IF NOT EXISTS matched_ticker TEXT,
              ADD COLUMN IF NOT EXISTS is_primary BOOLEAN DEFAULT FALSE;
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS web_discovery_attempts (
                ticker TEXT PRIMARY KEY,
                last_attempt_at TIMESTAMPTZ NOT NULL,
                links_found INT NOT NULL
            );
        """)

        # The upsert's ON CONFLICT needs a unique index on exactly these columns.
        cur.execute("""
            SELECT 1
            FROM pg_index i
            WHERE i.indrelid = 'equity_supply_chain'::regclass
              AND i.indisunique
              AND i.indpred IS NULL
              AND (
                SELECT array_agg(a.attname::text ORDER BY a.attname::text)
                FROM pg_attribute a
                WHERE a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
              ) = ARRAY['counterparty_name','direction','material_or_product','ticker'];
        """)
        if cur.fetchone() is None:
            try:
                cur.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_equity_supply_chain_link
                    ON equity_supply_chain (ticker, direction, counterparty_name, material_or_product);
                """)
                print("Created unique index uq_equity_supply_chain_link.", flush=True)
            except Exception as e:
                print(
                    "WARNING: no unique index on (ticker, direction, counterparty_name, "
                    f"material_or_product) and creating one failed (duplicates?): {e}\n"
                    "Upserts will fail until this is resolved.",
                    flush=True,
                )


def load_universe_lookup(conn) -> dict[str, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT ticker, company_name FROM equities_universe;")
        lookup = {}
        for ticker, cname in cur.fetchall():
            nk = _norm_name(cname)
            if nk:
                lookup[nk] = ticker
        return lookup


def fetch_targets(conn) -> list[tuple[str, str, str]]:
    with conn.cursor() as cur:
        if TARGET_TICKER:
            cur.execute(
                """
                SELECT ticker, company_name, COALESCE(sub_sector, 'Advanced Materials')
                FROM equities_universe
                WHERE UPPER(ticker) = %s;
                """,
                (TARGET_TICKER,),
            )
            return cur.fetchall()

        # "Done" means a web-grounded SUPPLIER row exists. Competitor-only tickers
        # stay eligible, throttled by web_discovery_attempts (RETRY_DAYS).
        cur.execute(
            """
            SELECT e.ticker, e.company_name, COALESCE(e.sub_sector, 'Advanced Materials')
            FROM equities_universe e
            WHERE NOT EXISTS (
                SELECT 1
                FROM equity_supply_chain sc
                WHERE sc.ticker = e.ticker
                  AND sc.source_tier = 'web_grounded'
                  AND sc.direction = 'upstream_supplier'
            )
            AND NOT EXISTS (
                SELECT 1
                FROM web_discovery_attempts a
                WHERE a.ticker = e.ticker
                  AND a.last_attempt_at > NOW() - make_interval(days => %s)
            )
            ORDER BY
                CASE
                    WHEN NOT EXISTS (
                        SELECT 1 FROM equity_supply_chain sc2 WHERE sc2.ticker = e.ticker
                    ) THEN 0
                    ELSE 1
                END ASC,
                e.market_cap_usd DESC NULLS LAST,
                e.ticker ASC
            LIMIT %s;
            """,
            (RETRY_DAYS, BATCH_LIMIT),
        )
        return cur.fetchall()


def record_attempt(conn, ticker: str, links_found: int):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO web_discovery_attempts (ticker, last_attempt_at, links_found)
            VALUES (%s, NOW(), %s)
            ON CONFLICT (ticker) DO UPDATE SET
                last_attempt_at = EXCLUDED.last_attempt_at,
                links_found = EXCLUDED.links_found;
            """,
            (ticker, links_found),
        )


def fetch_company_materials(conn, ticker: str) -> tuple[list[str], list[str], set[str]]:
    with conn.cursor() as cur:
        # ORDER BY keeps product selection and query wording identical across runs.
        cur.execute(
            """
            SELECT m.canonical_name, m.tier, l.role
            FROM company_material_links l
            JOIN materials m ON m.id = l.material_id
            WHERE l.ticker = %s
            ORDER BY m.canonical_name, l.role;
            """,
            (ticker,),
        )
        sold_t2, consumed, self_made = [], [], set()
        for cname, tier, role in cur.fetchall():
            if role in ("sells", "makes_captive"):
                self_made.add((cname or "").strip().lower())
                if tier == "T2" and cname not in sold_t2:
                    sold_t2.append(cname)
            elif role == "consumes" and cname not in consumed:
                consumed.append(cname)
        return sold_t2, consumed, self_made


# ---------------------------------------------------------------------------
# Web search layer (Keenable -> Tavily -> Brave -> DuckDuckGo, per query)
# ---------------------------------------------------------------------------
def _search_keenable(query: str, n: int) -> list[dict]:
    try:
        from keenable import Keenable  # reads KEENABLE_API_KEY from env if set
    except ImportError as e:
        raise RuntimeError("keenable is not installed: pip install keenable") from e
    kc = Keenable()
    return [
        {
            "title": getattr(r, "title", "") or "",
            "url": getattr(r, "url", "") or "",
            "snippet": getattr(r, "snippet", "") or "",
        }
        for r in list(kc.search(query))[:n]
    ]


def _search_tavily(query: str, n: int) -> list[dict]:
    r = requests.post(
        "https://api.tavily.com/search",
        headers={"Authorization": f"Bearer {TAVILY_API_KEY}"},
        json={"query": query, "max_results": n, "search_depth": "basic"},
        timeout=SEARCH_TIMEOUT,
    )
    r.raise_for_status()
    return [
        {"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")}
        for x in r.json().get("results", [])
    ]


def _search_brave(query: str, n: int) -> list[dict]:
    r = requests.get(
        "https://api.search.brave.com/res/v1/web/search",
        headers={"X-Subscription-Token": BRAVE_API_KEY, "Accept": "application/json"},
        params={"q": query, "count": n},
        timeout=SEARCH_TIMEOUT,
    )
    r.raise_for_status()
    return [
        {"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("description", "")}
        for x in r.json().get("web", {}).get("results", [])
    ]


def _search_ddg(query: str, n: int) -> list[dict]:
    try:
        from ddgs import DDGS
    except ImportError as e:
        raise RuntimeError("ddgs is not installed: pip install ddgs") from e
    with DDGS() as d:
        hits = d.text(query, max_results=n) or []
    return [
        {"title": h.get("title", ""), "url": h.get("href", ""), "snippet": h.get("body", "")}
        for h in hits
    ]


def _web_search(queries: list[str], max_per_query: int = 6) -> list[dict]:
    backends = [("keenable", _search_keenable)]
    if TAVILY_API_KEY:
        backends.append(("tavily", _search_tavily))
    if BRAVE_API_KEY:
        backends.append(("brave", _search_brave))
    backends.append(("ddg", _search_ddg))

    per_query: list[list[dict]] = []
    for q in queries:
        hits_for_q: list[dict] = []
        for name, fn in backends:
            try:
                hits = fn(q, max_per_query)
            except Exception as e:
                print(f"Search backend {name} failed on {q!r}: {e}", flush=True)
                continue
            if not hits:
                print(f"Search backend {name}: 0 results for {q!r}", flush=True)
                continue
            print(f"Search backend {name}: {len(hits)} results for {q!r}", flush=True)
            hits_for_q = hits
            break  # first backend that returns hits wins for this query
        per_query.append(hits_for_q)

    results, seen_urls = [], set()
    depth = max((len(h) for h in per_query), default=0)
    for rank in range(depth):
        for hits in per_query:
            if rank >= len(hits):
                continue
            h = hits[rank]
            url = (h.get("url") or "").strip()
            if url and url not in seen_urls:
                seen_urls.add(url)
                results.append({**h, "url": url})
    return results


def _format_snippets(
    results: list[dict], char_budget: int = TASK_SNIPPET_BUDGET
) -> tuple[str, list[dict]]:
    """Format whole results until the budget is hit. Returns (text, results actually included)."""
    parts, included, used = [], [], 0
    for r in results:
        entry = (
            f"[{len(included) + 1}] {r.get('title', '')}\n"
            f"URL: {r['url']}\n"
            f"{(r.get('snippet') or '')[:SNIPPET_CHARS]}"
        )
        cost = len(entry) + 2
        if parts and used + cost > char_budget:
            break
        parts.append(entry)
        included.append(r)
        used += cost
    return "\n\n".join(parts), included


# ---------------------------------------------------------------------------
# LLM extraction
# ---------------------------------------------------------------------------
def _call_groq_structured(prompt: str, schema: type[BaseModel]) -> Optional[BaseModel]:
    """Returns None if Groq is unconfigured or every model failed."""
    if not GROQ_API_KEY:
        return None
    schema_json = json.dumps(schema.model_json_schema())

    for model_id in GROQ_MODELS:
        try:
            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model_id,
                    "response_format": {"type": "json_object"},
                    "temperature": 0.0,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "Return ONLY valid JSON matching this schema "
                                "(each item in `counterparties` must be an object):\n"
                                f"{schema_json}"
                            ),
                        },
                        {"role": "user", "content": prompt},
                    ],
                },
                timeout=45,
            )
            if resp.status_code == 429:
                print(f"Groq 429 on {model_id} - trying next model.", flush=True)
                continue
            resp.raise_for_status()
            raw = resp.json()["choices"][0]["message"]["content"] or ""
            raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
            return schema.model_validate(json.loads(raw))
        except Exception as e:
            print(f"Groq error on {model_id}: {e}", flush=True)
            continue
    print("All Groq models failed.", flush=True)
    return None


def _call_gemini_structured(prompt: str, schema: type[BaseModel]) -> Optional[BaseModel]:
    """Returns None if Gemini is unconfigured or every model failed."""
    if client is None:
        return None
    for model_name in GEMINI_MODELS:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=0.0,
                ),
            )
            return schema.model_validate(json.loads(resp.text))
        except Exception as e:
            print(f"Gemini error on {model_name}: {e}", flush=True)
            continue
    print("All Gemini models failed.", flush=True)
    return None


def _build_prompt(direction: str, company_name: str, ticker: str, label: str, search_context: str) -> str:
    if direction == "competitor":
        task = f"""Identify DIRECT COMPETITORS of {company_name} ({ticker}) in one product line: "{label}".
    Rules:
    - Include a company only if the snippets present it as a producer or supplier of {label} (or a direct substitute) in the market.
    - Use only the snippets below. Do NOT use outside knowledge. Do NOT invent companies or URLs.
    - Exclude {company_name} itself, and exclude its subsidiaries, divisions and affiliates (for example companies that share its group name).
    - Exclude customers, equipment or tooling vendors, distributors and market-research firms.
    - Copy source_url verbatim from a URL line in the snippets.
    - is_primary is true only if the snippets call the company a leading, top or primary player in {label}.
    - Return at most {MAX_COUNTERPARTIES_PER_TASK} companies, most prominent first. If the snippets name no qualifying competitor, return an empty list."""
    else:
        task = f"""Identify companies that SELL "{label}" TO {company_name} ({ticker}) as an input to its production.
    Rules:
    - Include a company only if the snippets say or clearly imply that it supplies {label} (or its direct feedstock) to {company_name}.
    - Use only the snippets below. Do NOT use outside knowledge. Do NOT invent companies or URLs.
    - Exclude {company_name} itself, and exclude its subsidiaries, divisions and affiliates.
    - Exclude equipment, machinery and tooling vendors, customers of {company_name}, and companies named only in a generic list with no statement of what they supply.
    - Ignore any source that says its supplier or customer lists are modeled, estimated, templated or not individually confirmed for {company_name}.
    - Copy source_url verbatim from a URL line in the snippets.
    - is_primary is true only if the snippets call the company a key or primary supplier of {label}.
    - Return at most {MAX_COUNTERPARTIES_PER_TASK} companies. If the snippets support none, return an empty list."""
    return f"""
    {task}

    SEARCH SNIPPETS:
    {search_context}
    """


def _filter_counterparties(
    items: list[Counterparty],
    direction: str,
    company_name: str,
    search_context: str,
    allowed_urls: set[str],
) -> tuple[list[Counterparty], list[tuple[str, str]]]:
    ctx_norm = re.sub(r"[^a-z0-9]", "", search_context.lower())
    ctx_lower = search_context.lower()
    self_nk = _norm_name(company_name)
    brand = _norm_name((company_name.strip().split() or [""])[0])  # "Shin-Etsu" -> "shinetsu"

    kept, rejected, seen = [], [], set()
    for c in items:
        nk = _norm_name(c.counterparty_name)
        reason = None
        if not nk or nk == self_nk:
            reason = "self/empty"
        elif len(brand) >= 6 and nk.startswith(brand):
            reason = "possible affiliate"
        elif len(nk) >= 3 and nk not in ctx_norm:
            reason = "name not in snippets"  # likely hallucinated
        elif direction == "upstream_supplier" and _described_as_affiliate(c.counterparty_name, ctx_lower):
            reason = "described as subsidiary/affiliate"
        elif nk in seen:
            continue  # same company twice in one task: silently collapse
        if reason:
            rejected.append((c.counterparty_name, reason))
            continue
        seen.add(nk)
        url = (c.source_url or "").strip()
        c.source_url = url if url in allowed_urls else None
        kept.append(c)
    return kept, rejected


def _extract_for_task(
    ticker: str, company_name: str, direction: str, label: str
) -> Optional[list[DiscoveredLink]]:
    """
    One product line (competitors) or one input (suppliers).
    Returns a list (possibly empty) if extraction ran, or None if it could not run
    (no search results, or every LLM provider failed).
    """
    if direction == "competitor":
        query = f"{company_name} competitors {label}"
    else:
        query = f"{company_name} {label} supplier"

    results = _web_search([query], max_per_query=6)
    blocked = [r["url"] for r in results if _is_blocked(r["url"])]
    if blocked:
        print(f"[{ticker}] Dropped {len(blocked)} result(s) from blocked domains: {blocked}", flush=True)
        results = [r for r in results if not _is_blocked(r["url"])]
    if not results:
        print(f"[{ticker}] {direction} | {label}: no usable search results.", flush=True)
        return None

    search_context, included = _format_snippets(results)
    if os.environ.get("DEBUG_SNIPPETS"):
        print(f"[{ticker}] ---- SNIPPETS: {direction} | {label} ----", flush=True)
        for i, r in enumerate(included, 1):
            print(f"[{i}] {r.get('title', '')} | {r['url']}\n    {(r.get('snippet') or '')[:250]!r}", flush=True)
        print(f"[{ticker}] ---- END ----", flush=True)

    prompt = _build_prompt(direction, company_name, ticker, label, search_context)
    res = _call_groq_structured(prompt, CounterpartyResult)
    if res is None:
        res = _call_gemini_structured(prompt, CounterpartyResult)
    time.sleep(LLM_CALL_DELAY)
    if res is None:
        print(f"[{ticker}] {direction} | {label}: no LLM provider produced a result.", flush=True)
        return None

    allowed_urls = {r["url"] for r in included}
    kept, rejected = _filter_counterparties(
        res.counterparties, direction, company_name, search_context, allowed_urls
    )
    kept = kept[:MAX_COUNTERPARTIES_PER_TASK]
    print(
        f"[{ticker}] {direction} | {label}: snippets={len(included)} "
        f"extracted={len(res.counterparties)} kept={len(kept)} rejected={rejected}",
        flush=True,
    )
    return [
        DiscoveredLink(
            counterparty_name=_display_name(c.counterparty_name),
            direction=direction,
            material_or_product=label,  # canonical label from OUR database, never the LLM's wording
            evidence_summary=c.evidence_summary,
            source_url=c.source_url,
            is_primary=c.is_primary,
        )
        for c in kept
    ]


def discover_suppliers_and_competitors(
    company_name: str,
    ticker: str,
    sub_sector: str,
    sold_t2: list[str],
    consumed_inputs: list[str],
    self_made: Optional[set[str]] = None,
) -> Optional[list[DiscoveredLink]]:
    """
    Returns a list (possibly empty) if at least one product/input task ran extraction,
    or None if none could run. Callers must treat None as "retry later", not "no relationships".
    """
    self_made = self_made or set()
    external_inputs = [i for i in consumed_inputs if i.strip().lower() not in self_made]
    captive_inputs = [i for i in consumed_inputs if i.strip().lower() in self_made]
    if captive_inputs:
        print(f"[{ticker}] Skipping supplier search for self-produced inputs: {captive_inputs}", flush=True)

    tasks: list[tuple[str, str]] = [("competitor", p) for p in sold_t2[:MAX_PRODUCTS_PER_TICKER]]
    if not tasks:
        tasks.append(("competitor", sub_sector))
    if external_inputs:
        tasks += [("upstream_supplier", i) for i in external_inputs[:MAX_INPUTS_PER_TICKER]]
    else:
        print(
            f"[{ticker}] No external inputs to search suppliers for "
            f"(self-made={len(self_made)}); skipping supplier tasks.",
            flush=True,
        )

    links: list[DiscoveredLink] = []
    ran = failed = 0
    for direction, label in tasks:
        out = _extract_for_task(ticker, company_name, direction, label)
        if out is None:
            failed += 1
        else:
            ran += 1
            links.extend(out)
    print(f"[{ticker}] tasks: ran={ran} failed={failed} links={len(links)}", flush=True)
    return links if ran else None


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def save_links(
    conn,
    ticker: str,
    links: list[DiscoveredLink],
    universe_lookup: dict[str, str],
) -> int:
    today_str = date.today().isoformat()
    rows = []
    seen = set()

    # Reuse the name already stored for a counterparty ("Sumitomo Bakelite Co., Ltd." vs
    # "Sumitomo Bakelite") so reruns update rows instead of inserting near-duplicates.
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT direction, counterparty_name, material_or_product
            FROM equity_supply_chain
            WHERE ticker = %s AND source_tier = 'web_grounded';
            """,
            (ticker,),
        )
        existing = {
            (d, _norm_name(n), (m or "").strip().lower()): n
            for d, n, m in cur.fetchall()
        }

    for link in links:
        direction = (link.direction or "").strip().lower()
        if direction not in ("upstream_supplier", "competitor"):
            continue
        cname = (link.counterparty_name or "").strip()[:140]
        mat = (link.material_or_product or "").strip()[:180]
        if not cname or not mat:
            continue

        nk = _norm_name(cname)
        matched_tk = universe_lookup.get(nk)
        if matched_tk == ticker:
            continue  # skip self-reference

        dedup_key = (direction, nk or cname.lower(), mat.lower())
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        cname = existing.get(dedup_key, cname)

        rows.append((
            ticker,
            direction,
            cname,
            True,                       # is_named_entity
            mat,
            False,                      # is_sole_source: snippets cannot establish this
            bool(link.is_primary),      # is_primary (separate column)
            None,                       # exposure_pct
            "Web Research",
            today_str,
            (link.evidence_summary or "").strip()[:400],
            "web_grounded",
            (link.source_url or "").strip()[:500] or None,
            matched_tk,
        ))

    if not rows:
        return 0

    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO equity_supply_chain (
                ticker, direction, counterparty_name, is_named_entity,
                material_or_product, is_sole_source, is_primary, exposure_pct,
                source_filing_type, source_filing_date, source_quote,
                source_tier, source_url, matched_ticker
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (ticker, direction, counterparty_name, material_or_product) DO UPDATE SET
                is_primary = EXCLUDED.is_primary,
                source_filing_type = EXCLUDED.source_filing_type,
                source_filing_date = EXCLUDED.source_filing_date,
                source_quote = EXCLUDED.source_quote,
                source_tier = EXCLUDED.source_tier,
                source_url = COALESCE(EXCLUDED.source_url, equity_supply_chain.source_url),
                matched_ticker = COALESCE(EXCLUDED.matched_ticker, equity_supply_chain.matched_ticker),
                updated_at = NOW()
            WHERE COALESCE(equity_supply_chain.source_tier, 'sec_filing') = 'web_grounded';
            """,
            rows,
        )
    return len(rows)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    if not (GROQ_API_KEY or client):
        print("ERROR: set GROQ_API_KEY and/or GEMINI_API_KEY.", flush=True)
        sys.exit(2)

    conn = connect_db()
    failures = 0
    try:
        ensure_columns(conn)
        universe_lookup = load_universe_lookup(conn)
        targets = fetch_targets(conn)

        if not targets:
            print(
                f"No matching targets found (TARGET_TICKER={TARGET_TICKER or 'ALL'}, BATCH_LIMIT={BATCH_LIMIT}).",
                flush=True,
            )
            return

        print(f"Starting web-grounded value-chain discovery for {len(targets)} ticker(s)...", flush=True)

        for ticker, company_name, sub_sector in targets:
            sold_t2, consumed, self_made = fetch_company_materials(conn, ticker)
            print(
                f"[{ticker}] {company_name} | T2={len(sold_t2)}, Inputs={len(consumed)}, "
                f"SelfMade={len(self_made)}",
                flush=True,
            )
            try:
                links = discover_suppliers_and_competitors(
                    company_name, ticker, sub_sector, sold_t2, consumed, self_made
                )
                if links is None:
                    failures += 1
                    print(f"[{ticker}] Discovery could not run; not recording an attempt.", flush=True)
                else:
                    saved = save_links(conn, ticker, links, universe_lookup)
                    record_attempt(conn, ticker, saved)
                    print(f"[{ticker}] Saved {saved} web-grounded link(s).", flush=True)
            except Exception as e:
                failures += 1
                print(f"[{ticker}] Error during discovery: {e}\n{traceback.format_exc()}", flush=True)
            time.sleep(1.5)

        print(
            f"Value-chain discovery run complete ({failures}/{len(targets)} failed).",
            flush=True,
        )
    finally:
        if conn and not conn.closed:
            conn.close()

    if failures and failures == len(targets):
        sys.exit(1)  # surface total failure in CI instead of a green run


if __name__ == "__main__":
    main()
