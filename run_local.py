"""Start the local Antigravity qualifier from a CSV or public YC company IDs."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
DIRECTORY = "https://raw.githubusercontent.com/yc-oss/api/main/companies/all.json"


def select_companies(companies, ids):
    lookup = {row["id"]: row for row in companies}
    selected = []
    for key in dict.fromkeys(ids):
        if key not in lookup:
            raise ValueError(f"Company {key} was not found in the YC directory.")
        row = lookup[key]
        website = row["website"].replace("http://", "https://", 1)
        parsed = urlsplit(website)
        if parsed.scheme != "https" or not parsed.hostname or "." not in parsed.hostname or parsed.username:
            raise ValueError(f"Missing or invalid public website for company {key}.")
        selected.append({
            "company_name": row["name"], "website": website, "industry": row["subindustry"],
            "location": row["all_locations"], "description": (row["long_description"] or "")[:1200],
            "yc_profile_url": row["url"], "yc_slug": row["slug"], "yc_batch": row["batch"],
            "team_size": row["team_size"], "directory_hiring": row["isHiring"],
            "tags": ", ".join(row["tags"] or []),
        })
    return selected


def prepare(ids):
    folder = ROOT / "storage" / "local-input"
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(ids).encode()).hexdigest()[:16]
    path = folder / f"yc-{key}.csv"
    if not path.exists():
        with urlopen(DIRECTORY, timeout=60) as response:
            rows = select_companies(json.load(response), ids)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        tmp.replace(path)
        print(f"Saved {len(rows)} public company records in {path}", flush=True)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--yc", nargs="+", type=int, help="Public YC company IDs in desired order")
    source.add_argument("--csv", type=Path, help="CSV file (default pending.csv)")
    source.add_argument("--input", type=Path, help="ActorInput JSON config (enables Apify scrapers/datasets with Antigravity)")
    parser.add_argument("--apify-tokens-file", type=Path, help="Local file with fallback Apify API tokens (one per line or comma-separated)")
    parser.add_argument("--output", type=Path, help="Output directory (default storage/antigravity)")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--prepare-only", action="store_true", help="Fetch and cache evidence/prompts without invoking agy")
    parser.add_argument("--import-scores", type=Path, help="Import validated Antigravity evaluation JSON and export CSVs")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Use Python 3.11 or later.")
    if not args.input and args.limit < 1:
        parser.error("Use a positive --limit.")
    needs_cli = not (args.prepare_only or args.import_scores)
    if needs_cli and not shutil.which("agy"):
        parser.error("Install Antigravity CLI, then open a new terminal and sign in with agy.")

    if args.input:
        config_path = args.input.resolve()
        if not config_path.is_file():
            parser.error("Supply --input with an existing JSON configuration file.")
        req_file = "requirements.txt"
        cmd_tail = ["--input", str(config_path)]
    else:
        path = prepare(args.yc) if args.yc else (args.csv or ROOT / "pending.csv").resolve()
        if not path.is_file():
            parser.error("Supply --csv with a local CSV file, --yc followed by public company IDs, or --input with a JSON config.")
        req_file = "requirements-local.txt"
        cmd_tail = [str(path), "--limit", str(args.limit)]
        if args.prepare_only:
            cmd_tail.append("--prepare-only")
        if args.import_scores:
            cmd_tail.extend(["--import-scores", str(args.import_scores.resolve())])

    if args.apify_tokens_file:
        cmd_tail.extend(["--apify-tokens-file", str(args.apify_tokens_file.resolve())])
    if args.output:
        cmd_tail.extend(["--output", str(args.output.resolve())])

    env = ROOT / ".venv-local"
    python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not python.exists():
        subprocess.run([sys.executable, "-m", "venv", str(env)], check=True)
    subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                    "-r", req_file], cwd=ROOT, check=True)
    subprocess.run([str(python), "-m", "src.antigravity", *cmd_tail],
                   cwd=ROOT, check=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(f"Setup stopped. {exc}")
