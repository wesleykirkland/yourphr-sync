"""Provider documents (PDFs, images, DICOM) -> Health Assistant documents.

Since YourPHR v3.28 (yourphr#776) a sync follows every DocumentReference /
DiagnosticReport attachment that has a URL and no inline data to the provider's
``Binary`` and keeps it, under the id the URL names, in the same source. The
source export therefore carries the bytes; before that they were "attachments
only at the provider". v3.29 (yourphr#737) keeps PDF, DICOM and image uploads
the same way (a Binary plus a DocumentReference, in an "Uploaded documents"
source).

Two things follow:

- :func:`inline_binaries` copies each Binary's bytes into the attachment that
  points at it, so the existing note handling (``extras.note_text``) reads HTML
  and plain-text notes that used to be URL-only, and so a changed document
  changes its DocumentReference's digest.
- :func:`to_documents` lists the file attachments Health Assistant keeps as
  documents (``POST /api/v1/documents``), each with a stable id carried in its
  filename: that endpoint has no idempotency key for a user upload, so the sync
  lists Health Assistant's documents and uploads only ids it does not find.
"""

from __future__ import annotations

import base64
import copy
import re
from dataclasses import dataclass
from typing import Any

from phr_sync.transform import _concept_text, stable_id

# Content types Health Assistant's upload allowlist takes (document_service
# ALLOWED_UPLOAD_EXTENSIONS), by the extension it checks. Text, HTML and XML are
# not here: they are notes (extras.note_text), and HTML/XML uploads are refused.
EXTENSIONS = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/webp": ".webp",
    "image/tiff": ".tiff",
    "application/dicom": ".dcm",
}

# Where each type keeps its attachments.
_ATTACHMENTS = {
    "DocumentReference": lambda r: [(c or {}).get("attachment") for c in r.get("content") or []],
    "DiagnosticReport": lambda r: list(r.get("presentedForm") or []),
}

_BINARY_REF = re.compile(r"(?:^|/)Binary/(?P<id>[A-Za-z0-9\-.]{1,64})(?:/_history/[^/]+)?$")
# The stable id in a filename this sync wrote: "... [phr-<uuid>].pdf".
TAG = re.compile(r"\[phr-(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\]")
_UNSAFE = re.compile(r"[^A-Za-z0-9 ._,()&+-]+")


def content_type(value: Any) -> str:
    return str(value or "").split(";")[0].strip().lower()


def binary_id(url: Any) -> str | None:
    match = _BINARY_REF.search(url) if isinstance(url, str) else None
    return match.group("id") if match else None


def _fill_from_binary(att: Any, binaries: dict[str, dict[str, Any]]) -> bool:
    """Copy the bytes of the Binary an attachment's URL names into it; whether it did."""
    if not isinstance(att, dict) or att.get("data"):
        return False
    binary = binaries.get(binary_id(att.get("url")) or "")
    if not binary or not isinstance(binary.get("data"), str):
        return False
    att["data"] = binary["data"]
    if not att.get("contentType") and binary.get("contentType"):
        att["contentType"] = binary["contentType"]
    return True


def _inlined(r: dict[str, Any], pick: Any, binaries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """``r``, or a copy of it with its attachments' Binary bytes filled in."""
    r2 = copy.deepcopy({k: v for k, v in r.items() if k in ("content", "presentedForm")})
    # sum, not any(): every attachment is filled, with no short cut after the first.
    filled = sum(_fill_from_binary(att, binaries) for att in pick(r2))
    return {**r, **r2} if filled else r


def inline_binaries(resources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The export without its Binary resources, their bytes inlined where used.

    A DocumentReference or DiagnosticReport whose attachment URL names a Binary
    in the export gets a copy with that attachment's ``data`` (and a missing
    ``contentType``) filled in. The export itself is not changed, and the bytes
    are shared, not copied. A Binary nothing points at is dropped with the rest:
    Health Assistant has no use for bytes without a record.
    """
    binaries = {
        r["id"]: r
        for r in resources
        if r.get("resourceType") == "Binary" and isinstance(r.get("id"), str)
    }
    if not binaries:
        return resources
    out = []
    for r in resources:
        rtype = r.get("resourceType")
        if rtype == "Binary":
            continue
        pick = _ATTACHMENTS.get(rtype)
        out.append(r if pick is None else _inlined(r, pick, binaries))
    return out


def unreachable(resources: list[dict[str, Any]]) -> int:
    """Attachments that still have a URL and no bytes (after inline_binaries)."""
    n = 0
    for r in resources:
        pick = _ATTACHMENTS.get(r.get("resourceType"))
        if pick is None:
            continue
        for att in pick(r):
            if isinstance(att, dict) and att.get("url") and not att.get("data"):
                n += 1
    return n


@dataclass(frozen=True)
class Document:
    key: str  # the stable id, carried in the filename
    filename: str
    content_type: str
    data: str  # base64, decoded only when uploaded
    examination_id: str | None


def _encounter(r: dict[str, Any]) -> str | None:
    refs = [r.get("encounter"), *((r.get("context") or {}).get("encounter") or [])]
    for ref in refs:
        value = (ref or {}).get("reference") if isinstance(ref, dict) else None
        if isinstance(value, str) and value.startswith("Encounter/"):
            return value.split("/", 1)[1].split("/")[0]
    return None


def _label(r: dict[str, Any], att: dict[str, Any]) -> str:
    when = str(r.get("date") or r.get("effectiveDateTime") or r.get("issued") or "")[:10]
    title = att.get("title") if isinstance(att.get("title"), str) else None
    what = title or _concept_text(r.get("type")) or _concept_text(r.get("code"))
    what = what or ("Report" if r.get("resourceType") == "DiagnosticReport" else "Document")
    label = " ".join(p for p in (when, _UNSAFE.sub(" ", what).strip()) if p)
    return re.sub(r"\s+", " ", label)[:100].strip() or "Document"


def _document(
    r: dict[str, Any], i: int, att: Any, *, source_key: str, encounters: set[str]
) -> Document | None:
    """The document for attachment ``i`` of ``r``, or None for one not kept."""
    if not isinstance(att, dict) or not isinstance(att.get("data"), str):
        return None
    ctype = content_type(att.get("contentType"))
    ext = EXTENSIONS.get(ctype)
    if ext is None:
        return None
    bid = binary_id(att.get("url"))
    key = (
        stable_id(source_key, "Binary", bid)
        if bid
        else stable_id(source_key, r["resourceType"], f"{r['id']}#attachment{i}")
    )
    enc = _encounter(r)
    return Document(
        key=key,
        filename=f"{_label(r, att)} [phr-{key}]{ext}",
        content_type="image/jpeg" if ctype == "image/jpg" else ctype,
        data=att["data"],
        examination_id=stable_id(source_key, "Encounter", enc) if enc in encounters else None,
    )


def to_documents(resources: list[dict[str, Any]], *, source_key: str) -> list[Document]:
    """The file attachments to keep in Health Assistant, one per distinct file.

    A file named by a Binary id is keyed on that id, so a report and the note
    pointing at the same Binary give one document; an attachment that was inline
    from the start is keyed on its resource and position.
    """
    encounters = {
        r["id"]
        for r in resources
        if r.get("resourceType") == "Encounter" and isinstance(r.get("id"), str)
    }
    seen: set[str] = set()
    out = []
    for r in resources:
        pick = _ATTACHMENTS.get(r.get("resourceType"))
        if pick is None or not isinstance(r.get("id"), str):
            continue
        for i, att in enumerate(pick(r)):
            doc = _document(r, i, att, source_key=source_key, encounters=encounters)
            if doc is None or doc.key in seen:
                continue
            seen.add(doc.key)
            out.append(doc)
    return out


def decode(doc: Document) -> bytes | None:
    try:
        return base64.b64decode(doc.data, validate=False) or None
    except ValueError:  # binascii.Error included
        return None


def keys_in(filenames: list[Any]) -> set[str]:
    """The stable ids already in Health Assistant, from its documents' filenames."""
    out = set()
    for name in filenames:
        match = TAG.search(name) if isinstance(name, str) else None
        if match:
            out.add(match.group("id"))
    return out
