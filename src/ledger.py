"""Cross-run discovery snapshots and research records in a named Apify store."""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any
from uuid import uuid4

from src.models import ActorInput, CompanyLead, LeadOutput
from src.utils import extract_root_domain


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def company_id(lead: CompanyLead) -> str:
    domain = lead.normalized_domain or extract_root_domain(lead.website)
    if domain:
        return digest(["domain", domain])
    if lead.yc_slug:
        return digest(["yc", lead.yc_slug.lower()])
    return digest(["unresolved", lead.model_dump(mode="json")])


class Ledger:
    def __init__(self, store: Any, settings: ActorInput):
        self.store = store
        self.settings = settings
        self.hits = 0
        self.policy = digest([
            "qualification-v2", settings.min_qualification_score, settings.ai_provider, settings.gemini_model,
            settings.max_pages_per_company, settings.excluded_companies,
            settings.industry_preferences, settings.disable_ai,
            settings.require_revenue_quote, settings.require_business_email,
        ])

    async def freeze(self, leads: list[CompanyLead], raw_count: int) -> str:
        """Publish the manifest last so interrupted writes cannot be resumed."""
        key = uuid4().hex
        for start in range(0, len(leads), 50):
            await self.store.set_value(f"batch-{key}-{start}", [
                row.model_dump(mode="json") for row in leads[start:start + 50]
            ])
        await self.store.set_value(f"batch-{key}", {"count": len(leads), "raw": raw_count})
        return key

    async def read_batch(self, key: str) -> tuple[list[CompanyLead], int, int]:
        manifest = await self.store.get_value(f"batch-{key}")
        if not manifest:
            raise ValueError("Unknown discovery snapshot in this lead store")
        count = manifest["count"]
        start = self.settings.company_offset
        stop = min(count, start + self.settings.max_companies)
        rows = []
        for base in range(start - start % 50, stop, 50):
            chunk = await self.store.get_value(f"batch-{key}-{base}")
            if not chunk or len(chunk) != min(50, count - base):
                raise RuntimeError("Incomplete discovery snapshot")
            rows.extend(CompanyLead.model_validate(item) for item in chunk[max(0, start-base):stop-base])
        return rows, count, manifest["raw"]

    async def lookup(self, lead: CompanyLead) -> LeadOutput | None:
        if not self.settings.research_ttl_hours:
            return None
        record = await self.store.get_value("lead-" + company_id(lead))
        if not record or record["policy"] != self.policy or record["input"] != lead.model_dump(mode="json"):
            return None
        if time.time() - record["saved"] >= self.settings.research_ttl_hours * 3600:
            return None
        result = LeadOutput.model_validate(record["result"])
        if result.enrichment_status != "complete" or result.ai_evaluation_mode not in {"gemini", "antigravity", "disabled"}:
            return None
        self.hits += 1
        return result

    async def save(self, lead: CompanyLead, result: LeadOutput) -> None:
        await self.store.set_value("lead-" + company_id(lead), {
            "input": lead.model_dump(mode="json"), "result": result.model_dump(mode="json"),
            "policy": self.policy, "saved": time.time(),
        })
