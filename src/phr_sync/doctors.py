r"""The config file: who a provider's Practitioner ids are, one name per doctor, and which
entries are copies of another source's.

Some providers never name the doctors on a visit. athenahealth writes bare
``Practitioner/<id>`` references and does not serve Practitioner records to patient
apps, so phr-sync has an id and nothing else. Others name the same doctor several
ways (``SMITH, JANE MD``, ``J.,Smith Jane Smith MD``), which would make several
Health Assistant doctors out of one person. The config file fixes both. It is
yours: it describes the people in your own records, so it lives with your
deployment, never in this repository.

It is TOML, one ``[[doctor]]`` table per person::

    [[doctor]]
    name = "Jane Smith, MD"                  # the one name Health Assistant shows
    ids = ["a-12345.Provider-678"]           # Practitioner ids, as the provider writes them
    aliases = ["SMITH, JANE MD", "J.,Smith Jane Smith MD"]   # names providers write
    source = "fhir.example-ehr.com"          # optional: only for sources whose FHIR
                                             # base URL contains this text

- ``ids`` match a Practitioner reference's id (``Practitioner/`` optional), case and
  spacing aside. A configured id wins over every other name for it.
- ``aliases`` match a name a provider writes for someone, case and spacing aside,
  and replace it with ``name``. One between slashes is a regular expression that must
  match the whole name, whatever its case: ``'/S\.,\s*Smith Jane.*/'`` (single quotes,
  so TOML leaves the backslashes alone).
- ``source`` scopes the entry to the sources it names. Practitioner ids are only
  unique within one EHR, so scope ids that are short or generic (``12345``).

Each pass logs, per source, the doctors it named and the Practitioner ids nothing
names (with visit and record counts, most first): that list is what to fill in.
The file is read at the start of every pass, so an edit applies on the next one.

The same file says which entries are **copies**, with one ``[[duplicate]]`` table per
pattern (see ``phr_sync.filters``)::

    [[duplicate]]
    name = "Visits the clinic lists for the practice"  # optional label, for the log
    provider = ["Example Ortho *"]  # Encounter.serviceProvider.display globs: these are copies
    of = "Example Ortho"        # the source that holds the originals (text in its name or URL)
    in = "Example Health"       # optional: only look for copies in sources matching this
    match = "date+doctor"      # same day and a doctor in common (default), or "date"

A copy is skipped only when its original is found; without one it is kept.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from phr_sync.filters import DuplicateRule
from phr_sync.visits import DoctorNames, _clean, _key

_FIELDS = {"name", "ids", "aliases", "source"}
_DUPLICATE_FIELDS = {"name", "provider", "of", "in", "match"}
_MATCHES = ("date+doctor", "date")


class DoctorsFileError(ValueError):
    """The config file is unreadable or malformed. Carries every problem found."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def _regex(alias: str) -> str | None:
    """What is between the slashes of an alias written ``/regex/``; None for a plain name."""
    if len(alias) < 2 or not (alias.startswith("/") and alias.endswith("/")):
        return None
    return alias[1:-1]


def _patterns(doctors: Iterable[Doctor]) -> list[tuple[re.Pattern[str], str]]:
    return [(p, d.name) for d in doctors for p in d.patterns]


def _bad_patterns(aliases: tuple[str, ...], label: str) -> list[str]:
    out = []
    for alias in aliases:
        regex = _regex(alias)
        if regex is None:
            continue
        try:
            # One that matches "" (".*", or a slip like "//") would rename everybody.
            if re.compile(regex, re.IGNORECASE).fullmatch(""):
                out.append(f"{label}: alias {alias!r} matches an empty name")
        except re.error as exc:
            out.append(f"{label}: alias {alias!r} is not a valid regular expression ({exc})")
    return out


@dataclass(frozen=True)
class Doctor:
    name: str
    ids: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    source: str = ""

    @property
    def exact_aliases(self) -> tuple[str, ...]:
        return tuple(a for a in self.aliases if _regex(a) is None)

    @property
    def patterns(self) -> tuple[re.Pattern[str], ...]:
        """The aliases written as ``/regex/``. Checked when the file was read."""
        return tuple(re.compile(r, re.IGNORECASE) for a in self.aliases if (r := _regex(a)))

    def applies_to(self, source_key: str) -> bool:
        return not self.source or self.source.casefold() in source_key.casefold()


@dataclass(frozen=True)
class DoctorMap:
    doctors: tuple[Doctor, ...] = field(default_factory=tuple)
    duplicates: tuple[DuplicateRule, ...] = field(default_factory=tuple)
    # _key(name) -> the Health Assistant doctor kept for it (consolidate.MergeStats.rows).
    rows: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | None) -> DoctorMap:
        """The map in ``path``; empty when no file is configured."""
        if path is None:
            return cls()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise DoctorsFileError([f"{path}: {exc.strerror or exc}"]) from exc
        return cls.parse(text, where=str(path))

    @classmethod
    def parse(cls, text: str, *, where: str = "config file") -> DoctorMap:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise DoctorsFileError([f"{where}: not valid TOML ({exc})"]) from exc
        problems: list[str] = []
        extra = sorted(set(data) - {"doctor", "duplicate"})
        if extra:
            problems.append(
                f"{where}: unknown top-level keys {extra} (expected [[doctor]] or [[duplicate]])"
            )
        tables = data.get("doctor", [])
        if not isinstance(tables, list):
            raise DoctorsFileError([f"{where}: 'doctor' must be [[doctor]] tables"])
        doctors = []
        for n, table in enumerate(tables, 1):
            doctor = _doctor(table, f"{where}: doctor #{n}", problems)
            if doctor is not None:
                doctors.append(doctor)
        problems.extend(_conflicts(doctors, where))
        dup_tables = data.get("duplicate", [])
        if not isinstance(dup_tables, list):
            raise DoctorsFileError([f"{where}: 'duplicate' must be [[duplicate]] tables"])
        duplicates = []
        for n, table in enumerate(dup_tables, 1):
            rule = _duplicate(table, f"{where}: duplicate #{n}", problems)
            if rule is not None:
                duplicates.append(rule)
        if problems:
            raise DoctorsFileError(problems)
        return cls(tuple(doctors), tuple(duplicates))

    def for_source(self, source_key: str) -> DoctorNames:
        """What the file calls each id and written name, for one source (visits.Directory)."""
        mine = [d for d in self.doctors if d.applies_to(source_key)]
        return DoctorNames(
            {_key(key): d.name for d in mine for key in (*d.ids, *d.exact_aliases)},
            _patterns(mine),
        )

    def written_names(self) -> DoctorNames:
        """What the file calls each written name, in any source (consolidate.py: a doctor in
        Health Assistant does not say which source named them)."""
        return DoctorNames(
            {_key(n): d.name for d in self.doctors for n in (d.name, *d.exact_aliases)},
            _patterns(self.doctors),
        )

    def __len__(self) -> int:
        return len(self.doctors)

    def __bool__(self) -> bool:
        """A file with only ``[[duplicate]]`` rules is not empty."""
        return bool(self.doctors or self.duplicates)


def _strings(value: Any, what: str, problems: list[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        problems.append(f"{what} must be a list of strings")
        return ()
    out = []
    for v in value:
        if not _clean(v):
            problems.append(f"{what} has an empty entry")
        else:
            out.append(_clean(v))
    return tuple(out)


def _doctor(table: Any, what: str, problems: list[str]) -> Doctor | None:
    if not isinstance(table, dict):
        problems.append(f"{what} is not a table")
        return None
    before = len(problems)
    unknown = sorted(set(table) - _FIELDS)
    if unknown:
        problems.append(f"{what}: unknown keys {unknown} (expected {sorted(_FIELDS)})")
    name = table.get("name")
    if not isinstance(name, str) or not _clean(name):
        problems.append(f"{what}: 'name' is missing or empty")
        name = ""
    label = f"{what} ({_clean(name)})" if _clean(name) else what
    ids = tuple(
        i.removeprefix("Practitioner/")
        for i in _strings(table.get("ids"), f"{label}: 'ids'", problems)
    )
    aliases = _strings(table.get("aliases"), f"{label}: 'aliases'", problems)
    problems.extend(_bad_patterns(aliases, label))
    source = table.get("source", "")
    if not isinstance(source, str):
        problems.append(f"{label}: 'source' must be a string")
        source = ""
    if not ids and not aliases and len(problems) == before:
        problems.append(f"{label}: give at least one of 'ids' or 'aliases'")
    if len(problems) != before:
        return None
    return Doctor(_clean(name), ids, aliases, _clean(source))


def _duplicate(table: Any, what: str, problems: list[str]) -> DuplicateRule | None:
    if not isinstance(table, dict):
        problems.append(f"{what} is not a table")
        return None
    before = len(problems)
    unknown = sorted(set(table) - _DUPLICATE_FIELDS)
    if unknown:
        problems.append(f"{what}: unknown keys {unknown} (expected {sorted(_DUPLICATE_FIELDS)})")
    provider = table.get("provider")
    if isinstance(provider, str):
        provider = [provider]
    patterns = _strings(provider, f"{what}: 'provider'", problems)
    if not patterns:
        problems.append(f"{what}: 'provider' needs at least one serviceProvider pattern")
    of = table.get("of")
    if not isinstance(of, str) or not _clean(of):
        problems.append(f"{what}: 'of' (the source holding the originals) is missing or empty")
        of = ""
    in_source = table.get("in", "")
    if not isinstance(in_source, str):
        problems.append(f"{what}: 'in' must be a string")
        in_source = ""
    match = table.get("match", "date+doctor")
    if match not in _MATCHES:
        problems.append(f"{what}: 'match' must be one of {list(_MATCHES)}")
    name = table.get("name", "")
    if not isinstance(name, str):
        problems.append(f"{what}: 'name' must be a string")
        name = ""
    if len(problems) != before:
        return None
    return DuplicateRule(patterns, _clean(of), _clean(in_source), match, _clean(name))


def _conflicts(doctors: list[Doctor], where: str) -> list[str]:
    """The same id or alias given two different names in the same scope."""
    seen: dict[tuple[str, str], str] = {}
    out = []
    for doctor in doctors:
        scope = doctor.source.casefold()
        for key in (*doctor.ids, *doctor.aliases):
            have = seen.setdefault((scope, _key(key)), doctor.name)
            if _key(have) != _key(doctor.name):
                out.append(
                    f"{where}: {key!r} is given to both {have!r} and {doctor.name!r}"
                    + (f" (source {doctor.source!r})" if doctor.source else "")
                )
    return out
