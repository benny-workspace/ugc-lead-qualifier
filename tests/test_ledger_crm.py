import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from src import crm
from src.ledger import Ledger
from src.main import run_pipeline
from src.models import ActorInput, CompanyLead, LeadOutput, RunSummary


class MemoryStore(dict):
    async def set_value(self, key, value):
        self[key] = json.loads(json.dumps(value))

    async def get_value(self, key):
        return self.get(key)


def test_snapshot_resume_and_cache():
    async def check():
        store = MemoryStore()
        rows = [f"Company {i},https://company{i}.test" for i in range(102)]
        settings = ActorInput(disableAi=True, csvText="company_name,website\n" + "\n".join(rows), maxCompanies=49)
        calls = []

        def respond(request):
            calls.append(request.url)
            return httpx.Response(200, text="<html><body>Live consumer app</body></html>",
                                  headers={"Content-Type": "text/html"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            async def run(options):
                return await run_pipeline(options, store=store, http_client=client,
                                          per_domain_delay_secs=0, respect_robots=False)

            first, summary = await run(settings)
            assert len(first) == 49 and summary.next_company_offset == 49
            resume = ActorInput(disableAi=True, discoveryId=summary.discovery_id, companyOffset=49, maxCompanies=53)
            second, tail = await run(resume)
            assert tail.next_company_offset is None
            assert len({r.website for r in first + second}) == 102
            calls.clear()
            _, repeat = await run(resume)
            assert repeat.research_cache_hits == 53 and not calls
            resume.excluded_companies = ["Company 49"]
            _, changed = await run(resume)
            assert changed.research_cache_hits == 0 and changed.icp_excluded_count == 1
            del store[f"batch-{summary.discovery_id}-50"]
            with pytest.raises(RuntimeError, match="Incomplete"):
                await run(resume)

    asyncio.run(check())


def test_failed_research_and_new_signals_invalidate_cache():
    async def check():
        ledger = Ledger(MemoryStore(), ActorInput())
        lead = CompanyLead(company_name="Alpha", website="https://alpha.test")
        result = LeadOutput(company_name="Alpha")
        await ledger.save(lead, result)
        assert await ledger.lookup(lead) is None
        result.enrichment_status = "complete"
        await ledger.save(lead, result)
        assert await ledger.lookup(lead)
        lead.funding_hint = "New round"
        assert await ledger.lookup(lead) is None

    asyncio.run(check())


def test_crm_retry_duplicate_suppression_and_review_filter(monkeypatch):
    monkeypatch.setenv("CRM_WEBHOOK_URL", "https://crm.test/upsert")
    monkeypatch.setenv("CRM_WEBHOOK_TOKEN", "test-only")
    monkeypatch.setattr(crm.asyncio, "sleep", AsyncMock())
    requests = []
    statuses = iter([503, 200, 400, 200])

    def respond(request):
        requests.append(request)
        return httpx.Response(next(statuses))

    async def check():
        store = MemoryStore()
        summary = RunSummary(run_timestamp="", execution_mode="full")
        lead = LeadOutput(company_name="Alpha", website="https://alpha.test", meets_min_score=True,
                          review_required=False, original_fields={"private": "internal"})
        review = lead.model_copy(update={"review_required": True})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            await crm.sync([lead, review], summary, store, client)
            await crm.sync([lead], summary, store, client)
            assert summary.crm_synced == summary.crm_unchanged == 1
            assert len(requests) == 2
            assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
            body = json.loads(requests[0].content)
            assert body["external_id"] == "alpha.test" and "original_fields" not in body["lead"]
            lead.qualification_score = 99
            await crm.sync([lead], summary, store, client)
            assert summary.crm_failed == 1
            await crm.sync([lead], summary, store, client)
            assert summary.crm_synced == 2
            assert requests[2].headers["Idempotency-Key"] == requests[3].headers["Idempotency-Key"]

    asyncio.run(check())


def test_full_qualification_to_crm():
    from tests.test_mock_pipeline import MOCK_ROUTES, _FakeGeminiClient

    url = "https://pulseai.mock.test"
    quote = "We reached $1 million ARR."
    ai = _FakeGeminiClient()
    generate = ai.models.generate_content

    def evaluate(**kwargs):
        assert quote in kwargs["contents"]
        response = generate(**kwargs)
        response.parsed.revenue_quote = quote
        response.parsed.revenue_url = url
        response.parsed.score_breakdown.evidence_of_ability_to_pay.evidence_type = "confirmed"
        return response

    ai.models.generate_content = evaluate

    def respond(request):
        route = str(request.url).rstrip("/")
        status, html, headers = MOCK_ROUTES.get(route, (404, "", {}))
        if route == url:
            html = html.replace("</body>", f'<p>{quote}</p><a href="/affiliate">Creator program</a></body>')
        return httpx.Response(status, text=html, headers=headers)

    async def check():
        store = MemoryStore()
        settings = ActorInput(csvText=f"company_name,website,location\nPulseAI Wellness,{url},USA")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            leads, summary = await run_pipeline(settings, store=store, genai_client=ai,
                                                http_client=client, per_domain_delay_secs=0)
            assert summary.qualified_above_threshold == 1, leads[0].missing_information
            assert leads[0].qualified
            settings.csv_text = ""
            settings.discovery_id = summary.discovery_id
            cached, repeat = await run_pipeline(settings, store=store, genai_client=ai, http_client=client)
            assert cached[0].qualified and repeat.research_cache_hits == 1
            assert repeat.token_usage.api_calls == 0

    asyncio.run(check())
