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

[Headless mode](https://antigravity.google/docs/cli/headless/) · [Subscription limits](https://antigravity.google/docs/plans/)
