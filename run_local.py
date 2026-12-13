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
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Use Python 3.11 or later.")
    if args.limit < 1:
        parser.error("Use a positive --limit.")
    if not shutil.which("agy"):
        parser.error("Install Antigravity CLI, then open a new terminal and sign in with agy.")
    path = prepare(args.yc) if args.yc else (args.csv or ROOT / "pending.csv").resolve()
    if not path.is_file():
        parser.error("Supply --csv with a local CSV file or --yc followed by public company IDs.")
    env = ROOT / ".venv-local"
    python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not python.exists():
        subprocess.run([sys.executable, "-m", "venv", str(env)], check=True)
    subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                    "-r", "requirements-local.txt"], cwd=ROOT, check=True)
    subprocess.run([str(python), "-m", "src.antigravity", str(path), "--limit", str(args.limit)],
                   cwd=ROOT, check=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(f"Setup stopped. {exc}")
