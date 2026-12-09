"""Upstream Apify Y Combinator scraper connectors (Scrape First -> Then Qualify).

Connects:
1. michael.g/y-combinator-scraper (YC company profiles, founders, socials, batch, location)
2. parsebird/yc-jobs-scraper (Work at a Startup jobs -> verified growth-related hiring signals)

Supports both:
- Direct invocation via Apify SDK / ApifyClientAsync (when runUpstreamScrapers=true)
- Zero-cost ingestion of existing Apify Dataset IDs produced by the MCP connectors
"""

from __future__ import annotations

import logging
import os
from typing import Any

from src.icp import is_growth_hiring_role
from src.models import (
    ActorInput,
    CompanyLead,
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

logger = logging.getLogger(__name__)


def _stringify_list(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts = [str(v).strip() for v in value if v is not None and str(v).strip()]
        return ", ".join(parts)
    return str(value).strip()


def _parse_founders_list(raw_founders: Any, source_url: str = "") -> list[FounderRecord]:
    founders: list[FounderRecord] = []
    if not isinstance(raw_founders, list):
        return founders
    for item in raw_founders:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("fullName") or "").strip()
            if not name:
                continue
            title = str(item.get("title") or item.get("role") or "Founder").strip()
            profile = normalize_url(
                str(
                    item.get("linkedinUrl")
                    or item.get("linkedin")
                    or item.get("twitterUrl")
                    or item.get("twitter")
                    or ""
                )
            )
            founders.append(
                FounderRecord(
                    name=name,
                    title=title,
                    profile_url=profile,
                    source_url=source_url,
                )
            )
        elif isinstance(item, str) and item.strip():
            founders.append(FounderRecord(name=item.strip(), title="Founder", source_url=source_url))
    return founders


def _parse_socials_from_dict(item: dict[str, Any], source_url: str = "") -> list[SocialLinkRecord]:
    socials: list[SocialLinkRecord] = []
    field_map = [
        ("twitterUrl", "X/Twitter"),
        ("twitter", "X/Twitter"),
        ("linkedinUrl", "LinkedIn"),
        ("linkedin", "LinkedIn"),
        ("instagramUrl", "Instagram"),
        ("tiktokUrl", "TikTok"),
        ("youtubeUrl", "YouTube"),
        ("facebookUrl", "Facebook"),
    ]
    seen_urls: set[str] = set()
    for key, platform in field_map:
        raw = item.get(key)
        if isinstance(raw, str) and raw.strip():
            url = normalize_url(raw)
            if url and url not in seen_urls:
                seen_urls.add(url)
                socials.append(
                    SocialLinkRecord(
                        platform=platform,
                        url=url,
                        source_url=source_url,
                        activity_verified=False,
                    )
                )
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

    # Preserve compact scalar original fields for CSV export
    preserved: dict[str, Any] = {}
    for k, v in item.items():
        if isinstance(v, (str, int, float, bool)) and v != "":
            preserved[k] = v

    return CompanyLead(
        company_name=name,
        website=website,
        normalized_domain=extract_root_domain(website),
        source="yc_scraper",
        yc_slug=slug,
        yc_profile_url=yc_url,
        yc_batch=batch,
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
        desc_hint = f"{one_liner} — {company_desc[:400]}".strip(" —") if company_desc and company_desc != one_liner else (one_liner or company_desc[:500])
        industry_hint = ", ".join(
            p
            for p in [
                _stringify_list(item.get("industry")),
                _stringify_list(item.get("industries")),
            ]
            if p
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


def attach_growth_jobs_to_leads(
    leads: list[CompanyLead],
    jobs: list[GrowthJobSignal],
) -> int:
    """Cross-reference open growth/marketing jobs onto CompanyLead records.

    Matches by YC slug first, then normalized company name.
    Returns the total number of matched growth job attachments.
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
    # Prefer ApifyClientAsync directly when running outside Apify cloud or when APIFY_TOKEN is set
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


async def load_upstream_yc_data(
    actor_input: ActorInput,
    warnings: list[str],
    invoked_scrapers: list[str],
) -> tuple[list[CompanyLead], list[GrowthJobSignal]]:
    """Execute Stage 1 (Scrape First) or read existing MCP/Apify YC datasets.

    Returns (company_leads, growth_job_signals).
    """
    leads: list[CompanyLead] = []
    jobs: list[GrowthJobSignal] = []

    # 1A. Existing YC Companies Dataset (from MCP connector or previous Apify run — $0 scraping cost)
    if actor_input.yc_companies_dataset_id.strip():
        ds_id = actor_input.yc_companies_dataset_id.strip()
        try:
            items = await _fetch_dataset_items(ds_id, limit=max(actor_input.max_companies * 3, 50))
            for item in items:
                lead = parse_yc_company_item(item)
                if lead:
                    leads.append(lead)
            logger.info("Loaded %d YC company leads from dataset %s", len(leads), ds_id)
        except Exception as exc:
            msg = f"Failed to load ycCompaniesDatasetId '{ds_id}': {redact_secrets(str(exc))}"
            logger.warning(msg)
            warnings.append(msg)

    # 1B. Existing YC Jobs Dataset (from MCP connector or previous Apify run — $0 scraping cost)
    if actor_input.yc_jobs_dataset_id.strip():
        ds_id = actor_input.yc_jobs_dataset_id.strip()
        try:
            items = await _fetch_dataset_items(ds_id, limit=max(actor_input.yc_jobs_max_results, 100))
            for item in items:
                job, job_lead = parse_yc_job_item(item)
                if job and job.is_growth_role:
                    jobs.append(job)
                if job_lead and job and job.is_growth_role:
                    leads.append(job_lead)
            logger.info("Loaded %d growth jobs from dataset %s", len(jobs), ds_id)
        except Exception as exc:
            msg = f"Failed to load ycJobsDatasetId '{ds_id}': {redact_secrets(str(exc))}"
            logger.warning(msg)
            warnings.append(msg)

    # 1C. Optional live execution of upstream scrapers (skipped during dryRun to preserve credits!)
    if actor_input.run_upstream_scrapers:
        if actor_input.dry_run:
            warnings.append(
                "dryRun=true: skipped live upstream Apify scraper calls "
                f"({YC_COMPANIES_ACTOR_ID}, {YC_JOBS_ACTOR_ID}) to preserve Apify credits."
            )
            return leads, jobs

        # Call michael.g/y-combinator-scraper first
        yc_urls = [u.strip() for u in actor_input.yc_directory_urls if u.strip()]
        if yc_urls:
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

        # Call parsebird/yc-jobs-scraper second (growth/marketing hiring signals)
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

            # If we already scraped specific YC company slugs and user didn't filter batches,
            # cross-check jobs globally for growth roles (which also surfaces new high-intent YC startups!)
            try:
                invoked_scrapers.append(YC_JOBS_ACTOR_ID)
                raw_jobs = await _call_upstream_actor(YC_JOBS_ACTOR_ID, jobs_input)
                for item in raw_jobs:
                    job, job_lead = parse_yc_job_item(item)
                    if job and job.is_growth_role:
                        jobs.append(job)
                        if job_lead:
                            leads.append(job_lead)
                logger.info("Upstream %s returned %d job postings (%d growth roles)", YC_JOBS_ACTOR_ID, len(raw_jobs), len(jobs))
            except Exception as exc:
                msg = f"Upstream call to {YC_JOBS_ACTOR_ID} failed: {redact_secrets(str(exc))}"
                logger.warning(msg)
                warnings.append(msg)

    return leads, jobs
