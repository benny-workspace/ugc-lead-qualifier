"""CSV ingestion, flexible column mapping, normalization, and multi-source deduplication."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import httpx

from src.icp import is_growth_hiring_role
from src.models import (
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

logger = logging.getLogger(__name__)

# Canonical field -> accepted lowercase normalized header aliases
COLUMN_ALIASES: dict[str, set[str]] = {
    "company_name": {
        "company",
        "company_name",
        "name",
        "organization",
        "org",
        "org_name",
        "brand",
        "brand_name",
        "startup",
        "startup_name",
        "account",
        "account_name",
        "business",
        "business_name",
        "title",
    },
    "website": {
        "website",
        "website_url",
        "company_website",
        "company_url",
        "url",
        "domain",
        "homepage",
        "site",
        "web",
        "link",
        "official_website",
    },
    "yc_profile_url": {
        "yc_url",
        "ycurl",
        "yc_profile",
        "yc_profile_url",
        "profile_url",
    },
    "crunchbase_profile_url": {
        "crunchbase_url",
        "crunchbaseurl",
        "crunchbase",
        "cb_url",
    },
    "product_hunt_url": {
        "producthunturl",
        "product_hunt_url",
        "ph_url",
    },
    "launch_date": {
        "launchdate",
        "launch_date",
        "featuredat",
        "featured_at",
    },
    "pricing_type": {
        "pricingtype",
        "pricing_type",
    },
    "yc_slug": {
        "slug",
        "company_slug",
        "yc_slug",
    },
    "yc_batch": {
        "batch",
        "yc_batch",
        "batch_code",
        "batchcode",
    },
    "description": {
        "description",
        "one_liner",
        "oneliner",
        "short_description",
        "shortdescription",
        "long_description",
        "longdescription",
        "tagline",
        "about",
        "summary",
        "product_description",
        "bio",
        "pitch",
    },
    "industry": {
        "industry",
        "industries",
        "category",
        "categories",
        "industrygroups",
        "industry_groups",
        "subindustry",
        "vertical",
        "sector",
        "tags",
        "market",
        "niche",
    },
    "funding": {
        "funding",
        "funding_stage",
        "stage",
        "total_funding",
        "totalfunding",
        "lastfundingtype",
        "last_round_type",
        "raised",
        "investors",
        "accelerator",
        "crunchbase_funding_summary",
    },
    "last_funding_date": {
        "lastfundingat",
        "last_funding_at",
        "last_funding_date",
    },
    "location": {
        "location",
        "regions",
        "region",
        "city",
        "country",
        "hq",
        "headquarters",
        "address",
    },
    "team_size": {
        "team_size",
        "teamsize",
        "employees",
        "employee_count",
        "employeecount",
        "numemployeesenum",
        "headcount",
        "size",
    },
    "linkedin": {
        "linkedin",
        "linkedin_url",
        "linkedinurl",
        "company_linkedin",
    },
    "twitter": {
        "twitter",
        "twitter_url",
        "twitterurl",
        "x_url",
    },
    "instagram": {
        "instagram",
        "instagram_url",
        "ig",
    },
    "tiktok": {
        "tiktok",
        "tiktok_url",
    },
    "founder_name": {
        "founder",
        "founders",
        "founder_name",
        "decision_maker",
        "contact_name",
        "ceo",
        "owner",
        "founders_0_name",
    },
    "founder_title": {
        "founder_title",
        "decision_maker_title",
        "contact_title",
        "founders_0_title",
    },
    "founder_linkedin": {
        "founder_linkedin",
        "founder_profile",
        "founders_0_linkedinurl",
        "founders_0_linkedin",
    },
    "contact_email": {
        "email",
        "contact_email",
        "business_email",
        "work_email",
        "founder_email",
    },
}

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _normalize_header(header: str) -> str:
    """Normalize CSV header into snake_case identifier for alias matching."""
    cleaned = (header or "").lstrip("\ufeff").strip().lower()
    cleaned = re.sub(r"[^a-z0-9]+", "_", cleaned)
    return cleaned.strip("_")


def _pick_mapped_value(norm_row: dict[str, str], canonical_field: str) -> str:
    aliases = COLUMN_ALIASES[canonical_field]
    for key, val in norm_row.items():
        if key in aliases and val.strip():
            return val.strip()
    return ""


def _extract_apify_flattened_founders(norm_row: dict[str, str], raw_row: dict[str, str]) -> list[FounderRecord]:
    """Extract founders from JSON columns or Apify flattened CSV columns (e.g. founders/0/name)."""
    founders: list[FounderRecord] = []
    seen_names: set[str] = set()

    # Check JSON array in a `founders` column first
    raw_founders_val = norm_row.get("founders", "").strip()
    if raw_founders_val.startswith("["):
        try:
            parsed = json.loads(raw_founders_val)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and item.get("name"):
                        name = str(item["name"]).strip()
                        if name.lower() not in seen_names:
                            seen_names.add(name.lower())
                            founders.append(
                                FounderRecord(
                                    name=name,
                                    title=str(item.get("title") or "Founder").strip(),
                                    profile_url=normalize_url(str(item.get("linkedinUrl") or item.get("twitterUrl") or "")),
                                    source_url="csv_input",
                                )
                            )
        except json.JSONDecodeError:
            pass

    # Check flattened indexed columns: founders_0_name, founders_1_name, etc.
    indices: set[int] = set()
    for key in norm_row:
        match = re.match(r"^founders_(\d+)_name$", key)
        if match:
            indices.add(int(match.group(1)))

    for idx in sorted(indices):
        name = norm_row.get(f"founders_{idx}_name", "").strip()
        if not name or name.lower() in seen_names:
            continue
        seen_names.add(name.lower())
        title = norm_row.get(f"founders_{idx}_title", "").strip() or "Founder"
        profile = normalize_url(
            norm_row.get(f"founders_{idx}_linkedinurl", "")
            or norm_row.get(f"founders_{idx}_linkedin", "")
            or norm_row.get(f"founders_{idx}_twitterurl", "")
        )
        founders.append(FounderRecord(name=name, title=title, profile_url=profile, source_url="csv_input"))

    # Fallback to single founder_name / contact_name column
    if not founders:
        single_name = _pick_mapped_value(norm_row, "founder_name")
        if single_name and not single_name.startswith("["):
            title = _pick_mapped_value(norm_row, "founder_title")
            profile = normalize_url(_pick_mapped_value(norm_row, "founder_linkedin"))
            for part in [p.strip() for p in re.split(r"[;,]", single_name) if p.strip()][:3]:
                if part.lower() not in seen_names:
                    seen_names.add(part.lower())
                    founders.append(
                        FounderRecord(
                            name=part,
                            title=title or ("Founder" if "founder" in str(raw_row).lower() else ""),
                            profile_url=profile,
                            source_url="csv_input",
                        )
                    )

    return founders


async def load_csv_content(
    *,
    csv_url: str = "",
    csv_text: str = "",
    timeout_secs: float = 20.0,
) -> str:
    """Load CSV text from pasted text, Apify Key-Value Store (`kv://...`), HTTP(S) URL, or local path."""
    if csv_text and csv_text.strip():
        return csv_text.lstrip("\ufeff")

    ref = (csv_url or "").strip()
    if not ref:
        return ""

    # 1. Apify Key-Value Store reference: kv://RECORD_KEY or kv://STORE_ID/RECORD_KEY
    if ref.lower().startswith("kv://"):
        kv_path = ref[5:].strip("/")
        if "/" in kv_path:
            store_id, record_key = kv_path.split("/", 1)
        else:
            store_id, record_key = None, kv_path

        try:
            from apify import Actor

            store = await Actor.open_key_value_store(id=store_id) if store_id else await Actor.open_key_value_store()
            value = await store.get_value(record_key)
            if value is None:
                raise FileNotFoundError(f"Record '{record_key}' not found in Apify Key-Value Store.")
            if isinstance(value, bytes):
                return value.decode("utf-8-sig", errors="replace")
            if isinstance(value, str):
                return value.lstrip("\ufeff")
            raise TypeError(f"Key-Value record '{record_key}' is not text/CSV (got {type(value).__name__}).")
        except Exception as exc:
            raise RuntimeError(f"Failed reading Key-Value Store reference '{ref}': {redact_secrets(str(exc))}") from exc

    # 2. HTTP(S) URL (including Apify KV Store public/token API URLs)
    if ref.lower().startswith(("http://", "https://")):
        headers = {"User-Agent": "ugc-lead-qualifier/1.0"}
        # Attach Apify token automatically only when calling api.apify.com and token exists in env
        token = os.getenv("APIFY_TOKEN", "").strip()
        if token and "api.apify.com" in ref.lower():
            headers["Authorization"] = f"Bearer {token}"

        async with httpx.AsyncClient(timeout=timeout_secs, follow_redirects=True) as client:
            resp = await client.get(ref, headers=headers)
            resp.raise_for_status()
            return resp.text.lstrip("\ufeff")

    # 3. Local file path (for local testing & CLI runs)
    local_path = Path(ref)
    if local_path.exists() and local_path.is_file():
        return local_path.read_text(encoding="utf-8-sig")

    raise FileNotFoundError(f"CSV source not found or unsupported scheme: '{ref}'")


def parse_companies_csv(csv_content: str, warnings: list[str] | None = None) -> list[CompanyLead]:
    """Parse company CSV rows into normalized CompanyLead objects with flexible column mapping."""
    if not csv_content or not csv_content.strip():
        return []

    reader = csv.DictReader(io.StringIO(csv_content.lstrip("\ufeff")))
    if not reader.fieldnames:
        if warnings is not None:
            warnings.append("CSV input had no header row.")
        return []

    leads: list[CompanyLead] = []
    skipped_empty = 0

    for row_idx, raw_row in enumerate(reader, start=2):
        if not raw_row:
            continue
        cleaned_raw = {
            (k.lstrip("\ufeff").strip() if isinstance(k, str) else str(k)): (v.strip() if isinstance(v, str) else str(v or ""))
            for k, v in raw_row.items()
            if k is not None
        }
        norm_row = {_normalize_header(k): v for k, v in cleaned_raw.items()}

        raw_name = _pick_mapped_value(norm_row, "company_name")
        raw_website = _pick_mapped_value(norm_row, "website")

        # Handle case where `url` column holds a YC, Crunchbase, or Product Hunt profile URL while `website` holds official site
        yc_profile_url = normalize_url(_pick_mapped_value(norm_row, "yc_profile_url"))
        cb_profile_url = normalize_url(_pick_mapped_value(norm_row, "crunchbase_profile_url"))
        ph_profile_url = normalize_url(_pick_mapped_value(norm_row, "product_hunt_url"))
        if "ycombinator.com/companies/" in raw_website.lower() and not yc_profile_url:
            yc_profile_url = normalize_url(raw_website)
            raw_website = norm_row.get("website", "") or norm_row.get("company_website", "")
            if "ycombinator.com/companies/" in raw_website.lower():
                raw_website = ""
        elif "crunchbase.com/organization/" in raw_website.lower() and not cb_profile_url:
            cb_profile_url = normalize_url(raw_website)
            raw_website = norm_row.get("website", "") or norm_row.get("company_website", "")
            if "crunchbase.com/organization/" in raw_website.lower():
                raw_website = ""
        elif "producthunt.com/" in raw_website.lower() and not ph_profile_url:
            ph_profile_url = normalize_url(raw_website)
            raw_website = norm_row.get("website", "") or norm_row.get("company_website", "")
            if "producthunt.com/" in raw_website.lower():
                raw_website = ""

        website = normalize_url(raw_website)
        if not raw_name and not website:
            skipped_empty += 1
            continue

        company_name = raw_name or domain_to_display_name(website)
        yc_batch = _pick_mapped_value(norm_row, "yc_batch")
        last_funding_date = _pick_mapped_value(norm_row, "last_funding_date")
        funding_parts: list[str] = []
        for f_key in ("lastfundingtype", "last_round_type", "funding_stage", "totalfunding", "total_funding", "funding", "stage", "raised", "investors"):
            fv = norm_row.get(f_key, "").strip()
            if fv and fv not in funding_parts:
                funding_parts.append(fv)
        funding_hint = " | ".join(funding_parts) if funding_parts else _pick_mapped_value(norm_row, "funding")
        if yc_batch and "y combinator" not in funding_hint.lower() and "yc" not in funding_hint.lower():
            funding_hint = f"Y Combinator {yc_batch}" + (f" | {funding_hint}" if funding_hint else "")

        # Description can combine oneLiner + shortDescription + longDescription if present
        desc_parts: list[str] = []
        for k in ("oneliner", "one_liner", "shortdescription", "short_description", "tagline", "description", "long_description", "longdescription"):
            val = norm_row.get(k, "").strip()
            if val and val not in desc_parts:
                desc_parts.append(val)
        description_hint = " — ".join(desc_parts)[:700] if desc_parts else _pick_mapped_value(norm_row, "description")[:700]

        # Industry can combine industry + subindustry + categories + industryGroups + tags
        ind_parts: list[str] = []
        for k in ("industry", "subindustry", "category", "categories", "industrygroups", "industry_groups", "vertical", "tags", "industries"):
            val = norm_row.get(k, "").strip()
            if val and val not in ind_parts:
                ind_parts.append(val)
        industry_hint = ", ".join(ind_parts) if ind_parts else _pick_mapped_value(norm_row, "industry")

        # Socials from CSV (activity always unverified!)
        socials: list[SocialLinkRecord] = []
        for field_key, platform in [
            ("linkedin", "LinkedIn"),
            ("twitter", "X/Twitter"),
            ("instagram", "Instagram"),
            ("tiktok", "TikTok"),
        ]:
            s_url = normalize_url(_pick_mapped_value(norm_row, field_key))
            if s_url:
                socials.append(
                    SocialLinkRecord(platform=platform, url=s_url, source_url="csv_input", activity_verified=False)
                )

        # Published emails from CSV (never mark verified!)
        emails: list[ContactEmailRecord] = []
        raw_email = _pick_mapped_value(norm_row, "contact_email").lower()
        if raw_email and EMAIL_RE.match(raw_email):
            emails.append(
                ContactEmailRecord(
                    email=raw_email,
                    source_url="csv_input",
                    email_verification_status="not_checked",
                )
            )

        founders = _extract_apify_flattened_founders(norm_row, cleaned_raw)

        leads.append(
            CompanyLead(
                company_name=company_name,
                website=website,
                normalized_domain=extract_root_domain(website),
                source="csv",
                yc_slug=_pick_mapped_value(norm_row, "yc_slug").lower(),
                yc_profile_url=yc_profile_url,
                yc_batch=yc_batch,
                crunchbase_profile_url=cb_profile_url,
                last_funding_date=last_funding_date,
                product_hunt_url=ph_profile_url,
                product_hunt_launch_date=_pick_mapped_value(norm_row, "launch_date"),
                pricing_type_hint=_pick_mapped_value(norm_row, "pricing_type"),
                description_hint=description_hint,
                industry_hint=industry_hint,
                funding_hint=funding_hint,
                location_hint=_pick_mapped_value(norm_row, "location"),
                team_size_hint=_pick_mapped_value(norm_row, "team_size"),
                known_founders=founders,
                known_socials=socials,
                known_emails=emails,
                original_fields=cleaned_raw,
            )
        )

    if skipped_empty and warnings is not None:
        warnings.append(f"Skipped {skipped_empty} CSV row(s) missing both company name and website.")

    return leads


def parse_jobs_csv(csv_content: str) -> tuple[list[GrowthJobSignal], list[CompanyLead]]:
    """Parse an optional YC Jobs CSV (e.g. exported from parsebird/yc-jobs-scraper)."""
    if not csv_content or not csv_content.strip():
        return [], []

    reader = csv.DictReader(io.StringIO(csv_content.lstrip("\ufeff")))
    if not reader.fieldnames:
        return [], []

    jobs: list[GrowthJobSignal] = []
    job_leads: list[CompanyLead] = []

    for raw_row in reader:
        if not raw_row:
            continue
        norm = {_normalize_header(k): (v.strip() if isinstance(v, str) else "") for k, v in raw_row.items() if k}
        title = norm.get("title") or norm.get("job_title") or norm.get("jobtitle") or ""
        role_cat = norm.get("rolecategory") or norm.get("role_category") or norm.get("role") or ""
        company_name = norm.get("companyname") or norm.get("company_name") or norm.get("company") or ""
        company_slug = (norm.get("companyslug") or norm.get("company_slug") or norm.get("slug") or "").lower()
        website = normalize_url(norm.get("website") or norm.get("company_website") or "")
        job_url = normalize_url(norm.get("joburl") or norm.get("job_url") or norm.get("applyurl") or norm.get("url") or "")
        location = norm.get("location") or ""
        salary = norm.get("salaryrange") or norm.get("salary_range") or ""

        if not title:
            continue
        is_growth = is_growth_hiring_role(title, role_cat, norm.get("fulldescription", ""))
        signal = GrowthJobSignal(
            title=title,
            company_name=company_name or domain_to_display_name(website),
            company_slug=company_slug,
            location=location,
            salary_range=salary,
            job_url=job_url,
            source="yc_jobs_csv",
            is_growth_role=is_growth,
        )
        if is_growth:
            jobs.append(signal)
            if company_name or website:
                batch = norm.get("ycbatch") or norm.get("yc_batch") or norm.get("batch") or ""
                job_leads.append(
                    CompanyLead(
                        company_name=company_name or domain_to_display_name(website),
                        website=website,
                        normalized_domain=extract_root_domain(website),
                        source="yc_jobs_csv",
                        yc_slug=company_slug,
                        yc_batch=batch,
                        description_hint=norm.get("tagline") or norm.get("oneliner") or norm.get("description") or "",
                        industry_hint=norm.get("industry") or norm.get("industries") or "",
                        funding_hint=f"Y Combinator {batch}".strip() if batch else "",
                        location_hint=location,
                        team_size_hint=norm.get("teamsize") or norm.get("team_size") or "",
                        open_growth_jobs=[signal],
                        original_fields={k.strip(): (v or "").strip() for k, v in raw_row.items() if k},
                    )
                )
    return jobs, job_leads


def _merge_leads(primary: CompanyLead, incoming: CompanyLead) -> CompanyLead:
    """Merge duplicate CompanyLead records without losing enrichment hints, founders, or jobs."""
    if not primary.website and incoming.website:
        primary.website = incoming.website
        primary.normalized_domain = incoming.normalized_domain
    if not primary.yc_slug and incoming.yc_slug:
        primary.yc_slug = incoming.yc_slug
    if not primary.yc_profile_url and incoming.yc_profile_url:
        primary.yc_profile_url = incoming.yc_profile_url
    if not primary.yc_batch and incoming.yc_batch:
        primary.yc_batch = incoming.yc_batch
    if not primary.crunchbase_profile_url and incoming.crunchbase_profile_url:
        primary.crunchbase_profile_url = incoming.crunchbase_profile_url
    if not primary.last_funding_date and incoming.last_funding_date:
        primary.last_funding_date = incoming.last_funding_date
    for inv in incoming.investors_hint:
        if inv not in primary.investors_hint:
            primary.investors_hint.append(inv)
    for tech in incoming.tech_stack_hints:
        if tech not in primary.tech_stack_hints:
            primary.tech_stack_hints.append(tech)
    if not primary.product_hunt_url and incoming.product_hunt_url:
        primary.product_hunt_url = incoming.product_hunt_url
    if not primary.product_hunt_launch_date and incoming.product_hunt_launch_date:
        primary.product_hunt_launch_date = incoming.product_hunt_launch_date
    if incoming.product_hunt_upvotes > primary.product_hunt_upvotes:
        primary.product_hunt_upvotes = incoming.product_hunt_upvotes
    if not primary.product_hunt_rank and incoming.product_hunt_rank:
        primary.product_hunt_rank = incoming.product_hunt_rank
    if not primary.pricing_type_hint and incoming.pricing_type_hint:
        primary.pricing_type_hint = incoming.pricing_type_hint
    if not primary.description_hint and incoming.description_hint:
        primary.description_hint = incoming.description_hint
    elif incoming.description_hint and len(incoming.description_hint) > len(primary.description_hint) + 30:
        primary.description_hint = incoming.description_hint
    if not primary.industry_hint and incoming.industry_hint:
        primary.industry_hint = incoming.industry_hint
    elif incoming.industry_hint and incoming.industry_hint.lower() not in primary.industry_hint.lower():
        primary.industry_hint = f"{primary.industry_hint}, {incoming.industry_hint}"
    if not primary.funding_hint and incoming.funding_hint:
        primary.funding_hint = incoming.funding_hint
    elif incoming.funding_hint and incoming.funding_hint.lower() not in primary.funding_hint.lower():
        primary.funding_hint = f"{primary.funding_hint} | {incoming.funding_hint}"
    if not primary.location_hint and incoming.location_hint:
        primary.location_hint = incoming.location_hint
    if not primary.team_size_hint and incoming.team_size_hint:
        primary.team_size_hint = incoming.team_size_hint

    if primary.source != incoming.source:
        primary.source = "merged"

    # Merge founders uniquely by lowercase name
    seen_founders = {f.name.lower() for f in primary.known_founders}
    for f in incoming.known_founders:
        if f.name.lower() not in seen_founders:
            seen_founders.add(f.name.lower())
            primary.known_founders.append(f)

    # Merge open growth jobs uniquely by (title, url)
    seen_jobs = {(j.title.lower(), j.job_url) for j in primary.open_growth_jobs}
    for j in incoming.open_growth_jobs:
        key = (j.title.lower(), j.job_url)
        if key not in seen_jobs:
            seen_jobs.add(key)
            primary.open_growth_jobs.append(j)

    # Merge socials uniquely by URL
    seen_socials = {s.url for s in primary.known_socials}
    for s in incoming.known_socials:
        if s.url not in seen_socials:
            seen_socials.add(s.url)
            primary.known_socials.append(s)

    # Merge emails uniquely
    seen_emails = {e.email.lower() for e in primary.known_emails}
    for e in incoming.known_emails:
        if e.email.lower() not in seen_emails:
            seen_emails.add(e.email.lower())
            primary.known_emails.append(e)

    # Preserve non-empty original fields from incoming if not already set
    for k, v in incoming.original_fields.items():
        if k not in primary.original_fields or not primary.original_fields[k]:
            primary.original_fields[k] = v

    return primary


def deduplicate_leads(leads: list[CompanyLead]) -> list[CompanyLead]:
    """Deduplicate leads by normalized root domain, then YC slug, then normalized company name."""
    deduped: list[CompanyLead] = []
    index_by_domain: dict[str, int] = {}
    index_by_slug: dict[str, int] = {}
    index_by_name: dict[str, int | None] = {}

    for lead in leads:
        domain = lead.normalized_domain or extract_root_domain(lead.website)
        slug = (lead.yc_slug or "").strip().lower()
        norm_name = normalize_company_name(lead.company_name)

        existing_idx: int | None = None
        if domain and domain in index_by_domain:
            existing_idx = index_by_domain[domain]
        elif slug and slug in index_by_slug:
            existing_idx = index_by_slug[slug]
        elif norm_name and norm_name in index_by_name:
            candidate = index_by_name[norm_name]
            if candidate is not None:
                prior = deduped[candidate]
                prior_domain = prior.normalized_domain or extract_root_domain(prior.website)
                if not (domain and prior_domain and domain != prior_domain) and not (
                    slug and prior.yc_slug and slug != prior.yc_slug.lower()
                ):
                    existing_idx = candidate

        if existing_idx is not None:
            merged = _merge_leads(deduped[existing_idx], lead)
            deduped[existing_idx] = merged
            # Update secondary indices if newly discovered
            if merged.normalized_domain and merged.normalized_domain not in index_by_domain:
                index_by_domain[merged.normalized_domain] = existing_idx
            if merged.yc_slug and merged.yc_slug not in index_by_slug:
                index_by_slug[merged.yc_slug] = existing_idx
            if norm_name and norm_name not in index_by_name:
                index_by_name[norm_name] = existing_idx
        else:
            idx = len(deduped)
            deduped.append(lead)
            if domain:
                index_by_domain[domain] = idx
            if slug:
                index_by_slug[slug] = idx
            if norm_name:
                index_by_name[norm_name] = None if norm_name in index_by_name else idx

    return deduped
