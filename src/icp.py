"""Katie Chen's UGC Growth Agency Ideal Customer Profile (ICP) rules and matchers.

Encodes target segments, US geography detection, key decision-maker titles,
growth-hiring signals, and hard exclusions (pure B2B enterprise, pre-revenue,
competitors, and past clients) without ever fabricating evidence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

# Target ICP summary injected into Gemini system instructions
KATIE_ICP_SUMMARY = """
KATIE CHEN'S UGC GROWTH AGENCY — IDEAL CUSTOMER PROFILE (ICP)
- Geography: US-based companies (confirm US HQ/operations where evidence exists; do not guess).
- Business Model: B2C / consumer-facing companies.
- Revenue & Budget Floor: Ideal >$30,000/month revenue (hard minimum >$20,000/month) capable of affording UGC campaigns starting at $5,000.
  - IMPORTANT: Product unit pricing is IRRELEVANT as long as total revenue scale / traction supports $5,000+ UGC campaigns (a $5/mo high-volume app or $18 CPG product can be a great fit).
  - NEVER fabricate revenue or MRR figures; distinguish confirmed traction/monetization evidence from hypotheses.
- Primary Targets (Tier 1): Funded consumer tech startups — consumer AI products, mobile apps, EdTech, productivity, social, and wellness apps — especially backed by Y Combinator, a16z Speedrun, or comparable top consumer accelerators.
- Secondary Targets (Tier 2): DTC and CPG consumer brands scaling customer acquisition via organic short-form video (TikTok, Instagram Reels, YouTube Shorts).
- Key Decision-Makers (Priority Order): Founders / Co-Founders, CEOs, CMOs, Heads of Marketing, Heads of GTM, Heads or VPs of Growth.
- High-Value Buying Signals:
  1. Recent funding (accelerator batch, seed/Series A — NEVER sole proof of budget on its own).
  2. Product launches (only describe as "recent" when dated evidence establishes recency).
  3. Growth-related hiring (open roles in growth, marketing, social, creator, UGC, GTM, community, paid acquisition).
  4. Creative fatigue or paid-social scaling signals (e.g., active Meta/TikTok ad pixels or heavy paid-social reliance).
  5. Clear opportunity to scale organic short-form distribution and conversions without hiring a full internal creator team.
- Hard Exclusions (flag icp_excluded=true and explain clearly):
  1. Pure B2B enterprise businesses (enterprise SaaS, DevOps/infrastructure, B2B compliance/security, wholesale/industrial with no consumer user).
  2. Pre-revenue startups (waitlist-only, unlaunched stealth, or explicitly pre-revenue with no live product/monetization).
  3. Competitors (other UGC agencies, influencer marketing agencies, creator production studios/marketplaces selling UGC agency services).
  4. Past clients (explicitly supplied on the exclusion list).
""".strip()

# Priority ranking for decision-maker titles (lower number = higher priority)
DECISION_MAKER_TITLE_PATTERNS: list[tuple[int, str, re.Pattern[str]]] = [
    (1, "Co-Founder / Founder", re.compile(r"\b(?:co[\s-]?founder|founder)\b", re.I)),
    (2, "CEO", re.compile(r"\b(?:ceo|chief executive officer)\b", re.I)),
    (3, "CMO", re.compile(r"\b(?:cmo|chief marketing officer)\b", re.I)),
    (4, "Head of Growth / VP of Growth", re.compile(r"\b(?:head|vp|vice president|director)\s+of\s+growth\b|\bgrowth\s+lead\b", re.I)),
    (5, "Head of Marketing / VP Marketing", re.compile(r"\b(?:head|vp|vice president|director)\s+of\s+marketing\b|\bmarketing\s+lead\b", re.I)),
    (6, "Head of GTM / VP GTM", re.compile(r"\b(?:head|vp|vice president|director)\s+of\s+(?:gtm|go[\s-]to[\s-]market)\b|\bgtm\s+lead\b", re.I)),
    (7, "Brand / Social / Creator Lead", re.compile(r"\b(?:head|director|lead|manager)\s+of\s+(?:brand|social|content|creator|community|influencer|ugc)\b", re.I)),
]

# Growth-related hiring keywords for YC jobs & website /careers pages
GROWTH_HIRING_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b(?:growth|marketing|gtm|go[\s-]to[\s-]market)\b", re.I),
    re.compile(r"\b(?:ugc|creator|influencer|ambassador|affiliate)\b", re.I),
    re.compile(r"\b(?:tiktok|reels|short[\s-]?form|social\s+media|content\s+(?:creator|strategist|lead|marketing))\b", re.I),
    re.compile(r"\b(?:performance\s+marketing|paid\s+(?:social|acquisition|media)|user\s+acquisition|demand\s+gen)\b", re.I),
    re.compile(r"\b(?:brand\s+marketing|community\s+(?:manager|lead)|consumer\s+marketing)\b", re.I),
]

# Primary ICP vertical keywords (Consumer Tech / Apps / AI / EdTech / Productivity / Social / Wellness)
PRIMARY_ICP_KEYWORDS: tuple[str, ...] = (
    "consumer ai",
    "mobile app",
    "ios app",
    "android app",
    "app store",
    "google play",
    "edtech",
    "language learning",
    "study app",
    "tutor",
    "productivity",
    "note-taking",
    "calendar app",
    "habit tracker",
    "social app",
    "dating app",
    "community app",
    "wellness",
    "fitness app",
    "mental health",
    "meditation",
    "sleep app",
    "nutrition app",
    "consumer tech",
    "consumer software",
    "consumer app",
    "b2c",
    "personal finance",
    "photo editor",
    "video editor",
    "ai companion",
    "ai avatar",
    "gaming",
)

# Secondary ICP vertical keywords (DTC & CPG brands)
SECONDARY_ICP_KEYWORDS: tuple[str, ...] = (
    "dtc",
    "direct-to-consumer",
    "direct to consumer",
    "cpg",
    "consumer packaged goods",
    "skincare",
    "beauty",
    "cosmetics",
    "haircare",
    "supplements",
    "vitamins",
    "protein",
    "beverage",
    "snacks",
    "coffee",
    "matcha",
    "apparel",
    "activewear",
    "athleisure",
    "footwear",
    "jewelry",
    "pet food",
    "home goods",
    "fragrance",
    "shop now",
    "add to cart",
    "free shipping",
    "subscribe & save",
    "subscribe and save",
)

# Accelerator signals
ACCELERATOR_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Y Combinator", re.compile(r"\b(?:y\s*combinator|yc\s*[wsfx]\d{2}|backed\s+by\s+yc)\b", re.I)),
    ("a16z Speedrun", re.compile(r"\b(?:a16z\s+speedrun|speedrun\s+by\s+a16z|andreessen\s+horowitz\s+speedrun)\b", re.I)),
    ("Techstars", re.compile(r"\btechstars\b", re.I)),
    ("Antler", re.compile(r"\bantler\b", re.I)),
]

# Competitor detection (other UGC / creator / influencer agencies)
COMPETITOR_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b(?:ugc\s+(?:agency|studio|platform|marketplace|network|creators?\s+agency))\b", re.I),
    re.compile(r"\b(?:influencer\s+(?:marketing\s+)?agency|creator\s+(?:marketing\s+)?agency)\b", re.I),
    re.compile(r"\b(?:short[\s-]?form\s+(?:video\s+|content\s+)?agency|tiktok\s+(?:growth\s+|marketing\s+)?agency)\b", re.I),
    re.compile(r"\b(?:hire\s+ugc\s+creators|connect\s+brands\s+with\s+ugc\s+creators|done[\s-]for[\s-]you\s+ugc)\b", re.I),
]

# Pure B2B enterprise exclusion indicators (only trigger exclusion when NO genuine consumer/B2C signals exist)
PURE_B2B_ENTERPRISE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b(?:soc\s*2|iso\s*27001|hipaa\s+compliance\s+for\s+enterprises|enterprise\s+sso|saml\s+sso)\b", re.I),
    re.compile(r"\b(?:kubernetes|devops|ci/cd|observability(?:\s+platform)?|cloud\s+observability|apm|log\s+management|infrastructure\s+monitoring|data\s+warehouse|etl\s+pipeline|api\s+gateway)\b", re.I),
    re.compile(r"\b(?:enterprise\s+erp|procurement\s+platform|supply\s+chain\s+logistics|b2b\s+wholesale|freight\s+brokerage)\b", re.I),
    re.compile(r"\b(?:revenue\s+operations|revops|sales\s+enablement|b2b\s+saas\s+for\s+enterprise|contact\s+sales\s+for\s+enterprise)\b", re.I),
    re.compile(r"\b(?:endpoint\s+security|cloud\s+infrastructure|siem|zero[\s-]trust|developer\s+infrastructure|developerapplication|security\s+monitoring)\b", re.I),
]

# Genuine B2C consumer signals (note: an App Store link alone does NOT make a DevOps/B2B tool consumer!)
CONSUMER_COUNTER_SIGNALS: list[re.Pattern[str]] = [
    re.compile(r"\b(?:b2c|consumer\s+(?:app|brand|product|ai|goods)|for\s+consumers)\b", re.I),
    re.compile(r"\b(?:add\s+to\s+cart|shop\s+now|free\s+shipping|skincare|beauty|wellness|fitness|meditation|sleep\s+stories|students|learners|personal\s+use)\b", re.I),
    re.compile(r"\b(?:daily\s+habits|meal\s+plan|dating\s+app|language\s+learning|runners|cyclists)\b", re.I),
]

# Pre-revenue / unlaunched signals
PRE_REVENUE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b(?:join\s+(?:the\s+)?waitlist|coming\s+soon|launching\s+soon|early\s+access\s+only)\b", re.I),
    re.compile(r"\b(?:pre[\s-]?revenue|stealth\s+mode|under\s+construction|private\s+alpha)\b", re.I),
]

LIVE_PRODUCT_COUNTER_SIGNALS: list[re.Pattern[str]] = [
    re.compile(r"\b(?:add\s+to\s+cart|buy\s+now|shop\s+now|checkout|start\s+free\s+trial|pricing|subscribe)\b", re.I),
    re.compile(r"\b(?:download\s+on\s+the\s+app\s+store|get\s+it\s+on\s+google\s+play|apps\.apple\.com|play\.google\.com)\b", re.I),
    re.compile(r"\$\s*\d+(?:\.\d{2})?\s*(?:/\s*(?:mo|month|yr|year)|per\s+month)?", re.I),
]

# US geography patterns
US_LOCATION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b(?:united\s+states|u\.s\.a\.|u\.s\.|\busa\b)\b", re.I),
    re.compile(
        r"\b(?:san\s+francisco|new\s+york|nyc|los\s+angeles|austin|seattle|boston|chicago|miami|denver|atlanta|palo\s+alto|mountain\s+view|brooklyn|santa\s+monica|venice,\s*ca|menlo\s+park|oakland|san\s+diego)\b",
        re.I,
    ),
    re.compile(
        r",\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\b"
    ),
]

NON_US_COUNTRY_PATTERNS: list[re.Pattern[str]] = [
    re.compile(
        r"\b(?:united\s+kingdom|london,\s*uk|berlin,\s*germany|paris,\s*france|toronto,\s*canada|vancouver,\s*canada|sydney,\s*australia|melbourne,\s*australia|singapore|bangalore|bengaluru|mumbai|tel\s+aviv|amsterdam|stockholm|dublin,\s*ireland|zurich|madrid|tokyo|seoul)\b",
        re.I,
    ),
]


@dataclass
class IcpPrecheckResult:
    """Deterministic pre-check assessment derived strictly from collected evidence."""

    icp_tier: str
    icp_excluded: bool
    exclusion_reason: str
    us_based_status: str  # confirmed_us | non_us | unknown
    accelerators_detected: list[str]
    matched_verticals: list[str]


def is_growth_hiring_role(title: str, role_category: str = "", description: str = "") -> bool:
    """Return True if a job title or category signals marketing/growth/creator hiring."""
    text = f"{title} {role_category}".strip()
    if any(p.search(text) for p in GROWTH_HIRING_PATTERNS):
        return True
    if description:
        desc_head = description[:600]
        if re.search(r"\b(?:tiktok|ugc|creator\s+partnerships|short[\s-]?form\s+video|paid\s+social|user\s+acquisition)\b", desc_head, re.I):
            return True
    return False


def rank_decision_maker_title(title: str) -> int:
    """Return priority rank (1=highest) or 99 if not a target decision-maker title."""
    if not title:
        return 99
    for priority, _label, pattern in DECISION_MAKER_TITLE_PATTERNS:
        if pattern.search(title):
            return priority
    return 99


def detect_us_based_status(location_text: str, website_text: str = "") -> str:
    """Determine whether evidence confirms US location, non-US location, or unknown."""
    loc = (location_text or "").strip()
    if loc:
        if any(p.search(loc) for p in US_LOCATION_PATTERNS):
            return "confirmed_us"
        if any(p.search(loc) for p in NON_US_COUNTRY_PATTERNS):
            return "non_us"

    combined = (website_text or "")[:15000]
    if combined:
        if any(p.search(combined) for p in US_LOCATION_PATTERNS):
            return "confirmed_us"
        if any(p.search(combined) for p in NON_US_COUNTRY_PATTERNS):
            return "non_us"
    return "unknown"


def evaluate_icp_precheck(
    *,
    company_name: str,
    domain: str,
    industry_hint: str,
    location_hint: str,
    combined_text: str,
    excluded_companies: Iterable[str] = (),
    has_live_product_signals: bool = False,
) -> IcpPrecheckResult:
    """Run deterministic ICP tiering and hard-exclusion checks on gathered evidence."""
    from src.utils import extract_root_domain, normalize_company_name

    norm_name = normalize_company_name(company_name)
    norm_domain = extract_root_domain(domain)

    # 1. Past clients / explicit exclusion list
    for raw_excl in excluded_companies:
        excl = (raw_excl or "").strip()
        if not excl:
            continue
        excl_domain = extract_root_domain(excl) if "." in excl else ""
        excl_name = normalize_company_name(excl)
        if (norm_domain and excl_domain and norm_domain == excl_domain) or (
            norm_name and excl_name and norm_name == excl_name
        ):
            return IcpPrecheckResult(
                icp_tier="Excluded",
                icp_excluded=True,
                exclusion_reason=f"Listed in excluded companies / past clients ({excl})",
                us_based_status=detect_us_based_status(location_hint, combined_text),
                accelerators_detected=[],
                matched_verticals=[],
            )

    text_lower = f"{industry_hint} {combined_text}".lower()
    us_status = detect_us_based_status(location_hint, combined_text)

    accelerators = [
        name for name, pattern in ACCELERATOR_PATTERNS if pattern.search(combined_text)
    ]

    matched_primary = [kw for kw in PRIMARY_ICP_KEYWORDS if kw in text_lower]
    matched_secondary = [kw for kw in SECONDARY_ICP_KEYWORDS if kw in text_lower]

    # 2. Competitor check (other UGC / creator / influencer agencies)
    competitor_hits = [p.pattern for p in COMPETITOR_PATTERNS if p.search(combined_text)]
    if competitor_hits:
        return IcpPrecheckResult(
            icp_tier="Excluded",
            icp_excluded=True,
            exclusion_reason="Competitor (UGC / creator / influencer marketing agency)",
            us_based_status=us_status,
            accelerators_detected=accelerators,
            matched_verticals=matched_primary[:3] or matched_secondary[:3],
        )

    # 3. Pure B2B enterprise check (requires strong enterprise B2B evidence AND no genuine consumer counter-signals)
    b2b_industry_explicit = bool(
        re.search(
            r"\b(?:b2b|enterprise\s+software|cloud\s+observability|developer\s+tools|developerapplication|devops|infrastructure|cybersecurity)\b",
            industry_hint or "",
            re.I,
        )
    )
    b2b_hits = sum(1 for p in PURE_B2B_ENTERPRISE_PATTERNS if p.search(combined_text))
    consumer_hits = sum(1 for p in CONSUMER_COUNTER_SIGNALS if p.search(combined_text))
    consumer_industry_explicit = bool(
        re.search(r"\b(?:consumer|b2c|dtc|cpg|edtech|wellness|social|gaming|beauty|food|beverage)\b", industry_hint or "", re.I)
    )

    if (
        (b2b_hits >= 2 and consumer_hits == 0 and not consumer_industry_explicit)
        or (b2b_industry_explicit and b2b_hits >= 1 and consumer_hits == 0 and not consumer_industry_explicit)
    ):
        return IcpPrecheckResult(
            icp_tier="Excluded",
            icp_excluded=True,
            exclusion_reason="Pure B2B enterprise business (outside B2C UGC ICP)",
            us_based_status=us_status,
            accelerators_detected=accelerators,
            matched_verticals=[],
        )

    # 4. Pre-revenue / waitlist-only check (only exclude if explicit waitlist/pre-revenue AND no live product/pricing signals)
    pre_rev_hits = sum(1 for p in PRE_REVENUE_PATTERNS if p.search(combined_text))
    live_hits = sum(1 for p in LIVE_PRODUCT_COUNTER_SIGNALS if p.search(combined_text))
    if pre_rev_hits >= 1 and live_hits == 0 and not has_live_product_signals:
        return IcpPrecheckResult(
            icp_tier="Excluded",
            icp_excluded=True,
            exclusion_reason="Pre-revenue / waitlist-only startup (no live monetized product evidence)",
            us_based_status=us_status,
            accelerators_detected=accelerators,
            matched_verticals=matched_primary[:3] or matched_secondary[:3],
        )

    # 5. Tier classification (DTC/CPG physical brands take Secondary unless clearly consumer tech/app)
    if matched_primary or (accelerators and (consumer_hits >= 1 or "consumer" in text_lower)):
        tier = "Primary (Consumer Tech / Accelerator)"
        verticals = list(dict.fromkeys(matched_primary[:5]))
    elif matched_secondary:
        tier = "Secondary (DTC / CPG)"
        verticals = list(dict.fromkeys(matched_secondary[:5]))
    else:
        tier = "Adjacent / Unclear"
        verticals = []

    return IcpPrecheckResult(
        icp_tier=tier,
        icp_excluded=False,
        exclusion_reason="",
        us_based_status=us_status,
        accelerators_detected=accelerators,
        matched_verticals=verticals,
    )
