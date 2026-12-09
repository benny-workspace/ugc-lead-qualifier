"""Upstream Apify scraper connectors (Scrape First -> Then Qualify).

Unified connectors for all 5 upstream Apify Actors:
1. michael.g/y-combinator-scraper   (YC companies, founders, socials, batch, location)
2. parsebird/yc-jobs-scraper        (YC Work at a Startup jobs -> verified growth-hiring signals)
3. memo23/crunchbase-scraper        (Crunchbase org profiles, funding rounds, investors, tech stack)
4. omkar-cloud/crunchbase-scraper   (Crunchbase search/profiles, funding stage, growth/heat scores)
5. maximedupre/product-hunt-scraper (Product Hunt dated launches, upvotes, ranks, makers, pricing)

Supports BOTH:
- Direct invocation via Apify SDK / ApifyClientAsync (when runUpstreamScrapers=true)
- Zero-cost ingestion of existing Apify Dataset IDs produced by the MCP connectors
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from src.icp import is_growth_hiring_role, rank_decision_maker_title
from src.models import (
    ActorInput,
    CompanyLead,
    ContactEmailRecord,
    FounderRecord,
    GrowthJobSignal,
    SocialLinkRecord,
)
from src.utils import (
    domain_to_display_name,
    extract_root_domain,
    normalize_company_name,
    normalize_url,
    redact_secrets,
)

YC_COMPANIES_ACTOR_ID = "michael.g/y-combinator-scraper"
YC_JOBS_ACTOR_ID = "parsebird/yc-jobs-scraper"
CRUNCHBASE_MEMO23_ACTOR_ID = "memo23/crunchbase-scraper"
CRUNCHBASE_OMKAR_ACTOR_ID = "omkar-cloud/crunchbase-scraper"
PRODUCT_HUNT_ACTOR_ID = "maximedupre/product-hunt-scraper"

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,12}$")

logger = logging.getLogger(__name__)


def _stringify_list(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        # Handles Crunchbase location / money / tag dicts cleanly
        for k in ("value", "name", "label", "formatted", "value_usd"):
            if value.get(k):
                return str(value[k]).strip()
        parts = [str(v).strip() for v in value.values() if isinstance(v, (str, int, float)) and str(v).strip()]
        return ", ".join(parts)
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for item in value:
            s = _stringify_list(item)
            if s and s not in parts:
                parts.append(s)
        return ", ".join(parts)
    return str(value).strip()


def _extract_string_list(value: Any, max_items: int = 15) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()][:max_items]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            s = _stringify_list(item)
            if s and s not in out:
                out.append(s)
            if len(out) >= max_items:
                break
        return out
    s = _stringify_list(value)
    return [s] if s else []


def _format_funding_amount(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)):
        if raw <= 0:
            return ""
        if raw >= 1_000_000_000:
            return f"${raw / 1_000_000_000:.2f}B"
        if raw >= 1_000_000:
            return f"${raw / 1_000_000:.1f}M"
        if raw >= 1_000:
            return f"${raw / 1_000:.0f}K"
        return f"${int(raw)}"
    if isinstance(raw, dict):
        usd = raw.get("value_usd") or raw.get("value")
        if isinstance(usd, (int, float)):
            return _format_funding_amount(usd)
        return _stringify_list(raw)
    return str(raw).strip()


def _normalize_employee_enum(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    text = str(raw).strip()
    # Crunchbase enum format like c_00011_00050 -> 11-50
    m = re.match(r"^c_0*(\d+)_0*(\d+)$", text, re.I)
    if m:
        return f"{int(m.group(1))}-{int(m.group(2))}"
    return text


def _parse_founders_list(raw_founders: Any, source_url: str = "", default_title: str = "Founder") -> list[FounderRecord]:
    founders: list[FounderRecord] = []
    if not raw_founders:
        return founders
    items = raw_founders if isinstance(raw_founders, list) else [raw_founders]
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("fullName") or item.get("full_name") or item.get("value") or "").strip()
            if not name or name.lower() in seen:
                continue
            title = str(item.get("title") or item.get("jobTitle") or item.get("job_title") or item.get("role") or default_title).strip()
            profile = normalize_url(
                str(
                    item.get("linkedinUrl")
                    or item.get("linkedin")
                    or item.get("linkedin_url")
                    or item.get("twitterUrl")
                    or item.get("twitter")
                    or item.get("url")
                    or ""
                )
            )
            seen.add(name.lower())
            founders.append(
                FounderRecord(
                    name=name,
                    title=title,
                    profile_url=profile,
                    source_url=source_url,
                )
            )
        elif isinstance(item, str) and item.strip():
            for part in [p.strip() for p in item.split(",") if p.strip()]:
                if part.lower() not in seen:
                    seen.add(part.lower())
                    founders.append(FounderRecord(name=part, title=default_title, source_url=source_url))
    return founders


def _parse_socials_from_dict(item: dict[str, Any], source_url: str = "") -> list[SocialLinkRecord]:
    socials: list[SocialLinkRecord] = []
    field_map = [
        ("twitterUrl", "X/Twitter"),
        ("twitter", "X/Twitter"),
        ("twitter_url", "X/Twitter"),
        ("linkedinUrl", "LinkedIn"),
        ("linkedin", "LinkedIn"),
        ("linkedin_url", "LinkedIn"),
        ("instagramUrl", "Instagram"),
        ("instagram", "Instagram"),
        ("tiktokUrl", "TikTok"),
        ("tiktok", "TikTok"),
        ("youtubeUrl", "YouTube"),
        ("youtube", "YouTube"),
        ("facebookUrl", "Facebook"),
        ("facebook", "Facebook"),
    ]
    seen_urls: set[str] = set()

    def _add(platform: str, raw_url: Any) -> None:
        if not isinstance(raw_url, str) or not raw_url.strip():
            return
        url = normalize_url(raw_url)
        if url and url not in seen_urls and "linkedin.com/in/" not in url.lower():
            seen_urls.add(url)
            socials.append(
                SocialLinkRecord(
                    platform=platform,
                    url=url,
                    source_url=source_url,
                    activity_verified=False,
                )
            )

    for key, platform in field_map:
        _add(platform, item.get(key))

    # Also support nested `socials` dict or list (omkar-cloud & memo23 Crunchbase outputs)
    nested = item.get("socials") or item.get("socialLinks")
    if isinstance(nested, dict):
        for k, v in nested.items():
            k_low = str(k).lower()
            if "tiktok" in k_low:
                _add("TikTok", v)
            elif "instagram" in k_low:
                _add("Instagram", v)
            elif "youtube" in k_low:
                _add("YouTube", v)
            elif "twitter" in k_low or k_low == "x":
                _add("X/Twitter", v)
            elif "linkedin" in k_low:
                _add("LinkedIn", v)
            elif "facebook" in k_low:
                _add("Facebook", v)
    elif isinstance(nested, list):
        for entry in nested:
            raw_u = entry.get("url") if isinstance(entry, dict) else entry
            if not isinstance(raw_u, str):
                continue
            low = raw_u.lower()
            if "tiktok.com" in low:
                _add("TikTok", raw_u)
            elif "instagram.com" in low:
                _add("Instagram", raw_u)
            elif "youtube.com" in low or "youtu.be" in low:
                _add("YouTube", raw_u)
            elif "twitter.com" in low or "x.com" in low:
                _add("X/Twitter", raw_u)
            elif "linkedin.com" in low:
                _add("LinkedIn", raw_u)
            elif "facebook.com" in low:
                _add("Facebook", raw_u)

    return socials


def parse_yc_company_item(item: dict[str, Any]) -> CompanyLead | None:
    """Convert one dataset record from michael.g/y-combinator-scraper into a CompanyLead."""
    name = str(item.get("name") or item.get("companyName") or item.get("company_name") or "").strip()
    website = normalize_url(str(item.get("website") or item.get("companyWebsite") or item.get("url_website") or ""))

    if not name and not website:
        return None
    if not name:
        name = domain_to_display_name(website)

    yc_url = normalize_url(str(item.get("url") or item.get("ycUrl") or ""))
    cb_url = normalize_url(str(item.get("crunchbaseUrl") or item.get("crunchbase_url") or ""))
    slug = str(item.get("slug") or item.get("companySlug") or "").strip().lower()
    batch = str(item.get("batch") or item.get("batchCode") or item.get("ycBatch") or "").strip()

    one_liner = str(item.get("oneLiner") or item.get("tagline") or "").strip()
    long_desc = str(item.get("longDescription") or item.get("description") or "").strip()
    description_hint = one_liner
    if long_desc and long_desc != one_liner:
        description_hint = f"{one_liner} — {long_desc[:500]}" if one_liner else long_desc[:600]

    industry_parts = [
        _stringify_list(item.get("industry")),
        _stringify_list(item.get("subindustry")),
        _stringify_list(item.get("industries")),
        _stringify_list(item.get("tags")),
    ]
    industry_hint = ", ".join(p for p in industry_parts if p)

    location_parts = [
        _stringify_list(item.get("location")),
        _stringify_list(item.get("regions")),
    ]
    location_hint = ", ".join(p for p in location_parts if p)

    funding_hint = f"Y Combinator {batch}".strip() if batch else ""
    team_size = str(item.get("teamSize") or item.get("team_size") or "").strip()

    founders = _parse_founders_list(item.get("founders"), source_url=yc_url)
    socials = _parse_socials_from_dict(item, source_url=yc_url)

    # Also capture embedded jobs if michael.g/y-combinator-scraper ran with scrapeOpenJobs=true
    growth_jobs: list[GrowthJobSignal] = []
    raw_jobs = item.get("jobs")
    if isinstance(raw_jobs, list):
        for job in raw_jobs:
            if not isinstance(job, dict):
                continue
            title = str(job.get("title") or "").strip()
            if not title:
                continue
            if is_growth_hiring_role(title, str(job.get("roleCategory") or ""), str(job.get("description") or "")):
                growth_jobs.append(
                    GrowthJobSignal(
                        title=title,
                        company_name=name,
                        company_slug=slug,
                        location=str(job.get("location") or "").strip(),
                        salary_range=str(job.get("salaryRange") or "").strip(),
                        job_url=normalize_url(str(job.get("url") or job.get("jobUrl") or yc_url)),
                        source="yc_scraper",
                        is_growth_role=True,
                    )
                )

    preserved: dict[str, Any] = {
        k: v for k, v in item.items() if isinstance(v, (str, int, float, bool)) and v != ""
    }

    return CompanyLead(
        company_name=name,
        website=website,
        normalized_domain=extract_root_domain(website),
        source="yc_scraper",
        yc_slug=slug,
        yc_profile_url=yc_url,
        yc_batch=batch,
        crunchbase_profile_url=cb_url,
        description_hint=description_hint,
        industry_hint=industry_hint,
        funding_hint=funding_hint,
        location_hint=location_hint,
        team_size_hint=team_size,
        known_founders=founders,
        open_growth_jobs=growth_jobs,
        known_socials=socials,
        original_fields=preserved,
    )


def parse_yc_job_item(item: dict[str, Any]) -> tuple[GrowthJobSignal | None, CompanyLead | None]:
    """Parse one record from parsebird/yc-jobs-scraper into a GrowthJobSignal and optional CompanyLead."""
    job_title = str(item.get("title") or item.get("jobTitle") or item.get("job_title") or "").strip()
    role_category = str(item.get("roleCategory") or item.get("roleSubcategory") or item.get("role") or "").strip()
    full_desc = str(item.get("fullDescription") or item.get("jobDescription") or "").strip()

    company_name = str(item.get("companyName") or item.get("company") or item.get("company_name") or "").strip()
    company_slug = str(item.get("companySlug") or item.get("slug") or "").strip().lower()
    website = normalize_url(str(item.get("website") or item.get("companyWebsite") or ""))

    if not company_name and website:
        company_name = domain_to_display_name(website)

    job_url = normalize_url(str(item.get("jobUrl") or item.get("applyUrl") or item.get("url") or ""))
    salary_range = str(item.get("salaryRange") or "").strip()
    if not salary_range and item.get("salaryMin"):
        cur = str(item.get("currency") or "USD")
        salary_range = f"{cur} {item.get('salaryMin')}-{item.get('salaryMax') or ''}".strip("-")

    is_growth = is_growth_hiring_role(job_title, role_category, full_desc) if job_title else False
    job_signal: GrowthJobSignal | None = None
    if job_title:
        job_signal = GrowthJobSignal(
            title=job_title,
            company_name=company_name,
            company_slug=company_slug,
            location=str(item.get("location") or "").strip(),
            salary_range=salary_range,
            job_url=job_url,
            source="yc_jobs",
            is_growth_role=is_growth,
        )

    lead: CompanyLead | None = None
    if company_name or website:
        yc_batch = str(item.get("ycBatch") or item.get("batch") or "").strip()
        one_liner = str(item.get("tagline") or item.get("oneLiner") or "").strip()
        company_desc = str(item.get("description") or "").strip()
        desc_hint = (
            f"{one_liner} — {company_desc[:400]}".strip(" —")
            if company_desc and company_desc != one_liner
            else (one_liner or company_desc[:500])
        )
        industry_hint = ", ".join(
            p for p in [_stringify_list(item.get("industry")), _stringify_list(item.get("industries"))] if p
        )
        founders = _parse_founders_list(item.get("founders"), source_url=job_url)

        preserved = {
            k: v
            for k, v in item.items()
            if isinstance(v, (str, int, float, bool)) and v != "" and k not in {"fullDescription"}
        }

        lead = CompanyLead(
            company_name=company_name or domain_to_display_name(website),
            website=website,
            normalized_domain=extract_root_domain(website),
            source="yc_jobs",
            yc_slug=company_slug,
            yc_batch=yc_batch,
            description_hint=desc_hint,
            industry_hint=industry_hint,
            funding_hint=f"Y Combinator {yc_batch}".strip() if yc_batch else "",
            location_hint=str(item.get("location") or "").strip(),
            team_size_hint=str(item.get("teamSize") or "").strip(),
            known_founders=founders,
            open_growth_jobs=[job_signal] if (job_signal and job_signal.is_growth_role) else [],
            original_fields=preserved,
        )

    return job_signal, lead


def _parse_crunchbase_common(item: dict[str, Any], *, source_label: str) -> CompanyLead | None:
    """Shared parser normalizing Crunchbase records from memo23 and omkar-cloud Actors."""
    name = str(
        item.get("name")
        or item.get("organizationName")
        or item.get("companyName")
        or item.get("company_name")
        or item.get("legal_name")
        or ""
    ).strip()
    website = normalize_url(
        str(item.get("website") or item.get("homepage_url") or item.get("websiteUrl") or item.get("domain") or "")
    )
    if not name and not website:
        return None
    if not name:
        name = domain_to_display_name(website)

    # Canonical Crunchbase URL (never invent; derive only from real permalink/link/url)
    cb_url = normalize_url(str(item.get("crunchbase_url") or item.get("crunchbaseUrl") or item.get("link") or ""))
    if not cb_url:
        raw_url = str(item.get("url") or "").strip()
        if "crunchbase.com" in raw_url.lower():
            cb_url = normalize_url(raw_url)
    if not cb_url:
        slug_raw = str(item.get("permalink") or item.get("alias") or item.get("id") or "").strip().strip("/")
        if slug_raw and " " not in slug_raw and "http" not in slug_raw.lower():
            if slug_raw.startswith("organization/"):
                cb_url = f"https://www.crunchbase.com/{slug_raw}"
            else:
                cb_url = f"https://www.crunchbase.com/organization/{slug_raw}"

    short_desc = str(item.get("shortDescription") or item.get("short_description") or "").strip()
    long_desc = str(item.get("description") or "").strip()
    description_hint = short_desc
    if long_desc and long_desc != short_desc:
        description_hint = f"{short_desc} — {long_desc[:450]}" if short_desc else long_desc[:550]

    industry_parts = [
        _stringify_list(item.get("categories")),
        _stringify_list(item.get("industryGroups")),
        _stringify_list(item.get("industries")),
        _stringify_list(item.get("industry")),
    ]
    # Deduplicate comma-separated tags cleanly
    seen_ind: list[str] = []
    for chunk in industry_parts:
        for tag in [t.strip() for t in chunk.split(",") if t.strip()]:
            if tag.lower() not in {x.lower() for x in seen_ind}:
                seen_ind.append(tag)
    industry_hint = ", ".join(seen_ind[:10])

    location_hint = _stringify_list(
        item.get("headquarters") or item.get("location") or item.get("hq") or ""
    )
    team_size = _normalize_employee_enum(
        item.get("numEmployeesEnum") or item.get("employeeCount") or item.get("headcount") or ""
    )

    # Funding evidence (strictly factual from Crunchbase fields)
    total_funding = _format_funding_amount(item.get("totalFunding") or item.get("total_funding") or item.get("total_funding_usd"))
    last_round = str(item.get("lastFundingType") or item.get("last_round_type") or item.get("funding_stage") or "").strip()
    last_funding_date = str(item.get("lastFundingAt") or item.get("last_funding_date") or "").strip()
    investors = _extract_string_list(item.get("investors"), max_items=10)

    # Also inspect fundingRounds list if present (memo23)
    raw_rounds = item.get("fundingRounds")
    if isinstance(raw_rounds, list) and raw_rounds:
        first_round = raw_rounds[0]
        if isinstance(first_round, dict):
            if not last_round:
                last_round = str(first_round.get("type") or first_round.get("investmentType") or first_round.get("round") or "").strip()
            if not last_funding_date:
                last_funding_date = str(first_round.get("announcedOn") or first_round.get("date") or "").strip()
            round_inv = _extract_string_list(first_round.get("investors") or first_round.get("leadInvestors"), max_items=6)
            for inv in round_inv:
                if inv not in investors:
                    investors.append(inv)

    funding_parts: list[str] = []
    if last_round:
        funding_parts.append(f"Last round: {last_round}")
    if total_funding:
        funding_parts.append(f"Total funding: {total_funding}")
    if last_funding_date:
        funding_parts.append(f"Last funding date: {last_funding_date}")
    if investors:
        funding_parts.append(f"Investors: {', '.join(investors[:5])}")
    funding_hint = " | ".join(funding_parts)

    # People: combine founders + executive leadership, filtering leadership to Katie's target roles
    founders = _parse_founders_list(item.get("founders"), source_url=cb_url, default_title="Founder")
    seen_people = {f.name.lower() for f in founders}
    for extra_key in ("leadership", "people"):
        extra_people = _parse_founders_list(item.get(extra_key), source_url=cb_url, default_title="")
        for person in extra_people:
            if person.name.lower() not in seen_people and rank_decision_maker_title(person.title) < 99:
                seen_people.add(person.name.lower())
                founders.append(person)
    founders.sort(key=lambda d: (rank_decision_maker_title(d.title), d.name.lower()))

    socials = _parse_socials_from_dict(item, source_url=cb_url)

    # Published email if provided by Crunchbase (ALWAYS not_checked, never guessed!)
    emails: list[ContactEmailRecord] = []
    raw_email = str(item.get("email") or item.get("contactEmail") or "").strip().lower()
    if raw_email and EMAIL_RE.match(raw_email):
        emails.append(
            ContactEmailRecord(
                email=raw_email,
                source_url=cb_url or source_label,
                email_verification_status="not_checked",
            )
        )

    tech_stack = _extract_string_list(item.get("techStack") or item.get("tech_stack"), max_items=15)

    preserved: dict[str, Any] = {}
    for k, v in item.items():
        if isinstance(v, (str, int, float, bool)) and v != "":
            preserved[k] = v
    if funding_hint and "funding_hint" not in preserved:
        preserved["crunchbase_funding_summary"] = funding_hint

    return CompanyLead(
        company_name=name,
        website=website,
        normalized_domain=extract_root_domain(website),
        source=source_label,
        crunchbase_profile_url=cb_url,
        last_funding_date=last_funding_date,
        investors_hint=investors,
        tech_stack_hints=tech_stack,
        description_hint=description_hint,
        industry_hint=industry_hint,
        funding_hint=funding_hint,
        location_hint=location_hint,
        team_size_hint=team_size,
        known_founders=founders,
        known_socials=socials,
        known_emails=emails,
        original_fields=preserved,
    )


def parse_crunchbase_memo23_item(item: dict[str, Any]) -> CompanyLead | None:
    """Convert one dataset record from memo23/crunchbase-scraper into a CompanyLead."""
    return _parse_crunchbase_common(item, source_label="crunchbase_memo23")


def parse_crunchbase_omkar_item(item: dict[str, Any]) -> CompanyLead | None:
    """Convert one dataset record from omkar-cloud/crunchbase-scraper into a CompanyLead."""
    return _parse_crunchbase_common(item, source_label="crunchbase_omkar")


def parse_product_hunt_item(item: dict[str, Any]) -> CompanyLead | None:
    """Convert one dataset record from maximedupre/product-hunt-scraper into a CompanyLead."""
    # Skip promoted ads automatically
    if item.get("isPromoted") is True:
        return None

    name = str(item.get("name") or item.get("productName") or "").strip()
    website = normalize_url(str(item.get("website") or item.get("resolvedWebsite") or ""))
    if not name and not website:
        return None
    if not name:
        name = domain_to_display_name(website)

    ph_url = normalize_url(str(item.get("productHuntUrl") or item.get("url") or ""))
    if ph_url and "producthunt.com" not in ph_url.lower():
        ph_url = ""

    tagline = str(item.get("tagline") or "").strip()
    description = str(item.get("description") or "").strip()
    desc_hint = f"{tagline} — {description[:450]}".strip(" —") if description and description != tagline else (tagline or description[:500])

    # Categories & topics
    ind_parts = [
        _stringify_list(item.get("categories")),
        _stringify_list(item.get("topics")),
        _stringify_list(item.get("topicsAndTags")),
    ]
    seen_tags: list[str] = []
    for chunk in ind_parts:
        for tag in [t.strip() for t in chunk.split(",") if t.strip()]:
            if tag.lower() not in {x.lower() for x in seen_tags}:
                seen_tags.append(tag)
    industry_hint = ", ".join(seen_tags[:10])

    # Verified dated launch evidence (allows grounded 'recent launch' personalization!)
    launch_date = str(item.get("launchDate") or item.get("featuredAt") or item.get("createdAt") or "").strip()
    if not launch_date and isinstance(item.get("launches"), list) and item["launches"]:
        first_launch = item["launches"][0]
        if isinstance(first_launch, dict):
            launch_date = str(first_launch.get("launchDate") or first_launch.get("date") or "").strip()

    raw_votes = item.get("upvoteCount") if item.get("upvoteCount") is not None else item.get("votes")
    try:
        upvotes = int(raw_votes) if raw_votes is not None and str(raw_votes).strip() != "" else 0
    except (TypeError, ValueError):
        upvotes = 0

    rank_parts: list[str] = []
    for key, label in (("dailyRank", "Daily"), ("weeklyRank", "Weekly"), ("monthlyRank", "Monthly"), ("yearlyRank", "Yearly")):
        val = item.get(key)
        if val not in (None, "", 0):
            rank_parts.append(f"#{val} {label}")
    ph_rank = ", ".join(rank_parts)

    pricing_type = str(item.get("pricingType") or "").strip()

    # Makers / team extraction (keep makers with titles & optional public emails strictly as not_checked)
    makers: list[FounderRecord] = []
    emails: list[ContactEmailRecord] = []
    seen_makers: set[str] = set()
    seen_emails: set[str] = set()
    raw_team = item.get("team") or item.get("makers")
    if isinstance(raw_team, list):
        for member in raw_team:
            if not isinstance(member, dict):
                continue
            m_name = str(member.get("name") or member.get("fullName") or "").strip()
            if not m_name or m_name.lower() in seen_makers:
                continue
            m_title = str(member.get("title") or member.get("headline") or member.get("role") or "Maker / Founder").strip()
            m_profile = normalize_url(
                str(
                    member.get("linkedinUrl")
                    or member.get("twitterUrl")
                    or member.get("xUrl")
                    or member.get("profileUrl")
                    or member.get("url")
                    or ""
                )
            )
            seen_makers.add(m_name.lower())
            makers.append(
                FounderRecord(
                    name=m_name,
                    title=m_title[:80],
                    profile_url=m_profile,
                    source_url=ph_url or "product_hunt",
                )
            )
            m_email = str(member.get("email") or "").strip().lower()
            if m_email and EMAIL_RE.match(m_email) and m_email not in seen_emails:
                seen_emails.add(m_email)
                emails.append(
                    ContactEmailRecord(
                        email=m_email,
                        source_url=str(member.get("website") or ph_url or "product_hunt"),
                        email_verification_status="not_checked",
                    )
                )
    makers.sort(key=lambda d: (rank_decision_maker_title(d.title), d.name.lower()))

    preserved: dict[str, Any] = {
        k: v for k, v in item.items() if isinstance(v, (str, int, float, bool)) and v != ""
    }

    return CompanyLead(
        company_name=name,
        website=website,
        normalized_domain=extract_root_domain(website),
        source="product_hunt",
        product_hunt_url=ph_url,
        product_hunt_launch_date=launch_date,
        product_hunt_upvotes=upvotes,
        product_hunt_rank=ph_rank,
        pricing_type_hint=pricing_type,
        description_hint=desc_hint,
        industry_hint=industry_hint,
        known_founders=makers,
        known_emails=emails,
        original_fields=preserved,
    )


def attach_growth_jobs_to_leads(
    leads: list[CompanyLead],
    jobs: list[GrowthJobSignal],
) -> int:
    """Cross-reference open growth/marketing jobs onto CompanyLead records.

    Matches by YC slug first, then normalized company name.
    Returns the total number of newly attached growth jobs.
    """
    growth_jobs = [j for j in jobs if j.is_growth_role]
    if not growth_jobs or not leads:
        return 0

    by_slug: dict[str, CompanyLead] = {}
    by_name: dict[str, CompanyLead] = {}
    for lead in leads:
        if lead.yc_slug:
            by_slug[lead.yc_slug.lower()] = lead
        norm = normalize_company_name(lead.company_name)
        if norm:
            by_name[norm] = lead

    matched_count = 0
    for job in growth_jobs:
        target: CompanyLead | None = None
        if job.company_slug and job.company_slug.lower() in by_slug:
            target = by_slug[job.company_slug.lower()]
        elif job.company_name:
            norm_job_co = normalize_company_name(job.company_name)
            if norm_job_co in by_name:
                target = by_name[norm_job_co]

        if target is None:
            continue

        existing_keys = {(g.title.lower(), g.job_url) for g in target.open_growth_jobs}
        key = (job.title.lower(), job.job_url)
        if key not in existing_keys:
            target.open_growth_jobs.append(job)
            matched_count += 1

    return matched_count


async def _fetch_dataset_items(dataset_id: str, limit: int = 500) -> list[dict[str, Any]]:
    """Fetch items from an Apify Dataset via ApifyClientAsync using APIFY_TOKEN."""
    token = os.getenv("APIFY_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            f"Cannot fetch Apify dataset '{dataset_id}' without APIFY_TOKEN environment variable."
        )
    from apify_client import ApifyClientAsync

    client = ApifyClientAsync(token=token)
    dataset_client = client.dataset(dataset_id)
    page = await dataset_client.list_items(limit=limit, clean=True)
    return list(page.items or [])


async def _call_upstream_actor(
    actor_id: str,
    run_input: dict[str, Any],
    timeout_secs: int = 180,
) -> list[dict[str, Any]]:
    """Invoke an upstream Apify Actor using Actor.call (cloud) or ApifyClientAsync (local)."""
    token = os.getenv("APIFY_TOKEN", "").strip()
    in_apify_cloud = bool(os.getenv("APIFY_IS_AT_HOME"))

    if in_apify_cloud:
        from apify import Actor

        run = await Actor.call(
            actor_id=actor_id,
            run_input=run_input,
            timeout_secs=timeout_secs,
        )
        if not run or not run.get("defaultDatasetId"):
            raise RuntimeError(f"Upstream Actor '{actor_id}' finished without a defaultDatasetId.")
        dataset = await Actor.open_dataset(id=run["defaultDatasetId"])
        data = await dataset.get_data(clean=True)
        return list(data.items or [])

    if not token:
        raise RuntimeError(
            f"Cannot call upstream Apify Actor '{actor_id}' locally without APIFY_TOKEN in environment."
        )

    from apify_client import ApifyClientAsync

    client = ApifyClientAsync(token=token)
    run = await client.actor(actor_id).call(
        run_input=run_input,
        timeout_secs=timeout_secs,
    )
    if not run or not run.get("defaultDatasetId"):
        raise RuntimeError(f"Upstream Actor '{actor_id}' did not return a dataset.")
    page = await client.dataset(run["defaultDatasetId"]).list_items(clean=True)
    return list(page.items or [])


async def load_upstream_data(
    actor_input: ActorInput,
    warnings: list[str],
    invoked_scrapers: list[str],
) -> tuple[list[CompanyLead], list[GrowthJobSignal]]:
    """Execute Stage 1 (Scrape First) or read existing MCP/Apify datasets across YC & Crunchbase.

    Supports all 4 upstream Actors:
    - michael.g/y-combinator-scraper
    - parsebird/yc-jobs-scraper
    - memo23/crunchbase-scraper
    - omkar-cloud/crunchbase-scraper
    """
    leads: list[CompanyLead] = []
    jobs: list[GrowthJobSignal] = []

    # --- 1A. Existing Apify Datasets (from MCP connectors or prior runs — $0 extra scraping cost) ---
    if actor_input.yc_companies_dataset_id.strip():
        ds_id = actor_input.yc_companies_dataset_id.strip()
        try:
            items = await _fetch_dataset_items(ds_id, limit=max(actor_input.max_companies * 3, 50))
            for item in items:
                lead = parse_yc_company_item(item)
                if lead:
                    leads.append(lead)
            logger.info("Loaded %d YC company leads from dataset %s", len(items), ds_id)
        except Exception as exc:
            msg = f"Failed to load ycCompaniesDatasetId '{ds_id}': {redact_secrets(str(exc))}"
            logger.warning(msg)
            warnings.append(msg)

    if actor_input.yc_jobs_dataset_id.strip():
        ds_id = actor_input.yc_jobs_dataset_id.strip()
        try:
            items = await _fetch_dataset_items(ds_id, limit=max(actor_input.yc_jobs_max_results, 100))
            for item in items:
                job, job_lead = parse_yc_job_item(item)
                if job and job.is_growth_role:
                    jobs.append(job)
                    if job_lead:
                        leads.append(job_lead)
            logger.info("Loaded %d growth jobs from dataset %s", len(jobs), ds_id)
        except Exception as exc:
            msg = f"Failed to load ycJobsDatasetId '{ds_id}': {redact_secrets(str(exc))}"
            logger.warning(msg)
            warnings.append(msg)

    if actor_input.crunchbase_memo23_dataset_id.strip():
        ds_id = actor_input.crunchbase_memo23_dataset_id.strip()
        try:
            items = await _fetch_dataset_items(ds_id, limit=max(actor_input.max_companies * 3, 50))
            for item in items:
                lead = parse_crunchbase_memo23_item(item)
                if lead:
                    leads.append(lead)
            logger.info("Loaded %d memo23 Crunchbase leads from dataset %s", len(items), ds_id)
        except Exception as exc:
            msg = f"Failed to load crunchbaseMemo23DatasetId '{ds_id}': {redact_secrets(str(exc))}"
            logger.warning(msg)
            warnings.append(msg)

    if actor_input.crunchbase_omkar_dataset_id.strip():
        ds_id = actor_input.crunchbase_omkar_dataset_id.strip()
        try:
            items = await _fetch_dataset_items(ds_id, limit=max(actor_input.max_companies * 3, 50))
            for item in items:
                lead = parse_crunchbase_omkar_item(item)
                if lead:
                    leads.append(lead)
            logger.info("Loaded %d omkar-cloud Crunchbase leads from dataset %s", len(items), ds_id)
        except Exception as exc:
            msg = f"Failed to load crunchbaseOmkarDatasetId '{ds_id}': {redact_secrets(str(exc))}"
            logger.warning(msg)
            warnings.append(msg)

    if actor_input.product_hunt_dataset_id.strip():
        ds_id = actor_input.product_hunt_dataset_id.strip()
        try:
            items = await _fetch_dataset_items(ds_id, limit=max(actor_input.max_companies * 3, 50))
            for item in items:
                lead = parse_product_hunt_item(item)
                if lead:
                    leads.append(lead)
            logger.info("Loaded %d Product Hunt leads from dataset %s", len(items), ds_id)
        except Exception as exc:
            msg = f"Failed to load productHuntDatasetId '{ds_id}': {redact_secrets(str(exc))}"
            logger.warning(msg)
            warnings.append(msg)

    # --- 1B. Optional Live Upstream Execution (skipped in dryRun to protect credits!) ---
    if actor_input.run_upstream_scrapers:
        if actor_input.dry_run:
            warnings.append(
                "dryRun=true: skipped live upstream Apify scraper calls "
                f"({YC_COMPANIES_ACTOR_ID}, {YC_JOBS_ACTOR_ID}, {CRUNCHBASE_MEMO23_ACTOR_ID}, "
                f"{CRUNCHBASE_OMKAR_ACTOR_ID}, {PRODUCT_HUNT_ACTOR_ID}) "
                "to preserve Apify credits."
            )
            return leads, jobs

        # 1) michael.g/y-combinator-scraper
        yc_urls = [u.strip() for u in actor_input.yc_directory_urls if u.strip()]
        if actor_input.run_yc_companies_scraper and yc_urls:
            companies_input = {
                "urls": yc_urls,
                "scrapeFounders": True,
                "scrapeOpenJobs": False,
                "maxCompanies": actor_input.yc_scraper_max_companies,
                "maxConcurrency": min(actor_input.max_concurrency, 3),
            }
            try:
                invoked_scrapers.append(YC_COMPANIES_ACTOR_ID)
                raw_companies = await _call_upstream_actor(YC_COMPANIES_ACTOR_ID, companies_input)
                for item in raw_companies:
                    lead = parse_yc_company_item(item)
                    if lead:
                        leads.append(lead)
                logger.info("Upstream %s returned %d companies", YC_COMPANIES_ACTOR_ID, len(raw_companies))
            except Exception as exc:
                msg = f"Upstream call to {YC_COMPANIES_ACTOR_ID} failed: {redact_secrets(str(exc))}"
                logger.warning(msg)
                warnings.append(msg)

        # 2) parsebird/yc-jobs-scraper
        if actor_input.run_yc_jobs_scraper:
            jobs_input: dict[str, Any] = {
                "keywords": actor_input.yc_jobs_keywords or ["growth", "marketing", "ugc", "social"],
                "roles": ["marketing"],
                "location": "United States",
                "includeDescription": False,
                "maxResults": actor_input.yc_jobs_max_results,
            }
            if actor_input.yc_jobs_batches:
                jobs_input["batches"] = actor_input.yc_jobs_batches

            try:
                invoked_scrapers.append(YC_JOBS_ACTOR_ID)
                raw_jobs = await _call_upstream_actor(YC_JOBS_ACTOR_ID, jobs_input)
                for item in raw_jobs:
                    job, job_lead = parse_yc_job_item(item)
                    if job and job.is_growth_role:
                        jobs.append(job)
                        if job_lead:
                            leads.append(job_lead)
                logger.info("Upstream %s returned %d jobs (%d growth roles)", YC_JOBS_ACTOR_ID, len(raw_jobs), len(jobs))
            except Exception as exc:
                msg = f"Upstream call to {YC_JOBS_ACTOR_ID} failed: {redact_secrets(str(exc))}"
                logger.warning(msg)
                warnings.append(msg)

        # 3) memo23/crunchbase-scraper
        memo23_urls = [u.strip() for u in actor_input.crunchbase_memo23_start_urls if u.strip()]
        if actor_input.run_crunchbase_memo23 and (memo23_urls or actor_input.crunchbase_memo23_funding_monitor):
            memo23_input: dict[str, Any] = {}
            if memo23_urls:
                memo23_input["startUrls"] = memo23_urls
            if actor_input.crunchbase_memo23_funding_monitor:
                memo23_input["fundingMonitor"] = True

            try:
                invoked_scrapers.append(CRUNCHBASE_MEMO23_ACTOR_ID)
                raw_cb_memo = await _call_upstream_actor(CRUNCHBASE_MEMO23_ACTOR_ID, memo23_input)
                for item in raw_cb_memo:
                    lead = parse_crunchbase_memo23_item(item)
                    if lead:
                        leads.append(lead)
                logger.info("Upstream %s returned %d Crunchbase records", CRUNCHBASE_MEMO23_ACTOR_ID, len(raw_cb_memo))
            except Exception as exc:
                msg = f"Upstream call to {CRUNCHBASE_MEMO23_ACTOR_ID} failed: {redact_secrets(str(exc))}"
                logger.warning(msg)
                warnings.append(msg)

        # 4) omkar-cloud/crunchbase-scraper
        omkar_companies = [c.strip() for c in actor_input.crunchbase_omkar_companies if c.strip()]
        omkar_industries = [i.strip() for i in actor_input.crunchbase_omkar_industries if i.strip()]
        omkar_locations = [l.strip() for l in actor_input.crunchbase_omkar_locations if l.strip()]
        if actor_input.run_crunchbase_omkar and (omkar_companies or omkar_industries):
            omkar_input: dict[str, Any] = {
                "maxItems": actor_input.crunchbase_omkar_max_items,
                "fullCompanyProfiles": actor_input.crunchbase_omkar_full_profiles,
            }
            if omkar_companies:
                omkar_input["companies"] = omkar_companies
            else:
                if omkar_industries:
                    omkar_input["industries"] = omkar_industries
                if omkar_locations:
                    omkar_input["locations"] = omkar_locations

            try:
                invoked_scrapers.append(CRUNCHBASE_OMKAR_ACTOR_ID)
                raw_cb_omkar = await _call_upstream_actor(CRUNCHBASE_OMKAR_ACTOR_ID, omkar_input)
                for item in raw_cb_omkar:
                    lead = parse_crunchbase_omkar_item(item)
                    if lead:
                        leads.append(lead)
                logger.info("Upstream %s returned %d Crunchbase records", CRUNCHBASE_OMKAR_ACTOR_ID, len(raw_cb_omkar))
            except Exception as exc:
                msg = f"Upstream call to {CRUNCHBASE_OMKAR_ACTOR_ID} failed: {redact_secrets(str(exc))}"
                logger.warning(msg)
                warnings.append(msg)

        # 5) maximedupre/product-hunt-scraper
        if actor_input.run_product_hunt:
            ph_input: dict[str, Any] = {
                "target": actor_input.product_hunt_target or "weekly",
                "maxResults": actor_input.product_hunt_max_results,
                "shouldIncludeTeam": actor_input.product_hunt_include_team,
                "maxTeamMembersPerProduct": 5,
                "shouldIncludeMakerEmails": actor_input.product_hunt_include_maker_emails,
                "shouldIncludeLaunches": False,
                "shouldIncludeComments": False,
                "resolveWebsites": True,
                "shouldIncludePromotedListings": False,
                "shouldScrapeOnlyFeaturedLaunches": actor_input.product_hunt_only_featured,
            }
            if actor_input.product_hunt_start_date.strip():
                ph_input["startDate"] = actor_input.product_hunt_start_date.strip()
            if actor_input.product_hunt_end_date.strip():
                ph_input["endDate"] = actor_input.product_hunt_end_date.strip()
            ph_urls = [u.strip() for u in actor_input.product_hunt_page_urls if u.strip()]
            if ph_urls:
                ph_input["pageUrls"] = ph_urls

            try:
                invoked_scrapers.append(PRODUCT_HUNT_ACTOR_ID)
                raw_ph = await _call_upstream_actor(PRODUCT_HUNT_ACTOR_ID, ph_input)
                for item in raw_ph:
                    lead = parse_product_hunt_item(item)
                    if lead:
                        leads.append(lead)
                logger.info("Upstream %s returned %d Product Hunt launches", PRODUCT_HUNT_ACTOR_ID, len(raw_ph))
            except Exception as exc:
                msg = f"Upstream call to {PRODUCT_HUNT_ACTOR_ID} failed: {redact_secrets(str(exc))}"
                logger.warning(msg)
                warnings.append(msg)

    return leads, jobs


# Backwards-compatible alias
load_upstream_yc_data = load_upstream_data
