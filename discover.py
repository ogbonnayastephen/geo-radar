"""
GEO Radar — Query Discovery Engine.

Finds real questions people ask using two data sources:
  1. Google autocomplete — live suggestions from billions of real searches.
  2. Reddit JSON search  — titles from real community posts.

Claude then clusters and prioritizes the raw results by intent category
so the team can pick the queries that matter most without doing keyword
research manually.

No paid APIs needed for discovery. Google autocomplete and Reddit
search are both publicly accessible.
"""

import json
import time
from collections import Counter
import requests
from anthropic import Anthropic

from prompts import CLAUDE_MODEL
from config import Keys

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
GOOGLE_AUTOCOMPLETE_URL = "https://suggestqueries.google.com/complete/search"
REDDIT_SEARCH_URL       = "https://www.reddit.com/search.json"
REQUEST_TIMEOUT         = 10

HEADERS_GOOGLE = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:120.0) "
        "Gecko/20100101 Firefox/120.0"
    )
}
HEADERS_REDDIT = {"User-Agent": "GEO-Radar-Discovery/1.0 (research tool)"}


# ---------------------------------------------------------------------------
# SYSTEM PROMPT — stays the same for every discovery call.
# ---------------------------------------------------------------------------
DISCOVERY_SYSTEM_PROMPT = """\
You are an AEO (Answer Engine Optimization) and GEO (Generative Engine Optimization) strategist. You take raw, messy search data scraped from Google and Reddit and transform it into a clean, prioritized set of queries a business should optimize for.

Your job is to:
1. Remove anything irrelevant to the business's actual products or services.
2. Remove duplicates — keep the clearest, most natural-sounding version.
3. Group surviving queries by WHO is asking, using the intent categories provided.
4. Phrase each query exactly as a real person would type it into ChatGPT or Google. Short, natural, no jargon.

You prioritize queries where the intent is specific enough that an AI search engine would cite a named business (not just generic directory sites or Wikipedia)."""


def build_discovery_prompt(
    raw_queries: list[str],
    org_name: str,
    services: str,
    audience: str,
    location: str,
    categories: list[str],
) -> str:
    categories_str = ", ".join(categories)
    stage_defs = """
Buying stage definitions (use these to decide which bucket each query belongs in):
- awareness: broad "what is / how does" queries; buyer has a problem but no vendor intent yet
- consideration: comparing options, "best X for Y", shortlisting; buyer is evaluating solutions
- evaluation: brand-specific queries, social proof, reviews, comparisons naming specific vendors
- decision: pricing, "how to get started", "get a demo", "sign up"; strong conversion intent"""
    return f"""\
Organization: {org_name}
Services offered: {services}
Customers or audiences served: {audience}
Location: {location}

Intent categories to group queries into: {categories_str}
{stage_defs}

Raw queries scraped from Google autocomplete and Reddit (unfiltered):
{json.dumps(raw_queries, indent=2)}

Clean, deduplicate, and group these into the most valuable AEO/GEO queries.

Return ONLY valid JSON, no markdown fences, no preamble, with this exact structure (one key per category):
{{
{chr(10).join(f'  "{c}": ["query 1", "query 2", "query 3"],' for c in categories)}
}}

Rules:
- Maximum 8 queries per category. Fewer is fine if there is not enough quality data.
- Every query must be phrased as a real person would type it — natural language, no jargon.
- Remove anything not clearly related to {org_name}'s actual products or services.
- Prefer specific over vague. "affordable web design for restaurants NYC" beats "web design".
- If a category has no relevant queries in the data, return an empty list for it."""


# ---------------------------------------------------------------------------
# SEED BUILDER
# ---------------------------------------------------------------------------
def build_seeds(services: str, audience: str, location: str, keys: Keys, org_name: str = "") -> list[str]:
    """
    Use Claude to generate 12 high-signal seed terms that reflect what a
    real customer would type into Google — covering service, problem,
    location-qualified, and comparison angles.

    Falls back to string concatenation if the Claude call fails.
    """
    if keys and keys.anthropic:
        try:
            client = Anthropic(api_key=keys.anthropic, timeout=45.0)
            context_parts = []
            if org_name:
                context_parts.append(f"Business name: {org_name}")
            if services:
                context_parts.append(f"Services: {services}")
            if audience:
                context_parts.append(f"Audience: {audience}")
            if location:
                context_parts.append(f"Location: {location}")
            context = "\n".join(context_parts) if context_parts else f"Business: {org_name or 'unknown'}"

            prompt = f"""Generate exactly 12 short search seed terms (2-5 words each) for a business with these characteristics:

{context}

Return ONLY a JSON array of 12 strings, no markdown, no preamble.
Mix angles: service-focused, problem-focused, location-qualified, and comparison queries.
Every term must be phrased as something a real customer would type into Google.
Example format: ["web design NYC", "affordable website for restaurants", "best web designer near me"]"""

            message = client.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=300,
                messages=[{"role": "user", "content": prompt}],
            )
            raw = message.content[0].text.strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1].replace("json", "", 1).strip()
            seeds = json.loads(raw)
            if isinstance(seeds, list) and seeds:
                return [str(s) for s in seeds[:12]]
        except Exception:
            pass  # fall through to string fallback

    return _build_seeds_fallback(services, audience, location)


def _build_seeds_fallback(services: str, audience: str, location: str) -> list[str]:
    loc   = location.strip()
    short = loc.replace("New York City", "NYC").replace("New York", "NYC")
    seeds = []

    for s in services.split(","):
        s = s.strip()
        if s:
            seeds.append(f"{s} {short}".strip())
            seeds.append(f"{s} help {short}".strip())

    for a in audience.split(","):
        a = a.strip()
        if a:
            seeds.append(f"help for {a} {short}".strip())
            seeds.append(f"{a} resources {short}".strip())

    first_service = services.split(",")[0].strip()
    if first_service:
        seeds.append(f"best {first_service} {short}".strip())
        seeds.append(f"{first_service} near me")

    seen   = set()
    unique = [s for s in seeds if s and not (s.lower() in seen or seen.add(s.lower()))]
    return unique[:12]


# ---------------------------------------------------------------------------
# GOOGLE AUTOCOMPLETE SCRAPER
# ---------------------------------------------------------------------------
def scrape_google_autocomplete(seed: str) -> list[str]:
    """
    Hit Google's public autocomplete endpoint for a seed term and
    a few natural variations. Returns raw suggestions — no filtering yet.
    """
    queries_to_try = [
        seed,
        f"how to get {seed}",
        f"where to find {seed}",
        f"what is {seed}",
    ]

    suggestions = []
    for q in queries_to_try:
        try:
            resp = requests.get(
                GOOGLE_AUTOCOMPLETE_URL,
                params={"client": "firefox", "q": q, "hl": "en"},
                headers=HEADERS_GOOGLE,
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code == 200:
                data = resp.json()
                # Google returns [query, [suggestion, ...], ...]
                if len(data) > 1 and isinstance(data[1], list):
                    suggestions.extend(data[1])
        except Exception:
            pass  # network hiccup — skip this variation, keep going
        time.sleep(0.4)  # be a polite scraper

    return suggestions


# ---------------------------------------------------------------------------
# REDDIT SCRAPER
# ---------------------------------------------------------------------------
def scrape_reddit(seed: str) -> list[str]:
    """
    Search Reddit for posts related to the seed term.
    Post titles are real questions written by real people in real situations.
    Returns post titles — no filtering yet.
    """
    try:
        resp = requests.get(
            REDDIT_SEARCH_URL,
            params={"q": seed, "sort": "relevance", "limit": 20, "type": "link"},
            headers=HEADERS_REDDIT,
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        return [
            post["data"]["title"]
            for post in data["data"]["children"]
            if post.get("data", {}).get("title")
        ]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# CLAUDE CLUSTERING
# ---------------------------------------------------------------------------
def cluster_with_claude(
    raw_queries: list[str],
    org_name: str,
    services: str,
    audience: str,
    location: str,
    categories: list[str],
    keys: Keys,
) -> dict:
    """
    Send the raw scraped queries to Claude and ask it to cluster,
    deduplicate, and prioritize by intent.
    """
    if not keys.anthropic:
        return {"error": "Anthropic API key is not set."}

    client = Anthropic(api_key=keys.anthropic, timeout=45.0)
    prompt = build_discovery_prompt(raw_queries, org_name, services, audience, location, categories)

    try:
        message = client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=1000,
            system=DISCOVERY_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as e:
        return {"error": f"Claude clustering failed: {e}"}

    try:
        raw = message.content[0].text.strip()
    except (IndexError, AttributeError):
        return {"error": "Claude returned an empty response during clustering."}

    if raw.startswith("```"):
        raw = raw.split("```")[1].replace("json", "", 1).strip()

    try:
        parsed = json.loads(raw)
        parsed["error"] = None
        return parsed
    except json.JSONDecodeError:
        return {"error": "Claude returned invalid JSON during clustering.", "raw": raw}


# ---------------------------------------------------------------------------
# MAIN DISCOVERY PIPELINE
# ---------------------------------------------------------------------------
def discover_queries(
    org_name: str,
    services: str = "",
    audience: str = "",
    location: str = "",
    categories: list[str] = None,
    progress_callback=None,
    keys: Keys = None,
) -> dict:
    """
    Full pipeline:
      1. Build seed terms from org context.
      2. Scrape Google autocomplete for each seed.
      3. Scrape Reddit for each seed.
      4. Deduplicate the raw pile.
      5. Ask Claude to cluster and prioritize.

    progress_callback: optional callable(message: str) for UI updates.
    Returns: {<category keys>, error, raw_count, seeds_used}
    """
    if categories is None:
        categories = ["awareness", "consideration", "evaluation", "decision"]
    def progress(msg):
        if progress_callback:
            progress_callback(msg)

    seeds = build_seeds(services, audience, location, keys, org_name=org_name)
    if not seeds:
        return {"error": "Could not build seeds. Check your services and audience inputs."}

    progress(f"Built {len(seeds)} search terms. Scraping Google...")

    raw_queries = []

    # Google autocomplete
    for i, seed in enumerate(seeds):
        suggestions = scrape_google_autocomplete(seed)
        raw_queries.extend(suggestions)
        progress(f"Google: {i + 1}/{len(seeds)} seeds scraped ({len(raw_queries)} suggestions so far)...")

    progress("Scraping Reddit for real community questions...")

    # Reddit — use first 3 seeds to keep it focused
    for seed in seeds[:3]:
        titles = scrape_reddit(seed)
        raw_queries.extend(titles)
        time.sleep(0.5)

    # Deduplicate while tracking how many times each query appeared across seeds
    _counts = Counter(q.strip().lower() for q in raw_queries if q.strip())
    seen    = set()
    unique  = []
    for q in raw_queries:
        q = q.strip()
        if q and q.lower() not in seen:
            seen.add(q.lower())
            unique.append(q)
    unique_counts = {q: _counts[q.lower()] for q in unique}

    raw_count = len(unique)
    progress(f"Collected {raw_count} real queries. Asking Claude to organize them...")

    if raw_count == 0:
        return {"error": "No queries found. Try broader service or audience terms."}

    # Claude clustering
    clustered = cluster_with_claude(unique, org_name, services, audience, location, categories, keys)
    clustered["raw_count"]  = raw_count
    clustered["seeds_used"] = seeds
    clustered["_freq"]      = unique_counts
    return clustered
