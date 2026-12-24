"""Discover T0/T1 raw material inputs for T2 products in `company_material_links`.

Finds sold T2 products lacking `target_product`-scoped `consumes` rows, searches
product datasheets/specs, extracts bill-of-materials inputs, maps them to
existing `materials` (T0/T1), and inserts `role = 'consumes'` links.

Examples:
    python pipeline/discover_product_inputs.py --ticker 5713.T --dry-run
    python pipeline/discover_product_inputs.py --ticker 5713.T --product "S'PERFLEX"
    python pipeline/discover_product_inputs.py --limit 15 --create-missing-materials
"""
import argparse
import json
import os
import re
import sys
import time
import traceback
from typing import List, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import psycopg
import requests
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DATABASE_URL = os.environ["DATABASE_URL"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "")
BRAVE_API_KEY = os.environ.get("BRAVE_API_KEY", "")

BATCH_LIMIT = int(os.environ.get("BATCH_LIMIT", "15"))
TARGET_TICKER = (os.environ.get("TARGET_TICKER") or "").strip().upper()

SEARCH_TIMEOUT = 20
SNIPPET_CHARS = 950
TASK_SNIPPET_BUDGET = int(os.environ.get("TASK_SNIPPET_BUDGET", "7500"))
MAX_INPUTS_PER_PRODUCT = int(os.environ.get("MAX_INPUTS_PER_PRODUCT", "6"))
LLM_CALL_DELAY = float(os.environ.get("LLM_CALL_DELAY", "2.5"))


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name, "")
    items = [x.strip() for x in raw.split(",") if x.strip()]
    return items or default


GROQ_MODELS = _env_list(
    "GROQ_MODELS",
    ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"],
)
GEMINI_MODELS = _env_list(
    "GEMINI_MODELS",
    ["gemini-3.5-flash-lite", "gemini-3.8-flash"],
)

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
http_session = requests.Session()
_keenable_client = None


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
class RawMaterialInput(BaseModel):
    material_name: str = Field(
        description="Specific raw material, substrate, metal, or chemical feedstock (e.g., 'Polyimide Film', 'Copper', 'PET Film')."
    )
    matched_existing_material: Optional[str] = Field(
        default=None,
        description="Exact canonical_name copied from EXISTING T0/T1 MATERIALS if it represents the same material, else null.",
    )
    tier: str = Field(
        description="'T0' for primary mined/extracted commodities (e.g., Copper, Silicon, Fluorspar) or 'T1' for refined intermediates/films/resins (e.g., Polyimide Film, Polysilicon)."
    )
    component_role: str = Field(
        description="Functional role in the product (e.g., 'Dielectric Base Film', 'Conductive Metal Layer', 'Precursor Feedstock')."
    )
    is_captive: bool = Field(
        default=False,
        description="True only if the snippets explicitly state the company produces/refines this input in-house.",
    )
    evidence_quote: str = Field(
        description="One concise factual sentence from the snippets citing specs or composition."
    )
    source_url: Optional[str] = Field(
        default=None,
        description="Supporting URL copied verbatim from a URL line in SEARCH SNIPPETS, or null.",
    )
    confidence: str = Field(
        default="high",
        description="'high' if from manufacturer datasheet/product page/filing, else 'med'.",
    )


class ProductInputsResult(BaseModel):
    inputs: List[RawMaterialInput] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:90]


def _norm_mat(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _clean_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if not parsed.scheme or not parsed.netloc:
            return raw
        drop = ("utm_", "mc_", "ga_", "fbclid", "gclid", "ref")
        kept = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if not k.lower().startswith(drop)
        ]
        return urlunparse(parsed._replace(query=urlencode(kept), fragment=""))
    except Exception:
        return raw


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
# Web search layer (Keenable -> Tavily -> Brave -> DDG)
# ---------------------------------------------------------------------------
def _get_keenable_client():
    global _keenable_client
    if _keenable_client is None:
        from keenable import Keenable
        _keenable_client = Keenable()
    return _keenable_client


def _search_keenable(query: str, n: int) -> list[dict]:
    kc = _get_keenable_client()
    try:
        raw = kc.search(query, max_results=n)
    except TypeError:
        raw = kc.search(query)
    return [
        {
            "title": getattr(r, "title", "") or "",
            "url": _clean_url(getattr(r, "url", "") or ""),
            "snippet": getattr(r, "snippet", "") or "",
        }
        for r in list(raw)[:n]
    ]


def _search_tavily(query: str, n: int) -> list[dict]:
    r = http_session.post(
        "https://api.tavily.com/search",
        headers={"Authorization": f"Bearer {TAVILY_API_KEY}"},
        json={"query": query, "max_results": n, "search_depth": "basic"},
        timeout=SEARCH_TIMEOUT,
    )
    r.raise_for_status()
    return [
        {
            "title": x.get("title", ""),
            "url": _clean_url(x.get("url", "")),
            "snippet": x.get("content", ""),
        }
        for x in r.json().get("results", [])
    ]


def _search_brave(query: str, n: int) -> list[dict]:
    r = http_session.get(
        "https://api.search.brave.com/res/v1/web/search",
        headers={"X-Subscription-Token": BRAVE_API_KEY, "Accept": "application/json"},
        params={"q": query, "count": n},
        timeout=SEARCH_TIMEOUT,
    )
    r.raise_for_status()
    return [
        {
            "title": x.get("title", ""),
            "url": _clean_url(x.get("url", "")),
            "snippet": x.get("description", ""),
        }
        for x in r.json().get("web", {}).get("results", [])
    ]


def _search_ddg(query: str, n: int) -> list[dict]:
    from ddgs import DDGS
    with DDGS() as d:
        hits = d.text(query, max_results=n) or []
    return [
        {
            "title": h.get("title", ""),
            "url": _clean_url(h.get("href", "")),
            "snippet": h.get("body", ""),
        }
        for h in hits
    ]


def _web_search(queries: list[str], max_per_query: int = 5) -> list[dict]:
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
            if hits:
                hits_for_q = hits
                break
        per_query.append(hits_for_q)

    results, seen = [], set()
    depth = max((len(h) for h in per_query), default=0)
    for rank in range(depth):
        for hits in per_query:
            if rank >= len(hits):
                continue
            url = (hits[rank].get("url") or "").strip()
            if url and url not in seen:
                seen.add(url)
                results.append(hits[rank])
    return results


def _format_snippets(results: list[dict]) -> tuple[str, list[dict]]:
    parts, included, used = [], [], 0
    for r in results:
        entry = (
            f"[{len(included) + 1}] {r.get('title', '')}\n"
            f"URL: {r['url']}\n"
            f"{(r.get('snippet') or '')[:SNIPPET_CHARS]}"
        )
        cost = len(entry) + 2
        if parts and used + cost > TASK_SNIPPET_BUDGET:
            break
        parts.append(entry)
        included.append(r)
        used += cost
    return "\n\n".join(parts), included


# ---------------------------------------------------------------------------
# LLM extraction
# ---------------------------------------------------------------------------
def _call_groq(prompt: str) -> Optional[ProductInputsResult]:
    if not GROQ_API_KEY:
        return None
    schema_json = json.dumps(ProductInputsResult.model_json_schema())
    for model_id in GROQ_MODELS:
        for attempt in range(2):
            try:
                resp = http_session.post(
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
                                "content": f"Return ONLY valid JSON matching this schema:\n{schema_json}",
                            },
                            {"role": "user", "content": prompt},
                        ],
                    },
                    timeout=45,
                )
                if resp.status_code == 429:
                    if attempt == 0:
                        time.sleep(min(int(resp.headers.get("retry-after", "4")), 10))
                        continue
                    break
                resp.raise_for_status()
                raw = resp.json()["choices"][0]["message"]["content"] or ""
                raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
                return ProductInputsResult.model_validate(json.loads(raw))
            except Exception as e:
                print(f"Groq error on {model_id}: {e}", flush=True)
                break
    return None


def _call_gemini(prompt: str) -> Optional[ProductInputsResult]:
    if client is None:
        return None
    for model_name in GEMINI_MODELS:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=ProductInputsResult,
                    temperature=0.0,
                ),
            )
            return ProductInputsResult.model_validate(json.loads(resp.text))
        except Exception as e:
            print(f"Gemini error on {model_name}: {e}", flush=True)
    return None


def _build_prompt(
    company_name: str,
    ticker: str,
    product_name: str,
    t2_canonical: str,
    existing_catalog: list[str],
    search_context: str,
) -> str:
    catalog_str = ", ".join(existing_catalog[:180])
    return f"""You are a materials-science bill-of-materials analyst.
Identify the PRIMARY RAW MATERIAL INPUTS (T0 commodities and T1 intermediates/substrates/films/resins) used to manufacture:
- Company: {company_name} ({ticker})
- Product: {product_name} (T2 Class: {t2_canonical})

Rules:
- Extract ONLY physical materials/feedstocks explicitly supported by the SEARCH SNIPPETS (e.g., dielectric base films like Polyimide/PET/COP, conductive metals like Copper, precursor chemicals, minerals).
- Do NOT include eliminated/absent layers (e.g., if a product is "adhesiveless", do NOT list adhesive).
- Do NOT include manufacturing equipment, end-markets, or the final T2 product itself.
- If an input matches a material in EXISTING T0/T1 MATERIALS below, copy that exact name into `matched_existing_material`. Otherwise set `matched_existing_material` to null.
- Return at most {MAX_INPUTS_PER_PRODUCT} primary inputs. If snippets do not specify composition, return an empty list.

EXISTING T0/T1 MATERIALS:
{catalog_str}

SEARCH SNIPPETS:
{search_context}
"""


# ---------------------------------------------------------------------------
# Database queries & persistence
# ---------------------------------------------------------------------------
def load_t0_t1_materials(conn) -> tuple[dict[str, int], list[str]]:
    """Returns ({normalized_name: id}, [canonical_names])."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, canonical_name
            FROM materials
            WHERE tier IN ('T0', 'T1')
            ORDER BY canonical_name;
        """)
        by_norm: dict[str, int] = {}
        names: list[str] = []
        for mid, cname in cur.fetchall():
            by_norm[_norm_mat(cname)] = mid
            names.append(cname)
        return by_norm, names


def fetch_target_products(
    conn, target_ticker: str, product_filter: str, limit: int
) -> list[tuple[str, str, str, str]]:
    """Returns [(ticker, company_name, product_name, t2_canonical_name)]."""
    with conn.cursor() as cur:
        if target_ticker:
            cur.execute(
                """
                SELECT DISTINCT
                    l.ticker,
                    e.company_name,
                    COALESCE(NULLIF(TRIM(l.product_name), ''), m.canonical_name) AS prod_name,
                    m.canonical_name
                FROM company_material_links l
                JOIN equities_universe e ON e.ticker = l.ticker
                JOIN materials m ON m.id = l.material_id
                WHERE UPPER(l.ticker) = %s
                  AND l.role IN ('sells', 'makes_captive')
                  AND m.tier = 'T2'
                  AND (%s = '' OR LOWER(COALESCE(l.product_name, m.canonical_name)) LIKE %s)
                ORDER BY prod_name
                LIMIT %s;
                """,
                (target_ticker, product_filter.lower(), f"%{product_filter.lower()}%", limit),
            )
            return cur.fetchall()

        # Default batch mode: T2 products that have NO target_product-scoped `consumes` row yet
        cur.execute(
            """
            SELECT DISTINCT
                l.ticker,
                e.company_name,
                COALESCE(NULLIF(TRIM(l.product_name), ''), m.canonical_name) AS prod_name,
                m.canonical_name
            FROM company_material_links l
            JOIN equities_universe e ON e.ticker = l.ticker
            JOIN materials m ON m.id = l.material_id
            WHERE l.role IN ('sells', 'makes_captive')
              AND m.tier = 'T2'
              AND NOT EXISTS (
                  SELECT 1
                  FROM company_material_links c
                  WHERE c.ticker = l.ticker
                    AND c.role = 'consumes'
                    AND LOWER(COALESCE(c.target_product, '')) LIKE
                        '%%' || LOWER(COALESCE(NULLIF(TRIM(l.product_name), ''), m.canonical_name)) || '%%'
              )
            ORDER BY l.ticker, prod_name
            LIMIT %s;
            """,
            (limit,),
        )
        return cur.fetchall()


def resolve_or_create_material_id(
    conn,
    inp: RawMaterialInput,
    by_norm: dict[str, int],
    create_missing: bool,
) -> Optional[int]:
    for candidate in (inp.matched_existing_material, inp.material_name):
        if candidate:
            nk = _norm_mat(candidate)
            if nk in by_norm:
                return by_norm[nk]

    if not create_missing:
        return None

    cname = inp.material_name.strip()[:120]
    slug = _slugify(cname)
    tier = "T0" if inp.tier == "T0" else "T1"
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO materials (slug, canonical_name, tier, material_group, summary)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (slug) DO UPDATE SET canonical_name = materials.canonical_name
            RETURNING id;
            """,
            (slug, cname, tier, inp.component_role[:80] or "Feedstock", inp.evidence_quote[:300]),
        )
        mid = cur.fetchone()[0]
    by_norm[_norm_mat(cname)] = mid
    return mid


def upsert_consumed_input(
    conn,
    ticker: str,
    material_id: int,
    product_name: str,
    inp: RawMaterialInput,
) -> str:
    """
    Upserts a `consumes` row scoped to `product_name` via `target_product`.
    If the ticker already has a `consumes` row for this material_id, appends `product_name`
    to pipe-separated `target_product` so DashboardClient.tsx attaches it cleanly.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, target_product
            FROM company_material_links
            WHERE ticker = %s AND material_id = %s AND role = 'consumes'
            LIMIT 1;
            """,
            (ticker, material_id),
        )
        existing = cur.fetchone()

        if existing:
            row_id, existing_tp = existing
            parts = [p.strip() for p in (existing_tp or "").split("|") if p.strip()]
            if not any(p.lower() == product_name.lower() for p in parts):
                parts.append(product_name)
                cur.execute(
                    """
                    UPDATE company_material_links
                    SET target_product = %s,
                        source_quote = COALESCE(NULLIF(source_quote, ''), %s)
                    WHERE id = %s;
                    """,
                    (" | ".join(parts)[:300], inp.evidence_quote[:400], row_id),
                )
                return "updated"
            return "exists"

        source_tag = "Web Datasheet (Captive)" if inp.is_captive else "Web Datasheet"
        cur.execute(
            """
            INSERT INTO company_material_links (
                ticker, material_id, role, product_name,
                performance_spec, target_product, source_section,
                source_quote, confidence
            ) VALUES (%s, %s, 'consumes', %s, %s, %s, %s, %s, %s);
            """,
            (
                ticker,
                material_id,
                inp.material_name[:140],
                inp.component_role[:180],
                product_name[:200],
                source_tag,
                inp.evidence_quote[:400],
                "high" if inp.confidence == "high" else "med",
            ),
        )
        return "inserted"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Discover raw material inputs for T2 products.")
    parser.add_argument("--ticker", default=TARGET_TICKER, help="Single ticker to process (e.g. 5713.T).")
    parser.add_argument("--product", default="", help="Optional product name substring filter.")
    parser.add_argument("--limit", type=int, default=BATCH_LIMIT, help="Max products to process.")
    parser.add_argument("--create-missing-materials", action="store_true", help="Insert unmatched T0/T1 inputs into `materials`.")
    parser.add_argument("--dry-run", action="store_true", help="Preview extracted inputs without DB writes.")
    args = parser.parse_args()

    if not (GROQ_API_KEY or client):
        print("ERROR: set GROQ_API_KEY and/or GEMINI_API_KEY.", flush=True)
        sys.exit(2)

    conn = connect_db()
    try:
        by_norm, existing_names = load_t0_t1_materials(conn)
        targets = fetch_target_products(conn, args.ticker.strip().upper(), args.product.strip(), args.limit)
        if not targets:
            print("No target products found.", flush=True)
            return

        print(f"Discovering raw material inputs for {len(targets)} product(s)...", flush=True)

        for ticker, company_name, prod_name, t2_canonical in targets:
            print(f"\n[{ticker}] {company_name} -> {prod_name} ({t2_canonical})", flush=True)
            queries = [
                f'"{company_name}" "{prod_name}" raw materials OR substrate OR composition',
                f'"{prod_name}" "{t2_canonical}" specifications materials',
            ]
            results = _web_search(queries, max_per_query=5)
            if not results:
                print(f"  No search results for {prod_name}.", flush=True)
                continue

            search_context, _ = _format_snippets(results)
            prompt = _build_prompt(
                company_name, ticker, prod_name, t2_canonical, existing_names, search_context
            )
            res = _call_groq(prompt) or _call_gemini(prompt)
            time.sleep(LLM_CALL_DELAY)
            if res is None or not res.inputs:
                print(f"  No verified raw material inputs extracted.", flush=True)
                continue

            for inp in res.inputs[:MAX_INPUTS_PER_PRODUCT]:
                if args.dry_run:
                    matched = inp.matched_existing_material or "NEW"
                    print(
                        f"  [DRY] {inp.material_name} ({inp.tier}, {inp.component_role}) "
                        f"| catalog={matched} | captive={inp.is_captive}",
                        flush=True,
                    )
                    continue

                mid = resolve_or_create_material_id(conn, inp, by_norm, args.create_missing_materials)
                if mid is None:
                    print(
                        f"  [SKIP] {inp.material_name} not in `materials` "
                        "(pass --create-missing-materials to add it).",
                        flush=True,
                    )
                    continue

                status = upsert_consumed_input(conn, ticker, mid, prod_name, inp)
                print(f"  [{status.upper()}] {inp.material_name} (material_id={mid}) -> {prod_name}", flush=True)
    finally:
        if conn and not conn.closed:
            conn.close()


if __name__ == "__main__":
    main()
