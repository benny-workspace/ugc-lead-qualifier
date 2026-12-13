"""Stage 8: Full end-to-end Actor pipeline test with 3 mock companies + YC jobs CSV."""

from __future__ import annotations

import asyncio
import csv
import io
from pathlib import Path
from types import SimpleNamespace

import httpx

from src.exporter import render_leads_csv
from src.main import run_pipeline
from src.models import (
    ActorInput,
    GeminiCriterionEvaluation,
    GeminiQualificationOutput,
    GeminiScoreBreakdown,
)

REQUIRED_OUTPUT_KEYS = {
    "company_name",
    "website",
    "industry",
    "product_description",
    "qualification_score",
    "qualification_status",
    "confidence",
    "score_breakdown",
    "buying_signals",
    "evidence_urls",
    "missing_information",
    "decision_maker",
    "decision_maker_title",
    "business_email",
    "email_verification_status",
    "personalization_angle",
    "email_opening",
    "review_required",
    "research_timestamp",
}

MOCK_ROUTES = {
    "https://pulseai.mock.test/robots.txt": (200, "User-agent: *\nAllow: /\n", {"content-type": "text/plain"}),
    "https://pulseai.mock.test": (
        200,
        """
        <html>
          <head>
            <title>PulseAI Wellness — Daily Recovery & Habit Coach</title>
            <meta name="description" content="AI-powered daily recovery and habit mobile app for iOS." />
            <script src="https://connect.facebook.net/en_US/fbevents.js"></script>
            <script src="https://analytics.tiktok.com/i18n/pixel/events.js"></script>
          </head>
          <body>
            <h1>Recover Faster Every Morning</h1>
            <p>Built for busy runners and wellness seekers in San Francisco, CA. Backed by Y Combinator W25.</p>
            <a href="https://apps.apple.com/us/app/pulseai/id999001">Download on the App Store</a>
            <a href="/pricing">Pricing</a>
            <a href="/about">About</a>
            <a href="https://tiktok.com/@pulseai">TikTok</a>
            <a href="mailto:growth@pulseai.mock.test">growth@pulseai.mock.test</a>
          </body>
        </html>
        """,
        {"content-type": "text/html"},
    ),
    "https://pulseai.mock.test/pricing": (
        200,
        "<html><body><h1>Membership</h1><p>Start free trial, then $12.99/month. Cancel anytime.</p></body></html>",
        {"content-type": "text/html"},
    ),
    "https://pulseai.mock.test/about": (
        200,
        """
        <html><body>
          <h1>Team</h1>
          <div><span>Maya Lin</span><span>Co-Founder & CEO</span><a href="https://linkedin.com/in/mayalin">LinkedIn</a></div>
        </body></html>
        """,
        {"content-type": "text/html"},
    ),
    "https://kubevault.mock.test/robots.txt": (200, "User-agent: *\nAllow: /\n", {"content-type": "text/plain"}),
    "https://kubevault.mock.test": (
        200,
        """
        <html>
          <head><title>KubeVault Enterprise — Kubernetes Observability</title></head>
          <body>
            <h1>Enterprise Kubernetes Security & SOC2 Observability Platform</h1>
            <p>Zero-trust developer infrastructure with SAML SSO and SIEM integration for Fortune 500 DevOps teams.</p>
          </body>
        </html>
        """,
        {"content-type": "text/html"},
    ),
}


class _FakeGeminiClient:
    """Deterministic mock google-genai client returning valid Pydantic outputs + usage metadata."""

    class _Models:
        def generate_content(self, *, model: str, contents: str, config=None):
            usage = SimpleNamespace(prompt_token_count=900, candidates_token_count=320, total_token_count=1220)

            if "PulseAI Wellness" in contents:
                parsed = GeminiQualificationOutput(
                    industry="Consumer AI / Wellness",
                    product_description="AI-powered daily recovery and habit mobile app for iOS.",
                    icp_tier="Primary (Consumer Tech / Accelerator)",
                    icp_excluded=False,
                    exclusion_reason="",
                    score_breakdown=GeminiScoreBreakdown(
                        fit_for_creator_led_organic_content=GeminiCriterionEvaluation(
                            score=24, evidence_type="confirmed", rationale="Daily wellness/habit mobile app fits TikTok/Reels POV content"
                        ),
                        launched_usable_product=GeminiCriterionEvaluation(
                            score=19, evidence_type="confirmed", rationale="Live iOS App Store listing and free-trial subscription"
                        ),
                        evidence_of_ability_to_pay=GeminiCriterionEvaluation(
                            score=14, evidence_type="hypothesis", rationale="YC W25 + live $12.99/mo subscription + hiring Head of Growth ($150k-$190k), though MRR is unconfirmed"
                        ),
                        marketing_activity_or_growth_intent=GeminiCriterionEvaluation(
                            score=15, evidence_type="confirmed", rationale="Hiring Head of Growth on YC Jobs plus active Meta and TikTok pixels"
                        ),
                        specific_opportunity_for_ugc=GeminiCriterionEvaluation(
                            score=9, evidence_type="confirmed", rationale="Morning routine / recovery score UGC hooks can scale organic installs"
                        ),
                        identifiable_decision_maker=GeminiCriterionEvaluation(
                            score=10, evidence_type="confirmed", rationale="Maya Lin, Co-Founder & CEO publicly listed with LinkedIn"
                        ),
                    ),
                    confidence="medium",
                    buying_signals=[
                        "[Confirmed] Hiring Head of Growth ($150k-$190k) on YC Work at a Startup",
                        "[Confirmed] Active Meta and TikTok pixels on pulseai.mock.test",
                        "[Confirmed] Live iOS App Store listing with $12.99/mo membership",
                    ],
                    missing_information=["Exact monthly revenue (MRR) not publicly disclosed"],
                    decision_maker="Maya Lin",
                    decision_maker_title="Co-Founder & CEO",
                    specific_observation="PulseAI Wellness has a live iOS recovery app with active Meta/TikTok pixels and an open Head of Growth role.",
                    ugc_growth_opportunity="Creator-led morning recovery POV videos demonstrating the app's daily readiness workflow on TikTok and Reels.",
                    personalization_angle="Help scale organic short-form installs alongside paid social before hiring a full internal creator team.",
                    email_opening="Noticed you're hiring a Head of Growth for PulseAI while scaling the iOS app. Curious whether creator-led short-form is part of your organic acquisition mix yet.",
                    observation_evidence_url="https://pulseai.mock.test",
                    review_required=False,
                )
            elif "KubeVault Enterprise" in contents:
                parsed = GeminiQualificationOutput(
                    industry="B2B Enterprise / DevOps",
                    product_description="Enterprise Kubernetes security and SOC2 observability platform for DevOps teams.",
                    icp_tier="Excluded",
                    icp_excluded=True,
                    exclusion_reason="Pure B2B enterprise DevOps infrastructure business",
                    score_breakdown=GeminiScoreBreakdown(
                        fit_for_creator_led_organic_content=GeminiCriterionEvaluation(score=0, evidence_type="confirmed", rationale="Enterprise Kubernetes DevOps is not B2C UGC"),
                        launched_usable_product=GeminiCriterionEvaluation(score=12, evidence_type="confirmed", rationale="Live B2B enterprise platform"),
                        evidence_of_ability_to_pay=GeminiCriterionEvaluation(score=10, evidence_type="hypothesis", rationale="Enterprise B2B"),
                        marketing_activity_or_growth_intent=GeminiCriterionEvaluation(score=0, evidence_type="unknown", rationale="No consumer marketing signals"),
                        specific_opportunity_for_ugc=GeminiCriterionEvaluation(score=0, evidence_type="confirmed", rationale="No consumer UGC fit"),
                        identifiable_decision_maker=GeminiCriterionEvaluation(score=0, evidence_type="unknown", rationale="Not target marketing/founder DM"),
                    ),
                    confidence="high",
                    buying_signals=[],
                    missing_information=[],
                    decision_maker="",
                    decision_maker_title="",
                    specific_observation="Pure B2B enterprise Kubernetes platform.",
                    ugc_growth_opportunity="",
                    personalization_angle="",
                    email_opening="",
                    observation_evidence_url="https://kubevault.mock.test",
                    review_required=True,
                )
            else:
                parsed = GeminiQualificationOutput(
                    industry="Consumer",
                    product_description="Stealth consumer goods project (website unavailable).",
                    icp_tier="Adjacent / Unclear",
                    icp_excluded=False,
                    exclusion_reason="",
                    score_breakdown=GeminiScoreBreakdown(
                        fit_for_creator_led_organic_content=GeminiCriterionEvaluation(score=0, evidence_type="unknown", rationale="Website missing"),
                        launched_usable_product=GeminiCriterionEvaluation(score=0, evidence_type="unknown", rationale="No product URL"),
                        evidence_of_ability_to_pay=GeminiCriterionEvaluation(score=0, evidence_type="unknown", rationale="Unknown"),
                        marketing_activity_or_growth_intent=GeminiCriterionEvaluation(score=0, evidence_type="unknown", rationale="Unknown"),
                        specific_opportunity_for_ugc=GeminiCriterionEvaluation(score=0, evidence_type="unknown", rationale="Unknown"),
                        identifiable_decision_maker=GeminiCriterionEvaluation(score=0, evidence_type="unknown", rationale="None listed"),
                    ),
                    confidence="low",
                    buying_signals=[],
                    missing_information=["No company website available for verification"],
                    decision_maker="",
                    decision_maker_title="",
                    specific_observation="",
                    ugc_growth_opportunity="",
                    personalization_angle="",
                    email_opening="",
                    observation_evidence_url="",
                    review_required=True,
                )

            return SimpleNamespace(parsed=parsed, usage_metadata=usage, text=parsed.model_dump_json())

    def __init__(self) -> None:
        self.models = self._Models()


def test_end_to_end_3_mock_companies_pipeline(tmp_path: Path) -> None:
    companies_csv = tmp_path / "companies.csv"
    companies_csv.write_text(
        "company_name,website,industry,location,CRM Lead ID\n"
        "PulseAI Wellness,https://pulseai.mock.test,Consumer wellness app,USA,LEAD-001\n"
        "KubeVault Enterprise,https://kubevault.mock.test,B2B enterprise software,USA,\n"
        "QuietBrand Labs,,,,\n",
        encoding="utf-8",
    )
    jobs_csv = tmp_path / "jobs.csv"
    jobs_csv.write_text(
        "company_name,website,title\nPulseAI Wellness,https://pulseai.mock.test,Head of Growth\n",
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        key = str(request.url).rstrip("/")
        if key in MOCK_ROUTES:
            code, body, headers = MOCK_ROUTES[key]
            return httpx.Response(code, text=body, headers=headers)
        return httpx.Response(404, text="Not found", headers={"content-type": "text/html"})

    actor_input = ActorInput(
        csvUrl=str(companies_csv),
        jobsCsvUrl=str(jobs_csv),
        maxCompanies=10,
        minQualificationScore=75,
        maxPagesPerCompany=3,
        maxConcurrency=2,
        geminiModel="gemini-2.5-flash",
    )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await run_pipeline(
                actor_input,
                http_client=client,
                genai_client=_FakeGeminiClient(),
                per_domain_delay_secs=0,
            )

    results, summary = asyncio.run(_run())

    # All 3 processed companies exported, sorted highest score first!
    assert len(results) == 3
    assert summary.processed_companies == 3
    assert summary.growth_jobs_matched == 1
    assert summary.qualified_above_threshold == 0
    assert summary.icp_excluded_count == 1
    assert summary.token_usage.api_calls == 1
    assert summary.token_usage.total_tokens == 1220
    assert summary.token_usage.estimated_gemini_cost_usd > 0

    # Verify required Section 9 keys exist on every exported JSON record
    for rec in results:
        dumped = rec.model_dump(mode="json")
        assert REQUIRED_OUTPUT_KEYS.issubset(dumped.keys())

    # 1st place: PulseAI Wellness -> High-priority candidate (91/100)
    top = results[0]
    assert top.company_name == "PulseAI Wellness"
    assert top.qualification_score == 91
    assert top.qualification_status == "High-priority candidate"
    assert top.meets_min_score is True
    assert top.review_required is True
    assert "Unconfirmed criterion: evidence_of_ability_to_pay" in top.missing_information
    assert top.icp_excluded is False
    assert top.decision_maker == "Maya Lin"
    assert top.decision_maker_profile_url == "https://linkedin.com/in/mayalin"
    assert top.business_email == "growth@pulseai.mock.test"
    assert top.email_verification_status == "not_checked"
    assert top.observation_evidence_url == "https://pulseai.mock.test"
    assert "Head of Growth" in " ".join(top.growth_hiring_signals)
    assert top.email_opening != ""
    assert top.original_fields["CRM Lead ID"] == "LEAD-001"

    # Excluded & Incomplete records are both exported with review_required=True and no outreach email
    by_name = {r.company_name: r for r in results}
    kube = by_name["KubeVault Enterprise"]
    assert kube.icp_excluded is True
    assert kube.qualification_status == "Low priority"
    assert kube.qualification_score <= 35
    assert kube.email_opening == ""
    assert kube.review_required is True

    quiet = by_name["QuietBrand Labs"]
    assert quiet.website == ""
    assert quiet.enrichment_status == "incomplete"
    assert quiet.qualification_score == 0
    assert quiet.review_required is True
    assert quiet.email_opening == ""

    # Verify downloadable CSV export preserves original columns (e.g., CRM Lead ID)
    csv_out = render_leads_csv(results)
    rows = list(csv.DictReader(io.StringIO(csv_out)))
    assert len(rows) == 3
    assert rows[0]["company_name"] == "PulseAI Wellness"
    assert rows[0]["CRM Lead ID"] == "LEAD-001"
    assert rows[0]["email_verification_status"] == "not_checked"


def test_dry_run_and_max_companies_and_upstream_scrape_first(monkeypatch) -> None:
    """Verify dry-run skips web/AI calls and upstream scrape-first joins YC companies + YC jobs."""
    from src import upstream_scrapers

    async def fake_call_upstream(actor_id: str, run_input: dict, timeout_secs: int = 180):
        if actor_id == upstream_scrapers.YC_COMPANIES_ACTOR_ID:
            return [
                {
                    "name": "PulseAI Wellness",
                    "slug": "pulseai-wellness",
                    "url": "https://www.ycombinator.com/companies/pulseai-wellness",
                    "website": "https://pulseai.mock.test",
                    "oneLiner": "AI wellness habit app",
                    "batch": "W25",
                    "industry": "Consumer",
                    "location": "San Francisco, CA",
                    "founders": [{"name": "Maya Lin", "title": "Co-Founder & CEO", "linkedinUrl": "https://linkedin.com/in/mayalin"}],
                },
                {
                    "name": "ExtraCo",
                    "slug": "extraco",
                    "website": "https://extraco.mock.test",
                    "batch": "W25",
                    "industry": "Consumer",
                },
            ]
        if actor_id == upstream_scrapers.YC_JOBS_ACTOR_ID:
            return [
                {
                    "title": "Head of Growth",
                    "roleCategory": "Marketing",
                    "companyName": "PulseAI Wellness",
                    "companySlug": "pulseai-wellness",
                    "location": "San Francisco, CA",
                    "salaryRange": "$160k",
                    "jobUrl": "https://www.workatastartup.com/jobs/777",
                    "ycBatch": "W25",
                    "website": "https://pulseai.mock.test",
                }
            ]
        return []

    monkeypatch.setattr(upstream_scrapers, "_call_upstream_actor", fake_call_upstream)

    def handler(request: httpx.Request) -> httpx.Response:
        key = str(request.url).rstrip("/")
        if key in MOCK_ROUTES:
            code, body, headers = MOCK_ROUTES[key]
            return httpx.Response(code, text=body, headers=headers)
        return httpx.Response(404, text="Not found", headers={"content-type": "text/html"})

    # 1. Scrape-first live mock + maxCompanies=1 budget cap
    actor_input = ActorInput(
        runUpstreamScrapers=True,
        runYcJobsScraper=True,
        maxCompanies=1,
        maxPagesPerCompany=2,
        disableAi=True,
    )

    async def _run_scrape_first():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await run_pipeline(actor_input, http_client=client, per_domain_delay_secs=0)

    results, summary = asyncio.run(_run_scrape_first())
    assert upstream_scrapers.YC_COMPANIES_ACTOR_ID in summary.upstream_scrapers_invoked
    assert upstream_scrapers.YC_JOBS_ACTOR_ID in summary.upstream_scrapers_invoked
    assert summary.deduplicated_records == 2
    assert summary.processed_companies == 1
    assert summary.skipped_due_to_max_companies == 1
    assert summary.growth_jobs_matched == 1
    assert results[0].company_name == "PulseAI Wellness"
    assert any("Head of Growth" in g for g in results[0].growth_hiring_signals)

    # 2. Dry-run mode skips both upstream calls and web/AI calls
    dry_input = ActorInput(
        runUpstreamScrapers=True,
        csvText="company_name,website\nPulseAI Wellness,https://pulseai.mock.test\n",
        dryRun=True,
    )
    dry_results, dry_summary = asyncio.run(run_pipeline(dry_input, per_domain_delay_secs=0))
    assert dry_summary.execution_mode == "dry_run"
    assert dry_summary.upstream_scrapers_invoked == []
    assert dry_summary.token_usage.api_calls == 0
    assert len(dry_results) == 1
    assert dry_results[0].enrichment_status == "dry_run"
    assert dry_results[0].ai_evaluation_mode == "dry_run"


def test_unified_5_actor_scrape_first_yc_crunchbase_producthunt_pipeline(monkeypatch) -> None:
    """Verify all 5 upstream Apify Actors (2 YC + 2 Crunchbase + Product Hunt) run and merge cleanly."""
    from src import upstream_scrapers

    async def fake_call_all_5(actor_id: str, run_input: dict, timeout_secs: int = 180):
        if actor_id == upstream_scrapers.YC_COMPANIES_ACTOR_ID:
            return [
                {
                    "name": "PulseAI Wellness",
                    "slug": "pulseai-wellness",
                    "url": "https://www.ycombinator.com/companies/pulseai-wellness",
                    "website": "https://pulseai.mock.test",
                    "oneLiner": "AI daily recovery app for iOS",
                    "batch": "W25",
                    "industry": "Consumer",
                    "location": "San Francisco, CA",
                }
            ]
        if actor_id == upstream_scrapers.YC_JOBS_ACTOR_ID:
            return [
                {
                    "title": "Head of Growth",
                    "roleCategory": "Marketing",
                    "companyName": "PulseAI Wellness",
                    "companySlug": "pulseai-wellness",
                    "location": "San Francisco, CA",
                    "salaryRange": "$170k",
                    "jobUrl": "https://www.workatastartup.com/jobs/888",
                    "ycBatch": "W25",
                    "website": "https://pulseai.mock.test",
                }
            ]
        if actor_id == upstream_scrapers.CRUNCHBASE_MEMO23_ACTOR_ID:
            return [
                {
                    "name": "PulseAI Wellness",
                    "permalink": "pulseai-wellness",
                    "website": "https://pulseai.mock.test",
                    "totalFunding": 4200000,
                    "lastFundingType": "Seed",
                    "lastFundingAt": "2026-09-01",
                    "investors": ["Y Combinator", "a16z Speedrun"],
                    "techStack": ["TikTok Pixel", "RevenueCat"],
                }
            ]
        if actor_id == upstream_scrapers.CRUNCHBASE_OMKAR_ACTOR_ID:
            return [
                {
                    "id": "sunbeam-matcha",
                    "name": "Sunbeam Matcha",
                    "crunchbase_url": "https://www.crunchbase.com/organization/sunbeam-matcha",
                    "website": "https://sunbeam.mock.test",
                    "description": "Direct-to-consumer ceremonial matcha beverage brand.",
                    "industries": ["DTC", "Food and Beverage"],
                    "headquarters": "Austin, TX, United States",
                    "funding_stage": "Seed",
                    "email": "partnerships@sunbeam.mock.test",
                }
            ]
        if actor_id == upstream_scrapers.PRODUCT_HUNT_ACTOR_ID:
            return [
                {
                    "name": "PulseAI Wellness",
                    "tagline": "AI daily recovery coach on iOS",
                    "productHuntUrl": "https://www.producthunt.com/posts/pulseai-wellness",
                    "website": "https://pulseai.mock.test",
                    "launchDate": "2026-12-03",
                    "upvoteCount": 510,
                    "dailyRank": 1,
                    "pricingType": "Freemium",
                    "isFeatured": True,
                    "isPromoted": False,
                },
                {
                    "name": "StudyBuddy AI",
                    "tagline": "Consumer AI flashcard and study app for college students",
                    "productHuntUrl": "https://www.producthunt.com/posts/studybuddy-ai",
                    "website": "https://studybuddy.mock.test",
                    "launchDate": "2026-12-05",
                    "upvoteCount": 420,
                    "dailyRank": 3,
                    "categories": ["EdTech", "Mobile Apps"],
                    "pricingType": "Freemium",
                    "isFeatured": True,
                    "isPromoted": False,
                    "team": [{"name": "Leo Gomez", "title": "Co-Founder & CEO", "twitterUrl": "https://x.com/leogomez"}],
                },
            ]
        return []

    monkeypatch.setattr(upstream_scrapers, "_call_upstream_actor", fake_call_all_5)

    extra_routes = dict(MOCK_ROUTES)
    extra_routes["https://sunbeam.mock.test/robots.txt"] = (200, "User-agent: *\nAllow: /\n", {"content-type": "text/plain"})
    extra_routes["https://sunbeam.mock.test"] = (
        200,
        "<html><head><title>Sunbeam Matcha</title></head><body><h1>Shop Matcha</h1><p>Add to cart $29.00 free shipping across the USA.</p></body></html>",
        {"content-type": "text/html"},
    )
    extra_routes["https://studybuddy.mock.test/robots.txt"] = (200, "User-agent: *\nAllow: /\n", {"content-type": "text/plain"})
    extra_routes["https://studybuddy.mock.test"] = (
        200,
        "<html><head><title>StudyBuddy AI</title></head><body><h1>Ace Exams Faster</h1><p>Built for students in Boston, MA. Pro $6.99/mo.</p></body></html>",
        {"content-type": "text/html"},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        key = str(request.url).rstrip("/")
        if key in extra_routes:
            code, body, headers = extra_routes[key]
            return httpx.Response(code, text=body, headers=headers)
        return httpx.Response(404, text="Not found", headers={"content-type": "text/html"})

    actor_input = ActorInput(
        runUpstreamScrapers=True,
        runYcCompaniesScraper=True,
        runYcJobsScraper=True,
        runCrunchbaseMemo23=True,
        crunchbaseMemo23StartUrls=["https://www.crunchbase.com/organization/pulseai-wellness"],
        runCrunchbaseOmkar=True,
        crunchbaseOmkarIndustries=["Consumer", "Food and Beverage"],
        runProductHunt=True,
        productHuntTarget="weekly",
        maxCompanies=10,
        maxPagesPerCompany=2,
        disableAi=True,
    )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await run_pipeline(actor_input, http_client=client, per_domain_delay_secs=0)

    results, summary = asyncio.run(_run())

    assert set(summary.upstream_scrapers_invoked) == {
        upstream_scrapers.YC_COMPANIES_ACTOR_ID,
        upstream_scrapers.YC_JOBS_ACTOR_ID,
        upstream_scrapers.CRUNCHBASE_MEMO23_ACTOR_ID,
        upstream_scrapers.CRUNCHBASE_OMKAR_ACTOR_ID,
        upstream_scrapers.PRODUCT_HUNT_ACTOR_ID,
    }
    # PulseAI merged across YC + YC Jobs + memo23 Crunchbase + Product Hunt; plus Sunbeam + StudyBuddy = 3 unique companies!
    assert summary.deduplicated_records == 3
    assert summary.processed_companies == 3
    assert summary.growth_jobs_matched == 1

    by_name = {r.company_name: r for r in results}
    pulse = by_name["PulseAI Wellness"]
    assert pulse.yc_batch == "W25"
    assert pulse.crunchbase_url == "https://www.crunchbase.com/organization/pulseai-wellness"
    assert pulse.product_hunt_url == "https://www.producthunt.com/posts/pulseai-wellness"
    assert pulse.launch_date == "2026-12-03"
    assert "$4.2M" in pulse.funding_summary
    assert "a16z Speedrun" in pulse.funding_summary
    assert any("Head of Growth" in g for g in pulse.growth_hiring_signals)
    assert any("Product Hunt launch" in s for s in pulse.buying_signals)
    assert "https://www.crunchbase.com/organization/pulseai-wellness" in pulse.evidence_urls
    assert "https://www.producthunt.com/posts/pulseai-wellness" in pulse.evidence_urls

    sunbeam = by_name["Sunbeam Matcha"]
    assert sunbeam.icp_tier == "Secondary (DTC / CPG)"
    assert sunbeam.us_based_status == "confirmed_us"
    assert sunbeam.business_email == "partnerships@sunbeam.mock.test"
    assert sunbeam.email_verification_status == "not_checked"

    study = by_name["StudyBuddy AI"]
    assert study.icp_tier == "Primary (Consumer Tech / Accelerator)"
    assert study.us_based_status == "confirmed_us"
    assert study.decision_maker == "Leo Gomez"
    assert study.launch_date == "2026-12-05"
    assert study.product_hunt_url == "https://www.producthunt.com/posts/studybuddy-ai"


