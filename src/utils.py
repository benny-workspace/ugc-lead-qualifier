"""Shared utilities: URL normalization, secret redaction, anti-bot detection, and cost estimation."""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse, urlunparse


# Patterns that indicate an API key / bearer token so they are NEVER printed in logs
_SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"apify_api_[A-Za-z0-9_\-]{10,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]{12,}", re.I),
    re.compile(r"((?:api[_-]?key|token|secret)\s*[=:]\s*['\"]?)[A-Za-z0-9_\-\.]{10,}", re.I),
]

# Approximate published Gemini API pricing per 1M tokens (USD) for conservative estimation only.
# Users should NEVER assume Gemini API usage is free simply because they hold Google AI Pro.
GEMINI_ESTIMATED_RATES_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-1.5-flash": (0.075, 0.30),
    "gemini-1.5-pro": (1.25, 5.00),
}
DEFAULT_GEMINI_RATE_PER_1M = (0.30, 1.20)

# Anti-bot / CAPTCHA / login-wall signatures (never bypass; stop politely and report)
ANTI_BOT_BODY_MARKERS: tuple[str, ...] = (
    "cf-browser-verification",
    "challenge-platform",
    "just a moment...",
    "attention required! | cloudflare",
    "verify you are human",
    "are you a robot",
    "g-recaptcha",
    "h-captcha",
    "cf-turnstile",
    "perimeterx",
    "datadome",
    "incapsula",
    "access denied |",
    "bot detection",
)

TRACKING_QUERY_PREFIXES = ("utm_", "ref", "fbclid", "gclid", "mc_cid", "mc_eid")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def redact_secrets(text: str) -> str:
    """Scrub any API keys or bearer tokens before logging or persisting error text."""
    if not text:
        return ""
    cleaned = str(text)
    cleaned = _SECRET_PATTERNS[0].sub("apify_api_***REDACTED***", cleaned)
    cleaned = _SECRET_PATTERNS[1].sub("AIza***REDACTED***", cleaned)
    cleaned = _SECRET_PATTERNS[2].sub(r"\1***REDACTED***", cleaned)
    cleaned = _SECRET_PATTERNS[3].sub(r"\1***REDACTED***", cleaned)
    return cleaned


def normalize_url(raw_url: str) -> str:
    """Normalize a website URL into clean https:// form without tracking params."""
    if not raw_url:
        return ""
    url = raw_url.strip().strip('"').strip("'")
    if not url or url.lower() in {"n/a", "na", "none", "null", "-", "unknown"}:
        return ""

    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+\-.]*://", url):
        url = f"https://{url}"

    parsed = urlparse(url)
    if not parsed.netloc:
        return ""

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return ""

    host = parsed.netloc.lower().strip()
    if host.endswith(":80") and scheme == "http":
        host = host[:-3]
    elif host.endswith(":443") and scheme == "https":
        host = host[:-4]

    # Strip tracking query parameters
    clean_query = ""
    if parsed.query:
        kept_parts = [
            part
            for part in parsed.query.split("&")
            if part and not part.lower().startswith(TRACKING_QUERY_PREFIXES)
        ]
        clean_query = "&".join(kept_parts)

    path = parsed.path or ""
    if path == "/":
        path = ""

    return urlunparse((scheme, host, path.rstrip("/"), "", clean_query, ""))


def extract_root_domain(raw_url: str) -> str:
    """Extract lowercase normalized host without leading www."""
    normalized = normalize_url(raw_url)
    if not normalized:
        return ""
    host = urlparse(normalized).netloc.lower()
    if ":" in host:
        host = host.split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def normalize_company_name(name: str) -> str:
    """Normalize a company name for deduplication and YC-jobs cross-referencing."""
    if not name:
        return ""
    text = name.lower().strip()
    # Remove common legal suffixes
    text = re.sub(r"\b(?:inc\.?|llc\.?|ltd\.?|corp\.?|co\.?|labs?|technologies|ai|hq)\b", "", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def domain_to_display_name(raw_url: str) -> str:
    """Derive a clean fallback company name when a CSV row has only a website."""
    domain = extract_root_domain(raw_url)
    if not domain:
        return "Unknown Company"
    label = domain.split(".")[0]
    return label.replace("-", " ").replace("_", " ").title()


def detect_access_restriction(status_code: int, body_text: str, headers: dict[str, str] | None = None) -> str | None:
    """Detect HTTP access blocks, CAPTCHA, Cloudflare challenges, or login walls.

    Returns a concise human-readable reason if blocked, or None if accessible.
    Never attempts to bypass any restriction.
    """
    if status_code == 401:
        return "HTTP 401 authentication required"
    if status_code == 403:
        return "HTTP 403 access forbidden / bot protection"
    if status_code == 429:
        return "HTTP 429 rate limited by target site"

    lower_body = (body_text or "")[:12000].lower()
    if headers:
        server = headers.get("server", "").lower()
        cf_mitigated = headers.get("cf-mitigated", "").lower()
        if cf_mitigated == "challenge" or ("cloudflare" in server and "just a moment" in lower_body):
            return "Cloudflare anti-bot challenge detected (not bypassed)"

    for marker in ANTI_BOT_BODY_MARKERS:
        if marker in lower_body:
            return f"Anti-bot / CAPTCHA / access gate detected ({marker}; not bypassed)"

    return None


def estimate_gemini_cost_usd(model: str, prompt_tokens: int, candidate_tokens: int) -> float:
    """Conservatively estimate Gemini API USD spend from token counts."""
    model_lower = (model or "").lower()
    input_rate, output_rate = DEFAULT_GEMINI_RATE_PER_1M
    for prefix, rates in GEMINI_ESTIMATED_RATES_PER_1M.items():
        if model_lower.startswith(prefix):
            input_rate, output_rate = rates
            break
    cost = (prompt_tokens / 1_000_000.0) * input_rate + (candidate_tokens / 1_000_000.0) * output_rate
    return round(cost, 6)


class BudgetTracker:
    """Tracks run duration, estimated Apify compute cost, and Gemini token spend."""

    # Conservative Apify estimate: ~1 GB RAM container = 1 CU/hour * ~$0.40/CU
    APIFY_USD_PER_SECOND = 0.40 / 3600.0

    def __init__(self, max_estimated_cost_usd: float = 0.50) -> None:
        self.max_estimated_cost_usd = max_estimated_cost_usd
        self.start_time = time.monotonic()
        self.prompt_tokens = 0
        self.candidate_tokens = 0
        self.total_tokens = 0
        self.api_calls = 0
        self.gemini_cost_usd = 0.0

    def record_gemini_usage(self, model: str, prompt_tokens: int, candidate_tokens: int, total_tokens: int | None = None) -> None:
        self.prompt_tokens += max(0, prompt_tokens)
        self.candidate_tokens += max(0, candidate_tokens)
        self.total_tokens += max(0, total_tokens if total_tokens is not None else (prompt_tokens + candidate_tokens))
        self.api_calls += 1
        self.gemini_cost_usd += estimate_gemini_cost_usd(model, prompt_tokens, candidate_tokens)

    @property
    def estimated_apify_compute_usd(self) -> float:
        elapsed = max(0.0, time.monotonic() - self.start_time)
        return round(elapsed * self.APIFY_USD_PER_SECOND, 6)

    @property
    def estimated_total_cost_usd(self) -> float:
        return round(self.gemini_cost_usd + self.estimated_apify_compute_usd, 6)

    def ceiling_reached(self) -> bool:
        return self.estimated_total_cost_usd >= self.max_estimated_cost_usd
