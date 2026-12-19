from google.genai import types
from pydantic import BaseModel, Field
from typing import List, Optional
import json


class DiscoveredLink(BaseModel):
    counterparty_name: str
    direction: str = Field(description="'upstream_supplier' or 'competitor'")
    material_or_product: str = Field(description="Specific T2 product or T0/T1 feedstock shared")
    evidence_summary: str = Field(description="1-sentence factual basis from the search results")
    source_url: Optional[str] = Field(default=None, description="Best supporting URL from search")
    confidence: str = Field(description="'high' if explicitly cited in IR/trade press, else 'med'")


class DiscoveryResult(BaseModel):
    links: List[DiscoveredLink]


def discover_suppliers_and_competitors(client, company_name: str, ticker: str, sold_t2: list[str], consumed_inputs: list[str]):
    # Pass 1: Grounded web research (no response_schema so grounding_metadata stays intact)
    research_prompt = f"""
    Research the specific supply chain and direct competitors for {company_name} ({ticker})
    STRICTLY within these advanced materials product lines:
    - Products sold (T2): {', '.join(sold_t2) or 'Advanced Materials'}
    - Key raw inputs consumed: {', '.join(consumed_inputs) or 'Specialty feedstocks'}

    Find:
    1. 3 to 6 named DIRECT COMPETITORS (specify which exact product line they compete in).
    2. 2 to 5 named UPSTREAM SUPPLIERS or key feedstock producers supplying the inputs above
       (only include if verified in annual reports, press releases, or industry supply-chain reporting).

    Do NOT guess or invent relationships. Cite the specific source for every company named.
    """

    grounded_resp = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=research_prompt,
        config=types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            temperature=0.1,
        ),
    )

    # Extract real verified URLs from grounding metadata
    urls = []
    cand = grounded_resp.candidates[0] if grounded_resp.candidates else None
    meta = getattr(cand, "grounding_metadata", None)
    if meta and getattr(meta, "grounding_chunks", None):
        for chunk in meta.grounding_chunks:
            web = getattr(chunk, "web", None)
            if web and getattr(web, "uri", None):
                urls.append(f"{getattr(web, 'title', '')}: {web.uri}")

    # Pass 2: Structure into strict JSON using only the grounded research + verified URLs
    structure_prompt = f"""
    Convert the verified research below into JSON. Only include companies explicitly supported
    by the text, and attach the closest matching URL from the verified sources list.

    RESEARCH:
    {grounded_resp.text}

    VERIFIED SOURCES:
    {chr(10).join(urls[:12])}
    """

    structured_resp = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=structure_prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=DiscoveryResult,
            temperature=0.0,
        ),
    )
    return DiscoveryResult.model_validate(json.loads(structured_resp.text)).links
