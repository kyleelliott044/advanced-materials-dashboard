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

GEMINI_MODEL = "gemini-3.8-flash"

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


def discover_suppliers_and_competitors(
    company_name: str,
    ticker: str,
    sub_sector: str,
    sold_t2: list[str],
    consumed_inputs: list[str],
) -> list[DiscoveredLink]:
    # Pass 1: Grounded web research
    research_prompt = f"""
    Research the specific supply chain and direct competitors for {company_name} ({ticker})
    in the "{sub_sector}" space, STRICTLY within these advanced materials product lines:
    - Products sold (T2): {', '.join(sold_t2) if sold_t2 else sub_sector}
    - Key raw inputs consumed: {', '.join(consumed_inputs) if consumed_inputs else 'Specialty feedstocks'}

    Find:
    1. 3 to 6 named DIRECT COMPETITORS (specify which exact product line they compete in).
    2. 2 to 5 named UPSTREAM SUPPLIERS or key feedstock producers supplying the inputs above
       (only include if verified in annual/integrated reports, press releases, or industry supply-chain reporting).

    Do NOT guess or invent relationships. Cite the specific evidence for every company named.
    """

    grounded_resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=research_prompt,
        config=types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            temperature=0.1,
        ),
    )

    urls = []
    cand = grounded_resp.candidates[0] if grounded_resp.candidates else None
    meta = getattr(cand, "grounding_metadata", None)
    if meta and getattr(meta, "grounding_chunks", None):
        for chunk in meta.grounding_chunks:
            web = getattr(chunk, "web", None)
            if web and getattr(web, "uri", None):
                urls.append(f"{getattr(web, 'title', '')}: {web.uri}")

    # Pass 2: Structure into strict JSON using only grounded text + verified URLs
    structure_prompt = f"""
    Convert the verified research below into JSON.
    - Only include companies explicitly supported by the research text.
    - Set direction to 'competitor' or 'upstream_supplier'.
    - Attach the closest matching URL from VERIFIED SOURCES (copy the exact URL, or use null).

    RESEARCH:
    {grounded_resp.text}

    VERIFIED SOURCES:
    {chr(10).join(urls[:15]) if urls else 'None'}
    """

    structured_resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=structure_prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=DiscoveryResult,
            temperature=0.0,
        ),
    )
    return DiscoveryResult.model_validate(json.loads(structured_resp.text)).links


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
