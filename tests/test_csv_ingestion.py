"""Unit tests for CSV ingestion, flexible column mapping, YC scraper parsing, and deduplication."""

from __future__ import annotations

from src.csv_ingestion import deduplicate_leads, parse_companies_csv, parse_jobs_csv
from src.upstream_scrapers import (
    attach_growth_jobs_to_leads,
    parse_crunchbase_memo23_item,
    parse_crunchbase_omkar_item,
    parse_product_hunt_item,
    parse_yc_company_item,
    parse_yc_job_item,
)


def test_flexible_column_mapping_and_apify_flattened_founders() -> None:
    csv_text = "\ufeffOrg Name,Homepage,YC Batch,One Liner,founders/0/name,founders/0/title,founders/0/linkedinUrl,Work Email,Custom CRM Tag\n"
    csv_text += "HabitSpark,habitspark.app?utm_source=yc,W25,Daily AI habit coach for iOS,Elena Cruz,Co-Founder & CEO,https://linkedin.com/in/elenacruz,elena@habitspark.app,tier1\n"
    csv_text += "NoSite Co,,S24,Consumer study app,,,,,manual\n"
    csv_text += ",,,Empty row should skip,,,,,\n"

    warnings: list[str] = []
    leads = parse_companies_csv(csv_text, warnings=warnings)

    assert len(leads) == 2
    assert any("Skipped 1 CSV row" in w for w in warnings)

    first = leads[0]
    assert first.company_name == "HabitSpark"
    assert first.website == "https://habitspark.app"
    assert first.normalized_domain == "habitspark.app"
    assert first.yc_batch == "W25"
    assert len(first.known_founders) == 1
    assert first.known_founders[0].name == "Elena Cruz"
    assert first.known_founders[0].profile_url == "https://linkedin.com/in/elenacruz"
    assert len(first.known_emails) == 1
    assert first.known_emails[0].email == "elena@habitspark.app"
    assert first.known_emails[0].email_verification_status == "not_checked"
    assert first.original_fields["Custom CRM Tag"] == "tier1"

    # Company missing website is retained cleanly
    second = leads[1]
    assert second.company_name == "NoSite Co"
    assert second.website == ""


def test_deduplication_merges_yc_and_csv_sources() -> None:
    yc_item = {
        "name": "GlowSip",
        "slug": "glowsip",
        "url": "https://www.ycombinator.com/companies/glowsip",
        "website": "https://www.glowsip.com/",
        "oneLiner": "Functional hydration packets for Gen Z",
        "batch": "S24",
        "industry": "Consumer",
        "location": "Los Angeles, CA",
        "founders": [
            {
                "name": "Jordan Park",
                "title": "Co-Founder & CEO",
                "linkedinUrl": "https://linkedin.com/in/jordanpark",
            }
        ],
    }
    yc_lead = parse_yc_company_item(yc_item)
    assert yc_lead is not None

    csv_text = "Company,Domain,Email,Owner Note\nGlowSip Inc.,glowsip.com,hello@glowsip.com,Saw on TikTok\n"
    csv_leads = parse_companies_csv(csv_text)

    merged = deduplicate_leads([yc_lead, *csv_leads])
    assert len(merged) == 1
    lead = merged[0]
    assert lead.source == "merged"
    assert lead.yc_batch == "S24"
    assert len(lead.known_founders) == 1
    assert lead.known_founders[0].name == "Jordan Park"
    assert len(lead.known_emails) == 1
    assert lead.known_emails[0].email == "hello@glowsip.com"
    assert lead.original_fields["Owner Note"] == "Saw on TikTok"


def test_yc_jobs_parsing_and_growth_hiring_attachment() -> None:
    company = parse_yc_company_item(
        {
            "name": "FocusPal",
            "slug": "focuspal",
            "website": "https://focuspal.io",
            "batch": "W25",
            "industry": "Consumer",
            "location": "New York, NY",
        }
    )
    assert company is not None

    growth_job_item = {
        "title": "Head of Growth & Creator Partnerships",
        "roleCategory": "Marketing",
        "companyName": "FocusPal",
        "companySlug": "focuspal",
        "location": "New York, NY",
        "salaryRange": "$160k - $200k",
        "jobUrl": "https://www.workatastartup.com/jobs/12345",
        "ycBatch": "W25",
        "website": "https://focuspal.io",
    }
    eng_job_item = {
        "title": "Backend Rust Engineer",
        "roleCategory": "Engineering",
        "companyName": "FocusPal",
        "companySlug": "focuspal",
        "jobUrl": "https://www.workatastartup.com/jobs/12346",
    }

    sig1, _lead1 = parse_yc_job_item(growth_job_item)
    sig2, _lead2 = parse_yc_job_item(eng_job_item)
    assert sig1 is not None and sig1.is_growth_role is True
    assert sig2 is not None and sig2.is_growth_role is False

    matched = attach_growth_jobs_to_leads([company], [sig1, sig2])
    assert matched == 1
    assert len(company.open_growth_jobs) == 1
    assert company.open_growth_jobs[0].title == "Head of Growth & Creator Partnerships"


def test_parse_jobs_csv() -> None:
    jobs_csv = (
        "companyName,companySlug,title,roleCategory,location,salaryRange,jobUrl,ycBatch,website\n"
        "GlowSip,glowsip,Social Media & UGC Lead,Marketing,Los Angeles CA,$110k,https://workatastartup.com/jobs/55,S24,https://glowsip.com\n"
        "GlowSip,glowsip,DevOps Engineer,Engineering,Remote,$180k,https://workatastartup.com/jobs/56,S24,https://glowsip.com\n"
    )
    jobs, job_leads = parse_jobs_csv(jobs_csv)
    assert len(jobs) == 1
    assert jobs[0].title == "Social Media & UGC Lead"
    assert len(job_leads) == 1
    assert job_leads[0].company_name == "GlowSip"


def test_crunchbase_memo23_and_omkar_parsers_and_cross_source_merge() -> None:
    memo23_item = {
        "name": "PulseAI Wellness",
        "permalink": "pulseai-wellness",
        "website": "https://pulseai.mock.test",
        "shortDescription": "AI daily recovery coach app for runners",
        "categories": ["Wellness", "Mobile Apps", "Artificial Intelligence"],
        "headquarters": "San Francisco, California, United States",
        "numEmployeesEnum": "c_00011_00050",
        "totalFunding": 3500000,
        "lastFundingType": "Seed",
        "lastFundingAt": "2026-08-15",
        "investors": ["Y Combinator", "a16z Speedrun"],
        "founders": [{"name": "Maya Lin", "title": "Co-Founder & CEO", "linkedinUrl": "https://linkedin.com/in/mayalin"}],
        "leadership": [
            {"name": "Chloe Park", "title": "Head of Growth", "linkedinUrl": "https://linkedin.com/in/chloepark"},
            {"name": "Sam Engineer", "title": "Senior Backend Engineer"},
        ],
        "techStack": ["Shopify", "TikTok Pixel", "RevenueCat"],
        "socials": {"tiktok": "https://tiktok.com/@pulseai", "instagram": "https://instagram.com/pulseai"},
    }
    omkar_item = {
        "id": "sunbeam-matcha",
        "name": "Sunbeam Matcha",
        "crunchbase_url": "https://www.crunchbase.com/organization/sunbeam-matcha",
        "website": "https://sunbeammatcha.test",
        "description": "Direct-to-consumer ceremonial matcha and sparkling wellness drinks.",
        "industries": ["Food and Beverage", "E-Commerce", "DTC"],
        "headquarters": "Los Angeles, CA, United States",
        "headcount": "11-50",
        "funding_stage": "Seed",
        "last_round_type": "Seed",
        "email": "growth@sunbeammatcha.test",
        "socials": {"instagram": "https://instagram.com/sunbeammatcha"},
    }
    yc_item = {
        "name": "PulseAI Wellness",
        "slug": "pulseai-wellness",
        "url": "https://www.ycombinator.com/companies/pulseai-wellness",
        "website": "https://pulseai.mock.test",
        "batch": "W25",
        "industry": "Consumer",
        "location": "San Francisco, CA",
    }

    cb_memo = parse_crunchbase_memo23_item(memo23_item)
    cb_omkar = parse_crunchbase_omkar_item(omkar_item)
    yc_lead = parse_yc_company_item(yc_item)
    assert cb_memo is not None and cb_omkar is not None and yc_lead is not None

    assert cb_memo.crunchbase_profile_url == "https://www.crunchbase.com/organization/pulseai-wellness"
    assert cb_memo.team_size_hint == "11-50"
    assert "$3.5M" in cb_memo.funding_hint
    assert "a16z Speedrun" in cb_memo.investors_hint
    # Leadership filtered to Katie's ICP decision-makers (Backend Engineer excluded!)
    dm_names = [d.name for d in cb_memo.known_founders]
    assert "Maya Lin" in dm_names
    assert "Chloe Park" in dm_names
    assert "Sam Engineer" not in dm_names
    assert all(s.activity_verified is False for s in cb_memo.known_socials)

    assert cb_omkar.crunchbase_profile_url == "https://www.crunchbase.com/organization/sunbeam-matcha"
    assert cb_omkar.known_emails[0].email == "growth@sunbeammatcha.test"
    assert cb_omkar.known_emails[0].email_verification_status == "not_checked"

    # Merge YC + memo23 Crunchbase + omkar-cloud Crunchbase -> 2 unique companies!
    deduped = deduplicate_leads([yc_lead, cb_memo, cb_omkar])
    assert len(deduped) == 2
    pulse = deduped[0]
    assert pulse.source == "merged"
    assert pulse.yc_batch == "W25"
    assert pulse.crunchbase_profile_url == "https://www.crunchbase.com/organization/pulseai-wellness"
    assert "Y Combinator W25" in pulse.funding_hint and "$3.5M" in pulse.funding_hint
    assert "TikTok Pixel" in pulse.tech_stack_hints


def test_product_hunt_parser_skips_promoted_and_captures_dated_launch() -> None:
    promoted = {"name": "AdProduct", "website": "https://ad.test", "isPromoted": True}
    assert parse_product_hunt_item(promoted) is None

    launch_item = {
        "recordType": "launch",
        "name": "HabitBeam",
        "tagline": "AI daily habit streak tracker for iOS",
        "productHuntUrl": "https://www.producthunt.com/posts/habitbeam",
        "website": "https://habitbeam.app",
        "launchDate": "2026-12-01",
        "upvoteCount": 642,
        "dailyRank": 2,
        "categories": ["Productivity", "Health & Fitness"],
        "topics": ["Artificial Intelligence", "iOS"],
        "pricingType": "Freemium",
        "isFeatured": True,
        "isPromoted": False,
        "team": [
            {
                "name": "Ava Chen",
                "title": "Co-Founder & CEO",
                "twitterUrl": "https://x.com/avachen",
                "email": "ava@habitbeam.app",
            }
        ],
    }

    lead = parse_product_hunt_item(launch_item)
    assert lead is not None
    assert lead.source == "product_hunt"
    assert lead.product_hunt_url == "https://www.producthunt.com/posts/habitbeam"
    assert lead.product_hunt_launch_date == "2026-12-01"
    assert lead.product_hunt_upvotes == 642
    assert lead.product_hunt_rank == "#2 Daily"
    assert lead.pricing_type_hint == "Freemium"
    assert lead.known_founders[0].name == "Ava Chen"
    assert lead.known_emails[0].email == "ava@habitbeam.app"
    assert lead.known_emails[0].email_verification_status == "not_checked"


