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

## 2. Architecture: Scrape First -> Then Qualify

This Actor supports **three flexible workflows**:

### Workflow A — MCP Connectors First (Recommended for Interactive Discovery, $0 Duplicate Scraping)
Use the two Apify MCP connectors first to scrape Y Combinator companies and growth-hiring jobs:
1. **`michael.g/y-combinator-scraper`** — scrapes US consumer YC companies + founders + LinkedIn URLs.
2. **`parsebird/yc-jobs-scraper`** — scrapes YC *Work at a Startup* marketing/growth/social/creator roles for verified growth-hiring signals.

Ready-to-use MCP templates are included in `mcp/`:
- `mcp/apify_yc_mcp.example.json` (two separate servers: `apify-yc-companies` and `apify-yc-jobs`)
- `mcp/apify_yc_mcp_combined.example.json` (single combined `apify` MCP server exposing both tools)

Copy either template to your MCP client config and inject your Apify token via environment variable (`APIFY_TOKEN`) — **never commit raw API keys to git**:
```json
{
  "mcpServers": {
    "apify": {
      "serverUrl": "https://mcp.apify.com/?tools=michael.g/y-combinator-scraper,parsebird/yc-jobs-scraper",
      "headers": {
        "Authorization": "Bearer ${APIFY_TOKEN}"
      }
    }
  }
}
```
After running those MCP tools, pass their resulting Dataset IDs into `ugc-lead-qualifier`:
```json
{
  "ycCompaniesDatasetId": "<DATASET_ID_FROM_YC_SCRAPER>",
  "ycJobsDatasetId": "<DATASET_ID_FROM_YC_JOBS_SCRAPER>",
  "maxCompanies": 10,
  "minQualificationScore": 75,
  "geminiModel": "gemini-2.5-flash"
}
```
The Actor automatically **merges and cross-references YC Jobs onto YC Companies** by slug/domain/name before enriching websites and qualifying with Gemini.

### Workflow B — Automated One-Click "Scrape First -> Then Qualify" Inside the Actor
Set `runUpstreamScrapers: true` so `ugc-lead-qualifier` calls `michael.g/y-combinator-scraper` and `parsebird/yc-jobs-scraper` automatically first, joins the growth-hiring roles onto the companies, and then enriches and qualifies them in one run:
```json
{
  "runUpstreamScrapers": true,
  "ycDirectoryUrls": [
    "https://www.ycombinator.com/companies?industry=Consumer&regions=United%20States%20of%20America"
  ],
  "ycScraperMaxCompanies": 10,
  "runYcJobsScraper": true,
  "ycJobsMaxResults": 25,
  "maxCompanies": 10,
  "minQualificationScore": 75,
  "geminiModel": "gemini-2.5-flash"
}
```

### Workflow C — Manual CSV Upload / URL / Key-Value Store / Pasted CSV
Export CSVs from any Apify Actor (including `michael.g/y-combinator-scraper` or `parsebird/yc-jobs-scraper`) and pass via:
- `csvUrl`: HTTPS URL, Apify KV Store reference (`kv://RECORD_KEY` or `kv://STORE_ID/RECORD_KEY`), or local file path
- `csvText`: pasted CSV for small batches
- Optional `jobsCsvUrl` / `jobsCsvText`: attach growth-hiring roles from a YC Jobs CSV export

Varying CSV column headers (including Apify flattened founder columns like `founders/0/name`) are mapped automatically.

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
3. **Key-Value Store → `QUALIFIED_LEADS.csv`** — Downloadable filtered CSV containing non-excluded leads meeting `minQualificationScore`.
4. **Key-Value Store → `RUN_SUMMARY.json`** — Deduplication stats, growth jobs matched, ICP exclusions, Gemini token counts, and estimated API + Apify compute spend.

---

## 5. Budget Controls & Gemini API Quota Notice

Designed to protect a **~$5 Apify credit balance**:
- `maxCompanies` (default `10`) — hard cap after deduplication
- `maxPagesPerCompany` (default `3`) — homepage, pricing/product, about/team/careers only
- `maxConcurrency` (default `2`) — polite rate-limited fetching with timeouts (12s), bounded retries (2), URL caching, `robots.txt` respect, and anti-bot/CAPTCHA non-bypass
- `maxEstimatedCostUsd` (default `0.50`) — stops processing remaining leads gracefully if reached
- `dryRun: true` — validates CSV/deduplication/budget with **zero** web requests, **zero** upstream scraper calls, and **zero** Gemini calls

> **Important Gemini Quota Note:**
> Having a consumer **Google AI Pro** subscription does **not** guarantee free Gemini Developer API quota. Always verify your API key quota in [Google AI Studio](https://aistudio.google.com/).
> - This Actor **never silently falls back to a paid or alternative model**.
> - If free Gemini API quota is unavailable or you want zero AI spend, set **`"disableAi": true`** to run full website enrichment, YC growth-hiring matching, contact extraction, and deterministic ICP exclusion checks with zero Gemini API calls.

---

## 6. Local Setup & Testing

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
$env:GEMINI_API_KEY = "your-gemini-api-key"
$env:APIFY_TOKEN    = "your-apify-api-token"   # Only needed for upstream YC scrapers / Apify datasets
```

### Run Unit & 3-Company End-to-End Mock Pipeline Tests
```bash
pytest
```

### Run Stage 9: Live 10-Real-Companies Test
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
2. Place an input payload in `storage/key_value_stores/default/INPUT.json`, e.g.:
   ```json
   {
     "csvUrl": "sample_data/real_10_companies.csv",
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
