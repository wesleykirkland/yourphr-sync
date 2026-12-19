"""Immunizations into Health Assistant's Vaccinations (not its bundle import).

Health Assistant v0.12.2 keeps vaccinations in their own table and page
(``/api/v1/vaccines/patient/{patient_id}``), linked to a vaccine catalog keyed by
CVX code; its FHIR bundle import does not take Immunization at all. Each FHIR
Immunization becomes one vaccination, matched to the catalog by CVX code.

Health Assistant de-duplicates ``external_id`` only for its own integrations, so
phr-sync does it: ``external_id`` is the resource's stable id, existing rows are
listed once per pass, and a row is written only when it is new or differs.
"""

from __future__ import annotations

from typing import Any

from phr_sync.transform import _concept_text, stable_id

CVX = "http://hl7.org/fhir/sid/cvx"
_STATUS = {"completed", "entered-in-error", "not-done"}
# The fields phr-sync owns on a vaccination; a difference in any is an update.
FIELDS = (
    "vaccine_catalog_id",
    "examination_id",
    "status",
    "vaccine_code",
    "administered_at",
    "dose_number",
    "lot_number",
    "manufacturer",
    "location",
    "note",
)


def _iso(value: str | None) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if len(value) == 4:
        value += "-01-01"
    if len(value) == 7:
        value += "-01"
    return value + "T00:00:00Z" if len(value) == 10 else value


def _display(ref: Any) -> str | None:
    if isinstance(ref, dict):
        text = ref.get("display")
        return text.strip() if isinstance(text, str) and text.strip() else None
    return None


def cvx_code(imm: dict[str, Any]) -> str | None:
    for coding in (imm.get("vaccineCode") or {}).get("coding") or []:
        if isinstance(coding, dict) and coding.get("system") == CVX and coding.get("code"):
            return str(coding["code"])
    return None


def _dose(imm: dict[str, Any]) -> str | None:
    for applied in imm.get("protocolApplied") or []:
        for key in ("doseNumberPositiveInt", "doseNumberString"):
            if applied.get(key) not in (None, ""):
                return str(applied[key])
    return None


def _note(imm: dict[str, Any]) -> str | None:
    lines = [n.get("text") for n in imm.get("note") or [] if isinstance(n, dict)]
    for label, key in (("Site", "site"), ("Route", "route")):
        text = _concept_text(imm.get(key))
        if text:
            lines.append(f"{label}: {text}")
    performers = [_display((p or {}).get("actor")) for p in imm.get("performer") or []]
    if any(performers):
        lines.append("Given by: " + ", ".join(p for p in performers if p))
    if imm.get("status") == "not-done":
        reason = _concept_text(imm.get("statusReason"))
        if reason:
            lines.append(f"Not given: {reason}")
    text = "\n".join(line for line in lines if line)
    return text or None


def missing_catalog_entries(
    resources: list[dict[str, Any]], catalog_by_cvx: dict[str, str]
) -> list[dict[str, Any]]:
    """VaccineCatalogCreate payloads for CVX codes the catalog lacks, one per code.

    Health Assistant seeds only a handful of vaccines; without an entry a
    vaccination shows by name but has no catalog link (schedule, details). The
    name is the coding's display, else the record's text, first seen wins.
    """
    out: dict[str, dict[str, Any]] = {}
    for r in resources:
        if r.get("resourceType") != "Immunization":
            continue
        code = cvx_code(r)
        if not code or code in catalog_by_cvx or code in out:
            continue
        concept = r.get("vaccineCode") or {}
        display = next(
            (
                c.get("display")
                for c in concept.get("coding") or []
                if c.get("system") == CVX and c.get("display")
            ),
            None,
        )
        name = (display or _concept_text(concept) or f"CVX {code}").strip()
        out[code] = {
            "name": name[:200],
            "coding_system": "cvx",
            "code": code,
            "description": f"Added by phr-sync for CVX {code} (as named in your records).",
        }
    return list(out.values())


def to_vaccinations(
    resources: list[dict[str, Any]],
    *,
    source_key: str,
    patient_id: str,
    catalog_by_cvx: dict[str, str],
) -> list[dict[str, Any]]:
    """PatientImmunizationCreate payloads for every Immunization in the export."""
    encounters = {
        r["id"]
        for r in resources
        if r.get("resourceType") == "Encounter" and isinstance(r.get("id"), str)
    }
    out = []
    for r in resources:
        if r.get("resourceType") != "Immunization" or not isinstance(r.get("id"), str):
            continue
        concept = r.get("vaccineCode") or {}
        code = cvx_code(r)
        catalog_id = catalog_by_cvx.get(code) if code else None
        enc_ref = (r.get("encounter") or {}).get("reference") or ""
        enc = enc_ref.split("/", 1)[1] if enc_ref.startswith("Encounter/") else None
        status = str(r.get("status") or "completed")
        out.append(
            {
                "patient_id": patient_id,
                "vaccine_catalog_id": catalog_id,
                "examination_id": (
                    stable_id(source_key, "Encounter", enc) if enc in encounters else None
                ),
                "status": status if status in _STATUS else "completed",
                "vaccine_code": {
                    "text": _concept_text(concept) or "Vaccine",
                    "coding": concept.get("coding") or None,
                    "catalog_id": catalog_id,
                },
                "administered_at": _iso(r.get("occurrenceDateTime") or r.get("recorded")),
                "dose_number": _dose(r),
                "lot_number": r.get("lotNumber") or None,
                "manufacturer": _display(r.get("manufacturer")),
                "location": _display(r.get("location")),
                "note": _note(r),
                "external_id": stable_id(source_key, "Immunization", r["id"]),
            }
        )
    return out


def _same_instant(a: Any, b: Any) -> bool:
    from datetime import datetime

    if a == b:
        return True
    try:
        return datetime.fromisoformat(str(a)) == datetime.fromisoformat(str(b))
    except ValueError:
        return False


def differs(want: dict[str, Any], have: dict[str, Any]) -> bool:
    """Whether a stored vaccination differs from what phr-sync would write."""
    for key in FIELDS:
        if key == "vaccine_catalog_id":
            continue  # set at create only (not in PatientImmunizationUpdate)
        w, h = want.get(key), have.get(key)
        if key == "administered_at":
            if not _same_instant(w, h):
                return True
        elif key == "vaccine_code":
            hv = h or {}
            if (w["text"], w.get("coding"), str(w.get("catalog_id") or "")) != (
                hv.get("text"),
                hv.get("coding"),
                str(hv.get("catalog_id") or ""),
            ):
                return True
        elif str(w or "") != str(h or ""):
            return True
    return False
