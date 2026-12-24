import argparse
import json
import os
import re
import sys
import time
from typing import Dict, List, Optional

import psycopg
import requests
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

DATABASE_URL = os.environ["DATABASE_URL"]
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

GROQ_MODELS = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]

BATCH_SIZE = 40
# Matches any character outside basic ASCII + common technical/punctuation symbols
NON_ASCII_SQL_RE = r"[^\x00-\x7F\u00B0\u00B5\u00AE\u2122\u2013\u2014\u2022]"

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
http_session = requests.Session()


class TranslationItem(BaseModel):
    original: str = Field(description="Exact original product name from input.")
    english: str = Field(description="Clean, standard English materials-industry product name.")


class TranslationBatch(BaseModel):
    translations: List[TranslationItem] = Field(default_factory=list)


def _build_prompt(names: list[str]) -> str:
    numbered = "\n".join(f"{i + 1}. {n}" for i, n in enumerate(names))
    return f"""Translate the following advanced-materials product names into concise, standard English industry terminology.

Rules:
- Copy each `original` string verbatim from the list.
- Translate into natural English used in equity research and materials science (not literal word-for-word).
- Preserve chemical/industry acronyms (SiC, GaN, NdFeB, PVDF, PTFE, PEEK, CMP, EUV, ABF, MLCC, OLED, etc.) and established brand/trademark names.
- If a name is already in English (e.g., just has an accented character or unit symbol), return a clean English version.
- Do not add explanations or parentheticals.

PRODUCT NAMES:
{numbered}
"""


def _call_groq(prompt: str) -> Optional[TranslationBatch]:
    if not GROQ_API_KEY:
        return None
    schema_json = json.dumps(TranslationBatch.model_json_schema())
    for model_id in GROQ_MODELS:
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
                print(f"Groq 429 on {model_id} — trying next model.", flush=True)
                continue
            resp.raise_for_status()
            raw = resp.json()["choices"][0]["message"]["content"] or ""
            raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
            return TranslationBatch.model_validate(json.loads(raw))
        except Exception as e:
            print(f"Groq error on {model_id}: {e}", flush=True)
    return None


def _call_gemini(prompt: str) -> Optional[TranslationBatch]:
    if client is None:
        return None
    for model_name in GEMINI_MODELS:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=TranslationBatch,
                    temperature=0.0,
                ),
            )
            return TranslationBatch.model_validate(json.loads(resp.text))
        except Exception as e:
            print(f"Gemini error on {model_name}: {e}", flush=True)
    return None


def translate_batch(names: list[str]) -> Dict[str, str]:
    prompt = _build_prompt(names)
    res = _call_groq(prompt) or _call_gemini(prompt)
    if res is None:
        raise RuntimeError("All LLM providers failed for batch.")
    allowed = set(names)
    out: Dict[str, str] = {}
    for item in res.translations:
        orig = item.original.strip()
        eng = item.english.strip()
        if orig in allowed and eng and eng != orig:
            out[orig] = eng
    return out


def main():
    parser = argparse.ArgumentParser(description="Translate non-English product names to English.")
    parser.add_argument(
        "--table",
        choices=["company_material_links", "company_products"],
        default="company_material_links",
        help="Target table to translate.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview translations without updating DB.")
    args = parser.parse_args()

    col = "product_name" if args.table == "company_material_links" else "name"

    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT DISTINCT {col}
                FROM {args.table}
                WHERE {col} IS NOT NULL
                  AND {col} ~ %s
                ORDER BY {col};
                """,
                (NON_ASCII_SQL_RE,),
            )
            names = [row[0] for row in cur.fetchall()]

        if not names:
            print(f"No non-English values found in {args.table}.{col}.")
            return

        print(f"Found {len(names)} distinct non-English product name(s) in {args.table}.{col}.")
        total_updated = 0

        for i in range(0, len(names), BATCH_SIZE):
            chunk = names[i : i + BATCH_SIZE]
            mapping = translate_batch(chunk)
            for orig, eng in mapping.items():
                print(f"  {orig!r}  -->  {eng!r}", flush=True)

            if not args.dry_run and mapping:
                with conn.cursor() as cur:
                    cur.executemany(
                        f"UPDATE {args.table} SET {col} = %s WHERE {col} = %s;",
                        [(eng, orig) for orig, eng in mapping.items()],
                    )
                    total_updated += len(mapping)
            time.sleep(1.5)

        if args.dry_run:
            print("Dry run complete (no database changes made).")
        else:
            print(f"Updated {total_updated} distinct product name(s) in {args.table}.{col}.")


if __name__ == "__main__":
    main()
