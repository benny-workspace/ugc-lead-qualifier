import asyncio
import csv
import json
import subprocess
from types import SimpleNamespace

import pytest

from src import antigravity as ag
from tests.test_mock_pipeline import _FakeGeminiClient


def test_cli_contract_and_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "unused")
    output = _FakeGeminiClient().models.generate_content(model="", contents="PulseAI Wellness").parsed
    calls = []

    def fake(cmd, **kwargs):
        assert "GEMINI_API_KEY" not in kwargs["env"]
        assert "command(*)" in json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        assert json.loads(kwargs["input"])["event"] == "user"
        calls.append(cmd)
        event = {"event": "result", "result": {"status": "SUCCESS", "structured_output": output.model_dump()}}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(event) + "\n", "")

    async def research(self, lead):
        return ag.EnrichedCompany(lead=lead, enrichment_status="complete")

    monkeypatch.setattr(ag.subprocess, "run", fake)
    monkeypatch.setattr(ag.WebsiteEnricher, "enrich_company", research)
    path = tmp_path / "test.csv"
    path.write_text("company_name,website\nPulseAI Wellness,https://pulseai.mock.test")
    for _ in range(2):
        asyncio.run(ag.run(path, tmp_path, 1, "agy"))
    assert len(calls) == 1
    rows = list(csv.DictReader((tmp_path / "OUTPUT.csv").open()))
    assert rows[0]["ai_evaluation_mode"] == "antigravity"
    assert not list(csv.DictReader((tmp_path / "QUALIFIED_LEADS.csv").open()))


def test_cli_failure_never_falls_back(monkeypatch):
    monkeypatch.setattr(ag.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", ""))
    with pytest.raises(RuntimeError, match="agy exited"):
        ag.ask_cli("agy", "classify")


def test_yc_page_and_job_evidence():
    url = "https://www.ycombinator.com/companies/test"
    props = {"company": {"founders": [{"full_name": "Founder", "is_active": True}]},
             "jobPostings": [{"title": "Growth Lead", "url": url + "/jobs/1"}]}

    async def fetch(link):
        html = f"""<div data-page='{json.dumps({"props": props})}'>Profile</div>""" if link == url else "Job"
        return SimpleNamespace(status_code=200, restricted_reason=None, html=html)

    lead = ag.CompanyLead(company_name="Test", yc_profile_url=url)
    pages = asyncio.run(ag.yc_evidence(SimpleNamespace(fetch_page=fetch), lead))
    assert len(pages) == 2 and lead.open_growth_jobs[0].title == "Growth Lead"
    assert lead.known_founders[0].source_url == url


def test_directory_selection():
    from run_local import select_companies

    row = dict(id=1, website="http://one.test", name="One", subindustry="Consumer", all_locations="USA",
               url="https://www.ycombinator.com/companies/one", slug="one", batch="W25", team_size=5,
               isHiring=False, tags=[], long_description=None)
    rows = select_companies([row, dict(row, id=2, name="Two")], [2, 1, 2])
    assert [r["company_name"] for r in rows] == ["Two", "One"]
    assert rows[1]["website"] == "https://one.test"
    with pytest.raises(ValueError, match="not found"):
        select_companies([row], [3])
