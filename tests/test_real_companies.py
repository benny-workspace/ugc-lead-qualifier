"""Stage 9: Live integration test script for 10 real companies.

Run directly with:
    python tests/test_real_companies.py

Or via pytest when LIVE_TEST=1 is set:
    LIVE_TEST=1 pytest tests/test_real_companies.py -s

Uses live website enrichment against 10 real consumer/B2B companies.
If GEMINI_API_KEY is set in the environment, runs live Gemini qualification;
otherwise runs transparently with disableAi=True so no fake scores are produced.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.exporter import render_leads_csv
from src.main import run_pipeline
from src.models import ActorInput


async def run_live_10_companies() -> tuple[list, object]:
    csv_path = ROOT_DIR / "sample_data" / "real_10_companies.csv"
    has_gemini_key = bool(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))

    actor_input = ActorInput(
        csvUrl=str(csv_path),
        maxCompanies=10,
        minQualificationScore=75,
        maxPagesPerCompany=2,
        maxConcurrency=3,
        geminiModel=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        disableAi=not has_gemini_key,
    )

    results, summary = await run_pipeline(actor_input, per_domain_delay_secs=0.4)

    out_dir = ROOT_DIR / "storage" / "live_10_test"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "OUTPUT.csv").write_text(render_leads_csv(results), encoding="utf-8")
    (out_dir / "RESULTS.json").write_text(
        json.dumps([r.model_dump(mode="json") for r in results], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (out_dir / "RUN_SUMMARY.json").write_text(
        json.dumps(summary.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return results, summary


@pytest.mark.skipif(os.getenv("LIVE_TEST") != "1", reason="Set LIVE_TEST=1 to execute live network test against 10 real sites.")
def test_live_10_real_companies() -> None:
    results, summary = asyncio.run(run_live_10_companies())
    assert len(results) == 10
    assert summary.processed_companies == 10
    # Ensure at least half of real sites responded cleanly without unexpected crash
    fetched_count = sum(1 for r in results if r.enrichment_status in {"complete", "partial"})
    assert fetched_count >= 5
    # Datadog pure B2B enterprise control should be flagged excluded and low priority
    datadog = next(r for r in results if r.company_name == "Datadog")
    assert datadog.icp_excluded is True
    assert datadog.qualification_status == "Low priority"


if __name__ == "__main__":
    results, summary = asyncio.run(run_live_10_companies())
    print(f"Processed {summary.processed_companies} real companies | mode={summary.execution_mode}")
    for idx, r in enumerate(results, start=1):
        print(
            f"{idx:2d}. {r.company_name:<12} | status={r.enrichment_status:<10} | "
            f"tier={r.icp_tier:<36} | excl={str(r.icp_excluded):<5} | "
            f"us={r.us_based_status:<12} | score={r.qualification_score:3d} | "
            f"pages={len(r.evidence_urls)} | signals={len(r.buying_signals)}"
        )
    print(f"Estimated compute+AI cost: ${summary.estimated_total_cost_usd:.5f}")
    print("Artifacts written to storage/live_10_test/")
