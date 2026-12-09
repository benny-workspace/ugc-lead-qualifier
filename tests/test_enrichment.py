"""Unit tests for polite website enrichment, contact rules, robots/anti-bot respect, and ICP exclusions."""

from __future__ import annotations

import asyncio
import httpx

from src.enrichment import WebsiteEnricher
from src.models import CompanyLead


def _make_mock_client(routes: dict[str, tuple[int, str, dict[str, str]]]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url).rstrip("/")
        if url_str in routes:
            code, body, headers = routes[url_str]
            return httpx.Response(code, text=body, headers=headers)
        return httpx.Response(404, text="Not Found", headers={"content-type": "text/html"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_website_enrichment_prioritizes_pages_and_extracts_verified_facts() -> None:
    routes = {
        "https://glowapp.test/robots.txt": (200, "User-agent: *\nAllow: /\n", {"content-type": "text/plain"}),
        "https://glowapp.test": (
            200,
            """
            <html>
              <head>
                <title>GlowApp — AI Skincare Coach</title>
                <meta name="description" content="Consumer mobile app built for daily skincare routines." />
                <script src="https://connect.facebook.net/en_US/fbevents.js"></script>
                <script src="https://analytics.tiktok.com/i18n/pixel/events.js"></script>
              </head>
              <body>
                <h1>Your Daily AI Skincare Coach</h1>
                <p>Built for skincare lovers in San Francisco, CA. Backed by Y Combinator.</p>
                <a href="https://apps.apple.com/us/app/glowapp/id12345">Download on the App Store</a>
                <a href="/pricing">Pricing</a>
                <a href="/about">About & Team</a>
                <a href="/careers">Careers</a>
                <a href="https://tiktok.com/@glowapp">TikTok</a>
                <a href="https://instagram.com/glowapp">Instagram</a>
                <a href="mailto:growth@glowapp.test">Contact Growth</a>
                <p>Ignore junk noreply@glowapp.test and asset@example.com</p>
              </body>
            </html>
            """,
            {"content-type": "text/html"},
        ),
        "https://glowapp.test/pricing": (
            200,
            """
            <html>
              <head><title>Pricing | GlowApp</title></head>
              <body>
                <h1>Simple Plans</h1>
                <p>Pro membership $9.99/month. Start free trial today.</p>
              </body>
            </html>
            """,
            {"content-type": "text/html"},
        ),
        "https://glowapp.test/about": (
            200,
            """
            <html>
              <head><title>About GlowApp</title></head>
              <body>
                <h1>Our Team</h1>
                <div class="card">
                  <span>Hannah Patel</span>
                  <span>Co-Founder & CEO</span>
                  <a href="https://linkedin.com/in/hannahpatel">LinkedIn</a>
                </div>
              </body>
            </html>
            """,
            {"content-type": "text/html"},
        ),
    }

    async def _run() -> None:
        lead = CompanyLead(company_name="GlowApp", website="https://glowapp.test", normalized_domain="glowapp.test")
        async with _make_mock_client(routes) as client:
            async with WebsiteEnricher(max_pages_per_company=3, per_domain_delay_secs=0, http_client=client) as enricher:
                enriched = await enricher.enrich_company(lead)

        assert enriched.enrichment_status == "complete"
        assert len(enriched.pages_fetched) == 3  # homepage + pricing + about (capped at 3)
        assert enriched.us_based_status == "confirmed_us"
        assert enriched.icp_excluded is False
        assert enriched.icp_tier == "Primary (Consumer Tech / Accelerator)"

        # Social links present, activity strictly NOT verified
        assert len(enriched.social_links) == 2
        assert all(s.activity_verified is False for s in enriched.social_links)
        assert any("not verified" in m.lower() for m in enriched.missing_information)

        # Published email extracted cleanly, junk filtered, status strictly not_checked
        emails = [e.email for e in enriched.business_emails]
        assert emails == ["growth@glowapp.test"]
        assert enriched.business_emails[0].email_verification_status == "not_checked"
        assert enriched.business_emails[0].source_url == "https://glowapp.test"

        # Decision maker extracted cleanly with public LinkedIn
        assert len(enriched.decision_makers) == 1
        assert enriched.decision_makers[0].name == "Hannah Patel"
        assert "CEO" in enriched.decision_makers[0].title
        assert enriched.decision_makers[0].profile_url == "https://linkedin.com/in/hannahpatel"

        # Pixels & App Store detected
        joined_signals = " ".join(enriched.marketing_growth_signals)
        assert "Meta Pixel" in joined_signals
        assert "TikTok Pixel" in joined_signals
        assert "iOS mobile app" in joined_signals

    asyncio.run(_run())


def test_antibot_cloudflare_is_respected_not_bypassed() -> None:
    routes = {
        "https://guarded.test/robots.txt": (404, "", {"content-type": "text/plain"}),
        "https://guarded.test": (
            403,
            "<html><title>Just a moment...</title><body>Verify you are human cf-turnstile</body></html>",
            {"content-type": "text/html", "server": "cloudflare", "cf-mitigated": "challenge"},
        ),
    }

    async def _run() -> None:
        lead = CompanyLead(company_name="GuardedCo", website="https://guarded.test", normalized_domain="guarded.test")
        async with _make_mock_client(routes) as client:
            async with WebsiteEnricher(max_pages_per_company=3, per_domain_delay_secs=0, http_client=client) as enricher:
                enriched = await enricher.enrich_company(lead)

        assert enriched.access_restricted is True
        assert enriched.enrichment_status == "incomplete"
        assert len(enriched.pages_fetched) == 0
        assert any("restricted" in m.lower() for m in enriched.missing_information)

    asyncio.run(_run())


def test_robots_txt_disallow_is_respected() -> None:
    routes = {
        "https://private.test/robots.txt": (200, "User-agent: *\nDisallow: /\n", {"content-type": "text/plain"}),
        "https://private.test": (200, "<html><body>Should never be scraped</body></html>", {"content-type": "text/html"}),
    }

    async def _run() -> None:
        lead = CompanyLead(company_name="PrivateCo", website="https://private.test", normalized_domain="private.test")
        async with _make_mock_client(routes) as client:
            async with WebsiteEnricher(max_pages_per_company=2, per_domain_delay_secs=0, http_client=client) as enricher:
                enriched = await enricher.enrich_company(lead)

        assert enriched.access_restricted is True
        assert len(enriched.pages_fetched) == 0
        assert any("robots.txt" in n.lower() for n in enriched.access_restriction_notes)

    asyncio.run(_run())


def test_icp_exclusions_past_client_and_competitor() -> None:
    routes = {
        "https://ugcstudio.test/robots.txt": (404, "", {"content-type": "text/plain"}),
        "https://ugcstudio.test": (
            200,
            "<html><body><h1>Top UGC Agency for Brands</h1><p>Done-for-you UGC creator marketplace.</p></body></html>",
            {"content-type": "text/html"},
        ),
        "https://b2bmonitor.test/robots.txt": (404, "", {"content-type": "text/plain"}),
        "https://b2bmonitor.test": (
            200,
            """
            <html><body>
              <h1>Enterprise Cloud Observability & Log Management</h1>
              <p>APM and infrastructure monitoring for DevOps teams.</p>
              <a href="https://apps.apple.com/app/b2bmonitor/id999">On-call iOS App</a>
            </body></html>
            """,
            {"content-type": "text/html"},
        ),
    }

    async def _run() -> None:
        comp_lead = CompanyLead(company_name="ViralStudio", website="https://ugcstudio.test", normalized_domain="ugcstudio.test")
        past_lead = CompanyLead(company_name="OldClient Brand", website="", normalized_domain="")
        b2b_lead = CompanyLead(
            company_name="B2BMonitor",
            website="https://b2bmonitor.test",
            normalized_domain="b2bmonitor.test",
            industry_hint="B2B Enterprise / Cloud Observability",
        )
        async with _make_mock_client(routes) as client:
            async with WebsiteEnricher(max_pages_per_company=1, per_domain_delay_secs=0, http_client=client) as enricher:
                e_comp = await enricher.enrich_company(comp_lead)
                e_past = await enricher.enrich_company(past_lead, excluded_companies=["OldClient Brand"])
                e_b2b = await enricher.enrich_company(b2b_lead)

        assert e_comp.icp_excluded is True
        assert "competitor" in e_comp.exclusion_reason.lower()
        assert e_past.icp_excluded is True
        assert "past clients" in e_past.exclusion_reason.lower()
        assert e_b2b.icp_excluded is True
        assert "pure b2b enterprise" in e_b2b.exclusion_reason.lower()

    asyncio.run(_run())
