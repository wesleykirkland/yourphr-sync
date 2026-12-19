"""The doctors file: who a provider's Practitioner ids are, and one name per doctor.

Some providers never name the doctors on a visit. athenahealth writes bare
``Practitioner/<id>`` references and does not serve Practitioner records to patient
apps, so phr-sync has an id and nothing else. Others name the same doctor several
ways (``SMITH, JANE MD``, ``J.,Smith Jane Smith MD``), which would make several
Health Assistant doctors out of one person. The doctors file fixes both. It is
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
  and replace it with ``name``.
- ``source`` scopes the entry to the sources it names. Practitioner ids are only
  unique within one EHR, so scope ids that are short or generic (``12345``).

Each pass logs, per source, the doctors it named and the Practitioner ids nothing
names (with visit and record counts, most first): that list is what to fill in.
The file is read at the start of every pass, so an edit applies on the next one.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from phr_sync.visits import _clean, _key

_FIELDS = {"name", "ids", "aliases", "source"}


class DoctorsFileError(ValueError):
    """The doctors file is unreadable or malformed. Carries every problem found."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Doctor:
    name: str
    ids: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    source: str = ""

    def applies_to(self, source_key: str) -> bool:
        return not self.source or self.source.casefold() in source_key.casefold()


@dataclass(frozen=True)
class DoctorMap:
    doctors: tuple[Doctor, ...] = field(default_factory=tuple)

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
    def parse(cls, text: str, *, where: str = "doctors file") -> DoctorMap:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise DoctorsFileError([f"{where}: not valid TOML ({exc})"]) from exc
        problems: list[str] = []
        extra = sorted(set(data) - {"doctor"})
        if extra:
            problems.append(f"{where}: unknown top-level keys {extra} (expected [[doctor]])")
        tables = data.get("doctor", [])
        if not isinstance(tables, list):
            raise DoctorsFileError([f"{where}: 'doctor' must be [[doctor]] tables"])
        doctors = []
        for n, table in enumerate(tables, 1):
            doctor = _doctor(table, f"{where}: doctor #{n}", problems)
            if doctor is not None:
                doctors.append(doctor)
        problems.extend(_conflicts(doctors, where))
        if problems:
            raise DoctorsFileError(problems)
        return cls(tuple(doctors))

    def for_source(self, source_key: str) -> dict[str, str]:
        """``_key(id or written name) -> name`` for one source (visits.Directory)."""
        out: dict[str, str] = {}
        for doctor in self.doctors:
            if not doctor.applies_to(source_key):
                continue
            for key in (*doctor.ids, *doctor.aliases):
                out[_key(key)] = doctor.name
        return out

    def __len__(self) -> int:
        return len(self.doctors)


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
    source = table.get("source", "")
    if not isinstance(source, str):
        problems.append(f"{label}: 'source' must be a string")
        source = ""
    if not ids and not aliases and len(problems) == before:
        problems.append(f"{label}: give at least one of 'ids' or 'aliases'")
    if len(problems) != before:
        return None
    return Doctor(_clean(name), ids, aliases, _clean(source))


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
