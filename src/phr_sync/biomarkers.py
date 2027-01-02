"""The vital-sign biomarkers Health Assistant needs, created when its catalog lacks them.

Health Assistant ships no blood pressure or heart rate biomarker. Its import creates one
from a record's own label, which goes wrong for these: a blood pressure panel becomes
"Blood pressure", with nothing for the systolic and diastolic values in its components,
and a heart rate takes whatever the first provider calls it ("Peripheral Pulse Rate"). Its
dashboard looks for "Systolic blood pressure" and "Heart rate", and shows "--".

Its import matches by LOINC code before label, so a biomarker that exists under the code is
used whatever its name; one is created only when nothing has the code.
"""

from __future__ import annotations

from typing import Any

from phr_sync.transform import loinc_codes

# LOINC code -> the name Health Assistant's own dashboard and integrations use.
VITALS = {
    "8480-6": "Systolic blood pressure",
    "8462-4": "Diastolic blood pressure",
    "8867-4": "Heart rate",
}


def vitals_in(entries: list[dict[str, Any]]) -> set[str]:
    """The VITALS codes the entries' Observations carry, themselves or in a component."""
    found: set[str] = set()
    for entry in entries:
        res = entry["resource"]
        if res.get("resourceType") != "Observation":
            continue
        found.update(loinc_codes(res.get("code")))
        components = [c for c in res.get("component") or [] if isinstance(c, dict)]
        found.update(code for c in components for code in loinc_codes(c.get("code")))
    return found & VITALS.keys()


def missing(codes: set[str], catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """BiomarkerCreate payloads for the ``codes`` no biomarker in ``catalog`` has."""
    have = {b.get("code") for b in catalog}
    return [
        {"name": name, "coding_system": "loinc", "code": code}
        for code, name in VITALS.items()
        if code in codes and code not in have
    ]
