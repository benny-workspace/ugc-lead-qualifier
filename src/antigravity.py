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
    env = {
        k: v for k, v in os.environ.items()
        if k.upper() not in {
            "GEMINI_API_KEY", "GOOGLE_API_KEY", "APIFY_TOKEN", "APIFY_TOKENS",
            "CRM_WEBHOOK_TOKEN", "CRM_WEBHOOK_URL",
            "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GENAI_USE_VERTEXAI",
        }
        and not k.upper().startswith("APIFY_TOKEN_")
    }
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
                if len(links) < 6:
                    links.append(job_url)
    return pages


def save(path: Path, body: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(path)


def load_tokens_file(path: Path) -> list[str]:
    """Read Apify API tokens from a local file (one per line or comma-separated, # comments ignored)."""
    tokens: list[str] = []
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        for part in line.replace(";", ",").split(","):
            tok = part.strip()
            if tok and tok not in tokens:
                tokens.append(tok)
    return tokens


async def run(
    csv_file: Path,
    folder: Path,
    limit: int,
    executable: str,
    *,
    prepare_only: bool = False,
    import_scores: Path | None = None,
) -> None:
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

    settings = ActorInput(aiProvider="antigravity")

    if import_scores is not None:
        raw_scores = json.loads(import_scores.read_text(encoding="utf-8-sig"))
        score_map: dict[str, dict] = {}
        if isinstance(raw_scores, dict):
            score_map = {str(k): v for k, v in raw_scores.items()}
        elif isinstance(raw_scores, list):
            for entry in raw_scores:
                if isinstance(entry, dict) and entry.get("key") and isinstance(entry.get("output"), dict):
                    score_map[str(entry["key"])] = entry["output"]
        else:
            raise ValueError("Scores JSON must be an object keyed by company key or a list of {key, output}.")

        imported = 0
        for key in keys:
            if key not in score_map:
                continue
            evidence_path = folder / f"{key}.evidence.json"
            if not evidence_path.exists():
                raise ValueError(f"Missing cached evidence for key {key}; run --prepare-only first.")
            enriched = EnrichedCompany.model_validate_json(evidence_path.read_bytes())
            evaluation = GeminiQualificationOutput.model_validate(score_map[key])
            result = apply_post_validation_guardrails(
                enriched=enriched,
                gemini_out=evaluation,
                min_qualification_score=settings.min_qualification_score,
                require_revenue_quote=settings.require_revenue_quote,
                require_business_email=settings.require_business_email,
            )
            result.ai_evaluation_mode = "antigravity"
            save(folder / f"{key}.json", result.model_dump_json())
            results[key] = result
            imported += 1
        print(f"Imported {imported} Antigravity evaluation(s).", flush=True)
        export()
        return

    export()
    count = 0
    pending_prompts: list[dict[str, str]] = []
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
            elif prepare_only:
                pending_prompts.append({
                    "key": key,
                    "company_name": lead.company_name,
                    "website": enriched.official_website or lead.website,
                    "prompt": build_gemini_prompt(enriched, settings.industry_preferences),
                })
                count += 1
                continue
            else:
                prompt = build_gemini_prompt(enriched, settings.industry_preferences)
                evaluation = await asyncio.to_thread(ask_cli, executable, prompt)
                result = apply_post_validation_guardrails(
                    enriched=enriched,
                    gemini_out=evaluation,
                    min_qualification_score=settings.min_qualification_score,
                    require_revenue_quote=settings.require_revenue_quote,
                    require_business_email=settings.require_business_email,
                )
                result.ai_evaluation_mode = "antigravity"
            save(folder / f"{key}.json", result.model_dump_json())
            results[key] = result
            count += 1
            export()

    if prepare_only:
        save(folder / "PENDING_PROMPTS.json", json.dumps(pending_prompts, ensure_ascii=False, indent=2))
        print(f"Prepared {len(pending_prompts)} prompt(s) in {folder / 'PENDING_PROMPTS.json'}.", flush=True)


async def run_input_config(
    config_file: Path,
    folder: Path,
    executable: str,
    *,
    apify_tokens_file: Path | None = None,
    prepare_only: bool = False,
    import_scores: Path | None = None,
) -> None:
    """Run the full pipeline (Apify scrapers/datasets + enrichment + Antigravity) from an input JSON.

    Supports both:
    - Direct CLI execution (`agy` binary on PATH)
    - Two-step Antigravity-session execution (`--prepare-only`, then `--import-scores`)
    """
    from src.exporter import build_run_summary
    from src.main import _discover, _prefilter, run_pipeline
    from src.utils import BudgetTracker

    raw_input = json.loads(config_file.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_input, dict):
        raise ValueError("Input config JSON must be an object.")
    raw_input = dict(raw_input)
    raw_input.setdefault("aiProvider", "antigravity")
    if executable:
        raw_input.setdefault("antigravityCli", executable)
    actor_input = ActorInput.model_validate(raw_input)
    if apify_tokens_file is not None:
        file_tokens = load_tokens_file(apify_tokens_file)
        actor_input.apify_tokens = list(dict.fromkeys(actor_input.apify_tokens + file_tokens))

    folder.mkdir(parents=True, exist_ok=True)
    discovered_path = folder / "DISCOVERED_LEADS.json"
    meta_path = folder / "RUN_META.json"

    if not prepare_only and import_scores is None:
        leads, summary = await run_pipeline(actor_input)
        save(folder / "OUTPUT.csv", render_leads_csv(leads))
        save(folder / "QUALIFIED_LEADS.csv", render_leads_csv([r for r in leads if r.qualified]))
        save(folder / "RESULTS.json", json.dumps([r.model_dump(mode="json") for r in leads], ensure_ascii=False, indent=2))
        save(folder / "RUN_SUMMARY.json", json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2))
        print(
            f"Completed {len(leads)} companies (provider={actor_input.ai_provider}). "
            f"Qualified {sum(r.qualified for r in leads)}. Outputs saved in {folder}.",
            flush=True,
        )
        return

    if prepare_only:
        warnings: list[str] = []
        invoked_scrapers: list[str] = []
        if discovered_path.exists() and meta_path.exists():
            deduped = [CompanyLead.model_validate(item) for item in json.loads(discovered_path.read_text(encoding="utf-8"))]
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            total_raw_records = int(meta.get("total_raw_records", len(deduped)))
            invoked_scrapers = list(meta.get("invoked_scrapers") or [])
            warnings = list(meta.get("warnings") or [])
        else:
            deduped, total_raw_records = await _discover(actor_input, warnings, invoked_scrapers)
            save(discovered_path, json.dumps([r.model_dump(mode="json") for r in deduped], ensure_ascii=False, indent=2))
            save(
                meta_path,
                json.dumps(
                    {
                        "total_raw_records": total_raw_records,
                        "deduplicated_records": len(deduped),
                        "invoked_scrapers": invoked_scrapers,
                        "warnings": warnings,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )

        start = actor_input.company_offset
        stop = start + actor_input.max_companies
        target_leads = deduped[start:stop]
        keys = [hashlib.sha256(lead.model_dump_json().encode()).hexdigest() for lead in target_leads]

        semaphore = asyncio.Semaphore(actor_input.max_concurrency)
        pending_prompts: list[dict[str, str]] = []
        completed_count = 0

        async with WebsiteEnricher(max_pages_per_company=actor_input.max_pages_per_company) as enricher:
            async def _enrich_one(lead: CompanyLead, key: str) -> None:
                nonlocal completed_count
                result_path = folder / f"{key}.json"
                if result_path.exists():
                    completed_count += 1
                    return
                async with semaphore:
                    evidence_path = folder / f"{key}.evidence.json"
                    if evidence_path.exists():
                        enriched = EnrichedCompany.model_validate_json(evidence_path.read_bytes())
                    else:
                        enriched = _prefilter(lead, actor_input)
                        if enriched is None:
                            pages = await yc_evidence(enricher, lead)
                            enriched = await enricher.enrich_company(
                                lead, excluded_companies=actor_input.excluded_companies, dry_run=actor_input.dry_run,
                            )
                            enriched.pages_fetched.extend(pages)
                        save(evidence_path, enriched.model_dump_json())

                    if enriched.icp_excluded or enriched.enrichment_status != "complete":
                        res = build_non_ai_lead_output(
                            enriched=enriched,
                            mode="excluded" if enriched.icp_excluded else "incomplete",
                            note=enriched.exclusion_reason or "Incomplete website research. Manual review required.",
                        )
                        save(result_path, res.model_dump_json())
                        completed_count += 1
                    else:
                        pending_prompts.append({
                            "key": key,
                            "company_name": lead.company_name,
                            "website": enriched.official_website or lead.website,
                            "prompt": build_gemini_prompt(enriched, actor_input.industry_preferences),
                        })

            await asyncio.gather(*(_enrich_one(lead, key) for lead, key in zip(target_leads, keys)))

        save(folder / "PENDING_PROMPTS.json", json.dumps(pending_prompts, ensure_ascii=False, indent=2))
        print(
            f"Discovered {len(deduped)} unique leads (batch {len(target_leads)}). "
            f"Prepared {len(pending_prompts)} prompt(s) in {folder / 'PENDING_PROMPTS.json'} "
            f"({completed_count} pre-resolved/cached).",
            flush=True,
        )
        return

    # --import-scores mode for --input
    assert import_scores is not None
    if not discovered_path.exists():
        raise ValueError(f"Missing {discovered_path}; run --input ... --prepare-only first.")
    deduped = [CompanyLead.model_validate(item) for item in json.loads(discovered_path.read_text(encoding="utf-8"))]
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    start = actor_input.company_offset
    stop = start + actor_input.max_companies
    target_leads = deduped[start:stop]
    keys = [hashlib.sha256(lead.model_dump_json().encode()).hexdigest() for lead in target_leads]

    raw_scores = json.loads(import_scores.read_text(encoding="utf-8-sig"))
    score_map: dict[str, dict] = {}
    if isinstance(raw_scores, dict):
        score_map = {str(k): v for k, v in raw_scores.items()}
    elif isinstance(raw_scores, list):
        for entry in raw_scores:
            if isinstance(entry, dict) and entry.get("key") and isinstance(entry.get("output"), dict):
                score_map[str(entry["key"])] = entry["output"]
    else:
        raise ValueError("Scores JSON must be an object keyed by company key or a list of {key, output}.")

    budget = BudgetTracker(max_estimated_cost_usd=actor_input.max_estimated_cost_usd)
    results: list[LeadOutput] = []
    imported = 0
    for key in keys:
        result_path = folder / f"{key}.json"
        if key in score_map:
            evidence_path = folder / f"{key}.evidence.json"
            if not evidence_path.exists():
                raise ValueError(f"Missing cached evidence for key {key}; run --prepare-only first.")
            enriched = EnrichedCompany.model_validate_json(evidence_path.read_bytes())
            evaluation = GeminiQualificationOutput.model_validate(score_map[key])
            res = apply_post_validation_guardrails(
                enriched=enriched,
                gemini_out=evaluation,
                min_qualification_score=actor_input.min_qualification_score,
                require_revenue_quote=actor_input.require_revenue_quote,
                require_business_email=actor_input.require_business_email,
            )
            res.ai_evaluation_mode = "antigravity"
            save(result_path, res.model_dump_json())
            budget.api_calls += 1
            imported += 1
            results.append(res)
        elif result_path.exists():
            results.append(LeadOutput.model_validate_json(result_path.read_bytes()))

    sorted_leads = sort_leads(results)
    summary = build_run_summary(
        actor_input=actor_input,
        leads=sorted_leads,
        budget=budget,
        upstream_scrapers_invoked=list(meta.get("invoked_scrapers") or []),
        total_raw_records=int(meta.get("total_raw_records", len(deduped))),
        deduplicated_records=len(deduped),
        skipped_due_to_max_companies=max(0, len(deduped) - stop),
        skipped_due_to_budget_cap=0,
        growth_jobs_matched=sum(len(lead.open_growth_jobs) for lead in target_leads),
        warnings=list(meta.get("warnings") or []),
        errors=[],
    )
    save(folder / "OUTPUT.csv", render_leads_csv(sorted_leads))
    save(folder / "QUALIFIED_LEADS.csv", render_leads_csv([r for r in sorted_leads if r.qualified]))
    save(folder / "RESULTS.json", json.dumps([r.model_dump(mode="json") for r in sorted_leads], ensure_ascii=False, indent=2))
    save(folder / "RUN_SUMMARY.json", json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2))
    print(
        f"Imported {imported} evaluation(s). Completed {len(sorted_leads)}/{len(target_leads)}. "
        f"Qualified {sum(r.qualified for r in sorted_leads)}. Outputs saved in {folder}.",
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, nargs="?", default=Path("pending.csv"))
    parser.add_argument("--input", type=Path, help="ActorInput JSON config (enables Apify scrapers/datasets with Antigravity)")
    parser.add_argument("--apify-tokens-file", type=Path, help="Local file with fallback Apify API tokens (one per line or comma-separated)")
    parser.add_argument("--output", type=Path, default=Path("storage/antigravity"))
    parser.add_argument("--limit", type=int, default=5, help="Maximum new companies this time (CSV mode)")
    parser.add_argument("--prepare-only", action="store_true", help="Fetch and cache evidence/prompts without invoking agy")
    parser.add_argument("--import-scores", type=Path, help="Import validated Antigravity evaluation JSON and export CSVs")
    args = parser.parse_args()

    needs_cli = not (args.prepare_only or args.import_scores)
    exe = shutil.which("agy") or ""
    if needs_cli and not exe:
        parser.error("Install agy and sign in interactively (or use --prepare-only / --import-scores).")
    if not args.input and args.limit < 1:
        parser.error("Use a positive --limit.")
    try:
        resolved_exe = str(Path(exe).resolve()) if exe else ""
        if args.input:
            asyncio.run(run_input_config(
                args.input, args.output, resolved_exe,
                apify_tokens_file=args.apify_tokens_file,
                prepare_only=args.prepare_only,
                import_scores=args.import_scores,
            ))
        else:
            asyncio.run(run(
                args.csv, args.output, args.limit, resolved_exe,
                prepare_only=args.prepare_only, import_scores=args.import_scores,
            ))
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as error:
        reason = str(error) if isinstance(error, (RuntimeError, ValueError)) else type(error).__name__
        raise SystemExit(f"Stopped. {reason} Completed records are saved. Repeat to resume.") from None
