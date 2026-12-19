import os
import re
import json
import time
from datetime import date
from typing import List, Optional

import psycopg
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

DATABASE_URL = os.environ["DATABASE_URL"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
BATCH_LIMIT = int(os.environ.get("BATCH_LIMIT", "15"))
TARGET_TICKER = (os.environ.get("TARGET_TICKER") or "").strip().upper()

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
GROQ_MODELS = [
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
]
GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
]

client = genai.Client(api_key=GEMINI_API_KEY)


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
        description="Best supporting URL copied verbatim from the VERIFIED SOURCES list, or null.",
    )
    is_primary: bool = Field(
        default=False,
        description="True if explicitly described as a top/primary rival or sole/key supplier.",
    )


class DiscoveryResult(BaseModel):
    links: List[DiscoveredLink] = Field(default_factory=list)


def _norm_name(name: str) -> str:
    cleaned = re.sub(
        r"\b(ag|se|sa|nv|inc|corp|corporation|co|ltd|limited|plc|gmbh|kgaa|holdings?|group|industries)\b",
        "",
        (name or "").lower(),
    )
    return re.sub(r"[^a-z0-9]", "", cleaned)


def connect_db():
    return psycopg.connect(
        DATABASE_URL,
        autocommit=True,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
    )


def ensure_columns(conn):
    with conn.cursor() as cur:
        cur.execute("""
            ALTER TABLE equity_supply_chain
              ADD COLUMN IF NOT EXISTS source_tier TEXT DEFAULT 'sec_filing',
              ADD COLUMN IF NOT EXISTS source_url TEXT,
              ADD COLUMN IF NOT EXISTS matched_ticker TEXT;
        """)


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

        cur.execute(
            """
            SELECT e.ticker, e.company_name, COALESCE(e.sub_sector, 'Advanced Materials')
            FROM equities_universe e
            WHERE NOT EXISTS (
                SELECT 1
                FROM equity_supply_chain sc
                WHERE sc.ticker = e.ticker
                  AND sc.source_tier = 'web_grounded'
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
            (BATCH_LIMIT,),
        )
        return cur.fetchall()


def fetch_company_materials(conn, ticker: str) -> tuple[list[str], list[str]]:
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
        sold_t2, consumed = [], []
        for cname, tier, role in cur.fetchall():
            if role in ("sells", "makes_captive") and tier == "T2" and cname not in sold_t2:
                sold_t2.append(cname)
            elif role == "consumes" and cname not in consumed:
                consumed.append(cname)
        return sold_t2, consumed


import requests


def _call_groq_structured(prompt: str) -> Optional[DiscoveryResult]:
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
                        {"role": "user", "content": prompt[:16000]},
                    ],
                },
                timeout=45,
            )
            if resp.status_code == 429:
                print(f"Groq 429 on {model_id} — trying next model.", flush=True)
                continue
            resp.raise_for_status()
            raw = resp.json()["choices"][0]["message"]["content"]
            return DiscoveryResult.model_validate(json.loads(raw))
        except Exception as e:
            print(f"Groq error on {model_id}: {e}", flush=True)
            continue
    return None


def discover_suppliers_and_competitors(
    company_name: str,
    ticker: str,
    sub_sector: str,
    sold_t2: list[str],
    consumed_inputs: list[str],
) -> list[DiscoveredLink]:
    t2_focus = ", ".join(sold_t2[:4]) if sold_t2 else sub_sector
    input_focus = ", ".join(consumed_inputs[:3]) if consumed_inputs else "raw materials"

    search_context = _web_search_snippets(
        [
            f'"{company_name}" competitors {t2_focus}',
            f'"{company_name}" suppliers OR "raw material" {input_focus}',
        ],
        max_per_query=6,
    )

    prompt = f"""
    Extract verified direct competitors ('competitor') and upstream suppliers ('upstream_supplier')
    for {company_name} ({ticker}) in "{sub_sector}".
    - Products sold (T2): {', '.join(sold_t2) if sold_t2 else sub_sector}
    - Key raw inputs consumed: {', '.join(consumed_inputs) if consumed_inputs else 'Specialty feedstocks'}

    Only include companies supported by the search snippets below, and copy exact URLs from them.
    Do NOT invent companies or URLs.

    SEARCH SNIPPETS:
    {search_context or 'None'}
    """

    groq_res = _call_groq_structured(prompt)
    if groq_res is not None:
        return groq_res.links

    if client:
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
                return DiscoveryResult.model_validate(json.loads(resp.text)).links
            except Exception as e:
                print(f"Gemini fallback error on {model_name}: {e}", flush=True)
                continue

    return []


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
            True,
            mat,
            bool(link.is_primary),
            None,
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
                material_or_product, is_sole_source, exposure_pct,
                source_filing_type, source_filing_date, source_quote,
                source_tier, source_url, matched_ticker
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (ticker, direction, counterparty_name, material_or_product) DO UPDATE SET
                is_sole_source = EXCLUDED.is_sole_source,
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


def main():
    conn = connect_db()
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
            sold_t2, consumed = fetch_company_materials(conn, ticker)
            print(
                f"[{ticker}] {company_name} | T2={len(sold_t2)}, Inputs={len(consumed)}",
                flush=True,
            )
            try:
                links = discover_suppliers_and_competitors(
                    company_name, ticker, sub_sector, sold_t2, consumed
                )
                saved = save_links(conn, ticker, links, universe_lookup)
                print(f"[{ticker}] Saved {saved} web-grounded link(s).", flush=True)
            except Exception as e:
                print(f"[{ticker}] Error during discovery: {e}", flush=True)
            time.sleep(1.5)

        print("Value-chain discovery run complete.", flush=True)
    finally:
        if conn and not conn.closed:
            conn.close()


if __name__ == "__main__":
    main()
