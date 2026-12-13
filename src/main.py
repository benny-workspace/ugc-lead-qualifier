"""Main Apify Actor entrypoint and end-to-end orchestration pipeline."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from src.csv_ingestion import (
    deduplicate_leads,
    load_csv_content,
    parse_companies_csv,
    parse_jobs_csv,
)
from src import crm
from src.icp import evaluate_icp_precheck
from src.ledger import Ledger
from src.enrichment import WebsiteEnricher
from src.exporter import build_run_summary, export_to_apify, sort_leads
from src.models import ActorInput, CompanyLead, EnrichedCompany, GrowthJobSignal, LeadOutput, RunSummary
from src.qualifier import AntigravityQualifier, GeminiQualifier, RUBRIC_MAX_SCORES, build_non_ai_lead_output
from src.upstream_scrapers import attach_growth_jobs_to_leads, load_upstream_data
from src.utils import BudgetTracker, redact_secrets, utc_now_iso

logger = logging.getLogger("ugc_lead_qualifier")


def _build_error_record(lead: CompanyLead, err_message: str) -> LeadOutput:
    """Isolated fallback record when a single company encounters an unexpected exception."""
    safe_msg = redact_secrets(err_message)[:300]
    return LeadOutput(
        company_name=lead.company_name,
        website=lead.website,
        industry=lead.industry_hint or "Unknown",
        product_description=lead.description_hint,
        qualification_score=0,
        qualification_status="Low priority",
        confidence="low",
        score_breakdown={
            key: {"score": 0, "max": max_pts, "evidence_type": "unknown", "rationale": f"Processing error: {safe_msg}"}
            for key, max_pts in RUBRIC_MAX_SCORES.items()
        },
        buying_signals=[],
        evidence_urls=[u for u in (lead.yc_profile_url, lead.crunchbase_profile_url, lead.product_hunt_url) if u],
        missing_information=[f"Per-company processing failed: {safe_msg}"],
        decision_maker=lead.known_founders[0].name if lead.known_founders else "",
        decision_maker_title=lead.known_founders[0].title if lead.known_founders else "",
        decision_maker_profile_url=lead.known_founders[0].profile_url if lead.known_founders else "",
        business_email=lead.known_emails[0].email if lead.known_emails else "",
        email_verification_status="not_checked",
        email_source_url=lead.known_emails[0].source_url if lead.known_emails else "",
        personalization_angle="Manual review required (processing error).",
        email_opening="",
        review_required=True,
        research_timestamp=utc_now_iso(),
        yc_batch=lead.yc_batch,
        crunchbase_url=lead.crunchbase_profile_url,
        funding_summary=lead.funding_hint,
        product_hunt_url=lead.product_hunt_url,
        launch_date=lead.product_hunt_launch_date,
        enrichment_status="incomplete",
        ai_evaluation_mode="error",
        lead_source=lead.source,
        original_fields=dict(lead.original_fields),
    )


async def _discover(
    actor_input: ActorInput, warnings: list[str], invoked_scrapers: list[str],
) -> tuple[list[CompanyLead], int]:
    errors: list[str] = []
    raw_leads: list[CompanyLead] = []
    all_jobs: list[GrowthJobSignal] = []

    # --- Stage 1: Upstream Y Combinator & Crunchbase Scrapers / Existing MCP Datasets ---
    upstream_leads, upstream_jobs = await load_upstream_data(actor_input, warnings, invoked_scrapers)
    raw_leads.extend(upstream_leads)
    all_jobs.extend(upstream_jobs)

    # --- Stage 2: Manual CSV Ingestion (Companies + Optional YC Jobs CSV) ---
    if actor_input.csv_text.strip() or actor_input.csv_url.strip():
        try:
            csv_content = await load_csv_content(
                csv_url=actor_input.csv_url,
                csv_text=actor_input.csv_text,
            )
            csv_leads = parse_companies_csv(csv_content, warnings=warnings)
            raw_leads.extend(csv_leads)
        except Exception as exc:
            err_msg = f"Failed to load companies CSV: {redact_secrets(str(exc))}"
            logger.error(err_msg)
            errors.append(err_msg)

    if actor_input.jobs_csv_text.strip() or actor_input.jobs_csv_url.strip():
        try:
            jobs_csv_content = await load_csv_content(
                csv_url=actor_input.jobs_csv_url,
                csv_text=actor_input.jobs_csv_text,
            )
            csv_jobs, job_leads = parse_jobs_csv(jobs_csv_content)
            all_jobs.extend(csv_jobs)
            # Only add job-only leads if no primary company list was provided
            if not raw_leads:
                raw_leads.extend(job_leads)
        except Exception as exc:
            warn_msg = f"Failed to load optional jobs CSV: {redact_secrets(str(exc))}"
            logger.warning(warn_msg)
            errors.append(warn_msg)

    if errors:
        raise RuntimeError("Input source failure. Refusing a partial batch: " + " | ".join(errors + warnings))
    # --- Stage 3: Deduplicate & Join Growth Hiring Signals ---
    deduped = deduplicate_leads(raw_leads)
    attach_growth_jobs_to_leads(deduped, all_jobs)
    return deduped, len(raw_leads)


def _prefilter(lead: CompanyLead, settings: ActorInput) -> EnrichedCompany | None:
    check = evaluate_icp_precheck(
        company_name=lead.company_name, domain=lead.normalized_domain or lead.website,
        industry_hint=lead.industry_hint, location_hint=lead.location_hint,
        combined_text=lead.description_hint, excluded_companies=settings.excluded_companies,
    )
    if not check.icp_excluded and check.us_based_status != "non_us":
        return None
    return EnrichedCompany(
        lead=lead, icp_tier="Excluded", icp_excluded=True, us_based_status=check.us_based_status,
        exclusion_reason=check.exclusion_reason or "Outside US target geography",
    )


async def run_pipeline(
    actor_input: ActorInput,
    *,
    store: Any = None,
    http_client: httpx.AsyncClient | None = None,
    genai_client: Any | None = None,
    antigravity_runner: Any | None = None,
    per_domain_delay_secs: float = 0.5,
    respect_robots: bool = True,
) -> tuple[list[LeadOutput], RunSummary]:
    """Run the full Scrape-First / CSV -> Enrichment -> AI Qualification (Gemini or Antigravity) -> Sort pipeline."""
    if actor_input.company_offset and actor_input.run_upstream_scrapers:
        raise ValueError("companyOffset requires stable inputs. Reuse dataset IDs and disable live scrapers.")
    budget = BudgetTracker(max_estimated_cost_usd=actor_input.max_estimated_cost_usd)
    use_antigravity = actor_input.ai_provider == "antigravity" and genai_client is None
    if use_antigravity:
        qualifier: Any = AntigravityQualifier(actor_input, budget, cli_runner=antigravity_runner)
        if not (actor_input.disable_ai or actor_input.dry_run or qualifier.is_available()):
            raise ValueError(
                f"Antigravity CLI ('{actor_input.antigravity_cli}') was not found on PATH. "
                "Install and sign in with agy, or switch aiProvider='gemini' / disableAi=true."
            )
    else:
        qualifier = GeminiQualifier(actor_input, budget, genai_client=genai_client)
        if not (actor_input.disable_ai or actor_input.dry_run or genai_client or qualifier.api_key):
            raise ValueError(
                "Configure GEMINI_API_KEY before discovery, set aiProvider='antigravity' to use Antigravity CLI, "
                "or explicitly set disableAi=true."
            )
    warnings: list[str] = []
    errors: list[str] = []
    invoked_scrapers: list[str] = []

    ledger = Ledger(store, actor_input) if store is not None and not actor_input.dry_run else None
    discovery_id = actor_input.discovery_id
    start = actor_input.company_offset
    stop = start + actor_input.max_companies
    if discovery_id:
        sources = {"csv_url", "csv_text", "jobs_csv_url", "jobs_csv_text"}
        has_input = any(value for name, value in actor_input if name.endswith("_dataset_id") or name in sources)
        if not ledger or actor_input.run_upstream_scrapers or has_input:
            raise ValueError("Resume with a lead store and discoveryId alone. Remove live, dry-run and source inputs.")
        target_leads, total, total_raw_records = await ledger.read_batch(discovery_id)
    else:
        deduped, total_raw_records = await _discover(actor_input, warnings, invoked_scrapers)
        total = len(deduped)
        target_leads = deduped[start:stop]
        if ledger and total:
            discovery_id = await ledger.freeze(deduped, total_raw_records)
            logger.info("Saved discoveryId=%s", discovery_id)
    if not total:
        warnings.append("No leads found. Check input sources and scraper settings.")
    growth_jobs_matched = sum(len(lead.open_growth_jobs) for lead in target_leads)
    skipped_max = max(0, total - stop)
    if skipped_max:
        warnings.append(f"{skipped_max} companies remain after this batch.")

    # --- Stage 4 & 5: Concurrent Polite Enrichment + Gemini Qualification ---
    semaphore = asyncio.Semaphore(actor_input.max_concurrency)
    results: list[LeadOutput] = []
    skipped_budget = 0
    budget_lock = asyncio.Lock()

    async with WebsiteEnricher(
        max_pages_per_company=actor_input.max_pages_per_company,
        per_domain_delay_secs=per_domain_delay_secs,
        respect_robots=respect_robots,
        http_client=http_client,
    ) as enricher:

        async def _process_one(lead: CompanyLead) -> LeadOutput | None:
            nonlocal skipped_budget
            async with semaphore:
                async with budget_lock:
                    if budget.ceiling_reached():
                        skipped_budget += 1
                        return None

                if ledger:
                    cached = await ledger.lookup(lead)
                    if cached is not None:
                        return cached
                try:
                    enriched = None if actor_input.dry_run else _prefilter(lead, actor_input)
                    if enriched is None:
                        enriched = await enricher.enrich_company(
                            lead, excluded_companies=actor_input.excluded_companies, dry_run=actor_input.dry_run,
                        )
                    if enriched.icp_excluded and not actor_input.dry_run:
                        result = build_non_ai_lead_output(
                            enriched=enriched, mode="excluded", note=enriched.exclusion_reason,
                        )
                    elif not enriched.pages_fetched and not (actor_input.dry_run or actor_input.disable_ai):
                        result = build_non_ai_lead_output(
                            enriched=enriched, mode="incomplete", note="No website pages available for verification.",
                        )
                    else:
                        result = await qualifier.qualify(enriched, warnings)
                except Exception as exc:
                    err_text = f"Error processing '{lead.company_name}': {redact_secrets(str(exc))}"
                    logger.exception(err_text)
                    errors.append(err_text)
                    return _build_error_record(lead, str(exc))

                if ledger:
                    await ledger.save(lead, result)
                return result

        processed = await asyncio.gather(*(_process_one(lead) for lead in target_leads))
        results = [r for r in processed if r is not None]

    if skipped_budget > 0:
        warnings.append(
            f"Estimated spending ceiling (${actor_input.max_estimated_cost_usd:.2f}) reached; "
            f"stopped gracefully with {skipped_budget} remaining company(ies) skipped."
        )

    sorted_results = sort_leads(results)
    summary = build_run_summary(
        actor_input=actor_input,
        leads=sorted_results,
        budget=budget,
        upstream_scrapers_invoked=invoked_scrapers,
        total_raw_records=total_raw_records,
        deduplicated_records=total,
        skipped_due_to_max_companies=skipped_max,
        skipped_due_to_budget_cap=skipped_budget,
        growth_jobs_matched=growth_jobs_matched,
        warnings=warnings,
        errors=errors,
    )
    summary.discovery_id = discovery_id
    if ledger:
        summary.research_cache_hits = ledger.hits
        if skipped_max and not skipped_budget:
            summary.next_company_offset = stop
    return sorted_results, summary


async def main() -> None:
    """Apify Actor main entry point."""
    from apify import Actor

    async with Actor:
        raw_input = await Actor.get_input() or {}
        try:
            actor_input = ActorInput.model_validate(raw_input)
        except Exception as exc:
            Actor.log.error(f"Invalid Actor input: {redact_secrets(str(exc))}")
            raise

        Actor.log.info(
            "Starting ugc-lead-qualifier | aiProvider=%s | maxCompanies=%d | minScore=%d | maxPages=%d | "
            "concurrency=%d | runUpstreamScrapers=%s | disableAi=%s | dryRun=%s | model=%s",
            actor_input.ai_provider,
            actor_input.max_companies,
            actor_input.min_qualification_score,
            actor_input.max_pages_per_company,
            actor_input.max_concurrency,
            actor_input.run_upstream_scrapers,
            actor_input.disable_ai,
            actor_input.dry_run,
            actor_input.gemini_model,
        )

        if actor_input.sync_crm:
            if actor_input.dry_run or actor_input.disable_ai:
                raise ValueError("syncCrm requires full scoring")
            crm.configuration()
        store = None if actor_input.dry_run else await Actor.open_key_value_store(name=actor_input.lead_store)
        leads, summary = await run_pipeline(actor_input, store=store)
        if actor_input.sync_crm:
            async with httpx.AsyncClient(timeout=15) as client:
                await crm.sync(leads, summary, store, client)
        await export_to_apify(leads=leads, summary=summary)

        if summary.crm_failed:
            raise RuntimeError("CRM delivery incomplete. See RUN_SUMMARY.json and retry the same discovery batch.")

        Actor.log.info(
            "Completed ugc-lead-qualifier | processed=%d | qualified(>=%d)=%d | excluded=%d | "
            "tokens=%d | estTotalCost=$%.4f | Outputs saved: Dataset, OUTPUT.csv, QUALIFIED_LEADS.csv, RUN_SUMMARY.json",
            summary.processed_companies,
            summary.min_qualification_score,
            summary.qualified_above_threshold,
            summary.icp_excluded_count,
            summary.token_usage.total_tokens,
            summary.estimated_total_cost_usd,
        )
        for w in summary.warnings:
            Actor.log.warning(f"Warning: {redact_secrets(w)}")
        for e in summary.errors:
            Actor.log.error(f"Error: {redact_secrets(e)}")
