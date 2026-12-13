"""Opt-in delivery to a trusted CRM upsert endpoint."""
import asyncio
import os
from urllib.parse import urlsplit

import httpx

from src.ledger import digest
from src.models import LeadOutput, RunSummary
from src.utils import extract_root_domain


def configuration() -> tuple[str, str]:
    url = os.getenv("CRM_WEBHOOK_URL", "").strip()
    token = os.getenv("CRM_WEBHOOK_TOKEN", "").strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.fragment or not token:
        raise ValueError("CRM sync requires an HTTPS CRM_WEBHOOK_URL and CRM_WEBHOOK_TOKEN")
    return url, token


async def sync(leads: list[LeadOutput], summary: RunSummary, store, client: httpx.AsyncClient) -> None:
    url, token = configuration()
    for lead in leads:
        if not lead.qualified:
            continue
        domain = extract_root_domain(lead.website)
        if not domain:
            summary.crm_failed += 1
            continue
        payload = lead.model_dump(mode="json", exclude={"original_fields", "research_timestamp"})
        body = {"operation": "upsert", "external_id": domain, "lead": payload}
        receipt = "crm-" + digest([url, domain])
        previous = await store.get_value(receipt) or {}
        fingerprint = digest(body)
        if previous.get("fingerprint") == fingerprint:
            summary.crm_unchanged += 1
            continue
        event = digest([url, fingerprint, previous.get("event")])
        headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": event}
        for attempt in range(3):
            try:
                response = await client.post(url, json=body, headers=headers, follow_redirects=False)
                if response.is_success:
                    await store.set_value(receipt, {"fingerprint": fingerprint, "event": event})
                    summary.crm_synced += 1
                    break
                if response.status_code != 429 and response.status_code < 500:
                    summary.crm_failed += 1
                    break
            except httpx.TransportError:
                pass
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
        else:
            summary.crm_failed += 1
    if summary.crm_failed:
        summary.errors.append(f"{summary.crm_failed} CRM upserts failed. Retry this snapshot and offset.")
