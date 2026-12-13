"""Upstream Apify scraper connectors (Scrape First -> Then Qualify).

Unified connectors for all 5 upstream Apify Actors:
1. michael.g/y-combinator-scraper   (YC companies, founders, socials, batch, location)
2. parsebird/yc-jobs-scraper        (YC Work at a Startup jobs -> verified growth-hiring signals)
3. memo23/crunchbase-scraper        (Crunchbase org profiles, funding rounds, investors, tech stack)
4. omkar-cloud/crunchbase-scraper   (Crunchbase search/profiles, funding stage, growth/heat scores)
5. maximedupre/product-hunt-scraper (Product Hunt dated launches, upvotes, ranks, makers, pricing)

Supports BOTH:
- Direct invocation via ApifyClientAsync (when runUpstreamScrapers=true)
- Zero-cost ingestion of existing Apify Dataset IDs produced by the MCP connectors
"""

from __future__ import annotations

from contextvars import ContextVar
import inspect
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
    cb_url = normalize_url(
        str(item.get("crunchbaseUrl") or item.get("crunchbase_url") or item.get("company_crunchbase") or "")
    )
    slug = str(item.get("slug") or item.get("companySlug") or "").strip().lower()
    if not slug and yc_url and "/companies/" in yc_url:
        slug = yc_url.rstrip("/").rsplit("/companies/", 1)[-1].split("/", 1)[0].strip().lower()
    batch = str(item.get("batch") or item.get("batchCode") or item.get("ycBatch") or "").strip()

    one_liner = str(item.get("oneLiner") or item.get("short_description") or item.get("tagline") or "").strip()
    long_desc = str(item.get("longDescription") or item.get("long_description") or item.get("description") or "").strip()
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
        _stringify_list(item.get("company_location")),
        _stringify_list(item.get("regions")),
    ]
    location_hint = ", ".join(p for p in dict.fromkeys(p for p in location_parts if p))

    funding_hint = f"Y Combinator {batch}".strip() if batch else ""
    team_size = str(item.get("teamSize") or item.get("team_size") or "").strip()

    founders = _parse_founders_list(item.get("founders"), source_url=yc_url)
    # Extract publicly listed founder/company emails if present (never guessed, status defaults to not_checked)
    known_emails: list[ContactEmailRecord] = []
    seen_emails: set[str] = set()
    raw_founders = item.get("founders")
    if isinstance(raw_founders, list):
        for f in raw_founders:
            if not isinstance(f, dict):
                continue
            em_obj = f.get("emails")
            em_val = ""
            if isinstance(em_obj, dict) and em_obj.get("email"):
                em_val = str(em_obj["email"]).strip().lower()
            elif isinstance(f.get("email"), str):
                em_val = f["email"].strip().lower()
            if em_val and EMAIL_RE.match(em_val) and em_val not in seen_emails:
                seen_emails.add(em_val)
                known_emails.append(
                    ContactEmailRecord(
                        email=em_val,
                        source_url=yc_url or "yc_scraper",
                        email_verification_status="not_checked",
                    )
                )

    social_dict = dict(item)
    for src_k, dst_k in (("company_linkedin", "linkedinUrl"), ("company_x", "twitterUrl"), ("company_facebook", "facebookUrl")):
        if item.get(src_k) and not social_dict.get(dst_k):
            social_dict[dst_k] = item[src_k]
    socials = _parse_socials_from_dict(social_dict, source_url=yc_url)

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
        known_emails=known_emails,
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
        _stringify_list(item.get("industry_groups")),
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
    if not location_hint:
        hq_parts = [
            str(item.get("hq_city") or "").strip(),
            str(item.get("hq_region") or "").strip(),
            str(item.get("hq_country") or "").strip(),
        ]
        location_hint = ", ".join(p for p in hq_parts if p)

    team_size = _normalize_employee_enum(
        item.get("numEmployeesEnum") or item.get("employeeCount") or item.get("employee_range") or item.get("headcount") or ""
    )

    # Funding evidence (strictly factual from Crunchbase fields)
    total_funding = _format_funding_amount(item.get("totalFunding") or item.get("total_funding") or item.get("total_funding_usd"))
    last_round = str(
        item.get("lastFundingType") or item.get("last_round_type") or item.get("funding_last_round_type") or item.get("funding_stage") or ""
    ).strip()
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

    # People: combine founders + omkar founder_names/founder_links + executive leadership
    founders = _parse_founders_list(item.get("founders"), source_url=cb_url, default_title="Founder")
    seen_people = {f.name.lower() for f in founders}
    if item.get("founder_names"):
        f_names = _extract_string_list(item.get("founder_names"), max_items=10)
        f_links = _extract_string_list(item.get("founder_links"), max_items=10)
        for idx, fname in enumerate(f_names):
            if fname.lower() in seen_people:
                continue
            seen_people.add(fname.lower())
            profile = normalize_url(f_links[idx]) if idx < len(f_links) else ""
            founders.append(
                FounderRecord(
                    name=fname,
                    title="Founder",
                    profile_url=profile,
                    source_url=cb_url or source_label,
                )
            )
    for extra_key in ("leadership", "people"):
        extra_people = _parse_founders_list(item.get(extra_key), source_url=cb_url, default_title="")
        for person in extra_people:
            if person.name.lower() not in seen_people and rank_decision_maker_title(person.title) < 99:
                seen_people.add(person.name.lower())
                founders.append(person)
    founders.sort(key=lambda d: (rank_decision_maker_title(d.title), d.name.lower()))

    social_dict = dict(item)
    for src_k, dst_k in (
        ("website_tiktoks", "tiktokUrl"),
        ("website_instagrams", "instagramUrl"),
        ("website_youtubes", "youtubeUrl"),
        ("website_twitters", "twitterUrl"),
        ("website_linkedins", "linkedinUrl"),
        ("website_facebooks", "facebookUrl"),
    ):
        if item.get(src_k) and not social_dict.get(dst_k):
            first_social = _extract_string_list(item.get(src_k), max_items=1)
            if first_social:
                social_dict[dst_k] = first_social[0]
    socials = _parse_socials_from_dict(social_dict, source_url=cb_url)

    # Published emails if provided by Crunchbase (ALWAYS not_checked, never guessed!)
    emails: list[ContactEmailRecord] = []
    seen_emails: set[str] = set()
    for raw_em in (
        [str(item.get("email") or ""), str(item.get("contactEmail") or "")]
        + _extract_string_list(item.get("website_emails"), max_items=5)
    ):
        cleaned = raw_em.strip().lower()
        if cleaned and EMAIL_RE.match(cleaned) and cleaned not in seen_emails:
            seen_emails.add(cleaned)
            emails.append(
                ContactEmailRecord(
                    email=cleaned,
                    source_url=website or cb_url or source_label,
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
    by_name: dict[str, CompanyLead | None] = {}
    for lead in leads:
        if lead.yc_slug:
            by_slug[lead.yc_slug.lower()] = lead
        norm = normalize_company_name(lead.company_name)
        if norm:
            by_name[norm] = None if norm in by_name else lead

    matched_count = 0
    for job in growth_jobs:
        target: CompanyLead | None = None
        if job.company_slug and job.company_slug.lower() in by_slug:
            target = by_slug[job.company_slug.lower()]
        elif job.company_name:
            norm_job_co = normalize_company_name(job.company_name)
            if norm_job_co in by_name:
                target = by_name[norm_job_co]
                if target and job.company_slug and target.yc_slug:
                    continue  # conflicting slugs

        if target is None:
            continue

        existing_keys = {(g.title.lower(), g.job_url) for g in target.open_growth_jobs}
        key = (job.title.lower(), job.job_url)
        if key not in existing_keys:
            target.open_growth_jobs.append(job)
            matched_count += 1

    return matched_count


_APIFY_FAILOVER_TYPES: frozenset[str] = frozenset({
    "monthly-usage-hard-limit-exceeded",
    "user-or-token-not-found",
    "token-not-found",
    "rate-limit-exceeded",
    "not-enough-usage",
    "actor-is-not-rented",
    "platform-feature-disabled",
})
_APIFY_FAILOVER_PHRASES: tuple[str, ...] = (
    "monthly usage",
    "maximum usage",
    "billing cycle",
    "hard limit",
    "usage limit",
    "limit exceeded",
    "limit reached",
    "quota",
    "insufficient",
    "not enough",
    "payment required",
    "rate limit",
    "too many requests",
    "invalid token",
    "token not found",
    "user-or-token-not-found",
    "free plan",
    "actor-is-not-rented",
)


def _split_token_string(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    return [tok.strip() for tok in re.split(r"[\s,;]+", raw) if tok and tok.strip()]


def resolve_apify_tokens(extra_tokens: list[str] | None = None) -> list[str]:
    """Collect deduplicated Apify API tokens from input and environment variables.

    Supported sources (in priority order):
    - extra_tokens (e.g. ActorInput.apify_tokens)
    - APIFY_TOKENS (comma, semicolon, newline, or whitespace separated)
    - APIFY_TOKEN (single token, or comma/newline separated)
    - APIFY_TOKEN_1, APIFY_TOKEN_2, ... (sorted numerically)
    """
    candidates: list[str] = []
    if extra_tokens:
        for tok in extra_tokens:
            candidates.extend(_split_token_string(str(tok)))

    candidates.extend(_split_token_string(os.getenv("APIFY_TOKENS", "")))
    candidates.extend(_split_token_string(os.getenv("APIFY_TOKEN", "")))

    numbered: list[tuple[int, str]] = []
    for key, val in os.environ.items():
        match = re.match(r"^APIFY_TOKEN_(\d+)$", key)
        if match and val and val.strip():
            numbered.append((int(match.group(1)), val))
    for _idx, val in sorted(numbered, key=lambda pair: pair[0]):
        candidates.extend(_split_token_string(val))

    return list(dict.fromkeys(candidates))


def is_apify_quota_or_auth_error(exc: Exception) -> bool:
    """Return True if an Apify error indicates quota/usage exhaustion, rate limiting, or invalid token."""
    status_code = getattr(exc, "status_code", None)
    err_type = str(getattr(exc, "type", "") or "").lower()
    message = str(exc).lower()

    if status_code in {401, 402, 429}:
        return True
    if err_type in _APIFY_FAILOVER_TYPES:
        return True
    if status_code == 403 and any(p in message for p in _APIFY_FAILOVER_PHRASES + ("forbidden", "limit", "credit")):
        return True
    if any(p in message for p in _APIFY_FAILOVER_PHRASES):
        return True
    return False


def _is_dataset_access_error(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    if status_code in {403, 404}:
        return True
    msg = str(exc).lower()
    return "not found" in msg or "404" in msg or "403" in msg


class ApifyTokenPool:
    """Manages ordered failover across multiple Apify API tokens without ever logging secrets."""

    def __init__(self, tokens: list[str], warnings: list[str] | None = None) -> None:
        self.tokens: list[str] = list(dict.fromkeys(t.strip() for t in tokens if t and t.strip()))
        self.exhausted: set[str] = set()
        self.active_index: int = 0
        self.warnings: list[str] = warnings if warnings is not None else []

    def iter_candidates(self) -> list[tuple[int, str]]:
        if not self.tokens:
            return []
        ordered = list(range(self.active_index, len(self.tokens))) + list(range(0, self.active_index))
        return [(idx, self.tokens[idx]) for idx in ordered if self.tokens[idx] not in self.exhausted]

    def mark_active(self, index: int) -> None:
        self.active_index = index

    def mark_exhausted(self, index: int, token: str, reason: str) -> None:
        self.exhausted.add(token)
        remaining = [i for i, t in enumerate(self.tokens) if t not in self.exhausted]
        safe_reason = redact_secrets(reason)[:140]
        if remaining:
            self.active_index = remaining[0]
            msg = (
                f"Apify token #{index + 1} exhausted/unavailable ({safe_reason}); "
                f"switching to token #{self.active_index + 1} of {len(self.tokens)}."
            )
        else:
            msg = f"All {len(self.tokens)} configured Apify token(s) exhausted/unavailable ({safe_reason})."
        logger.warning(msg)
        if msg not in self.warnings:
            self.warnings.append(msg)


def _default_apify_client(token: str | None = None):
    from apify_client import ApifyClientAsync

    resolved = (token or "").strip()
    if not resolved:
        tokens = resolve_apify_tokens()
        if not tokens:
            raise RuntimeError("APIFY_TOKEN or APIFY_TOKENS is required for upstream Actors and datasets.")
        resolved = tokens[0]
    return ApifyClientAsync(token=resolved)


_apify_client = _default_apify_client


def _build_client(token: str | None = None):
    if _apify_client is _default_apify_client:
        return _default_apify_client(token)
    params = inspect.signature(_apify_client).parameters
    if params:
        return _apify_client(token)
    return _apify_client()


def _is_custom_client_factory() -> bool:
    return _apify_client is not _default_apify_client


async def _iterate_dataset_items(client: Any, dataset_id: str) -> list[dict[str, Any]]:
    dataset = client.dataset(dataset_id)
    # Paginate before deduplication. Empty rows must not affect page offsets.
    return [row async for row in dataset.iterate_items(skip_hidden=True) if row]


_active_token_pool: ContextVar[ApifyTokenPool | None] = ContextVar("_active_token_pool", default=None)


async def _fetch_dataset_items(
    dataset_id: str,
    *,
    client: Any = None,
    token_pool: ApifyTokenPool | None = None,
) -> list[dict[str, Any]]:
    if client is not None:
        return await _iterate_dataset_items(client, dataset_id)

    pool = token_pool or _active_token_pool.get() or ApifyTokenPool(resolve_apify_tokens())
    candidates = pool.iter_candidates()
    if not candidates:
        if _is_custom_client_factory():
            return await _iterate_dataset_items(_build_client(None), dataset_id)
        raise RuntimeError("APIFY_TOKEN or APIFY_TOKENS is required for upstream Actors and datasets.")

    last_exc: Exception | None = None
    for idx, token in candidates:
        try:
            items = await _iterate_dataset_items(_build_client(token), dataset_id)
            pool.mark_active(idx)
            return items
        except Exception as exc:
            last_exc = exc
            if is_apify_quota_or_auth_error(exc):
                pool.mark_exhausted(idx, token, str(exc))
                continue
            if _is_dataset_access_error(exc) and len(candidates) > 1:
                logger.info("Dataset %s not accessible with Apify token #%d; trying next token.", dataset_id, idx + 1)
                continue
            raise

    assert last_exc is not None
    raise last_exc


async def _call_upstream_actor(
    actor_id: str,
    run_input: dict[str, Any],
    timeout_secs: int = 180,
    *,
    token_pool: ApifyTokenPool | None = None,
) -> list[dict[str, Any]]:
    """Use the same client contract locally and on Apify, with automatic multi-token failover."""
    pool = token_pool or _active_token_pool.get() or ApifyTokenPool(resolve_apify_tokens())
    candidates = pool.iter_candidates()

    if not candidates:
        if _is_custom_client_factory():
            client = _build_client(None)
            run = await client.actor(actor_id).call(run_input=run_input, timeout_secs=timeout_secs)
            if not run or run.get("status") != "SUCCEEDED" or not run.get("defaultDatasetId"):
                status = run.get("status") if run else "missing run"
                raise RuntimeError(f"Upstream Actor {actor_id} returned no usable dataset (status={status}).")
            return await _fetch_dataset_items(run["defaultDatasetId"], client=client)
        raise RuntimeError("APIFY_TOKEN or APIFY_TOKENS is required for upstream Actors and datasets.")

    last_exc: Exception | None = None
    for idx, token in candidates:
        client = _build_client(token)
        try:
            run = await client.actor(actor_id).call(run_input=run_input, timeout_secs=timeout_secs)
            if not run or run.get("status") != "SUCCEEDED" or not run.get("defaultDatasetId"):
                status = run.get("status") if run else "missing run"
                status_msg = str((run or {}).get("statusMessage") or "")
                err = RuntimeError(
                    f"Upstream Actor {actor_id} returned no usable dataset (status={status}"
                    + (f", message={redact_secrets(status_msg)}" if status_msg else "")
                    + ")."
                )
                if status_msg and any(p in status_msg.lower() for p in _APIFY_FAILOVER_PHRASES + ("memory limit",)):
                    last_exc = err
                    pool.mark_exhausted(idx, token, status_msg)
                    continue
                raise err
            pool.mark_active(idx)
            # Read the Actor's output dataset using the same token/account that ran it
            return await _fetch_dataset_items(run["defaultDatasetId"], client=client)
        except Exception as exc:
            last_exc = exc
            if is_apify_quota_or_auth_error(exc):
                pool.mark_exhausted(idx, token, str(exc))
                continue
            raise

    assert last_exc is not None
    raise last_exc


async def load_upstream_data(
    actor_input: ActorInput,
    warnings: list[str],
    invoked_scrapers: list[str],
) -> tuple[list[CompanyLead], list[GrowthJobSignal]]:
    """Execute Stage 1 (Scrape First) or read existing MCP/Apify datasets across YC & Crunchbase.

    Supports all 5 upstream Actors:
    - michael.g/y-combinator-scraper
    - parsebird/yc-jobs-scraper
    - memo23/crunchbase-scraper
    - omkar-cloud/crunchbase-scraper
    - maximedupre/product-hunt-scraper
    """
    leads: list[CompanyLead] = []
    jobs: list[GrowthJobSignal] = []
    token_pool = ApifyTokenPool(resolve_apify_tokens(actor_input.apify_tokens), warnings=warnings)
    pool_token = _active_token_pool.set(token_pool)
    try:
        # --- 1A. Existing Apify Datasets (from MCP connectors or prior runs — $0 extra scraping cost) ---
        if actor_input.yc_companies_dataset_id.strip():
            ds_id = actor_input.yc_companies_dataset_id.strip()
            try:
                items = await _fetch_dataset_items(ds_id)
                for item in items:
                    lead = parse_yc_company_item(item)
                    if lead:
                        leads.append(lead)
                logger.info("Loaded %d YC company leads from dataset %s", len(items), ds_id)
            except Exception as exc:
                msg = f"Failed to load ycCompaniesDatasetId '{ds_id}': {redact_secrets(str(exc))}"
                logger.warning(msg)
                raise RuntimeError(msg) from exc

        if actor_input.yc_jobs_dataset_id.strip():
            ds_id = actor_input.yc_jobs_dataset_id.strip()
            try:
                items = await _fetch_dataset_items(ds_id)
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
                raise RuntimeError(msg) from exc

        if actor_input.crunchbase_memo23_dataset_id.strip():
            ds_id = actor_input.crunchbase_memo23_dataset_id.strip()
            try:
                items = await _fetch_dataset_items(ds_id)
                for item in items:
                    lead = parse_crunchbase_memo23_item(item)
                    if lead:
                        leads.append(lead)
                logger.info("Loaded %d memo23 Crunchbase leads from dataset %s", len(items), ds_id)
            except Exception as exc:
                msg = f"Failed to load crunchbaseMemo23DatasetId '{ds_id}': {redact_secrets(str(exc))}"
                logger.warning(msg)
                raise RuntimeError(msg) from exc

        if actor_input.crunchbase_omkar_dataset_id.strip():
            ds_id = actor_input.crunchbase_omkar_dataset_id.strip()
            try:
                items = await _fetch_dataset_items(ds_id)
                for item in items:
                    lead = parse_crunchbase_omkar_item(item)
                    if lead:
                        leads.append(lead)
                logger.info("Loaded %d omkar-cloud Crunchbase leads from dataset %s", len(items), ds_id)
            except Exception as exc:
                msg = f"Failed to load crunchbaseOmkarDatasetId '{ds_id}': {redact_secrets(str(exc))}"
                logger.warning(msg)
                raise RuntimeError(msg) from exc

        if actor_input.product_hunt_dataset_id.strip():
            ds_id = actor_input.product_hunt_dataset_id.strip()
            try:
                items = await _fetch_dataset_items(ds_id)
                for item in items:
                    lead = parse_product_hunt_item(item)
                    if lead:
                        leads.append(lead)
                logger.info("Loaded %d Product Hunt leads from dataset %s", len(items), ds_id)
            except Exception as exc:
                msg = f"Failed to load productHuntDatasetId '{ds_id}': {redact_secrets(str(exc))}"
                logger.warning(msg)
                raise RuntimeError(msg) from exc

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

            # 1) michael.g/y-combinator-scraper (requires single `url` string per run)
            yc_urls = [u.strip() for u in actor_input.yc_directory_urls if u.strip()]
            if actor_input.run_yc_companies_scraper and yc_urls:
                invoked_scrapers.append(YC_COMPANIES_ACTOR_ID)
                total_yc_raw = 0
                for yc_url in yc_urls:
                    companies_input = {
                        "url": yc_url,
                        "scrape_founders": True,
                        "scrape_open_jobs": False,
                        "max_companies": actor_input.yc_scraper_max_companies,
                    }
                    try:
                        raw_companies = await _call_upstream_actor(YC_COMPANIES_ACTOR_ID, companies_input)
                        total_yc_raw += len(raw_companies)
                        for item in raw_companies:
                            lead = parse_yc_company_item(item)
                            if lead:
                                leads.append(lead)
                    except Exception as exc:
                        msg = f"Upstream call to {YC_COMPANIES_ACTOR_ID} failed: {redact_secrets(str(exc))}"
                        logger.warning(msg)
                        raise RuntimeError(msg) from exc
                logger.info("Upstream %s returned %d companies", YC_COMPANIES_ACTOR_ID, total_yc_raw)

            # 2) parsebird/yc-jobs-scraper
            if actor_input.run_yc_jobs_scraper:
                jobs_input: dict[str, Any] = {
                    "roleFilter": "marketing",
                    "locationFilter": "United States",
                    "maxResults": actor_input.yc_jobs_max_results,
                }
                if actor_input.yc_jobs_keywords:
                    jobs_input["searchQuery"] = " ".join(actor_input.yc_jobs_keywords[:3])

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
                    raise RuntimeError(msg) from exc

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
                    raise RuntimeError(msg) from exc

            # 4) omkar-cloud/crunchbase-scraper
            omkar_companies = [c.strip() for c in actor_input.crunchbase_omkar_companies if c.strip()]
            omkar_industries = [i.strip() for i in actor_input.crunchbase_omkar_industries if i.strip()]
            omkar_locations = [l.strip() for l in actor_input.crunchbase_omkar_locations if l.strip()]
            if actor_input.run_crunchbase_omkar and (omkar_companies or omkar_industries):
                omkar_input: dict[str, Any] = {
                    "maxCompaniesPerSearch": actor_input.crunchbase_omkar_max_items,
                    "fullProfiles": actor_input.crunchbase_omkar_full_profiles,
                    "operatingStatus": "active",
                    "websiteContacts": "homepage",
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
                    raise RuntimeError(msg) from exc

            # 5) maximedupre/product-hunt-scraper
            if actor_input.run_product_hunt:
                ph_input: dict[str, Any] = {
                    "resultType": "products",
                    "target": actor_input.product_hunt_target or "weekly",
                    "maxNbItemsToScrape": actor_input.product_hunt_max_results,
                    "shouldIncludeTeam": actor_input.product_hunt_include_team,
                    "maxTeamMembersPerProduct": 5,
                    "shouldIncludeMakerEmails": actor_input.product_hunt_include_maker_emails,
                    "shouldIncludeLaunches": False,
                    "shouldIncludeComments": False,
                    "shouldFindOfficialWebsite": True,
                    "shouldIncludePromotedListings": False,
                    "shouldScrapeOnlyFeaturedLaunches": actor_input.product_hunt_only_featured,
                }
                if actor_input.product_hunt_start_date.strip():
                    ph_input["startDate"] = actor_input.product_hunt_start_date.strip()
                if actor_input.product_hunt_end_date.strip():
                    ph_input["endDate"] = actor_input.product_hunt_end_date.strip()
                ph_urls = [u.strip() for u in actor_input.product_hunt_page_urls if u.strip()]
                if ph_urls:
                    ph_input["productHuntPageUrls"] = ph_urls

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
                    raise RuntimeError(msg) from exc

        return leads, jobs
    finally:
        _active_token_pool.reset(pool_token)


# Backwards-compatible alias
load_upstream_yc_data = load_upstream_data
