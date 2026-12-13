"""Pydantic data models for inputs, enrichment evidence, Gemini structured output, and final exports."""

from __future__ import annotations

import re
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator


class ActorInput(BaseModel):
    """Normalized Actor input supporting both Apify camelCase and Python snake_case."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    # Stage 1A: Upstream Apify YC Scrapers / MCP Datasets
    run_upstream_scrapers: bool = Field(default=False, alias="runUpstreamScrapers")
    run_yc_companies_scraper: bool = Field(default=True, alias="runYcCompaniesScraper")
    yc_directory_urls: list[str] = Field(
        default_factory=lambda: [
            "https://www.ycombinator.com/companies?industry=Consumer&regions=United%20States%20of%20America"
        ],
        alias="ycDirectoryUrls",
    )
    yc_scraper_max_companies: int = Field(default=10, ge=1, le=200, alias="ycScraperMaxCompanies")
    run_yc_jobs_scraper: bool = Field(default=True, alias="runYcJobsScraper")
    yc_jobs_keywords: list[str] = Field(
        default_factory=lambda: ["growth", "marketing", "social", "creator", "content", "ugc"],
        alias="ycJobsKeywords",
    )
    yc_jobs_batches: list[str] = Field(default_factory=list, alias="ycJobsBatches")
    yc_jobs_max_results: int = Field(default=25, ge=1, le=300, alias="ycJobsMaxResults")
    yc_companies_dataset_id: str = Field(default="", alias="ycCompaniesDatasetId")
    yc_jobs_dataset_id: str = Field(default="", alias="ycJobsDatasetId")

    # Stage 1B: Upstream Apify Crunchbase Scrapers (memo23 & omkar-cloud) / MCP Datasets
    run_crunchbase_memo23: bool = Field(default=False, alias="runCrunchbaseMemo23")
    crunchbase_memo23_start_urls: list[str] = Field(default_factory=list, alias="crunchbaseMemo23StartUrls")
    crunchbase_memo23_funding_monitor: bool = Field(default=False, alias="crunchbaseMemo23FundingMonitor")
    crunchbase_memo23_dataset_id: str = Field(default="", alias="crunchbaseMemo23DatasetId")

    run_crunchbase_omkar: bool = Field(default=False, alias="runCrunchbaseOmkar")
    crunchbase_omkar_companies: list[str] = Field(default_factory=list, alias="crunchbaseOmkarCompanies")
    crunchbase_omkar_industries: list[str] = Field(
        default_factory=lambda: ["Consumer", "Artificial Intelligence", "Mobile Apps", "Wellness", "E-Commerce"],
        alias="crunchbaseOmkarIndustries",
    )
    crunchbase_omkar_locations: list[str] = Field(
        default_factory=lambda: ["United States"],
        alias="crunchbaseOmkarLocations",
    )
    crunchbase_omkar_max_items: int = Field(default=10, ge=1, le=200, alias="crunchbaseOmkarMaxItems")
    crunchbase_omkar_full_profiles: bool = Field(default=False, alias="crunchbaseOmkarFullProfiles")
    crunchbase_omkar_dataset_id: str = Field(default="", alias="crunchbaseOmkarDatasetId")

    # Stage 1C: Upstream Apify Product Hunt Scraper (maximedupre/product-hunt-scraper) / MCP Dataset
    run_product_hunt: bool = Field(default=False, alias="runProductHunt")
    product_hunt_target: str = Field(default="weekly", alias="productHuntTarget")
    product_hunt_start_date: str = Field(default="", alias="productHuntStartDate")
    product_hunt_end_date: str = Field(default="", alias="productHuntEndDate")
    product_hunt_page_urls: list[str] = Field(default_factory=list, alias="productHuntPageUrls")
    product_hunt_max_results: int = Field(default=15, ge=1, le=200, alias="productHuntMaxResults")
    product_hunt_include_team: bool = Field(default=True, alias="productHuntIncludeTeam")
    product_hunt_include_maker_emails: bool = Field(default=False, alias="productHuntIncludeMakerEmails")
    product_hunt_only_featured: bool = Field(default=True, alias="productHuntOnlyFeatured")
    product_hunt_dataset_id: str = Field(default="", alias="productHuntDatasetId")
    apify_tokens: list[str] = Field(default_factory=list, alias="apifyTokens")

    # Stage 2: Manual CSV Inputs
    csv_url: str = Field(default="", alias="csvUrl")
    csv_text: str = Field(default="", alias="csvText")
    jobs_csv_url: str = Field(default="", alias="jobsCsvUrl")
    jobs_csv_text: str = Field(default="", alias="jobsCsvText")

    # Stage 3: Qualification, ICP & Budget Controls
    lead_store: str = Field(default="ugc-leads", alias="leadStore", pattern=r"^[a-z0-9][a-z0-9-]{0,61}$")
    discovery_id: str = Field(default="", alias="discoveryId", pattern=r"^(?:[a-f0-9]{32})?$")
    research_ttl_hours: int = Field(default=168, ge=0, le=720, alias="researchTtlHours")
    sync_crm: bool = Field(default=False, alias="syncCrm")
    company_offset: int = Field(default=0, ge=0, alias="companyOffset")
    max_companies: int = Field(default=10, ge=1, le=500, alias="maxCompanies")
    min_qualification_score: int = Field(default=75, ge=0, le=100, alias="minQualificationScore")
    industry_preferences: list[str] = Field(
        default_factory=lambda: [
            "Consumer AI",
            "Mobile Apps",
            "EdTech",
            "Productivity",
            "Social",
            "Wellness",
            "DTC",
            "CPG",
        ],
        alias="industryPreferences",
    )
    excluded_companies: list[str] = Field(default_factory=list, alias="excludedCompanies")
    max_pages_per_company: int = Field(default=3, ge=1, le=10, alias="maxPagesPerCompany")
    max_concurrency: int = Field(default=2, ge=1, le=10, alias="maxConcurrency")
    max_estimated_cost_usd: float = Field(default=0.50, ge=0.01, alias="maxEstimatedCostUsd")

    # Stage 4: AI Provider, Gemini & Run Modes
    ai_provider: Literal["gemini", "antigravity"] = Field(default="gemini", alias="aiProvider")
    antigravity_cli: str = Field(default="agy", alias="antigravityCli")
    require_revenue_quote: bool = Field(default=True, alias="requireRevenueQuote")
    require_business_email: bool = Field(default=False, alias="requireBusinessEmail")
    gemini_model: str = Field(default="gemini-2.5-flash", alias="geminiModel")
    gemini_api_key: str = Field(default="", alias="geminiApiKey")
    disable_ai: bool = Field(default=False, alias="disableAi")
    dry_run: bool = Field(default=False, alias="dryRun")

    @field_validator("apify_tokens", mode="before")
    @classmethod
    def _parse_apify_tokens(cls, value: Any) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            raw_items = re.split(r"[\s,;]+", value)
        elif isinstance(value, (list, tuple)):
            raw_items = []
            for item in value:
                if item is None:
                    continue
                raw_items.extend(re.split(r"[\s,;]+", str(item)))
        else:
            raw_items = [str(value)]
        return list(dict.fromkeys(tok.strip() for tok in raw_items if tok and tok.strip()))


class FounderRecord(BaseModel):
    """Publicly listed founder or marketing decision-maker."""

    name: str
    title: str = ""
    profile_url: str = ""
    source_url: str = ""


class GrowthJobSignal(BaseModel):
    """Open job posting indicating growth/marketing/creator hiring."""

    title: str
    company_name: str = ""
    company_slug: str = ""
    location: str = ""
    salary_range: str = ""
    job_url: str = ""
    source: str = "yc_jobs"
    is_growth_role: bool = True


class SocialLinkRecord(BaseModel):
    """Public social link found on a website or directory (activity not assumed verified)."""

    platform: str
    url: str
    source_url: str = ""
    activity_verified: bool = False


class ContactEmailRecord(BaseModel):
    """Publicly published business email (never guessed, defaults to not_checked)."""

    email: str
    source_url: str
    email_verification_status: Literal["not_checked", "verified", "failed"] = "not_checked"


class CompanyLead(BaseModel):
    """Normalized company lead from upstream YC/Crunchbase scrapers, datasets, or CSV."""

    company_name: str
    website: str = ""
    normalized_domain: str = ""
    source: str = "csv"  # csv | yc_scraper | yc_jobs | crunchbase_memo23 | crunchbase_omkar | merged
    yc_slug: str = ""
    yc_profile_url: str = ""
    yc_batch: str = ""
    crunchbase_profile_url: str = ""
    last_funding_date: str = ""
    investors_hint: list[str] = Field(default_factory=list)
    tech_stack_hints: list[str] = Field(default_factory=list)
    product_hunt_url: str = ""
    product_hunt_launch_date: str = ""
    product_hunt_upvotes: int = 0
    product_hunt_rank: str = ""
    pricing_type_hint: str = ""
    description_hint: str = ""
    industry_hint: str = ""
    funding_hint: str = ""
    location_hint: str = ""
    team_size_hint: str = ""
    known_founders: list[FounderRecord] = Field(default_factory=list)
    open_growth_jobs: list[GrowthJobSignal] = Field(default_factory=list)
    known_socials: list[SocialLinkRecord] = Field(default_factory=list)
    known_emails: list[ContactEmailRecord] = Field(default_factory=list)
    original_fields: dict[str, Any] = Field(default_factory=dict)


class PageSnapshot(BaseModel):
    """Compact extracted representation of one fetched public webpage."""

    url: str
    page_type: str  # homepage | pricing | product | about | team | careers | contact | other
    status_code: int
    title: str = ""
    meta_description: str = ""
    headings: list[str] = Field(default_factory=list)
    text_excerpt: str = ""


class EnrichedCompany(BaseModel):
    """Structured public evidence assembled before Gemini evaluation."""

    lead: CompanyLead
    official_website: str = ""
    enrichment_status: Literal["complete", "partial", "incomplete", "dry_run"] = "incomplete"
    access_restricted: bool = False
    access_restriction_notes: list[str] = Field(default_factory=list)

    # Collected evidence fields
    product_description: str = ""
    target_customers: str = ""
    industry_signals: list[str] = Field(default_factory=list)
    launch_status_evidence: list[str] = Field(default_factory=list)
    pricing_monetization_evidence: list[str] = Field(default_factory=list)
    funding_evidence: list[str] = Field(default_factory=list)
    marketing_growth_signals: list[str] = Field(default_factory=list)
    growth_hiring_signals: list[str] = Field(default_factory=list)
    social_links: list[SocialLinkRecord] = Field(default_factory=list)
    decision_makers: list[FounderRecord] = Field(default_factory=list)
    business_emails: list[ContactEmailRecord] = Field(default_factory=list)
    evidence_urls: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)

    # ICP pre-check signals
    icp_tier: str = "Adjacent / Unclear"
    icp_excluded: bool = False
    exclusion_reason: str = ""
    us_based_status: Literal["confirmed_us", "non_us", "unknown"] = "unknown"

    pages_fetched: list[PageSnapshot] = Field(default_factory=list)
    raw_text_digest: str = ""


# --- Strict Gemini structured response schema (kept Gemini JSON-schema friendly) ---

class GeminiCriterionEvaluation(BaseModel):
    """Score + evidence grounding for one rubric criterion."""

    score: int = Field(ge=0, le=25)
    evidence_type: Literal["confirmed", "hypothesis", "unknown"]
    rationale: str = Field(description="Concise evidence-backed reason citing only observed facts.")


class GeminiScoreBreakdown(BaseModel):
    """Exact 100-point rubric breakdown required by Katie's qualification system."""

    fit_for_creator_led_organic_content: GeminiCriterionEvaluation = Field(
        description="Max 25 points. Fit for creator-led organic short-form video (TikTok/Reels)."
    )
    launched_usable_product: GeminiCriterionEvaluation = Field(
        description="Max 20 points. Live, usable consumer product or app (not waitlist/pre-revenue)."
    )
    evidence_of_ability_to_pay: GeminiCriterionEvaluation = Field(
        description="Max 20 points. Evidence of revenue/scale supporting $5k+ UGC campaigns (do NOT infer solely from funding; unit price irrelevant)."
    )
    marketing_activity_or_growth_intent: GeminiCriterionEvaluation = Field(
        description="Max 15 points. Verified growth hiring, paid/organic acquisition activity, or active launch/scaling signals."
    )
    specific_opportunity_for_ugc: GeminiCriterionEvaluation = Field(
        description="Max 10 points. Concrete, specific angle for creator-led short-form distribution and conversions."
    )
    identifiable_decision_maker: GeminiCriterionEvaluation = Field(
        description="Max 10 points. Publicly confirmed Founder, CEO, CMO, Head of Marketing, Head of GTM, or Head/VP of Growth."
    )


class GeminiQualificationOutput(BaseModel):
    """Structured JSON schema enforced on Gemini via google-genai response_schema."""

    revenue_quote: str = Field(default="", description="Verbatim company revenue quote from a fetched page. Empty if unavailable.")
    revenue_url: str = Field(default="", description="Fetched URL containing the revenue quote.")
    industry: str = Field(description="Specific B2C/B2B industry category grounded in evidence, or 'Unknown'.")
    product_description: str = Field(description="1-2 sentence factual description of what the company sells.")
    icp_tier: Literal[
        "Primary (Consumer Tech / Accelerator)",
        "Secondary (DTC / CPG)",
        "Adjacent / Unclear",
        "Excluded",
    ]
    icp_excluded: bool = Field(
        description="True if pure B2B enterprise, pre-revenue/waitlist-only, UGC agency competitor, or past client."
    )
    exclusion_reason: str = Field(
        description="Empty string if not excluded; otherwise concise factual reason."
    )
    score_breakdown: GeminiScoreBreakdown
    confidence: Literal["high", "medium", "low"]
    buying_signals: list[str] = Field(
        description="Evidence-backed signals prefixed with '[Confirmed]' or '[Hypothesis]'."
    )
    missing_information: list[str] = Field(
        description="Specific unknown facts (e.g., unconfirmed MRR, unverified social activity, missing decision-maker)."
    )
    decision_maker: str = Field(
        description="Publicly confirmed decision-maker name from provided evidence ONLY, else empty string."
    )
    decision_maker_title: str = Field(
        description="Publicly confirmed job title from provided evidence ONLY, else empty string."
    )
    specific_observation: str = Field(
        description="One concrete, factual observation grounded in an actual evidence URL (no generic compliments)."
    )
    ugc_growth_opportunity: str = Field(
        description="One specific UGC short-form video growth opportunity tailored to this product."
    )
    personalization_angle: str = Field(
        description="Suggested outreach angle summarizing why Katie's UGC agency is relevant now."
    )
    email_opening: str = Field(
        description="Short, natural 1-2 sentence draft email opening for human review. No generic praise, no fabricated stats, no unverified 'recently launched' claims."
    )
    observation_evidence_url: str = Field(
        description="Exact URL from the provided evidence_urls supporting the observation, or empty string."
    )
    review_required: bool = Field(
        description="True if research is incomplete, low confidence, excluded, or needs manual verification."
    )


class TokenUsage(BaseModel):
    """Gemini API token usage and estimated USD cost tracking."""

    prompt_tokens: int = 0
    candidate_tokens: int = 0
    total_tokens: int = 0
    api_calls: int = 0
    estimated_gemini_cost_usd: float = 0.0


class LeadOutput(BaseModel):
    """Final exported record matching all required Section 9 fields plus ICP & contact metadata."""

    @computed_field
    @property
    def qualified(self) -> bool:
        return self.meets_min_score and not self.review_required and not self.icp_excluded

    # Required core fields (Section 9 exact keys)
    company_name: str
    website: str = ""
    industry: str = "Unknown"
    product_description: str = ""
    qualification_score: int = 0
    qualification_status: Literal[
        "High-priority candidate",
        "Qualified candidate",
        "Manual review",
        "Low priority",
    ] = "Low priority"
    confidence: Literal["high", "medium", "low"] = "low"
    score_breakdown: dict[str, Any] = Field(default_factory=dict)
    buying_signals: list[str] = Field(default_factory=list)
    evidence_urls: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    decision_maker: str = ""
    decision_maker_title: str = ""
    business_email: str = ""
    email_verification_status: Literal["not_checked", "verified", "failed"] = "not_checked"
    personalization_angle: str = ""
    email_opening: str = ""
    review_required: bool = True
    research_timestamp: str = ""

    # ICP, contact provenance & personalization fields
    icp_tier: str = "Adjacent / Unclear"
    icp_excluded: bool = False
    exclusion_reason: str = ""
    us_based_status: str = "unknown"
    yc_batch: str = ""
    crunchbase_url: str = ""
    funding_summary: str = ""
    product_hunt_url: str = ""
    launch_date: str = ""
    growth_hiring_signals: list[str] = Field(default_factory=list)
    decision_maker_profile_url: str = ""
    email_source_url: str = ""
    specific_observation: str = ""
    ugc_growth_opportunity: str = ""
    observation_evidence_url: str = ""
    meets_min_score: bool = False
    enrichment_status: str = "incomplete"
    ai_evaluation_mode: str = "gemini"  # gemini | disabled | dry_run | quota_unavailable | error
    lead_source: str = "csv"
    original_fields: dict[str, Any] = Field(default_factory=dict)


class RunSummary(BaseModel):
    """Run-level telemetry, budget estimate, and qualification summary."""

    actor_name: str = "ugc-lead-qualifier"
    run_timestamp: str
    execution_mode: str  # full | disable_ai | dry_run
    upstream_scrapers_invoked: list[str] = Field(default_factory=list)
    total_raw_records: int = 0
    deduplicated_records: int = 0
    processed_companies: int = 0
    skipped_due_to_max_companies: int = 0
    skipped_due_to_budget_cap: int = 0
    growth_jobs_matched: int = 0
    counts_by_status: dict[str, int] = Field(default_factory=dict)
    discovery_id: str = ""
    research_cache_hits: int = 0
    crm_synced: int = 0
    crm_unchanged: int = 0
    crm_failed: int = 0
    company_offset: int = 0
    next_company_offset: int | None = None
    qualified_above_threshold: int = 0
    min_qualification_score: int = 75
    icp_excluded_count: int = 0
    review_required_count: int = 0
    ai_provider: str = "gemini"
    gemini_model: str = ""
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    estimated_apify_compute_usd: float = 0.0
    estimated_total_cost_usd: float = 0.0
    cost_ceiling_usd: float = 0.50
    cost_ceiling_reached: bool = False
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
