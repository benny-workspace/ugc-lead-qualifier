"""Tests for Antigravity pipeline provider (no GEMINI_API_KEY) and Apify multi-token failover."""

from __future__ import annotations

import asyncio
import csv
import json
from types import SimpleNamespace

import httpx
import pytest

from src import antigravity as ag
from src import upstream_scrapers as upstream
from src.ledger import Ledger
from src.main import run_pipeline
from src.models import ActorInput, EnrichedCompany, PageSnapshot
from src.qualifier import AntigravityQualifier
from src.utils import BudgetTracker
from tests.test_ledger_crm import MemoryStore
from tests.test_mock_pipeline import MOCK_ROUTES, _FakeGeminiClient


def test_resolve_apify_tokens_merges_and_deduplicates_sources(monkeypatch, tmp_path):
    import os
    for key in list(os.environ):
        if key.upper().startswith("APIFY_TOKEN"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APIFY_TOKENS", "apify_api_env1_1234567890, apify_api_env2_1234567890\napify_api_env1_1234567890")
    monkeypatch.setenv("APIFY_TOKEN", "apify_api_single_1234567890")
    monkeypatch.setenv("APIFY_TOKEN_2", "apify_api_num2_1234567890")
    monkeypatch.setenv("APIFY_TOKEN_1", "apify_api_num1_1234567890")

    tokens = upstream.resolve_apify_tokens(["apify_api_input_1234567890"])
    assert tokens == [
        "apify_api_input_1234567890",
        "apify_api_env1_1234567890",
        "apify_api_env2_1234567890",
        "apify_api_single_1234567890",
        "apify_api_num1_1234567890",
        "apify_api_num2_1234567890",
    ]

    # ActorInput accepts comma/newline string or list
    inp = ActorInput(apifyTokens="tok_a, tok_b\ntok_a")
    assert inp.apify_tokens == ["tok_a", "tok_b"]

    # Token file loader ignores comments and blank lines
    tf = tmp_path / "apify_tokens.txt"
    tf.write_text("# comment\napify_api_file1_1234567890 # inline\n\napify_api_file2_1234567890, apify_api_file3_1234567890\n")
    assert ag.load_tokens_file(tf) == [
        "apify_api_file1_1234567890",
        "apify_api_file2_1234567890",
        "apify_api_file3_1234567890",
    ]


def test_apify_token_pool_fails_over_on_quota_and_sticks_to_working_token(monkeypatch):
    class QuotaError(RuntimeError):
        status_code = 402
        type = "monthly-usage-hard-limit-exceeded"

    calls: list[tuple[str, str]] = []
    dataset_reads: list[tuple[str, str]] = []

    def fake_client(token: str | None = None):
        assert token is not None

        class _Actor:
            def __init__(self, actor_id: str):
                self.actor_id = actor_id

            async def call(self, **kwargs):
                calls.append((token, self.actor_id))
                if token == "apify_api_exhausted_1111111111":
                    raise QuotaError(f"Monthly usage hard limit exceeded for {token}")
                return {"status": "SUCCEEDED", "defaultDatasetId": f"ds-{token[-4:]}"}

        class _Dataset:
            def __init__(self, ds_id: str):
                self.ds_id = ds_id

            async def iterate_items(self, **kwargs):
                dataset_reads.append((token, self.ds_id))
                yield {"name": "PulseAI", "website": "https://pulseai.test"}

        return SimpleNamespace(actor=lambda aid: _Actor(aid), dataset=lambda did: _Dataset(did))

    monkeypatch.setattr(upstream, "_apify_client", fake_client)

    warnings: list[str] = []
    pool = upstream.ApifyTokenPool(
        ["apify_api_exhausted_1111111111", "apify_api_healthy_2222222222"],
        warnings=warnings,
    )

    first = asyncio.run(upstream._call_upstream_actor("actor-1", {}, token_pool=pool))
    second = asyncio.run(upstream._call_upstream_actor("actor-2", {}, token_pool=pool))

    assert len(first) == 1 and len(second) == 1
    # Token 1 tried once, failed with 402 -> switched to token 2; actor-2 goes straight to token 2
    assert calls == [
        ("apify_api_exhausted_1111111111", "actor-1"),
        ("apify_api_healthy_2222222222", "actor-1"),
        ("apify_api_healthy_2222222222", "actor-2"),
    ]
    # Each output dataset was read with the same token that ran the actor
    assert dataset_reads == [
        ("apify_api_healthy_2222222222", "ds-2222"),
        ("apify_api_healthy_2222222222", "ds-2222"),
    ]
    assert any("token #1" in w.lower() and "token #2" in w.lower() for w in warnings)
    # Raw token values must NEVER appear in warnings
    assert all("apify_api_exhausted" not in w and "apify_api_healthy" not in w for w in warnings)


def test_apify_aborted_billing_cycle_triggers_failover(monkeypatch):
    calls: list[str] = []

    def fake_client(token: str | None = None):
        class _Actor:
            async def call(self, **kwargs):
                calls.append(token or "")
                if token == "apify_api_exhausted_1111111111":
                    return {
                        "status": "ABORTED",
                        "statusMessage": "Actor aborted. You've reached the maximum usage for your current billing cycle.",
                        "defaultDatasetId": "ds-partial",
                    }
                return {"status": "SUCCEEDED", "defaultDatasetId": "ds-ok"}

        class _Dataset:
            async def iterate_items(self, **kwargs):
                yield {"name": "Recovered", "website": "https://recovered.test"}

        return SimpleNamespace(actor=lambda _aid: _Actor(), dataset=lambda _did: _Dataset())

    monkeypatch.setattr(upstream, "_apify_client", fake_client)
    warnings: list[str] = []
    pool = upstream.ApifyTokenPool(
        ["apify_api_exhausted_1111111111", "apify_api_backup_2222222222"],
        warnings=warnings,
    )
    rows = asyncio.run(upstream._call_upstream_actor("omkar-cloud/crunchbase-scraper", {}, token_pool=pool))
    assert rows == [{"name": "Recovered", "website": "https://recovered.test"}]
    assert calls == ["apify_api_exhausted_1111111111", "apify_api_backup_2222222222"]
    assert any("token #2" in w.lower() for w in warnings)


def test_dataset_fetch_fails_over_when_dataset_belongs_to_second_token(monkeypatch):
    class NotFoundError(RuntimeError):
        status_code = 404

    tried: list[str] = []

    def fake_client(token: str | None = None):
        class _Dataset:
            async def iterate_items(self, **kwargs):
                tried.append(token or "")
                if token == "apify_api_first_1111111111":
                    raise NotFoundError("Dataset was not found")
                yield {"name": "FoundOnSecond", "website": "https://second.test"}

        return SimpleNamespace(dataset=lambda _did: _Dataset())

    monkeypatch.setattr(upstream, "_apify_client", fake_client)
    pool = upstream.ApifyTokenPool(["apify_api_first_1111111111", "apify_api_second_2222222222"])
    rows = asyncio.run(upstream._fetch_dataset_items("ds-private", token_pool=pool))
    assert rows == [{"name": "FoundOnSecond", "website": "https://second.test"}]
    assert tried == ["apify_api_first_1111111111", "apify_api_second_2222222222"]
    # 404 on account 1 should NOT permanently mark token 1 quota-exhausted
    assert "apify_api_first_1111111111" not in pool.exhausted


def test_pipeline_runs_with_antigravity_without_gemini_api_key_and_caches(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    url = "https://pulseai.mock.test"
    quote = "We reached $1 million ARR."
    fake_ai = _FakeGeminiClient()
    runner_calls = []

    def fake_antigravity_runner(prompt: str):
        runner_calls.append(prompt)
        out = fake_ai.models.generate_content(model="", contents=prompt).parsed
        out.revenue_quote = quote
        out.revenue_url = url
        out.score_breakdown.evidence_of_ability_to_pay.evidence_type = "confirmed"
        return out

    def respond(request):
        route = str(request.url).rstrip("/")
        status, html, headers = MOCK_ROUTES.get(route, (404, "", {}))
        if route == url:
            html = html.replace("</body>", f'<p>{quote}</p><a href="/affiliate">Creator program</a></body>')
        return httpx.Response(status, text=html, headers=headers)

    async def check():
        store = MemoryStore()
        settings = ActorInput(
            aiProvider="antigravity",
            csvText=f"company_name,website,location\nPulseAI Wellness,{url},USA",
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            leads, summary = await run_pipeline(
                settings,
                store=store,
                http_client=client,
                antigravity_runner=fake_antigravity_runner,
                per_domain_delay_secs=0,
            )
            assert len(leads) == 1
            assert leads[0].ai_evaluation_mode == "antigravity"
            assert leads[0].qualified is True
            assert summary.ai_provider == "antigravity"
            assert summary.gemini_model == ""
            assert summary.qualified_above_threshold == 1
            assert len(runner_calls) == 1

            # Resume from ledger cache -> zero extra Antigravity calls
            resume = ActorInput(aiProvider="antigravity", discoveryId=summary.discovery_id)
            cached, repeat = await run_pipeline(
                resume,
                store=store,
                http_client=client,
                antigravity_runner=fake_antigravity_runner,
                per_domain_delay_secs=0,
            )
            assert cached[0].qualified is True
            assert repeat.research_cache_hits == 1
            assert len(runner_calls) == 1

    asyncio.run(check())


def test_antigravity_provider_missing_cli_stops_before_discovery(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("src.qualifier.shutil.which", lambda _name: None)
    with pytest.raises(ValueError, match="Antigravity CLI"):
        asyncio.run(run_pipeline(ActorInput(aiProvider="antigravity", antigravityCli="nonexistent-agy-bin")))


def test_antigravity_qualifier_runtime_error_never_falls_back(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaShouldNeverBeUsed1234567890")

    def boom(_prompt: str):
        raise RuntimeError("agy exited 1. Check sign-in and /usage.")

    qualifier = AntigravityQualifier(
        ActorInput(aiProvider="antigravity"),
        BudgetTracker(),
        cli_runner=boom,
    )
    enriched = EnrichedCompany(
        lead={"company_name": "FocusApp", "website": "https://focusapp.test"},
        official_website="https://focusapp.test",
        enrichment_status="complete",
        evidence_urls=["https://focusapp.test"],
        pages_fetched=[PageSnapshot(url="https://focusapp.test", page_type="homepage", status_code=200)],
    )
    warnings: list[str] = []
    res = asyncio.run(qualifier.qualify(enriched, warnings))
    assert res.ai_evaluation_mode == "quota_unavailable"
    assert qualifier.quota_exhausted is True
    assert any("never falls back" in w.lower() for w in warnings)


def test_prepare_only_and_import_scores_roundtrip(tmp_path, monkeypatch):
    output = _FakeGeminiClient().models.generate_content(model="", contents="PulseAI Wellness").parsed

    async def research(self, lead):
        return EnrichedCompany(
            lead=lead,
            official_website=lead.website,
            enrichment_status="complete",
            evidence_urls=[lead.website],
            pages_fetched=[PageSnapshot(url=lead.website, page_type="homepage", status_code=200)],
        )

    monkeypatch.setattr(ag.WebsiteEnricher, "enrich_company", research)
    csv_path = tmp_path / "leads.csv"
    csv_path.write_text("company_name,website\nPulseAI Wellness,https://pulseai.mock.test\n")

    # Step 1: prepare prompts without requiring agy
    asyncio.run(ag.run(csv_path, tmp_path, 5, "", prepare_only=True))
    prompts = json.loads((tmp_path / "PENDING_PROMPTS.json").read_text())
    assert len(prompts) == 1
    key = prompts[0]["key"]

    # Step 2: import scores evaluated by Antigravity and export CSVs
    scores_path = tmp_path / "scores.json"
    scores_path.write_text(json.dumps({key: output.model_dump()}))
    asyncio.run(ag.run(csv_path, tmp_path, 5, "", import_scores=scores_path))
    rows = list(csv.DictReader((tmp_path / "OUTPUT.csv").open()))
    assert len(rows) == 1
    assert rows[0]["ai_evaluation_mode"] == "antigravity"


def test_input_schema_json_is_valid():
    schema = json.loads(open(".actor/input_schema.json", encoding="utf-8").read())
    assert "aiProvider" in schema["properties"]
    assert "apifyTokens" in schema["properties"]
    assert schema["properties"]["apifyTokens"]["isSecret"] is True


def test_input_config_prepare_and_import_roundtrip(tmp_path, monkeypatch):
    url = "https://pulseai.mock.test"
    quote = "We reached $1 million ARR."
    output = _FakeGeminiClient().models.generate_content(model="", contents="PulseAI Wellness").parsed
    output.revenue_quote = quote
    output.revenue_url = url
    output.score_breakdown.evidence_of_ability_to_pay.evidence_type = "confirmed"

    async def research(self, lead, **kwargs):
        return EnrichedCompany(
            lead=lead,
            official_website=url,
            enrichment_status="complete",
            us_based_status="confirmed_us",
            evidence_urls=[url],
            launch_status_evidence=["Live signup/purchase CTA present"],
            growth_hiring_signals=["Hiring: Head of Growth"],
            decision_makers=[{"name": "Maya Lin", "title": "Co-Founder & CEO", "source_url": url}],
            pages_fetched=[PageSnapshot(url=url, page_type="homepage", status_code=200, text_excerpt=quote)],
        )

    monkeypatch.setattr(ag.WebsiteEnricher, "enrich_company", research)
    cfg = tmp_path / "input.json"
    cfg.write_text(json.dumps({
        "csvText": f"company_name,website,location\nPulseAI Wellness,{url},USA\n",
        "maxCompanies": 5,
    }))
    out_dir = tmp_path / "out"

    # Step 1: prepare prompts without agy CLI
    asyncio.run(ag.run_input_config(cfg, out_dir, "", prepare_only=True))
    prompts = json.loads((out_dir / "PENDING_PROMPTS.json").read_text())
    assert len(prompts) == 1
    key = prompts[0]["key"]

    # Step 2: import Antigravity scores -> outputs + summary
    scores_path = tmp_path / "scores.json"
    scores_path.write_text(json.dumps({key: output.model_dump()}))
    asyncio.run(ag.run_input_config(cfg, out_dir, "", import_scores=scores_path))

    qualified = list(csv.DictReader((out_dir / "QUALIFIED_LEADS.csv").open()))
    assert len(qualified) == 1
    assert qualified[0]["ai_evaluation_mode"] == "antigravity"
    assert qualified[0]["qualified"] == "True"
    summary = json.loads((out_dir / "RUN_SUMMARY.json").read_text())
    assert summary["ai_provider"] == "antigravity"
    assert summary["qualified_above_threshold"] == 1


def test_configurable_revenue_and_email_gates():
    from src.models import ContactEmailRecord, FounderRecord
    from src.qualifier import apply_post_validation_guardrails

    url = "https://pulseai.mock.test"
    evaluation = _FakeGeminiClient().models.generate_content(model="", contents="PulseAI Wellness").parsed
    evaluation.revenue_quote = ""
    evaluation.revenue_url = ""
    evaluation.score_breakdown.evidence_of_ability_to_pay.evidence_type = "hypothesis"

    enriched = EnrichedCompany(
        lead={"company_name": "PulseAI Wellness", "website": url},
        official_website=url,
        enrichment_status="complete",
        us_based_status="confirmed_us",
        evidence_urls=[url],
        launch_status_evidence=["Live iOS App Store listing linked"],
        funding_evidence=["Listed in Y Combinator batch W25"],
        pricing_monetization_evidence=["Public pricing observed ($12.99/mo)"],
        growth_hiring_signals=["Hiring: Head of Growth"],
        decision_makers=[FounderRecord(name="Maya Lin", title="Co-Founder & CEO", source_url=url)],
        pages_fetched=[PageSnapshot(url=url, page_type="homepage", status_code=200, text_excerpt="Live consumer app")],
    )

    # Strict revenue quote mode -> blocked
    strict = apply_post_validation_guardrails(
        enriched=enriched, gemini_out=evaluation, min_qualification_score=75,
        require_revenue_quote=True, require_business_email=False,
    )
    assert strict.qualified is False

    # Buying-intent + funded/monetized scale mode without email gate -> qualified
    buying_intent = apply_post_validation_guardrails(
        enriched=enriched, gemini_out=evaluation, min_qualification_score=75,
        require_revenue_quote=False, require_business_email=False,
    )
    assert buying_intent.qualified is True

    # With require_business_email=True and no email -> blocked; with public email -> qualified
    missing_email = apply_post_validation_guardrails(
        enriched=enriched, gemini_out=evaluation, min_qualification_score=75,
        require_revenue_quote=False, require_business_email=True,
    )
    assert missing_email.qualified is False
    enriched.business_emails = [
        ContactEmailRecord(email="growth@pulseai.mock.test", source_url=url, email_verification_status="not_checked")
    ]
    with_email = apply_post_validation_guardrails(
        enriched=enriched, gemini_out=evaluation, min_qualification_score=75,
        require_revenue_quote=False, require_business_email=True,
    )
    assert with_email.qualified is True
    assert with_email.business_email == "growth@pulseai.mock.test"


def test_select_best_email_prioritizes_outreach_over_hr_and_privacy():
    from src.models import ContactEmailRecord
    from src.qualifier import _select_best_email

    noom_emails = [
        ContactEmailRecord(email="accommodations-help@noom.com", source_url="https://noom.com"),
        ContactEmailRecord(email="comms@noom.com", source_url="https://noom.com"),
        ContactEmailRecord(email="partners@noom.com", source_url="https://noom.com"),
    ]
    assert _select_best_email(noom_emails, company_domain="noom.com").email == "partners@noom.com"

    stepful_emails = [
        ContactEmailRecord(email="recruiting@stepful.com", source_url="https://stepful.com"),
        ContactEmailRecord(email="info@stepful.com", source_url="https://stepful.com"),
        ContactEmailRecord(email="hello@stepful.com", source_url="https://stepful.com"),
    ]
    assert _select_best_email(stepful_emails, company_domain="stepful.com").email == "hello@stepful.com"

    zbiotics_emails = [
        ContactEmailRecord(email="careers@zbiotics.com", source_url="https://zbiotics.com"),
        ContactEmailRecord(email="info@zbiotics.com", source_url="https://zbiotics.com"),
        ContactEmailRecord(email="pr@zbiotics.com", source_url="https://zbiotics.com"),
    ]
    assert _select_best_email(zbiotics_emails, company_domain="zbiotics.com").email == "pr@zbiotics.com"

    # Still falls back to careers@ if it is the only valid public company email
    only_careers = [ContactEmailRecord(email="careers@brand.com", source_url="https://brand.com")]
    assert _select_best_email(only_careers, company_domain="brand.com").email == "careers@brand.com"

