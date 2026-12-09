"""Unit tests for Gemini qualification guardrails, rubric math, quota handling, and secret redaction."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from src.models import (
    ActorInput,
    CompanyLead,
    ContactEmailRecord,
    EnrichedCompany,
    GeminiCriterionEvaluation,
    GeminiQualificationOutput,
    GeminiScoreBreakdown,
    PageSnapshot,
)
from src.qualifier import GeminiQualifier, apply_post_validation_guardrails
from src.utils import BudgetTracker, redact_secrets


def _sample_enriched(with_dm: bool = False, excluded: bool = False) -> EnrichedCompany:
    return EnrichedCompany(
        lead=CompanyLead(company_name="FocusApp", website="https://focusapp.test", normalized_domain="focusapp.test"),
        official_website="https://focusapp.test",
        enrichment_status="complete",
        product_description="Consumer productivity timer app for students.",
        evidence_urls=["https://focusapp.test", "https://focusapp.test/pricing"],
        business_emails=[
            ContactEmailRecord(
                email="hello@focusapp.test",
                source_url="https://focusapp.test",
                email_verification_status="not_checked",
            )
        ],
        pages_fetched=[
            PageSnapshot(
                url="https://focusapp.test",
                page_type="homepage",
                status_code=200,
                title="FocusApp",
                text_excerpt="FocusApp productivity mobile app $7.99/mo",
            )
        ],
        icp_tier="Excluded" if excluded else "Primary (Consumer Tech / Accelerator)",
        icp_excluded=excluded,
        exclusion_reason="Pure B2B enterprise" if excluded else "",
        us_based_status="confirmed_us",
    )


def test_post_validation_enforces_unknown_zero_and_blocks_hallucinated_dm() -> None:
    enriched = _sample_enriched(with_dm=False, excluded=False)

    # Simulate an over-eager LLM that assigns points to an 'unknown' criterion,
    # invents a decision-maker, invents a bad URL, and writes "confirmed buyer"
    gemini_out = GeminiQualificationOutput(
        industry="Consumer Productivity",
        product_description="Confirmed buyer mobile app for student study timers.",
        icp_tier="Primary (Consumer Tech / Accelerator)",
        icp_excluded=False,
        exclusion_reason="",
        score_breakdown=GeminiScoreBreakdown(
            fit_for_creator_led_organic_content=GeminiCriterionEvaluation(
                score=22, evidence_type="confirmed", rationale="Strong student POV video potential"
            ),
            launched_usable_product=GeminiCriterionEvaluation(
                score=18, evidence_type="confirmed", rationale="Live app with checkout"
            ),
            evidence_of_ability_to_pay=GeminiCriterionEvaluation(
                score=15, evidence_type="unknown", rationale="MRR unknown"
            ),
            marketing_activity_or_growth_intent=GeminiCriterionEvaluation(
                score=10, evidence_type="hypothesis", rationale="Active pricing page"
            ),
            specific_opportunity_for_ugc=GeminiCriterionEvaluation(
                score=9, evidence_type="confirmed", rationale="Study-with-me TikTok demos"
            ),
            identifiable_decision_maker=GeminiCriterionEvaluation(
                score=8, evidence_type="confirmed", rationale="Hallucinated founder John Doe"
            ),
        ),
        confidence="medium",
        buying_signals=["[Confirmed] Live student app — confirmed buyer"],
        missing_information=[],
        decision_maker="John Doe (Hallucinated)",
        decision_maker_title="CEO",
        specific_observation="Live student study timer app on focusapp.test",
        ugc_growth_opportunity="Study-with-me TikTok creator series",
        personalization_angle="Organic TikTok distribution for student study habits",
        email_opening="Noticed FocusApp is built for student study sessions. Curious whether creator-led short-form is part of your acquisition mix yet.",
        observation_evidence_url="https://hallucinated-url.invalid/fake",
        review_required=False,
    )

    result = apply_post_validation_guardrails(
        enriched=enriched,
        gemini_out=gemini_out,
        min_qualification_score=75,
    )

    # Unknown criterion forced to 0; hallucinated DM forced to 0 and cleared!
    assert result.score_breakdown["evidence_of_ability_to_pay"]["score"] == 0
    assert result.score_breakdown["identifiable_decision_maker"]["score"] == 0
    assert result.decision_maker == ""
    assert result.decision_maker_title == ""

    # Exact arithmetic: 22 + 18 + 0 + 10 + 9 + 0 = 59 -> Low priority
    assert result.qualification_score == 59
    assert result.qualification_status == "Low priority"
    assert result.meets_min_score is False

    # Email grounded in collected evidence only, strictly not_checked
    assert result.business_email == "hello@focusapp.test"
    assert result.email_verification_status == "not_checked"

    # Hallucinated evidence URL replaced with real verified evidence URL
    assert result.observation_evidence_url == "https://focusapp.test"

    # Overclaiming "confirmed buyer" sanitized
    assert "confirmed buyer" not in result.product_description.lower()
    assert all("confirmed buyer" not in sig.lower() for sig in result.buying_signals)


def test_disable_ai_and_quota_exhaustion_do_not_crash_or_fallback_to_paid_model() -> None:
    enriched = _sample_enriched()
    budget = BudgetTracker(max_estimated_cost_usd=0.50)

    # 1. Explicit disableAi=True
    q_disabled = GeminiQualifier(ActorInput(disableAi=True), budget)
    warnings: list[str] = []
    res_disabled = asyncio.run(q_disabled.qualify(enriched, warnings))
    assert res_disabled.ai_evaluation_mode == "disabled"
    assert res_disabled.qualification_score == 0
    assert res_disabled.review_required is True
    assert res_disabled.business_email == "hello@focusapp.test"

    # 2. Hard quota exhaustion (429 limit: 0)
    class _QuotaFailModels:
        def generate_content(self, **_kwargs):
            raise RuntimeError("429 RESOURCE_EXHAUSTED: exceeded your current quota (limit: 0) on free tier")

    fake_client = SimpleNamespace(models=_QuotaFailModels())
    q_quota = GeminiQualifier(
        ActorInput(geminiModel="gemini-2.5-flash", geminiApiKey="AIzaFakeKeyForTestOnly1234567890"),
        budget,
        genai_client=fake_client,
    )
    quota_warnings: list[str] = []
    res_quota = asyncio.run(q_quota.qualify(enriched, quota_warnings))
    assert res_quota.ai_evaluation_mode == "quota_unavailable"
    assert q_quota.quota_exhausted is True
    assert any("google ai pro" in w.lower() and "disableai=true" in w.lower() for w in quota_warnings)
    # API key must never leak into warnings!
    assert all("AIzaFakeKey" not in w for w in quota_warnings)


def test_secret_redaction_strips_apify_and_gemini_keys() -> None:
    raw = "Auth failed: Bearer apify_api_ABCDEF1234567890xyz and key=AIzaSyD1234567890abcdefghijk"
    cleaned = redact_secrets(raw)
    assert "apify_api_ABCDEF" not in cleaned
    assert "AIzaSyD" not in cleaned
    assert "REDACTED" in cleaned
