# `ugc-lead-qualifier` — AI Lead Enrichment & Qualification Apify Actor

A lightweight, production-ready **Apify Actor** built for **Katie Chen's UGC growth agency** to enrich and qualify consumer company leads using **upstream Y Combinator scrapers (Scrape First -> Then Qualify)** or **CSV uploads**, polite public website research, and structured **Gemini AI** scoring.

**Target user experience:**
`Scrape YC (or Upload CSV) → Click Start → Wait for processing → Download qualified leads (OUTPUT.csv / QUALIFIED_LEADS.csv)`

---

## 1. Katie Chen's ICP (Built Into Pre-Filtering, Enrichment & Scoring)

| Dimension | Specification |
|---|---|
| **Geography** | US-based companies (location explicitly tracked as `confirmed_us`, `non_us`, or `unknown`) |
| **Model** | B2C / consumer-facing companies |
| **Revenue / Budget Floor** | Ideal `>$30,000/mo` (hard minimum `>$20,000/mo`) able to afford UGC campaigns starting at **$5,000**. **Product unit price is irrelevant** as long as revenue scale supports `$5,000+` campaigns. |
| **Primary Targets (Tier 1)** | Funded consumer tech startups — consumer AI, mobile apps, EdTech, productivity, social, and wellness apps — especially backed by **Y Combinator** or **a16z Speedrun** |
| **Secondary Targets (Tier 2)** | **DTC** and **CPG** brands scaling acquisition via short-form video (TikTok, Instagram Reels, YouTube Shorts) |
| **Key Decision-Makers** | Founders / Co-Founders, CEOs, CMOs, Heads of Marketing, Heads of GTM, Heads / VPs of Growth |
| **High-Value Buying Signals** | Recent funding, product launches, **growth-related hiring** (from `parsebird/yc-jobs-scraper` & `/careers`), paid-social pixels / creative fatigue signals, organic short-form distribution gaps |
| **Hard Exclusions** | Pure B2B enterprise businesses, pre-revenue / waitlist-only startups, UGC/influencer agency competitors, and past clients (`excludedCompanies`) |

> **Honesty & Anti-Hallucination Guarantees:**
> - Never fabricates MRR/revenue, funding, budgets, employee counts, decision-makers, or email addresses.
> - Never assumes a YC listing or funding round alone proves budget or buying intent.
> - Social media links found on a website are marked `activity_verified: false` (never assumed active).
> - Published business emails always default to `email_verification_status: "not_checked"` and include `email_source_url`.
> - Unknown rubric criteria receive **0** evidence-backed points; incomplete research is flagged `review_required: true`.

---

## 2. Architecture: Scrape First -> Then Qualify (All 5 Upstream Actors Unified)

This Actor supports **five upstream discovery Actors** plus **manual CSV uploads** in one unified pipeline, automatically merging and deduplicating overlapping companies by normalized domain, slug, or name:

| Source | Apify Actor | Key ICP Signals Contributed |
|---|---|---|
| **Y Combinator Companies** | `michael.g/y-combinator-scraper` | US consumer YC startups, founders, LinkedIn profiles, YC batch |
| **Y Combinator Jobs** | `parsebird/yc-jobs-scraper` | Verified `[Confirmed]` growth/marketing/creator/social hiring roles |
| **Crunchbase (Funding & Tech)** | `memo23/crunchbase-scraper` | Total funding, dated rounds, investors (YC / a16z Speedrun), tech stack |
| **Crunchbase (US Consumer Discovery)** | `omkar-cloud/crunchbase-scraper` | US B2C / DTC / CPG industry+location discovery, stage, headcount |
| **Product Hunt Launches** | `maximedupre/product-hunt-scraper` | Verified dated product launches, upvotes, leaderboard ranks, makers, pricing type |

### Workflow A — MCP Connectors First (Recommended for Interactive Discovery, $0 Duplicate Scraping)
Ready-to-use MCP templates exposing all 5 Actors are included in `mcp/`:
- `mcp/apify_all_scrapers_mcp.example.json` (single combined `apify` MCP server with all 5 Actors)
- `mcp/apify_scrapers_separate_mcp.example.json` (5 separate named MCP servers)

Copy either template into your MCP client config and inject `APIFY_TOKEN` via environment variable (**never commit raw API keys to git**):
```json
{
  "mcpServers": {
    "apify": {
      "serverUrl": "https://mcp.apify.com/?tools=michael.g/y-combinator-scraper,parsebird/yc-jobs-scraper,memo23/crunchbase-scraper,omkar-cloud/crunchbase-scraper,maximedupre/product-hunt-scraper",
      "headers": {
        "Authorization": "Bearer ${APIFY_TOKEN}"
      }
    }
  }
}
```
After running any combination of those MCP tools, pass their resulting Dataset IDs into `ugc-lead-qualifier`:
```json
{
  "ycCompaniesDatasetId": "<OPTIONAL_YC_DATASET_ID>",
  "ycJobsDatasetId": "<OPTIONAL_YC_JOBS_DATASET_ID>",
  "crunchbaseMemo23DatasetId": "<OPTIONAL_MEMO23_DATASET_ID>",
  "crunchbaseOmkarDatasetId": "<OPTIONAL_OMKAR_DATASET_ID>",
  "productHuntDatasetId": "<OPTIONAL_PRODUCT_HUNT_DATASET_ID>",
  "maxCompanies": 10,
  "minQualificationScore": 75,
  "geminiModel": "gemini-2.5-flash"
}
```
The Actor automatically **merges and cross-references YC, Crunchbase, YC Jobs, and Product Hunt records** before enriching websites and qualifying with Gemini.

### Workflow B — Automated One-Click "Scrape First -> Then Qualify" Inside the Actor
Set `runUpstreamScrapers: true` and enable whichever of the 5 scrapers you want (`runYcCompaniesScraper`, `runYcJobsScraper`, `runCrunchbaseMemo23`, `runCrunchbaseOmkar`, `runProductHunt`).

### Workflow C — Manual CSV Upload / URL / Key-Value Store / Pasted CSV
Export CSVs from any Apify Actor (YC, Crunchbase, Product Hunt, or custom lists) and pass via `csvUrl` / `csvText` (plus optional `jobsCsvUrl` / `jobsCsvText`). Varying headers (including Apify flattened columns like `founders/0/name`) are mapped automatically.

---

## 3. Scoring Rubric (100 Points)

| Criterion | Max | Rules Enforced |
|---|---:|---|
| Fit for creator-led organic content | 25 | Consumer product visual/storytelling fit for TikTok/Reels |
| Launched, usable product | 20 | Live consumer app/checkout (waitlist/pre-revenue excluded) |
| Evidence of ability to pay | 20 | Scale supporting `$5k+` UGC campaigns (`>$20k-$30k/mo` target); unit pricing irrelevant; never inferred solely from funding |
| Marketing activity or growth intent | 15 | Verified growth hiring, active ad pixels, creator programs (unverified social icons alone do not count) |
| Specific opportunity for UGC | 10 | Product-specific organic short-form video angle |
| Identifiable decision-maker | 10 | Publicly confirmed Founder, CEO, CMO, Head of Marketing/GTM, or Head/VP of Growth |

**Heuristic Qualification Categories** *(initial prioritization thresholds, not proven purchase probabilities)*:
- `80–100`: `High-priority candidate`
- `75–79`: `Qualified candidate`
- `60–74`: `Manual review`
- `< 60`: `Low priority` (all `icp_excluded: true` leads are capped `<= 35` and marked `Low priority`)

---

## 4. Outputs (Dataset + Downloadable CSVs)

Every run writes to Apify Storage:
1. **Default Dataset** — All processed companies sorted highest `qualification_score` first, including rejected, excluded, and incomplete leads, with all required Section 9 fields plus ICP metadata and `original_fields`.
2. **Key-Value Store → `OUTPUT.csv`** — Downloadable full CSV (sorted highest score first, preserving original input columns).
3. **Key-Value Store → `QUALIFIED_LEADS.csv`** — Only rows with `qualified=true`. Use this field for automation. A high score alone can still require review.
4. **Key-Value Store → `RUN_SUMMARY.json`** — Deduplication stats, growth jobs matched, ICP exclusions, Gemini token counts, and estimated API + Apify compute spend.

---

### Batch processing and qualification

1. Run discovery with your CSV, Apify dataset IDs or live scraper settings. Choose a private named Apify key-value store with `leadStore` (default `ugc-leads`). Use one store per client. Start with `companyOffset=0` and up to 500 companies per batch.
2. The Actor deduplicates the discovery results in memory and saves the ordered companies and hiring signals in 50-record chunks. Each non-dry run with fresh inputs creates a snapshot. Keep the `discovery_id` from `RUN_SUMMARY.json` or the log.
3. To continue, set `discoveryId` to that ID, `companyOffset` to `next_company_offset`, and keep the same store, exclusion list and scoring settings. Remove CSV and dataset inputs and set `runUpstreamScrapers=false`. Resume reads only the relevant chunks and incurs no new upstream scraper calls.
4. Inspect errors, quota warnings and budget skips before advancing. A null next offset means either the end of the snapshot or a budget stop. Retry a partial batch at the same offset with sufficient budget. Outputs are per run. Run new discovery periodically to pick up changed hiring or launch signals.

The store also holds the latest research per company, keyed by normalized domain with YC slug or input fingerprint as fallback. Unchanged complete results are reusable for `researchTtlHours` (default 168). Set zero to force fresh research. Changes to inputs or scoring settings invalidate reuse. `research_cache_hits` reports reused results. The TTL governs reuse only. Snapshots and results contain company and contact data and remain until you delete them. Restrict access, clean up old snapshots and avoid overlapping runs on the same store. Dry runs skip persistence and CRM delivery.

The score ranks candidates. The qualified export also requires complete unrestricted research, confirmed US location, a target ICP tier, a sourced decision-maker in a target role, live product evidence, growth hiring or a creator program, all six rubric criteria marked confirmed with positive points, and no review flag. The Actor checks a verbatim revenue quote against a fetched page and accepts explicit dollar figures followed by monthly revenue above $20,000 or annual revenue above $240,000, including MRR and ARR. This conservative filter can miss private companies and other revenue formats. A matching quote does not independently verify the reporting period, ownership of the revenue or actual campaign budget. Review `missing_information` and `score_breakdown` in the full output.

Full scoring requires a Gemini key before discovery. Source load failures abort the batch. Upstream Actor charges are separate from the estimated Gemini and compute budget. Calls already in flight may exceed that estimate.

### CRM delivery

Delivery is off by default. Configure `CRM_WEBHOOK_URL` and `CRM_WEBHOOK_TOKEN` as private Actor environment settings. Use an HTTPS endpoint you control that accepts company upserts. Set `syncCrm=true` on each full-scoring batch. The Actor never sends outreach.

- Each POST uses bearer authentication and an `Idempotency-Key`. The JSON contains `operation` set to `upsert`, `external_id` set to the normalized website domain, and `lead` containing the qualified result without raw input columns or the research timestamp.
- Configure the receiver to upsert by domain, honor the idempotency key and return a 2xx status after accepting the record. The Actor records successful deliveries, skips unchanged payloads, and retries transport failures, 429s and 5xx responses up to twice.
- Review `crm_synced`, `crm_unchanged` and `crm_failed` in the summary. Delivery failures fail the run after export. Retry the same snapshot and offset. Previously delivered companies that later fail qualification are not automatically removed from the CRM.

## 5. Budget Controls & Gemini API Quota Notice

These controls estimate current-run compute and AI spend. Monitor upstream charges separately.
- `maxCompanies` (default `10`) — hard cap after deduplication
- `maxPagesPerCompany` (default `3`) — homepage, pricing/product, about/team/careers only
- `maxConcurrency` (default `2`) — polite rate-limited fetching with timeouts (12s), bounded retries (2), URL caching, `robots.txt` respect, and anti-bot/CAPTCHA non-bypass
- `maxEstimatedCostUsd` (default `0.50`) — stops processing remaining leads gracefully if reached
- `dryRun: true` — validates CSV/deduplication/budget without website enrichment, live scraper runs or Gemini calls. Remote CSV and dataset inputs still require network access

> **Important Gemini Quota Note:**
> Having a consumer **Google AI Pro** subscription does **not** guarantee free Gemini Developer API quota. Always verify your API key quota in [Google AI Studio](https://aistudio.google.com/).
> - This Actor **never silently falls back to a paid or alternative model**.
> - If free Gemini API quota is unavailable or you want zero AI spend, set **`"disableAi": true`** to run full website enrichment, YC growth-hiring matching, contact extraction, and deterministic ICP exclusion checks with zero Gemini API calls.

---

## 6. Local Setup & Testing

For local scoring through a signed-in Antigravity CLI session, see [the Windows launcher and local runner guide](ANTIGRAVITY.md).

### Install Dependencies (Python 3.11+)
```bash
cd ugc-lead-qualifier
python -m venv .venv

# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt pytest
```

### Set Environment Variables Securely (Never Hardcode Keys)
```powershell
# PowerShell
$env:GEMINI_API_KEY = "your-gemini-api-key"       # Omit when running with aiProvider="antigravity" (Antigravity CLI)
$env:APIFY_TOKEN    = "your-apify-api-token"      # Single Apify token for upstream scrapers / datasets
$env:APIFY_TOKENS   = "tok1,tok2,tok3"            # Optional: multiple fallback Apify tokens (or APIFY_TOKEN_1, APIFY_TOKEN_2, ...)
```

> **Antigravity CLI (`aiProvider: "antigravity"`) & Apify Token Failover:**
> - To score leads with your signed-in Antigravity CLI (`agy`) instead of a `GEMINI_API_KEY`, set `"aiProvider": "antigravity"` in input JSON or run `python3 run_local.py --input path/to/input.json` (see [ANTIGRAVITY.md](ANTIGRAVITY.md)).
> - To automatically fail over across multiple Apify accounts when one hits its usage limit, set `APIFY_TOKENS` (comma/newline separated), `APIFY_TOKEN_1` / `APIFY_TOKEN_2` / ..., or pass `--apify-tokens-file apify_tokens.txt` (gitignored). Tokens are never logged or committed.

### Run Unit & 3-Company End-to-End Mock Pipeline Tests
```bash
pytest
```

### Run Stage 9: Live 10-Real-Companies Test
Set `LIVE_COMPANIES_CSV` to your own CSV with 10 distinct companies and `LIVE_B2B_CONTROL` to the exact name of a pure B2B enterprise company in it.
```bash
# Enrichment-only if GEMINI_API_KEY is unset, or full live Gemini scoring if GEMINI_API_KEY is set:
python tests/test_real_companies.py

# Or via pytest:
# PowerShell:
$env:LIVE_TEST="1"; pytest tests/test_real_companies.py -s
```
Outputs are written locally to `storage/live_10_test/OUTPUT.csv`, `RESULTS.json`, and `RUN_SUMMARY.json`.

### Run Locally via Apify CLI
1. Install Apify CLI (Node.js 18+):
   ```bash
   npm install -g apify-cli
   ```
2. Save your CSV as `storage/companies.csv`. Place an input payload in `storage/key_value_stores/default/INPUT.json`, e.g.:
   ```json
   {
     "csvUrl": "storage/companies.csv",
     "maxCompanies": 10,
     "minQualificationScore": 75,
     "maxPagesPerCompany": 3,
     "maxConcurrency": 2,
     "geminiModel": "gemini-2.5-flash",
     "disableAi": false
   }
   ```
3. Run locally:
   ```bash
   apify run
   ```
   Or directly with Python:
   ```bash
   python -m src
   ```
   Results appear in `storage/datasets/default/` and `storage/key_value_stores/default/OUTPUT.csv`.

---

## 7. Deploying to Apify Cloud

```bash
# 1. Authenticate with Apify CLI (uses your Apify API token securely)
apify login

# 2. Push & build the Actor on Apify Cloud from the ugc-lead-qualifier directory
cd ugc-lead-qualifier
apify push
```

### Configure Secrets in Apify Console
1. Open **Apify Console → Actors → `ugc-lead-qualifier` → Source → Environment variables**.
2. Add `GEMINI_API_KEY` and check **Secret** (encrypted at rest, never printed in logs).
3. *(Optional, for running `michael.g/y-combinator-scraper` / `parsebird/yc-jobs-scraper` directly inside the Actor)*: Apify automatically provides run permissions on Apify Cloud, or you can store `APIFY_TOKEN` as an encrypted secret if accessing external private datasets.
4. Go to **Input** tab → either toggle **Run Apify YC Scrapers First**, paste MCP Dataset IDs, or paste/upload a CSV → click **Start** → open the **Output** tab and download **`OUTPUT.csv`** or **`QUALIFIED_LEADS.csv`**.
