"""One-time move of Fasten OnPrem's records into YourPHR.

Each Fasten source becomes one YourPHR manual source (an uploaded FHIR bundle),
and from there phr-sync carries it to Health Assistant like any other source.
Run it once: YourPHR treats every upload as new data, so a second run adds a
second copy of each source.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass

from phr_sync.clients import Fasten, YourPHR
from phr_sync.transform import collection_bundle

log = logging.getLogger("phr_sync")


@dataclass(frozen=True)
class FastenConfig:
    fasten_url: str
    fasten_username: str
    fasten_password: str
    fasten_token: str
    fasten_verify_tls: bool
    yourphr_url: str
    yourphr_username: str
    yourphr_password: str

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> FastenConfig:
        e = os.environ if env is None else env
        return cls(
            fasten_url=e.get("FASTEN_URL", "").strip(),
            fasten_username=e.get("FASTEN_USERNAME", ""),
            fasten_password=e.get("FASTEN_PASSWORD", ""),
            fasten_token=e.get("FASTEN_TOKEN", ""),
            fasten_verify_tls=e.get("FASTEN_VERIFY_TLS", "true").lower()
            not in ("0", "false", "no"),
            yourphr_url=e.get("YOURPHR_URL", "").strip(),
            yourphr_username=e.get("PHR_SYNC_YOURPHR_USERNAME", ""),
            yourphr_password=e.get("PHR_SYNC_YOURPHR_PASSWORD", ""),
        )

    def problems(self) -> list[str]:
        out = []
        for name, value in (
            ("FASTEN_URL", self.fasten_url),
            ("YOURPHR_URL", self.yourphr_url),
        ):
            if not value:
                out.append(f"{name} is not set")
        if not self.fasten_token and not (self.fasten_username and self.fasten_password):
            out.append("set FASTEN_TOKEN, or FASTEN_USERNAME and FASTEN_PASSWORD")
        if not (self.yourphr_username and self.yourphr_password):
            out.append("set PHR_SYNC_YOURPHR_USERNAME and PHR_SYNC_YOURPHR_PASSWORD")
        return out


def upload_name(source: dict) -> str:
    """fasten-<display>-<short id>.json: readable on YourPHR's Sources page, and unique."""
    display = str(source.get("display") or source.get("platform_type") or "source")
    slug = re.sub(r"[^a-z0-9]+", "-", display.lower()).strip("-")[:60] or "source"
    return f"fasten-{slug}-{str(source['id'])[:8]}.json"


def run(cfg: FastenConfig, *, dry_run: bool, fasten: Fasten, yourphr: YourPHR) -> int:
    """Returns the number of sources moved (or that would be, with dry_run)."""
    if cfg.fasten_token:
        fasten.use_token(cfg.fasten_token)
    else:
        fasten.sign_in(cfg.fasten_username, cfg.fasten_password)
    if not dry_run:
        yourphr.sign_in(cfg.yourphr_username, cfg.yourphr_password)
    moved = 0
    for source in fasten.sources():
        resources = fasten.resources(str(source["id"]))
        name = upload_name(source)
        if not resources:
            log.info("%s: no resources, skipped", name)
            continue
        if dry_run:
            log.info("%s: would upload %d resources", name, len(resources))
        else:
            yourphr.upload(name, collection_bundle(resources))
            log.info(
                "%s: uploaded %d resources; YourPHR imports it in the background",
                name,
                len(resources),
            )
        moved += 1
    return moved
