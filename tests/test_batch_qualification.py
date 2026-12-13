import asyncio
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from apify_client import ApifyClientAsync

from src import upstream_scrapers as upstream
from src.csv_ingestion import deduplicate_leads
from src.main import run_pipeline
from src.models import ActorInput, CompanyLead, EnrichedCompany, FounderRecord, GrowthJobSignal, PageSnapshot
from src.qualifier import apply_post_validation_guardrails
from tests.test_mock_pipeline import _FakeGeminiClient


def test_client_contract_and_pagination(monkeypatch):
    client = ApifyClientAsync()
    actor, dataset = client.actor("actor"), client.dataset("dataset")
    call = create_autospec(actor.call, return_value={"status": "SUCCEEDED", "defaultDatasetId": "dataset"})
    monkeypatch.setattr(actor, "call", call)
    monkeypatch.setattr(client, "actor", lambda name: actor)
    monkeypatch.setattr(client, "dataset", lambda name: dataset)
    monkeypatch.setattr(upstream, "_apify_client", lambda: client)
    rows = [{"id": i} for i in range(2101)]

    async def page(*, offset, limit, **kwargs):
        return SimpleNamespace(items=rows[offset:offset + limit])

    monkeypatch.setattr(dataset, "list_items", page)
    assert asyncio.run(upstream._call_upstream_actor("actor", {})) == rows
    call.return_value = {"status": "FAILED", "defaultDatasetId": "dataset"}
    with pytest.raises(RuntimeError, match="FAILED"):
        asyncio.run(upstream._call_upstream_actor("actor", {}))


def test_batches_after_deduplication():
    rows = [f"Brand {i},https://brand{i}.test" for i in range(1201)]
    csv = "company_name,website\n" + "\n".join(rows[:100] + rows)
    seen = set()
    offset = 0
    for expected in (500, 500, 201):
        results, summary = asyncio.run(run_pipeline(ActorInput(
            csvText=csv, companyOffset=offset, maxCompanies=500, dryRun=True,
        )))
        assert len(results) == expected
        seen.update(r.website for r in results)
        offset = summary.next_company_offset
    assert offset is None and len(seen) == 1201


def test_ambiguous_job_is_not_attached():
    leads = deduplicate_leads([CompanyLead(company_name="Same", website=f"https://{i}.test") for i in (1, 2)])
    assert len(leads) == 2
    job = GrowthJobSignal(title="Head of Growth", company_name="Same")
    assert upstream.attach_growth_jobs_to_leads(leads, [job]) == 0


@pytest.mark.parametrize("quote,location,eligible", [
    ("We reached $240,001 ARR.", "confirmed_us", True),
    ("We reached $240,000 ARR.", "confirmed_us", False),
    ("We reached $240,001 ARR.", "unknown", False),
    ("We reached $240,001 ARR.", "non_us", False),
    ("We reached $10M ARR.", "confirmed_us", False),
])
def test_qualification_requires_sourced_revenue_and_us_location(quote, location, eligible):
    url = "https://pulseai.mock.test"
    evaluation = _FakeGeminiClient().models.generate_content(model="", contents="PulseAI Wellness").parsed
    evaluation.score_breakdown.evidence_of_ability_to_pay.evidence_type = "confirmed"
    evaluation.revenue_quote = quote
    evaluation.revenue_url = url
    enriched = EnrichedCompany(
        lead=CompanyLead(company_name="PulseAI Wellness"), enrichment_status="complete",
        us_based_status=location, evidence_urls=[url],
        launch_status_evidence=["Live signup"], growth_hiring_signals=["Head of Growth"],
        decision_makers=[FounderRecord(name="Maya Lin", title="CEO", source_url=url)],
        pages_fetched=[PageSnapshot(url=url, page_type="about", status_code=200,
                                    text_excerpt="We reached $240,001 ARR. We reached $240,000 ARR.")],
    )
    result = apply_post_validation_guardrails(enriched=enriched, gemini_out=evaluation, min_qualification_score=75)
    assert result.meets_min_score
    assert result.qualified is eligible


def test_missing_key_stops_before_discovery(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        asyncio.run(run_pipeline(ActorInput(runUpstreamScrapers=True)))


def test_live_discovery_cannot_resume_by_offset():
    with pytest.raises(ValueError, match="stable inputs"):
        asyncio.run(run_pipeline(ActorInput(runUpstreamScrapers=True, companyOffset=500)))


def test_failed_dataset_cannot_shift_batch(monkeypatch):
    async def unavailable(dataset_id):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(upstream, "_fetch_dataset_items", unavailable)
    with pytest.raises(RuntimeError, match="Failed to load ycCompaniesDatasetId"):
        asyncio.run(run_pipeline(ActorInput(ycCompaniesDatasetId="missing", dryRun=True)))
