"""Polite async website and contact enrichment engine.

Fetches prioritized public pages (homepage, product/pricing, about/team/careers)
with timeouts, bounded retries, caching, per-domain politeness, robots.txt respect,
and strict anti-bot/CAPTCHA non-bypass rules. Never fabricates contacts or metrics.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from src.icp import (
    evaluate_icp_precheck,
    is_growth_hiring_role,
    rank_decision_maker_title,
)
from src.models import (
    CompanyLead,
    ContactEmailRecord,
    EnrichedCompany,
    FounderRecord,
    PageSnapshot,
    SocialLinkRecord,
)
from src.utils import (
    detect_access_restriction,
    extract_root_domain,
    normalize_url,
    redact_secrets,
)

logger = logging.getLogger(__name__)

USER_AGENT = "UGCLeadQualifierBot/1.0 (+https://apify.com; polite-research)"

# Link keyword buckets for page prioritization (homepage is always page #1)
PAGE_PRIORITY_RULES: list[tuple[str, int, tuple[str, ...]]] = [
    ("pricing", 1, ("/pricing", "/plans", "/price", "/subscribe", "/shop", "/store", "/products", "/product", "/features", "/app")),
    ("about", 2, ("/about", "/team", "/company", "/founders", "/leadership", "/our-story", "/story")),
    ("careers", 3, ("/careers", "/jobs", "/hiring", "/join-us", "/work-with-us")),
    ("contact", 4, ("/contact", "/press", "/media", "/creators", "/ambassadors", "/affiliates")),
]

SOCIAL_DOMAIN_MAP: dict[str, str] = {
    "tiktok.com": "TikTok",
    "instagram.com": "Instagram",
    "youtube.com": "YouTube",
    "youtu.be": "YouTube",
    "twitter.com": "X/Twitter",
    "x.com": "X/Twitter",
    "linkedin.com": "LinkedIn",
}

EMAIL_EXTRACT_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,12}\b")
IGNORED_EMAIL_DOMAINS: tuple[str, ...] = (
    "example.com",
    "example.org",
    "domain.com",
    "email.com",
    "sentry.io",
    "wixpress.com",
    "shopify.com",
    "cloudflare.com",
    "w3.org",
    "schema.org",
    "googleusercontent.com",
    "gravatar.com",
    "apple.com",
    "google.com",
    "company.com",
    "acme.com",
    "northwind.co",
    "slack.com",
    "test.com",
    "yourdomain.com",
)
IGNORED_EMAIL_PREFIXES: tuple[str, ...] = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "mailer-daemon",
    "postmaster",
    "privacy",
    "legal",
    "dmca",
    "security",
    "abuse",
    "unsubscribe",
)
ASSET_EXTENSION_RE = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|ico|css|js|woff2?|ttf|pdf|mp4|zip)$", re.I)

PRICE_PATTERN = re.compile(r"(?:[$€£]\s?\d{1,5}(?:[.,]\d{2})?(?:\s*/\s*(?:mo|month|yr|year|wk|week))?|\b\d{1,4}\s*(?:usd|dollars?)\s*/\s*(?:mo|month)\b)", re.I)
FUNDING_PATTERN = re.compile(
    r"(?:backed\s+by\s+[A-Za-z0-9\s,&]{2,40}|raised\s+\$[\d.]+\s*[mkb](?:illion)?|\bseries\s+[a-d]\b|\bseed\s+round\b|\ba16z\s+speedrun\b|\by\s*combinator\b|\byc\s*[wsfx]\d{2}\b)",
    re.I,
)
TARGET_CUSTOMER_PATTERN = re.compile(
    r"(?:(?:built|made|designed|created)\s+for\s+[^.!?\n]{5,90}|helping\s+[^.!?\n]{5,90}|trusted\s+by\s+[^.!?\n]{5,90})",
    re.I,
)
PERSON_NAME_RE = re.compile(r"^[A-Z][a-zA-Z'\-]+(?:\s+[A-Z][a-zA-Z'\-\.]+){1,2}$")


@dataclass
class FetchResult:
    url: str
    final_url: str
    status_code: int
    html: str = ""
    headers: dict[str, str] | None = None
    error: str = ""
    restricted_reason: str | None = None


class WebsiteEnricher:
    """Polite async website researcher with caching, robots.txt, and rate-limiting."""

    def __init__(
        self,
        *,
        max_pages_per_company: int = 3,
        timeout_secs: float = 12.0,
        max_retries: int = 2,
        per_domain_delay_secs: float = 0.5,
        respect_robots: bool = True,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.max_pages_per_company = max(1, max_pages_per_company)
        self.timeout_secs = timeout_secs
        self.max_retries = max(0, max_retries)
        self.per_domain_delay_secs = max(0.0, per_domain_delay_secs)
        self.respect_robots = respect_robots
        self._external_client = http_client
        self._client: httpx.AsyncClient | None = http_client
        self._cache: dict[str, FetchResult] = {}
        self._robots_cache: dict[str, RobotFileParser | None] = {}
        self._domain_last_request: dict[str, float] = {}
        self._domain_locks: dict[str, asyncio.Lock] = {}

    async def __aenter__(self) -> WebsiteEnricher:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_secs, connect=min(8.0, self.timeout_secs)),
                follow_redirects=True,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
                max_redirects=5,
            )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._client is not None and self._external_client is None:
            await self._client.aclose()
            self._client = None

    def _get_domain_lock(self, domain: str) -> asyncio.Lock:
        if domain not in self._domain_locks:
            self._domain_locks[domain] = asyncio.Lock()
        return self._domain_locks[domain]

    async def _polite_wait(self, domain: str) -> None:
        if self.per_domain_delay_secs <= 0:
            return
        now = time.monotonic()
        last = self._domain_last_request.get(domain)
        if last is not None:
            remaining = self.per_domain_delay_secs - (now - last)
            if remaining > 0:
                await asyncio.sleep(remaining)
        self._domain_last_request[domain] = time.monotonic()

    async def _is_allowed_by_robots(self, url: str) -> bool:
        if not self.respect_robots or self._client is None:
            return True
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        if base not in self._robots_cache:
            robots_url = f"{base}/robots.txt"
            rp: RobotFileParser | None = None
            try:
                resp = await self._client.get(robots_url, timeout=min(6.0, self.timeout_secs))
                if resp.status_code == 200 and resp.text:
                    rp = RobotFileParser()
                    rp.parse(resp.text.splitlines())
            except Exception:
                rp = None
            self._robots_cache[base] = rp

        cached_rp = self._robots_cache.get(base)
        if cached_rp is None:
            return True
        try:
            return cached_rp.can_fetch(USER_AGENT, url) and cached_rp.can_fetch("*", url)
        except Exception:
            return True

    async def fetch_page(self, url: str) -> FetchResult:
        """Fetch a single URL with caching, robots check, bounded retries, and access-restriction detection."""
        norm = normalize_url(url)
        if not norm:
            return FetchResult(url=url, final_url=url, status_code=0, error="Invalid URL")

        if norm in self._cache:
            return self._cache[norm]

        if self._client is None:
            raise RuntimeError("WebsiteEnricher must be used inside 'async with WebsiteEnricher(...)'.")

        domain = extract_root_domain(norm)
        lock = self._get_domain_lock(domain)

        async with lock:
            if norm in self._cache:
                return self._cache[norm]

            allowed = await self._is_allowed_by_robots(norm)
            if not allowed:
                res = FetchResult(
                    url=norm,
                    final_url=norm,
                    status_code=403,
                    restricted_reason="Disallowed by robots.txt (respected without bypassing)",
                )
                self._cache[norm] = res
                return res

            last_err = ""
            for attempt in range(self.max_retries + 1):
                await self._polite_wait(domain)
                try:
                    resp = await self._client.get(norm)
                    headers_lower = {k.lower(): v for k, v in resp.headers.items()}
                    content_type = headers_lower.get("content-type", "").lower()

                    if resp.status_code in {502, 503, 504} and attempt < self.max_retries:
                        await asyncio.sleep(0.8 * (attempt + 1))
                        continue

                    body = resp.text if ("html" in content_type or "text" in content_type or "xml" in content_type or not content_type) else ""
                    restriction = detect_access_restriction(resp.status_code, body, headers_lower)
                    if restriction:
                        res = FetchResult(
                            url=norm,
                            final_url=str(resp.url),
                            status_code=resp.status_code,
                            headers=headers_lower,
                            restricted_reason=restriction,
                        )
                        self._cache[norm] = res
                        return res

                    if resp.status_code >= 400:
                        res = FetchResult(
                            url=norm,
                            final_url=str(resp.url),
                            status_code=resp.status_code,
                            headers=headers_lower,
                            error=f"HTTP {resp.status_code}",
                        )
                        self._cache[norm] = res
                        return res

                    res = FetchResult(
                        url=norm,
                        final_url=normalize_url(str(resp.url)) or norm,
                        status_code=resp.status_code,
                        html=body[:350_000],  # cap memory per page
                        headers=headers_lower,
                    )
                    self._cache[norm] = res
                    return res

                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_err = redact_secrets(f"{type(exc).__name__}: {exc}")
                    if attempt < self.max_retries:
                        await asyncio.sleep(0.8 * (attempt + 1))
                        continue
                except Exception as exc:
                    last_err = redact_secrets(f"{type(exc).__name__}: {exc}")
                    break

            res = FetchResult(url=norm, final_url=norm, status_code=0, error=last_err or "Request failed")
            self._cache[norm] = res
            return res

    async def enrich_company(
        self,
        lead: CompanyLead,
        *,
        excluded_companies: list[str] | None = None,
        dry_run: bool = False,
    ) -> EnrichedCompany:
        """Collect public website + upstream evidence for one CompanyLead."""
        enriched = EnrichedCompany(
            lead=lead,
            official_website=lead.website,
            social_links=list(lead.known_socials),
            decision_makers=list(lead.known_founders),
            business_emails=list(lead.known_emails),
        )

        # Carry forward upstream YC / Crunchbase / Product Hunt / CSV hints transparently
        if lead.yc_profile_url:
            self._add_unique(enriched.evidence_urls, lead.yc_profile_url)
        if lead.crunchbase_profile_url:
            self._add_unique(enriched.evidence_urls, lead.crunchbase_profile_url)
        if lead.product_hunt_url:
            self._add_unique(enriched.evidence_urls, lead.product_hunt_url)
        if lead.product_hunt_launch_date or lead.product_hunt_url:
            ph_details = []
            if lead.product_hunt_launch_date:
                ph_details.append(f"launch date {lead.product_hunt_launch_date}")
            if lead.product_hunt_upvotes > 0:
                ph_details.append(f"{lead.product_hunt_upvotes} upvotes")
            if lead.product_hunt_rank:
                ph_details.append(lead.product_hunt_rank)
            detail_str = f" ({', '.join(ph_details)})" if ph_details else ""
            src_ref = f" [{lead.product_hunt_url}]" if lead.product_hunt_url else ""
            self._add_unique(
                enriched.launch_status_evidence,
                f"Live product launched on Product Hunt{detail_str}{src_ref}",
            )
            self._add_unique(
                enriched.marketing_growth_signals,
                f"[Confirmed] Product Hunt launch{detail_str}{src_ref}",
            )
        if lead.pricing_type_hint and lead.pricing_type_hint.lower() in {"paid", "freemium", "paid (with a free trial or plan)"}:
            self._add_unique(
                enriched.pricing_monetization_evidence,
                f"Product Hunt pricing model: {lead.pricing_type_hint}",
            )
        if lead.yc_batch:
            self._add_unique(
                enriched.funding_evidence,
                f"Listed in Y Combinator batch {lead.yc_batch} (from input/YC directory)",
            )
        if lead.funding_hint:
            # Avoid duplicating bare YC batch line if already recorded above
            if not (lead.yc_batch and lead.funding_hint.strip().lower() == f"y combinator {lead.yc_batch}".lower()):
                self._add_unique(enriched.funding_evidence, f"Upstream funding metadata: {lead.funding_hint}")
        if lead.last_funding_date and lead.last_funding_date not in " ".join(enriched.funding_evidence):
            self._add_unique(enriched.funding_evidence, f"Last funding date (Crunchbase/input): {lead.last_funding_date}")
        if lead.investors_hint and not any("investors:" in f.lower() for f in enriched.funding_evidence):
            self._add_unique(enriched.funding_evidence, f"Investors (Crunchbase/input): {', '.join(lead.investors_hint[:6])}")

        # Relevant consumer/marketing tech stack signals from Crunchbase (never fabricate)
        for tech in lead.tech_stack_hints:
            tech_low = tech.lower()
            if any(k in tech_low for k in ("shopify", "stripe", "revenuecat", "recharge")):
                self._add_unique(enriched.pricing_monetization_evidence, f"Commerce/subscription stack detected via Crunchbase: {tech}")
            if any(k in tech_low for k in ("tiktok", "facebook", "meta pixel", "klaviyo", "appsflyer", "adjust", "branch")):
                self._add_unique(enriched.marketing_growth_signals, f"[Confirmed] Growth/marketing tech listed on Crunchbase: {tech}")

        if lead.industry_hint:
            enriched.industry_signals.append(lead.industry_hint)
        if lead.description_hint:
            enriched.product_description = lead.description_hint[:450]

        for job in lead.open_growth_jobs:
            label = f"Hiring: {job.title}"
            if job.location:
                label += f" ({job.location})"
            if job.salary_range:
                label += f" [{job.salary_range}]"
            enriched.growth_hiring_signals.append(label)
            enriched.marketing_growth_signals.append(f"[Confirmed] Open growth/marketing role: {job.title}")
            if job.job_url and job.job_url not in enriched.evidence_urls:
                enriched.evidence_urls.append(job.job_url)

        if dry_run:
            enriched.enrichment_status = "dry_run"
            enriched.missing_information.append("Dry-run mode enabled: website pages were not fetched.")
            self._finalize_icp_and_gaps(enriched, excluded_companies=excluded_companies or [])
            return enriched

        if not lead.website:
            enriched.enrichment_status = "incomplete"
            enriched.missing_information.append("No company website provided in input; website enrichment skipped.")
            self._finalize_icp_and_gaps(enriched, excluded_companies=excluded_companies or [])
            return enriched

        # 1. Fetch homepage first
        home_res = await self.fetch_page(lead.website)
        if home_res.restricted_reason:
            enriched.access_restricted = True
            enriched.access_restriction_notes.append(f"{lead.website}: {home_res.restricted_reason}")
            enriched.missing_information.append(f"Website access restricted ({home_res.restricted_reason}).")
            enriched.enrichment_status = "incomplete"
            self._finalize_icp_and_gaps(enriched, excluded_companies=excluded_companies or [])
            return enriched

        if home_res.error or not home_res.html:
            enriched.missing_information.append(f"Could not fetch homepage ({home_res.error or 'empty response'}).")
            enriched.enrichment_status = "incomplete"
            self._finalize_icp_and_gaps(enriched, excluded_companies=excluded_companies or [])
            return enriched

        enriched.official_website = home_res.final_url or lead.website
        self._extract_page_evidence(enriched, home_res, page_type="homepage")

        # 2. Discover prioritized secondary pages (pricing/product, about/team, careers, contact)
        candidate_links = self._discover_priority_links(
            home_res.html,
            base_url=enriched.official_website,
            max_candidates=max(0, self.max_pages_per_company - 1),
        )

        # Fetch up to max_pages_per_company - 1 additional pages
        for page_type, target_url in candidate_links:
            if len(enriched.pages_fetched) >= self.max_pages_per_company:
                break
            sub_res = await self.fetch_page(target_url)
            if sub_res.restricted_reason:
                enriched.access_restricted = True
                enriched.access_restriction_notes.append(f"{target_url}: {sub_res.restricted_reason}")
                continue
            if sub_res.html and sub_res.status_code == 200:
                self._extract_page_evidence(enriched, sub_res, page_type=page_type)

        enriched.enrichment_status = "complete" if len(enriched.pages_fetched) >= 1 and not enriched.access_restricted else "partial"
        self._finalize_icp_and_gaps(enriched, excluded_companies=excluded_companies or [])
        return enriched

    def _discover_priority_links(
        self,
        html: str,
        *,
        base_url: str,
        max_candidates: int,
    ) -> list[tuple[str, str]]:
        """Select up to max_candidates internal links prioritizing pricing/product, about/team, careers, contact."""
        if max_candidates <= 0:
            return []

        soup = BeautifulSoup(html, "html.parser")
        base_domain = extract_root_domain(base_url)
        norm_base = normalize_url(base_url)

        best_by_type: dict[str, tuple[int, str]] = {}
        seen_urls: set[str] = {norm_base}

        ats_career_hosts = (
            "jobs.ashbyhq.com",
            "boards.greenhouse.io",
            "job-boards.greenhouse.io",
            "jobs.lever.co",
            "apply.workable.com",
            "wellfound.com",
            "workatastartup.com",
        )

        for a in soup.find_all("a", href=True):
            href = str(a.get("href") or "").strip()
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            full_url = normalize_url(urljoin(base_url + "/", href))
            if not full_url or full_url in seen_urls:
                continue
            parsed_url = urlparse(full_url)
            host_lower = parsed_url.netloc.lower()
            is_ats_careers = any(host_lower == h or host_lower.endswith("." + h) for h in ats_career_hosts)
            if extract_root_domain(full_url) != base_domain and not is_ats_careers:
                continue
            if ASSET_EXTENSION_RE.search(parsed_url.path):
                continue

            path_lower = parsed_url.path.lower()
            anchor_text = a.get_text(" ", strip=True).lower()
            if is_ats_careers:
                prev = best_by_type.get("careers")
                if prev is None or 31 < prev[0]:
                    best_by_type["careers"] = (31, full_url)
                seen_urls.add(full_url)
                continue

            for page_type, priority, keywords in PAGE_PRIORITY_RULES:
                if any(kw in path_lower or kw.lstrip("/") in anchor_text for kw in keywords):
                    # Prefer shorter, cleaner top-level paths
                    depth_score = len([seg for seg in path_lower.split("/") if seg])
                    candidate_rank = priority * 10 + depth_score
                    prev = best_by_type.get(page_type)
                    if prev is None or candidate_rank < prev[0]:
                        best_by_type[page_type] = (candidate_rank, full_url)
                    seen_urls.add(full_url)
                    break

        ordered = sorted(best_by_type.items(), key=lambda kv: kv[1][0])
        return [(ptype, url) for ptype, (_rank, url) in ordered[:max_candidates]]

    def _extract_page_evidence(
        self,
        enriched: EnrichedCompany,
        fetch: FetchResult,
        *,
        page_type: str,
    ) -> None:
        """Parse HTML and append structured, strictly grounded evidence to EnrichedCompany."""
        page_url = fetch.final_url or fetch.url
        if page_url not in enriched.evidence_urls:
            enriched.evidence_urls.append(page_url)

        soup = BeautifulSoup(fetch.html, "html.parser")

        # Raw HTML script signals BEFORE stripping scripts (ad pixels / app platform hints)
        html_lower = fetch.html.lower()
        if "connect.facebook.net" in html_lower and "fbevents.js" in html_lower:
            self._add_unique(
                enriched.marketing_growth_signals,
                f"[Confirmed] Meta Pixel detected in public page source ({page_url})",
            )
        if "analytics.tiktok.com" in html_lower or "ttq.load" in html_lower:
            self._add_unique(
                enriched.marketing_growth_signals,
                f"[Confirmed] TikTok Pixel detected in public page source ({page_url})",
            )
        if "cdn.shopify.com" in html_lower or "shopify.theme" in html_lower:
            self._add_unique(
                enriched.pricing_monetization_evidence,
                f"Shopify ecommerce storefront detected ({page_url})",
            )

        # JSON-LD structured data (Organization, Product, SoftwareApplication, Person)
        self._extract_json_ld(soup, enriched, page_url)

        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        meta_desc = ""
        for meta_attrs in ({"name": "description"}, {"property": "og:description"}):
            tag = soup.find("meta", attrs=meta_attrs)
            if tag and tag.get("content"):
                meta_desc = str(tag.get("content")).strip()
                break

        # Extract links BEFORE decomposing nav/footer so we find socials, app stores, mailto, creator programs
        self._extract_links_and_contacts(soup, enriched, page_url, page_type=page_type)

        # Remove non-visible tags before extracting readable body text
        for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
            tag.decompose()

        headings: list[str] = []
        for h in soup.find_all(["h1", "h2", "h3"]):
            txt = re.sub(r"\s+", " ", h.get_text(" ", strip=True))
            if txt and len(txt) <= 180 and txt not in headings:
                headings.append(txt)
            if len(headings) >= 12:
                break

        visible_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
        excerpt = visible_text[:3000]

        enriched.pages_fetched.append(
            PageSnapshot(
                url=page_url,
                page_type=page_type,
                status_code=fetch.status_code,
                title=title[:200],
                meta_description=meta_desc[:400],
                headings=headings,
                text_excerpt=excerpt,
            )
        )

        # Product description fallback from homepage meta/headings
        if page_type == "homepage":
            if not enriched.product_description:
                desc_candidate = meta_desc or (headings[0] if headings else "")
                if desc_candidate:
                    enriched.product_description = desc_candidate[:450]
            elif meta_desc and meta_desc.lower() not in enriched.product_description.lower() and len(enriched.product_description) < 220:
                enriched.product_description = f"{enriched.product_description} | {meta_desc}"[:500]

        # Extract visible emails (never guess!)
        self._extract_visible_emails(visible_text, enriched, page_url)

        # Target customers snippets
        if not enriched.target_customers:
            match = TARGET_CUSTOMER_PATTERN.search(visible_text[:6000])
            if match:
                enriched.target_customers = match.group(0).strip()[:200]

        # Launch status evidence
        text_lower = visible_text[:10000].lower()
        if any(
            p in text_lower
            for p in (
                "start free trial",
                "start for free",
                "get started",
                "sign up free",
                "sign up",
                "create free account",
                "try for free",
                "try free",
                "get the app",
                "download the app",
                "download now",
                "buy now",
                "add to cart",
                "shop now",
            )
        ):
            self._add_unique(enriched.launch_status_evidence, f"Live signup/purchase CTA present on {page_url}")
        if any(p in text_lower for p in ("join waitlist", "join the waitlist", "coming soon", "early access only")):
            self._add_unique(enriched.launch_status_evidence, f"Waitlist / coming-soon language found on {page_url}")

        # Pricing & monetization evidence
        prices = PRICE_PATTERN.findall(visible_text[:10000])
        if prices:
            sample_prices = ", ".join(dict.fromkeys(p.strip() for p in prices[:4]))
            self._add_unique(
                enriched.pricing_monetization_evidence,
                f"Public pricing observed ({sample_prices}) on {page_url}",
            )
        if page_type == "pricing" and any(k in text_lower for k in ("/month", "per month", "billed annually", "free trial", "subscribe", "checkout", "add to cart")):
            self._add_unique(enriched.pricing_monetization_evidence, f"Active pricing/subscription page found at {page_url}")

        # Publicly stated funding evidence
        for f_match in FUNDING_PATTERN.findall(visible_text[:10000])[:3]:
            cleaned = re.sub(r"\s+", " ", f_match).strip()
            if cleaned:
                self._add_unique(enriched.funding_evidence, f"Publicly stated on {page_url}: '{cleaned}'")

        # Decision-maker extraction from about/team/homepage text blocks
        if page_type in {"about", "homepage"}:
            self._extract_team_members_from_dom(soup, enriched, page_url)

        # Growth hiring extraction from /careers page
        if page_type == "careers":
            self._extract_careers_growth_roles(soup, enriched, page_url)

    def _extract_json_ld(self, soup: BeautifulSoup, enriched: EnrichedCompany, page_url: str) -> None:
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            raw = script.string or script.get_text()
            if not raw or not raw.strip():
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue

            nodes: list[dict[str, Any]] = []
            if isinstance(data, dict):
                if "@graph" in data and isinstance(data["@graph"], list):
                    nodes.extend(n for n in data["@graph"] if isinstance(n, dict))
                nodes.append(data)
            elif isinstance(data, list):
                nodes.extend(n for n in data if isinstance(n, dict))

            for node in nodes:
                node_type = str(node.get("@type") or "")
                if node.get("description") and not enriched.product_description:
                    enriched.product_description = str(node["description"]).strip()[:450]
                if node.get("applicationCategory"):
                    self._add_unique(enriched.industry_signals, str(node["applicationCategory"]).strip())
                if node_type in {"Product", "MobileApplication", "SoftwareApplication"}:
                    self._add_unique(enriched.launch_status_evidence, f"Structured schema declares live {node_type} on {page_url}")
                    offers = node.get("offers")
                    if isinstance(offers, dict) and offers.get("price"):
                        cur = offers.get("priceCurrency") or "USD"
                        self._add_unique(
                            enriched.pricing_monetization_evidence,
                            f"Structured offer price: {cur} {offers.get('price')} ({page_url})",
                        )

                # Founder(s) in JSON-LD
                founders = node.get("founder") or node.get("founders")
                if isinstance(founders, dict):
                    founders = [founders]
                if isinstance(founders, list):
                    for f in founders:
                        if isinstance(f, dict) and f.get("name"):
                            profile = ""
                            same_as = f.get("sameAs")
                            if isinstance(same_as, str):
                                profile = normalize_url(same_as)
                            elif isinstance(same_as, list) and same_as:
                                profile = normalize_url(str(same_as[0]))
                            self._add_decision_maker(
                                enriched,
                                FounderRecord(
                                    name=str(f["name"]).strip(),
                                    title=str(f.get("jobTitle") or "Founder").strip(),
                                    profile_url=profile,
                                    source_url=page_url,
                                ),
                            )

                # sameAs social links
                same_as_org = node.get("sameAs")
                if isinstance(same_as_org, list):
                    for link in same_as_org:
                        if isinstance(link, str):
                            self._maybe_add_social(enriched, link, page_url)

    def _extract_links_and_contacts(
        self,
        soup: BeautifulSoup,
        enriched: EnrichedCompany,
        page_url: str,
        *,
        page_type: str,
    ) -> None:
        for a in soup.find_all("a", href=True):
            href = str(a.get("href") or "").strip()
            if not href:
                continue
            href_lower = href.lower()
            anchor_text = a.get_text(" ", strip=True)

            # Mailto links (never guess, never mark verified)
            if href_lower.startswith("mailto:"):
                raw_email = href[7:].split("?", 1)[0].strip().lower()
                self._maybe_add_email(enriched, raw_email, page_url)
                continue

            full_url = normalize_url(urljoin(page_url + "/", href))
            if not full_url:
                continue
            full_lower = full_url.lower()

            # App Store / Google Play live consumer app evidence
            if "apps.apple.com/" in full_lower:
                self._add_unique(enriched.launch_status_evidence, f"Live iOS App Store listing linked: {full_url}")
                self._add_unique(enriched.marketing_growth_signals, f"[Confirmed] iOS mobile app available ({full_url})")
            elif "play.google.com/store/apps" in full_lower:
                self._add_unique(enriched.launch_status_evidence, f"Live Google Play listing linked: {full_url}")
                self._add_unique(enriched.marketing_growth_signals, f"[Confirmed] Android mobile app available ({full_url})")

            # Creator / ambassador / affiliate program signals
            if any(k in full_lower or k in anchor_text.lower() for k in ("/creator", "/ambassador", "/affiliate", "become a creator", "creator program", "influencer")):
                self._add_unique(
                    enriched.marketing_growth_signals,
                    f"[Confirmed] Creator/affiliate/ambassador link present ({full_url})",
                )

            # Social links (activity strictly NOT verified just from a link!)
            self._maybe_add_social(enriched, full_url, page_url)

            # On careers pages, also inspect job links
            if page_type == "careers" and anchor_text and is_growth_hiring_role(anchor_text):
                self._add_unique(enriched.growth_hiring_signals, f"Careers link: {anchor_text} ({full_url})")
                self._add_unique(
                    enriched.marketing_growth_signals,
                    f"[Confirmed] Open growth/marketing role on careers page: {anchor_text} ({page_url})",
                )

    def _extract_visible_emails(self, text: str, enriched: EnrichedCompany, page_url: str) -> None:
        for email in EMAIL_EXTRACT_RE.findall(text[:25000]):
            self._maybe_add_email(enriched, email.lower(), page_url)

    def _maybe_add_email(self, enriched: EnrichedCompany, email: str, source_url: str) -> None:
        if not email or "@" not in email:
            return
        local, domain = email.rsplit("@", 1)
        if not local or not domain or ASSET_EXTENSION_RE.search(email):
            return
        if any(domain == d or domain.endswith("." + d) for d in IGNORED_EMAIL_DOMAINS):
            return
        if any(local.startswith(p) for p in IGNORED_EMAIL_PREFIXES):
            return
        if any(e.email.lower() == email for e in enriched.business_emails):
            return
        enriched.business_emails.append(
            ContactEmailRecord(
                email=email,
                source_url=source_url,
                email_verification_status="not_checked",
            )
        )

    def _maybe_add_social(self, enriched: EnrichedCompany, url: str, source_url: str) -> None:
        norm = normalize_url(url)
        if not norm:
            return
        host = extract_root_domain(norm)
        platform = SOCIAL_DOMAIN_MAP.get(host)
        if not platform:
            return
        # Skip share/intent links and individual personal LinkedIn profiles (captured on FounderRecord)
        lower = norm.lower()
        if any(skip in lower for skip in ("/share", "intent/tweet", "sharer.php", "/privacy", "/terms", "linkedin.com/in/")):
            return
        if any(s.url == norm for s in enriched.social_links):
            return
        enriched.social_links.append(
            SocialLinkRecord(
                platform=platform,
                url=norm,
                source_url=source_url,
                activity_verified=False,
            )
        )

    def _extract_team_members_from_dom(
        self,
        soup: BeautifulSoup,
        enriched: EnrichedCompany,
        page_url: str,
    ) -> None:
        """Conservatively extract publicly named Founders / CEOs / Growth / Marketing leads from cards."""
        title_pattern = re.compile(
            r"\b(?:co[\s-]?founder|founder|ceo|chief executive officer|cmo|chief marketing officer|(?:head|vp|vice president|director)\s+of\s+(?:growth|marketing|gtm|go[\s-]to[\s-]market|brand|social))\b",
            re.I,
        )
        for container in soup.find_all(["div", "li", "article", "section"]):
            text = re.sub(r"\s+", " ", container.get_text(" | ", strip=True))
            if not text or len(text) > 220 or not title_pattern.search(text):
                continue

            parts = [p.strip() for p in text.split("|") if p.strip()]
            name_candidate = ""
            title_candidate = ""
            for part in parts[:4]:
                if not title_candidate and title_pattern.search(part) and len(part) <= 80:
                    title_candidate = part
                elif not name_candidate and PERSON_NAME_RE.match(part):
                    name_candidate = part

            if name_candidate and title_candidate:
                profile = ""
                for a in container.find_all("a", href=True):
                    href = normalize_url(str(a.get("href") or ""))
                    if href and any(d in href.lower() for d in ("linkedin.com/in/", "x.com/", "twitter.com/")):
                        profile = href
                        break
                self._add_decision_maker(
                    enriched,
                    FounderRecord(
                        name=name_candidate,
                        title=title_candidate,
                        profile_url=profile,
                        source_url=page_url,
                    ),
                )

    def _extract_careers_growth_roles(
        self,
        soup: BeautifulSoup,
        enriched: EnrichedCompany,
        page_url: str,
    ) -> None:
        for el in soup.find_all(["h2", "h3", "h4", "li"]):
            txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
            if 5 <= len(txt) <= 100 and is_growth_hiring_role(txt):
                self._add_unique(enriched.growth_hiring_signals, f"Careers page role: {txt} ({page_url})")
                self._add_unique(
                    enriched.marketing_growth_signals,
                    f"[Confirmed] Open growth/marketing role listed on {page_url}: {txt}",
                )

    def _add_decision_maker(self, enriched: EnrichedCompany, record: FounderRecord) -> None:
        for existing in enriched.decision_makers:
            if existing.name.lower() == record.name.lower():
                if not existing.profile_url and record.profile_url:
                    existing.profile_url = record.profile_url
                if not existing.title and record.title:
                    existing.title = record.title
                return
        enriched.decision_makers.append(record)

    def _finalize_icp_and_gaps(
        self,
        enriched: EnrichedCompany,
        *,
        excluded_companies: list[str],
    ) -> None:
        """Sort decision-makers by ICP priority, compute ICP pre-check, and record explicit gaps."""
        enriched.decision_makers.sort(key=lambda d: (rank_decision_maker_title(d.title), d.name.lower()))

        digest_parts = [
            enriched.lead.company_name,
            enriched.product_description,
            enriched.lead.industry_hint,
            enriched.lead.funding_hint,
            " ".join(enriched.lead.investors_hint),
            enriched.lead.location_hint,
            " ".join(enriched.launch_status_evidence),
            " ".join(enriched.pricing_monetization_evidence),
            " ".join(enriched.marketing_growth_signals),
            " ".join(p.title + " " + p.meta_description + " " + " ".join(p.headings) + " " + p.text_excerpt[:1500] for p in enriched.pages_fetched),
        ]
        enriched.raw_text_digest = "\n".join(p for p in digest_parts if p)[:12000]

        has_live = any(
            kw in " ".join(enriched.launch_status_evidence + enriched.pricing_monetization_evidence).lower()
            for kw in ("live", "app store", "google play", "pricing", "shopify", "signup/purchase")
        )
        precheck = evaluate_icp_precheck(
            company_name=enriched.lead.company_name,
            domain=enriched.official_website or enriched.lead.website,
            industry_hint=" ".join(enriched.industry_signals),
            location_hint=enriched.lead.location_hint,
            combined_text=enriched.raw_text_digest,
            excluded_companies=excluded_companies,
            has_live_product_signals=has_live,
        )
        enriched.icp_tier = precheck.icp_tier
        enriched.icp_excluded = precheck.icp_excluded
        enriched.exclusion_reason = precheck.exclusion_reason
        enriched.us_based_status = precheck.us_based_status  # type: ignore[assignment]
        for accel in precheck.accelerators_detected:
            self._add_unique(enriched.funding_evidence, f"Accelerator affiliation detected: {accel}")

        # Explicit missing information tracking (never hide unknowns!)
        if not enriched.pricing_monetization_evidence:
            self._add_unique(enriched.missing_information, "No public pricing or monetization evidence found on inspected pages.")
        self._add_unique(
            enriched.missing_information,
            "Monthly revenue (MRR) not publicly verified against Katie's $20k-$30k/mo ICP threshold.",
        )
        if enriched.social_links:
            self._add_unique(
                enriched.missing_information,
                "Social media links were found, but active posting cadence and engagement were not verified.",
            )
        else:
            self._add_unique(enriched.missing_information, "No public social media profiles found on inspected pages.")
        if not enriched.decision_makers:
            self._add_unique(
                enriched.missing_information,
                "No identifiable Founder, CEO, CMO, Head of Marketing/GTM, or Head/VP of Growth found publicly.",
            )
        if not enriched.business_emails:
            self._add_unique(enriched.missing_information, "No publicly published business email found on inspected pages.")
        if enriched.us_based_status == "unknown":
            self._add_unique(enriched.missing_information, "US headquarters/location could not be confirmed from inspected public pages.")

    @staticmethod
    def _add_unique(target: list[str], value: str) -> None:
        if value and value not in target:
            target.append(value)
