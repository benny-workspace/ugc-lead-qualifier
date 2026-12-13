"""Local CSV qualification with a signed-in Google Antigravity CLI."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from src.csv_ingestion import deduplicate_leads, parse_companies_csv
from src.enrichment import WebsiteEnricher
from src.exporter import render_leads_csv, sort_leads
from src.icp import is_growth_hiring_role
from src.models import (
    ActorInput, CompanyLead, EnrichedCompany, FounderRecord, GeminiQualificationOutput,
    GrowthJobSignal, LeadOutput, PageSnapshot,
)
from src.qualifier import apply_post_validation_guardrails, build_gemini_prompt, build_non_ai_lead_output


def ask_cli(executable: str, prompt: str) -> GeminiQualificationOutput:
    """Use a fresh conversation and a single stdin message per company."""
    schema = json.dumps(GeminiQualificationOutput.model_json_schema(), separators=(",", ":"))
    denied = ["command", "mcp", "read_file", "write_file", "read_url", "execute_url", "download_url"]
    settings = {"permissions": {"deny": [f"{action}(*)" for action in denied]}}
    cmd = [executable, "--settings", json.dumps(settings), "--disable-slash-commands", "--input-format", "stream-json", "--output-format", "stream-json",
           "--mode", "plan", "--sandbox", "--json-schema", schema]
    message = {"event": "user", "message": {"content": (
        "Use no tools, files, network or commands. Only classify the supplied evidence. "
        "Return a single JSON object matching the schema.\n" + prompt
    )}}
    env = {k: v for k, v in os.environ.items() if k.upper() not in {
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "APIFY_TOKEN", "CRM_WEBHOOK_TOKEN",
        "CRM_WEBHOOK_URL", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GENAI_USE_VERTEXAI",
    }}
    with tempfile.TemporaryDirectory() as cwd:
        run = subprocess.run(cmd, input=json.dumps(message) + "\n", cwd=cwd, env=env,
                             text=True, encoding="utf-8", capture_output=True, timeout=240)
    if run.returncode:
        raise RuntimeError(f"agy exited {run.returncode}. Check sign-in, /usage and CLI version in agy.")
    events = [json.loads(line) for line in run.stdout.splitlines() if line.strip()]
    results = [event["result"] for event in events if event.get("event") == "result"]
    if len(results) != 1 or results[0].get("status") != "SUCCESS":
        raise RuntimeError("Antigravity did not return one successful result. Check sign-in and quota.")
    result = results[0]
    if isinstance(result.get("structured_output"), dict):
        return GeminiQualificationOutput.model_validate(result["structured_output"])
    return GeminiQualificationOutput.model_validate_json(result.get("response", ""))


async def yc_evidence(enricher: WebsiteEnricher, lead: CompanyLead) -> list[PageSnapshot]:
    """Collect published YC founders, roles and source excerpts when available."""
    url = lead.yc_profile_url
    if not url.startswith("https://www.ycombinator.com/companies/"):
        return []
    pages = []
    links = [url]
    for link in links:
        page = await enricher.fetch_page(link)
        if page.status_code != 200 or page.restricted_reason or not page.html:
            continue
        soup = BeautifulSoup(page.html, "html.parser")
        text = " ".join(soup.stripped_strings)
        pages.append(PageSnapshot(url=link, status_code=200, page_type="YC profile" if link == url else "YC job",
                                  text_excerpt=text[:3000]))
        tag = soup.select_one("[data-page]")
        if not tag or link != url:
            continue
        try:
            props = json.loads(tag["data-page"])["props"]
        except (KeyError, TypeError, ValueError):
            continue
        for f in (props.get("company") or {}).get("founders") or []:
            if f.get("full_name") and f.get("is_active"):
                lead.known_founders.append(FounderRecord(
                    name=f["full_name"], title=f.get("title") or "Founder",
                    profile_url=f.get("linkedin_url") or "", source_url=url,
                ))
        for job in props.get("jobPostings") or []:
            title = job.get("title") or ""
            job_url = urljoin(url, job.get("url") or "")
            if job_url.startswith(url.rstrip("/") + "/jobs/") and is_growth_hiring_role(title):
                lead.open_growth_jobs.append(GrowthJobSignal(
                    title=title, company_name=lead.company_name, job_url=job_url,
                ))
                if len(links) < 3:
                    links.append(job_url)
    return pages


def save(path: Path, body: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(path)


async def run(csv_file: Path, folder: Path, limit: int, executable: str) -> None:
    leads = deduplicate_leads(parse_companies_csv(csv_file.read_text(encoding="utf-8-sig")))
    if not leads:
        raise ValueError("No companies found in the input CSV.")
    folder.mkdir(parents=True, exist_ok=True)
    keys = [hashlib.sha256(lead.model_dump_json().encode()).hexdigest() for lead in leads]
    results = {k: LeadOutput.model_validate_json((folder / f"{k}.json").read_bytes())
               for k in keys if (folder / f"{k}.json").exists()}

    def export():
        rows = sort_leads(list(results.values()))
        save(folder / "OUTPUT.csv", render_leads_csv(rows))
        save(folder / "QUALIFIED_LEADS.csv", render_leads_csv([r for r in rows if r.qualified]))
        print(f"Completed {len(rows)}/{len(leads)}. Qualified {sum(r.qualified for r in rows)}.", flush=True)

    export()
    count = 0
    settings = ActorInput()
    async with WebsiteEnricher(max_pages_per_company=4) as enricher:
        for lead, key in zip(leads, keys):
            if key in results:
                continue
            if count >= limit:
                break
            evidence = folder / f"{key}.evidence.json"
            if evidence.exists():
                enriched = EnrichedCompany.model_validate_json(evidence.read_bytes())
            else:
                pages = await yc_evidence(enricher, lead)
                enriched = await enricher.enrich_company(lead)
                enriched.pages_fetched.extend(pages)
                save(evidence, enriched.model_dump_json())
            if enriched.icp_excluded or enriched.enrichment_status != "complete":
                result = build_non_ai_lead_output(
                    enriched=enriched, mode="excluded" if enriched.icp_excluded else "incomplete",
                    note=enriched.exclusion_reason or "Incomplete website research. Manual review required.",
                )
            else:
                prompt = build_gemini_prompt(enriched, settings.industry_preferences)
                evaluation = await asyncio.to_thread(ask_cli, executable, prompt)
                result = apply_post_validation_guardrails(
                    enriched=enriched, gemini_out=evaluation, min_qualification_score=settings.min_qualification_score,
                )
                result.ai_evaluation_mode = "antigravity"
            save(folder / f"{key}.json", result.model_dump_json())
            results[key] = result
            count += 1
            export()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, nargs="?", default=Path("pending.csv"))
    parser.add_argument("--output", type=Path, default=Path("storage/antigravity"))
    parser.add_argument("--limit", type=int, default=5, help="Maximum new companies this time")
    args = parser.parse_args()
    exe = shutil.which("agy")
    if not exe or args.limit < 1:
        parser.error("Install agy, sign in interactively and use a positive --limit.")
    try:
        asyncio.run(run(args.csv, args.output, args.limit, str(Path(exe).resolve())))
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as error:
        reason = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        raise SystemExit(f"Stopped. {reason} Completed records are saved. Repeat to resume.") from None
