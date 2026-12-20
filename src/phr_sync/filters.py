"""What an export carries that is not sent: directory entries nothing uses, and copies.

Two independent filters, both applied before anything is digested or sent, so a record
that is filtered out is never recorded as sent (lifting a filter sends it next pass).

**Providers with no data attached.** A provider's FHIR server may serve its whole
Practitioner directory (NextGen returned 17,774 for one patient). A Practitioner is sent
only when a record in the export refers to it, directly or through a PractitionerRole a
record refers to. ``PHR_SYNC_IMPORT_UNREFERENCED_PRACTITIONERS=true`` sends them all.
The unsent ones still name doctors on visits (visits.Directory reads the full export).

**Copies.** One provider may carry another's entries: one health system's record lists
visits that happened at a practice with its own connected source. A ``[[duplicate]]``
rule in the config file says which entries are copies (``serviceProvider``), where the
originals live (``of``), and how to tell the same visit (same day and a doctor in common).
A copy with no original is kept: nothing is lost when the original source lags or fails.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from phr_sync.transform import resource_key

log = logging.getLogger(__name__)

# Types that describe who or where, not what happened: a reference *from* one of these
# does not make a Practitioner "used" unless something that happened refers to it.
_DIRECTORY = frozenset({"Practitioner", "PractitionerRole", "Organization", "Location"})
_PRACTITIONER_REF = re.compile(r"(?:^|/)Practitioner/([^/\s|#?]+)")
_ROLE_REF = re.compile(r"(?:^|/)PractitionerRole/([^/\s|#?]+)")


def _references(node: Any) -> Iterable[str]:
    """Every ``reference`` string anywhere in a resource."""
    if isinstance(node, dict):
        ref = node.get("reference")
        if isinstance(ref, str):
            yield ref
        for value in node.values():
            yield from _references(value)
    elif isinstance(node, list):
        for value in node:
            yield from _references(value)


def _targets(resource: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The Practitioner ids and the PractitionerRole ids ``resource`` refers to."""
    people: set[str] = set()
    roles: set[str] = set()
    for ref in _references(resource):
        if m := _PRACTITIONER_REF.search(ref):
            people.add(m.group(1))
        elif m := _ROLE_REF.search(ref):
            roles.add(m.group(1))
    return people, roles


def _used_practitioners(resources: list[dict[str, Any]]) -> set[str]:
    """Practitioner ids a non-directory record uses, directly or through a used role."""
    used: set[str] = set()
    used_roles: set[str] = set()
    for r in resources:
        if r.get("resourceType") not in _DIRECTORY:
            people, roles = _targets(r)
            used |= people
            used_roles |= roles
    # A PractitionerRole a record uses brings its Practitioner with it.
    for r in resources:
        if r.get("resourceType") == "PractitionerRole" and r.get("id") in used_roles:
            used |= _targets(r)[0]
    return used


def unreferenced_practitioners(resources: list[dict[str, Any]]) -> set[str]:
    """``Practitioner/<id>`` keys that nothing in ``resources`` uses."""
    used = _used_practitioners(resources)
    return {
        key
        for r in resources
        if r.get("resourceType") == "Practitioner"
        and r.get("id") not in used
        and (key := resource_key(r))
    }


# ---- copies ----------------------------------------------------------------------------

_NOISE = frozenset(
    {
        *("md", "do", "pt", "dpm", "dds", "np", "pa", "pac", "fnp", "aprn", "rn", "cma"),
        *("mac", "phd", "the", "and", "dr", "mr", "mrs", "ms", "jr", "sr", "ii", "iii"),
    }
)


def _day(encounter: dict[str, Any]) -> str:
    period = encounter.get("period") or {}
    return str(period.get("start") or period.get("end") or "")[:10]


def _people(encounter: dict[str, Any]) -> set[str]:
    """Name tokens of the people on a visit, ignoring credentials and word order, so
    ``Bryant PT, John`` and ``B.,Bryant John`` share ``bryant`` and ``john``."""
    out: set[str] = set()
    for p in encounter.get("participant") or []:
        display = ((p or {}).get("individual") or {}).get("display") or ""
        out |= {w for w in re.findall(r"[a-z]{3,}", str(display).lower()) if w not in _NOISE}
    return out


@dataclass(frozen=True)
class DuplicateRule:
    """One ``[[duplicate]]`` table: which entries are copies of another source's."""

    provider: tuple[str, ...]  # globs on Encounter.serviceProvider.display
    of: str  # the source holding the originals (text in its display or FHIR base URL)
    in_source: str = ""  # only look for copies in sources matching this text; empty: any
    match: str = "date+doctor"  # or "date"
    name: str = ""

    def source_matches(self, source: dict[str, Any]) -> bool:
        return _source_has(source, self.in_source) if self.in_source else True

    def is_copy(self, encounter: dict[str, Any]) -> bool:
        display = str((encounter.get("serviceProvider") or {}).get("display") or "")
        return bool(display) and any(
            fnmatch.fnmatchcase(display.casefold(), g.casefold()) for g in self.provider
        )


def _source_has(source: dict[str, Any], text: str) -> bool:
    needle = text.casefold()
    return (
        needle in str(source.get("display") or "").casefold()
        or needle in str(source.get("api_endpoint_base_url") or "").casefold()
    )


def _copies_with_originals(
    rule: DuplicateRule, copies: list[dict[str, Any]], originals: list[dict[str, Any]]
) -> set[str]:
    """Keys of the ``copies`` that have an original; each original is used at most once."""
    by_day: dict[str, list[dict[str, Any]]] = {}
    for o in originals:
        by_day.setdefault(_day(o), []).append(o)
    taken: set[str] = set()
    skip: set[str] = set()
    for copy in sorted(copies, key=_day):
        original = next(
            (
                o
                for o in by_day.get(_day(copy), [])
                if str(o.get("id")) not in taken
                and (rule.match == "date" or _people(copy) & _people(o))
            ),
            None,
        )
        if original is not None:
            taken.add(str(original.get("id")))
            if key := resource_key(copy):
                skip.add(key)
    return skip


def duplicate_encounters(
    rules: Iterable[DuplicateRule],
    source: dict[str, Any],
    resources: list[dict[str, Any]],
    originals_of: Callable[[DuplicateRule, dict[str, Any]], list[dict[str, Any]]],
) -> set[str]:
    """``Encounter/<id>`` keys in ``resources`` that copy an encounter of another source.

    ``originals_of(rule, source)`` returns that rule's originals' resources (the caller
    caches them per pass). Each original accounts for at most one copy, so two real
    visits on one day are not both swallowed by one original.
    """
    skip: set[str] = set()
    for rule in rules:
        if not rule.source_matches(source):
            continue
        copies = [r for r in resources if r.get("resourceType") == "Encounter" and rule.is_copy(r)]
        if not copies:
            continue
        originals = [r for r in originals_of(rule, source) if r.get("resourceType") == "Encounter"]
        skip |= _copies_with_originals(rule, copies, originals)
    return skip


class Peers:
    """Other sources' resources, fetched once per pass, for the duplicate rules."""

    def __init__(self, yourphr: Any, sources: list[dict[str, Any]]) -> None:
        self._yourphr = yourphr
        self._sources = sources
        self._cache: dict[str, list[dict[str, Any]]] = {}

    def originals(self, rule: DuplicateRule, source: dict[str, Any]) -> list[dict[str, Any]]:
        from phr_sync.clients import SyncError  # local: clients imports transform
        from phr_sync.transform import resources_of

        out: list[dict[str, Any]] = []
        for other in self._sources:
            if str(other.get("id")) == str(source.get("id")) or not _source_has(other, rule.of):
                continue
            sid = str(other["id"])
            if sid not in self._cache:
                try:
                    self._cache[sid] = resources_of(self._yourphr.export(sid))
                except SyncError as exc:
                    # Without the originals nothing is marked a copy: all are kept.
                    log.warning(
                        "duplicate rule: source %s unreadable (%s); keeping copies", sid, exc
                    )
                    self._cache[sid] = []
            out += self._cache[sid]
        return out
