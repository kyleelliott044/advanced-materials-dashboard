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
SNIPPET_CHARS = 800          # per-result snippet cap
SNIPPET_CHAR_BUDGET = 16000  # whole results are dropped, never cut mid-entry
COMPETITOR_QUERY_PRODUCTS = int(os.environ.get("COMPETITOR_QUERY_PRODUCTS", "4"))

# Sites that publish templated, modeled or unverified supplier/customer maps.
# A judgement call: override with BLOCKED_DOMAINS="a.com,b.com" (empty string = block nothing).
BLOCKED_DOMAINS = [
    d.strip().lower()
    for d in os.environ.get(
        "BLOCKED_DOMAINS", "makesureiknowit.com,titanstockanalysis.com,wafergraph.com"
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
# Schema
# ---------------------------------------------------------------------------
class DiscoveredLink(BaseModel):
    counterparty_name: str = Field(
        description="Official company name of the competitor or upstream supplier."
    )
    direction: str = Field(
        description="Must be exactly 'upstream_supplier' or 'competitor'."
    )
    material_or_product: str = Field(
        description="Specific T2 product line overlapped (for competitors) or T0/T1 feedstock supplied (for suppliers)."
    )
    evidence_summary: str = Field(
        description="1-sentence factual basis from the search results explaining the relationship."
    )
    source_url: Optional[str] = Field(
        default=None,
        description="Best supporting URL copied verbatim from the URL lines in the SEARCH SNIPPETS, or null.",
    )
    is_primary: bool = Field(
        default=False,
        description="True if explicitly described as a top/primary rival or a key supplier.",
    )


class DiscoveryResult(BaseModel):
    links: List[DiscoveredLink] = Field(default_factory=list)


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
        cur.execute(
            """
            SELECT m.canonical_name, m.tier, l.role
            FROM company_material_links l
            JOIN materials m ON m.id = l.material_id
            WHERE l.ticker = %s;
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

    # Round-robin across queries so the snippet budget cannot be consumed by the
    # first query alone (competitor results must not crowd out supplier results).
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
    results: list[dict], char_budget: int = SNIPPET_CHAR_BUDGET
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
def _call_groq_structured(prompt: str) -> Optional[DiscoveryResult]:
    """Returns None if Groq is unconfigured or every model failed."""
    if not GROQ_API_KEY:
        return None
    schema_json = json.dumps(DiscoveryResult.model_json_schema())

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
                                "(each item in `links` must be an object):\n"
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
            return DiscoveryResult.model_validate(json.loads(raw))
        except Exception as e:
            print(f"Groq error on {model_id}: {e}", flush=True)
            continue
    print("All Groq models failed.", flush=True)
    return None


def _call_gemini_structured(prompt: str) -> Optional[DiscoveryResult]:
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
                    response_schema=DiscoveryResult,
                    temperature=0.0,
                ),
            )
            return DiscoveryResult.model_validate(json.loads(resp.text))
        except Exception as e:
            print(f"Gemini error on {model_name}: {e}", flush=True)
            continue
    print("All Gemini models failed.", flush=True)
    return None


def discover_suppliers_and_competitors(
    company_name: str,
    ticker: str,
    sub_sector: str,
    sold_t2: list[str],
    consumed_inputs: list[str],
    self_made: Optional[set[str]] = None,
) -> Optional[list[DiscoveredLink]]:
    """
    Returns a list (possibly empty) when extraction actually ran, or None when it
    could not run (no search results, or every LLM provider failed). Callers must
    treat None as "retry later", not as "no relationships exist".
    """
    # Inputs the company itself makes or sells return its own product pages, not
    # third-party suppliers, and crowd competitor evidence out of the snippet budget.
    self_made = self_made or set()
    external_inputs = [i for i in consumed_inputs if i.strip().lower() not in self_made]
    captive_inputs = [i for i in consumed_inputs if i.strip().lower() in self_made]
    if captive_inputs:
        print(f"[{ticker}] Skipping supplier search for self-produced inputs: {captive_inputs}", flush=True)

    # One short query per product / input: long keyword lists match nothing.
    queries = [
        f"{company_name} competitors {p}" for p in sold_t2[:COMPETITOR_QUERY_PRODUCTS]
    ] or [f"{company_name} competitors {sub_sector}"]
    if external_inputs:
        queries += [f"{company_name} {i} supplier" for i in external_inputs[:3]]
    elif not consumed_inputs and os.environ.get("GENERIC_SUPPLIER_QUERY"):
        queries.append(f"{company_name} raw material suppliers")
    else:
        print(
            f"[{ticker}] No external inputs to search suppliers for "
            f"(self-made={len(self_made)}); skipping supplier queries.",
            flush=True,
        )

    results = _web_search(queries, max_per_query=4)
    blocked = [r["url"] for r in results if _is_blocked(r["url"])]
    if blocked:
        print(f"[{ticker}] Dropped {len(blocked)} result(s) from blocked domains: {blocked}", flush=True)
        results = [r for r in results if not _is_blocked(r["url"])]
    if not results:
        print(f"[{ticker}] No search results; skipping LLM extraction.", flush=True)
        return None

    search_context, included = _format_snippets(results)
    if os.environ.get("DEBUG_SNIPPETS"):
        print(f"[{ticker}] ---- SNIPPETS ----", flush=True)
        for i, r in enumerate(included, 1):
            print(f"[{i}] {r.get('title', '')} | {r['url']}\n    {(r.get('snippet') or '')[:250]!r}", flush=True)
        print(f"[{ticker}] ---- END ----", flush=True)
    allowed_urls = {r["url"] for r in included}
    ctx_norm = re.sub(r"[^a-z0-9]", "", search_context.lower())
    ctx_lower = search_context.lower()
    self_nk = _norm_name(company_name)
    first_word = (company_name.strip().split() or [""])[0]
    brand = _norm_name(first_word)  # e.g. "Shin-Etsu" -> "shinetsu"

    prompt = f"""
    Extract verified direct competitors ('competitor') and upstream suppliers ('upstream_supplier')
    for {company_name} ({ticker}) in "{sub_sector}".
    - Products sold (T2): {', '.join(sold_t2) if sold_t2 else sub_sector}
    - Key raw inputs consumed: {', '.join(consumed_inputs) if consumed_inputs else 'Specialty feedstocks'}

    Only include companies supported by the search snippets below, and copy exact URLs from them.
    Do NOT invent companies or URLs. If the snippets do not support any relationship, return an empty list.
    Direction matters. An 'upstream_supplier' must be a company that SELLS materials TO {company_name}.
    Do not list customers of {company_name}, or companies that {company_name} supplies.
    A 'competitor' must sell products that directly overlap {company_name}'s products.
    If a snippet is ambiguous about direction, omit the company.
    Do not list subsidiaries, divisions or affiliates of {company_name} (for example companies that
    share its group name); they are the same corporate group, not rivals or suppliers.
    An 'upstream_supplier' must sell raw materials, feedstock, intermediates or components that
    {company_name} consumes in production, and the snippet must say or clearly imply WHAT is supplied.
    Exclude equipment, machinery and tooling vendors, and any company named only in a generic list.
    Ignore any source that says its supplier or customer lists are modeled, estimated, templated or
    not individually confirmed for {company_name}.

    SEARCH SNIPPETS:
    {search_context}
    """

    def _sanitize(links: list[DiscoveredLink]) -> list[DiscoveredLink]:
        out, rejected = [], []
        for l in links:
            nk = _norm_name(l.counterparty_name)
            if not nk or nk == self_nk:
                rejected.append((l.counterparty_name, "self/empty"))
                continue
            if len(brand) >= 6 and nk.startswith(brand):
                rejected.append((l.counterparty_name, "possible affiliate"))
                continue
            if (l.direction or "").strip().lower() == "upstream_supplier" and _described_as_affiliate(
                l.counterparty_name, ctx_lower
            ):
                rejected.append((l.counterparty_name, "described as subsidiary/affiliate"))
                continue
            # Name must appear in the retrieved text, otherwise it is likely hallucinated.
            if len(nk) >= 3 and nk not in ctx_norm:
                rejected.append((l.counterparty_name, "name not in snippets"))
                continue
            if l.source_url and l.source_url.strip() not in allowed_urls:
                l.source_url = None
            out.append(l)
        by_dir: dict[str, int] = {}
        for l in links:
            by_dir[l.direction] = by_dir.get(l.direction, 0) + 1
        print(
            f"[{ticker}] snippets={len(included)} extracted={len(links)} {by_dir} "
            f"kept={len(out)} rejected={rejected}",
            flush=True,
        )
        return out

    res = _call_groq_structured(prompt)
    if res is None:
        res = _call_gemini_structured(prompt)
    if res is None:
        return None
    return _sanitize(res.links)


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
