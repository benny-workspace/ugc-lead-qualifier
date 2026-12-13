"""Sorting, CSV/JSON serialization, and Apify Dataset + Key-Value Store exports."""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from src.models import ActorInput, LeadOutput, RunSummary, TokenUsage
from src.utils import BudgetTracker, utc_now_iso

PRIMARY_CSV_COLUMNS: list[str] = [
    "company_name",
    "website",
    "qualification_score",
    "qualification_status",
    "meets_min_score",
    "qualified",
    "icp_tier",
    "icp_excluded",
    "exclusion_reason",
    "us_based_status",
    "yc_batch",
    "crunchbase_url",
    "funding_summary",
    "product_hunt_url",
    "launch_date",
    "confidence",
    "industry",
    "product_description",
    "decision_maker",
    "decision_maker_title",
    "decision_maker_profile_url",
    "business_email",
    "email_verification_status",
    "email_source_url",
    "specific_observation",
    "ugc_growth_opportunity",
    "personalization_angle",
    "email_opening",
    "observation_evidence_url",
    "buying_signals",
    "growth_hiring_signals",
    "evidence_urls",
    "missing_information",
    "score_breakdown",
    "review_required",
    "enrichment_status",
    "ai_evaluation_mode",
    "lead_source",
    "research_timestamp",
]


def sort_leads(leads: list[LeadOutput]) -> list[LeadOutput]:
    """Sort processed companies highest qualification_score first (non-excluded ahead on ties)."""
    return sorted(
        leads,
        key=lambda r: (-r.qualification_score, r.icp_excluded, r.company_name.lower()),
    )


def render_leads_csv(leads: list[LeadOutput], *, include_original_fields: bool = True) -> str:
    """Serialize LeadOutput records to a clean UTF-8 CSV, optionally preserving original input columns."""
    # Collect all original input column names across records in stable discovery order
    reserved = set(PRIMARY_CSV_COLUMNS)
    orig_col_map: dict[str, str] = {}  # original_key -> output_csv_column_name
    if include_original_fields:
        for lead in leads:
            for orig_key in lead.original_fields:
                clean_key = str(orig_key).strip()
                if not clean_key or clean_key in orig_col_map:
                    continue
                csv_col = f"input_{clean_key}" if clean_key in reserved else clean_key
                orig_col_map[clean_key] = csv_col

    fieldnames = PRIMARY_CSV_COLUMNS + list(orig_col_map.values())
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()

    for lead in leads:
        row: dict[str, Any] = {
            "company_name": lead.company_name,
            "website": lead.website,
            "qualification_score": lead.qualification_score,
            "qualification_status": lead.qualification_status,
            "meets_min_score": lead.meets_min_score,
            "qualified": lead.qualified,
            "icp_tier": lead.icp_tier,
            "icp_excluded": lead.icp_excluded,
            "exclusion_reason": lead.exclusion_reason,
            "us_based_status": lead.us_based_status,
            "yc_batch": lead.yc_batch,
            "crunchbase_url": lead.crunchbase_url,
            "funding_summary": lead.funding_summary,
            "product_hunt_url": lead.product_hunt_url,
            "launch_date": lead.launch_date,
            "confidence": lead.confidence,
            "industry": lead.industry,
            "product_description": lead.product_description,
            "decision_maker": lead.decision_maker,
            "decision_maker_title": lead.decision_maker_title,
            "decision_maker_profile_url": lead.decision_maker_profile_url,
            "business_email": lead.business_email,
            "email_verification_status": lead.email_verification_status,
            "email_source_url": lead.email_source_url,
            "specific_observation": lead.specific_observation,
            "ugc_growth_opportunity": lead.ugc_growth_opportunity,
            "personalization_angle": lead.personalization_angle,
            "email_opening": lead.email_opening,
            "observation_evidence_url": lead.observation_evidence_url,
            "buying_signals": " | ".join(lead.buying_signals),
            "growth_hiring_signals": " | ".join(lead.growth_hiring_signals),
            "evidence_urls": " | ".join(lead.evidence_urls),
            "missing_information": " | ".join(lead.missing_information),
            "score_breakdown": json.dumps(lead.score_breakdown, ensure_ascii=False),
            "review_required": lead.review_required,
            "enrichment_status": lead.enrichment_status,
            "ai_evaluation_mode": lead.ai_evaluation_mode,
            "lead_source": lead.lead_source,
            "research_timestamp": lead.research_timestamp,
        }
        for orig_key, csv_col in orig_col_map.items():
            val = lead.original_fields.get(orig_key, "")
            if isinstance(val, (dict, list)):
                val = json.dumps(val, ensure_ascii=False)
            row[csv_col] = val

        writer.writerow(row)

    return buf.getvalue()


def build_run_summary(
    *,
    actor_input: ActorInput,
    leads: list[LeadOutput],
    budget: BudgetTracker,
    upstream_scrapers_invoked: list[str],
    total_raw_records: int,
    deduplicated_records: int,
    skipped_due_to_max_companies: int,
    skipped_due_to_budget_cap: int,
    growth_jobs_matched: int,
    warnings: list[str],
    errors: list[str],
) -> RunSummary:
    """Assemble run summary metrics and estimated cost/token telemetry."""
    counts_by_status = {
        "High-priority candidate": 0,
        "Qualified candidate": 0,
        "Manual review": 0,
        "Low priority": 0,
    }
    for lead in leads:
        counts_by_status[lead.qualification_status] = counts_by_status.get(lead.qualification_status, 0) + 1

    mode = "dry_run" if actor_input.dry_run else ("disable_ai" if actor_input.disable_ai else "full")
    token_usage = TokenUsage(
        prompt_tokens=budget.prompt_tokens,
        candidate_tokens=budget.candidate_tokens,
        total_tokens=budget.total_tokens,
        api_calls=budget.api_calls,
        estimated_gemini_cost_usd=round(budget.gemini_cost_usd, 6),
    )

    return RunSummary(
        run_timestamp=utc_now_iso(),
        execution_mode=mode,
        upstream_scrapers_invoked=upstream_scrapers_invoked,
        total_raw_records=total_raw_records,
        deduplicated_records=deduplicated_records,
        processed_companies=len(leads),
        skipped_due_to_max_companies=skipped_due_to_max_companies,
        skipped_due_to_budget_cap=skipped_due_to_budget_cap,
        growth_jobs_matched=growth_jobs_matched,
        counts_by_status=counts_by_status,
        company_offset=actor_input.company_offset,
        next_company_offset=(
            actor_input.company_offset + len(leads)
            if skipped_due_to_max_companies and not skipped_due_to_budget_cap and not actor_input.run_upstream_scrapers
            else None
        ),
        qualified_above_threshold=sum(1 for r in leads if r.qualified),
        min_qualification_score=actor_input.min_qualification_score,
        icp_excluded_count=sum(1 for r in leads if r.icp_excluded),
        review_required_count=sum(1 for r in leads if r.review_required),
        ai_provider=actor_input.ai_provider,
        gemini_model="" if (actor_input.disable_ai or actor_input.dry_run or actor_input.ai_provider == "antigravity") else actor_input.gemini_model,
        token_usage=token_usage,
        estimated_apify_compute_usd=budget.estimated_apify_compute_usd,
        estimated_total_cost_usd=budget.estimated_total_cost_usd,
        cost_ceiling_usd=actor_input.max_estimated_cost_usd,
        cost_ceiling_reached=budget.ceiling_reached(),
        warnings=warnings,
        errors=errors,
    )


async def export_to_apify(
    *,
    leads: list[LeadOutput],
    summary: RunSummary,
) -> None:
    """Push sorted leads to Apify Dataset and save downloadable CSV + JSON summary to Key-Value Store."""
    from apify import Actor

    sorted_leads = sort_leads(leads)
    for start in range(0, len(sorted_leads), 50):
        await Actor.push_data([lead.model_dump(mode="json") for lead in sorted_leads[start:start + 50]])

    all_csv = render_leads_csv(sorted_leads)
    qualified_only = [lead for lead in sorted_leads if lead.qualified]
    qualified_csv = render_leads_csv(qualified_only)

    await Actor.set_value("OUTPUT.csv", all_csv, content_type="text/csv; charset=utf-8")
    await Actor.set_value("QUALIFIED_LEADS.csv", qualified_csv, content_type="text/csv; charset=utf-8")
    await Actor.set_value("RUN_SUMMARY.json", summary.model_dump(mode="json"), content_type="application/json")
