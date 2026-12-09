"""Unit tests for CSV ingestion, flexible column mapping, YC scraper parsing, and deduplication."""

from __future__ import annotations

from src.csv_ingestion import deduplicate_leads, parse_companies_csv, parse_jobs_csv
from src.upstream_scrapers import (
    attach_growth_jobs_to_leads,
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
