# Score existing leads with Google Antigravity CLI

This local option uses your personal Antigravity session and its selected model. It makes no Gemini Developer API requests and starts no Apify scrapers. It does not sync a CRM or send outreach. Antigravity still sends evidence to Google and may retain session history. Use public business data you are authorized to share. Keep your login on your machine.

## Setup

Use Python 3.11 or newer and [Google Antigravity CLI](https://antigravity.google/docs/install?tab=cli) version 1.5.30 or a compatible newer release. Run `agy` and sign in with the personal Google Account that has AI Pro. Choose a Gemini model in the CLI and check your usage and overage settings. Exit the interactive session before starting the runner. Run `agy usage` to check your account. The subscription has limits. Leave credit overages disabled if you want to stay within included usage.

On Windows, start PowerShell in the extracted repository folder. Run `py -3 run_local.py --csv "C:\path\to\your.csv" --limit 5` to create a project environment, install dependencies and start scoring. Alternatively use `--yc` followed by space-separated numeric public company IDs from the [YC directory mirror](https://github.com/yc-oss/api). This downloads the directory without submitting your selection and saves the chosen records locally under storage/local-input. Repeat with the same IDs to resume. Run `agy update` if the CLI reports unsupported flags.

For manual setup in a terminal inside the extracted folder, use these commands on macOS or Linux.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-local.txt
.venv/bin/python -m src.antigravity pending.csv --limit 5
```

In Windows PowerShell use these commands.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-local.txt
.\.venv\Scripts\python.exe -m src.antigravity pending.csv --limit 5
```

## Review and resume

- The separate pilot download includes pending.csv. For your own input, substitute a trusted CSV with company_name and website columns. Include location, description, industry and yc_profile_url where available. Avoid formulas, private URLs and credentials.
- The runner visits public company pages and matching YC profiles and growth jobs. It sends one company at a time to a fresh CLI conversation with tool denials, a JSON schema and the existing qualification rubric. The website research step runs in Python. Review and exclusion checks still run locally.
- Open storage/antigravity/OUTPUT.csv for all processed records and QUALIFIED_LEADS.csv for the verified subset. Review reported revenue, campaign fit and contact provenance before outreach. The limit counts newly processed companies, including incomplete and excluded records.
- Repeat the last command with --limit 20 to process the next 20. Keep the same input file and folder. Completed rows are keyed by their input data. Close spreadsheets before rerunning. Use --output storage/fresh for a new research pass. Run one instance at a time.
- If authentication, quota or response validation fails, completed rows remain on disk. Check `agy usage`, resolve the issue, and repeat the command. The pending company's cached evidence is reused. The runner never switches to an API key.

## Full pipeline with Apify scrapers & multiple Apify tokens

You can also run the full pipeline (including upstream YC, YC Jobs, Crunchbase, and Product Hunt Apify scrapers or Apify Dataset IDs) using Antigravity instead of `GEMINI_API_KEY`:

1. Set `"aiProvider": "antigravity"` in your input JSON (or pass it to `--input`, which defaults to `aiProvider: "antigravity"`).
2. Provide one or more Apify API tokens via environment variables or a local gitignored tokens file (`apify_tokens.txt`, one token per line or comma-separated). If one token hits its usage/quota limit (`402`, `429`, or monthly usage hard limit), the client automatically fails over to the next token for subsequent calls:

```sh
# macOS / Linux (comma- or newline-separated, or APIFY_TOKEN_1 / APIFY_TOKEN_2 ...)
export APIFY_TOKENS="apify_api_first,apify_api_second,apify_api_third"
python3 run_local.py --input storage/input.json --output storage/antigravity
```

```powershell
# Windows PowerShell (or pass --apify-tokens-file apify_tokens.txt)
$env:APIFY_TOKENS = "apify_api_first,apify_api_second,apify_api_third"
py -3 run_local.py --input storage\input.json --apify-tokens-file apify_tokens.txt --output storage\antigravity
```

Never commit `apify_tokens.txt` or raw API keys to git (they are listed in `.gitignore` and redacted from logs/warnings).

## Prepare / import mode (without local `agy` binary)

If you are enriching evidence in a headless environment and evaluating prompts inside an Antigravity session, run `--prepare-only` to save `*.evidence.json` and `PENDING_PROMPTS.json`, then run `--import-scores scores.json` to apply all post-validation guardrails and export `OUTPUT.csv` and `QUALIFIED_LEADS.csv`.

[Headless mode](https://antigravity.google/docs/cli/headless/) · [Subscription limits](https://antigravity.google/docs/plans/)
