# yourphr-sync

[![ci](https://github.com/wesleykirkland/yourphr-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/wesleykirkland/yourphr-sync/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/wesleykirkland/yourphr-sync/graph/badge.svg)](https://codecov.io/gh/wesleykirkland/yourphr-sync)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=wesleykirkland_yourphr-sync&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=wesleykirkland_yourphr-sync)

`phr-sync` carries a person's health records from [YourPHR](https://github.com/jwilleke/yourphr)
(the community continuation of Fasten OnPrem, which pulls records from patient portals over
SMART on FHIR) into [Health Assistant](https://github.com/health-assistant-io/health-assistant),
where they are read and worked with. It runs as a small service: every 15 minutes it exports each
YourPHR source and sends Health Assistant only what is new or changed, with stable ids, so a
re-send updates rows in place and never duplicates them.

```
providers' FHIR APIs ──▶ YourPHR ──export per source──▶ phr-sync ──PUT, stable ids──▶ Health Assistant
                                                          │
                                                     /state (what was sent)
```

It is not affiliated with either project.

## Requirements

- YourPHR **3.28 or later** for documents (earlier versions work, without them), and an account
  that owns the records.
- Health Assistant, tested against **0.18.2**, with a patient for the records and a **Manager**
  account with access to that patient and **no MFA** (see "Health Assistant credentials").
- Docker, or Python 3.12+ with [uv](https://docs.astral.sh/uv/).

## Quick start

1. In Health Assistant, create the patient and the Manager account phr-sync signs in as. Note the
   patient's UUID.
2. Copy [`examples/compose.yml`](examples/compose.yml) next to your YourPHR and Health Assistant
   services, and put the credentials in an `.env` beside it.
3. Optionally write a config file (below).
4. `docker compose up -d phr-sync`. The first pass sends everything; later passes send only new
   or changed records. Until the required settings are present, phr-sync idles and logs what is
   missing instead of exiting.

## Configuration

Everything comes from the environment.

| Variable | Default | |
|---|---|---|
| `YOURPHR_URL` | required | YourPHR's base URL, e.g. `http://yourphr:8080` |
| `PHR_SYNC_YOURPHR_USERNAME` / `_PASSWORD` | required | The YourPHR account that owns the records. Records are per account, so this is that account's own sign-in. (YourPHR's agent tokens last 24 h and need a person to renew them, so they cannot run unattended.) |
| `HA_URL` | required | Health Assistant's URL: its public one, or its backend container's (`http://health-assistant-backend:8000`) |
| `HA_HOST` | empty | Only with a backend-container `HA_URL`: the host name in Health Assistant's `APP_URL`. The backend refuses any other Host. Sent with `X-Forwarded-Proto: https`. |
| `PHR_SYNC_HA_USERNAME` / `_PASSWORD` | | A Health Assistant Manager account (email and password), without MFA |
| `PHR_SYNC_HA_API_TOKEN` | | An `ha_pat_…` token, used only when no username is set (see below) |
| `PHR_SYNC_HA_PATIENT_ID` | required | The Health Assistant patient's UUID. Every source's records land on this one chart. |
| `PHR_SYNC_CONFIG_FILE` | none | Path to your config file (below) |
| `PHR_SYNC_MERGE_DOCTORS` | `true` | One doctor per person: `true` points the patient's visits at one doctor record per person, `delete` also deletes the duplicates, `false` leaves doctors alone (below) |
| `PHR_SYNC_IMPORT_UNREFERENCED_PRACTITIONERS` | `false` | Send every Practitioner a provider serves, even ones no record refers to. Off by default: some providers serve their whole directory (tens of thousands of doctors) and only the ones with data attached are sent. |
| `PHR_SYNC_INTERVAL_SECONDS` | `900` | Time between passes, at least 60 |
| `PHR_SYNC_STATE_DIR` | `/state` | Where phr-sync keeps what it sent, and its pass lock. Keep it on a volume. |
| `PHR_SYNC_DOCUMENTS` | `true` | Upload provider documents (PDF, images, DICOM) |
| `PHR_SYNC_DOCUMENTS_PER_PASS` | `25` | At most this many document uploads per source and pass |
| `PHR_SYNC_DOCUMENTS_EXTRACT` | `false` | Let Health Assistant OCR uploaded documents. Off because the results are already imported as data; OCR would add a second copy of each value. |
| `PHR_SYNC_CHUNK_SIZE` | `2000` | Entries per import bundle |
| `PHR_SYNC_METRICS_PORT` | `9108` | `/healthz` and a Prometheus-text `/metrics` |
| `PHR_SYNC_LOG_ERRORS` | `false` | Log Health Assistant's per-entry import errors. Off because they can quote record content; the count is always in `phr_sync_import_errors_total`. |
| `OTEL_*` | unset | Standard OpenTelemetry variables (below) |

Values compose reads from `.env` are interpolated: single-quote a password containing `$`, `#`
or spaces (`KEY='…'`).

`phr-sync check` validates the settings and the config file and exits (0 when ready, 2 with each
problem logged).

### Health Assistant credentials

Health Assistant's bundle import (`POST /api/v1/import/fhir`, through 0.18.2) sits behind
a role check that refuses every API token ("Scoped credentials cannot satisfy a role gate"),
whatever its permissions. So phr-sync signs in as a user, a Manager, on every pass. The account
must not require MFA. `PHR_SYNC_HA_API_TOKEN` (an `ha_pat_…` token with `import:fhir` and the
patient granted) is there for when upstream drops that gate; the sign-in wins when both are set.

## The config file

> **Breaking change.** This file was the *doctors file* (`doctors.toml`, `PHR_SYNC_DOCTORS_FILE`).
> It now also holds `[[duplicate]]` rules, so it is `config.toml` and `PHR_SYNC_CONFIG_FILE`.
> To upgrade, rename the file, mount it at the new path and rename the variable. The contents are
> unchanged: every existing `[[doctor]]` table works as it did. `PHR_SYNC_DOCTORS_FILE` is refused
> (`phr-sync check` and every pass say so) rather than silently ignored.

Health Assistant's visit import keeps neither who saw the patient nor where, so phr-sync adds each
visit's doctors and facility itself. Some providers make that hard:

- **athenahealth** writes bare `Practitioner/<id>` references on visits, and does not serve
  Practitioner records to patient apps at all, so there is an id and no name.
- Providers spell the same doctor differently (`SMITH, JANE MD`, `S.,Smith Jane Smith MD`), which
  would make several Health Assistant doctors of one person.

The config file fixes both. It is **yours**: it names the people in your records, so keep it with
your deployment (mounted read-only into the container), never in a public repository. It is TOML,
one `[[doctor]]` per person:

```toml
[[doctor]]
name = "Jane Smith, MD"                    # the one name Health Assistant shows
ids = ["a-12345.Provider-678"]             # Practitioner ids, as the provider writes them
aliases = ["SMITH, JANE MD", "S.,Smith Jane Smith MD"]   # names providers write

[[doctor]]
name = "Maria Garcia, PT"
ids = ["4021"]
source = "fhir.example-ehr.com"            # only for sources whose FHIR base URL contains this
```

- `ids` match a Practitioner reference's id (`Practitioner/` optional). A configured id wins over
  every other name for it.
- `aliases` match a name a provider writes, and replace it with `name`.
- An alias between slashes is a **regular expression** (Python's) that must match the whole name, in any
  case: `'/S\.,\s*Smith Jane.*/'` covers `S.,Smith Jane Smith MD` and `S., SMITH JANE`. Use TOML's single
  quotes, which leave backslashes alone. A plain alias, or a name the file already gives someone, wins
  over a pattern. A name that patterns of two doctors match is left as written, with a warning in the
  log. Patterns never match ids. One that is invalid or matches an empty name (`/.*/`) is an error.
- `source` scopes an entry to matching sources. Practitioner ids are unique only within one EHR,
  so scope short or numeric ones.
- Matching ignores case and spacing. An id or alias given two different names in the same scope
  is an error.

**What to fill in.** Every pass logs, per source, the doctors it named and the Practitioner ids
nothing names, each with its visit and record counts, most visits first:

```
source 3: 2 Practitioner ids with no name (add them to the config file): a-12345.Provider-678 (41 visits, 97 records); ...
```

A name a provider writes elsewhere for the same id (athenahealth's CareTeam does) is used
automatically; the file is for the rest. Without a config file, phr-sync uses what the records
say. The file is read at the start of every pass, so an edit applies on the next one; a broken
file fails the pass (rather than send names it would later have to merge). See
[`examples/config.example.toml`](examples/config.example.toml).

A doctor's name, in order: the config file by id, the exported Practitioner's name, the
reference's display, a display written for the same id on another reference; then an alias in the
config file replaces whichever was found. Generic displays ("Physician", "Provider") name nobody.

### One doctor per person

Providers spell a doctor several ways (`Jane Smith, MD`, `S.,SMITH JANE`), and a doctor
created from a visit's name sits beside the imported Practitioner of the same name. Before the sources
sync and again after, phr-sync merges doctors that are the same name (case and spacing aside) or that
the config file gives the same `name` or `aliases`. Each group keeps one doctor (the imported
Practitioner when there is one), renamed to the config's `name` and given any specialty, licence, phone or
other detail it lacks and a duplicate has, and every visit of the patient that named a duplicate names the
keeper instead. A doctor with no duplicate is renamed too, so to rename one, change `name` in the config
file and add the old name to `aliases`. It is on by default; `PHR_SYNC_MERGE_DOCTORS=false` turns it off.
`phr_sync_doctors_merged_total{what}` counts the work and `phr_sync_duplicate_doctors` the duplicates left.

Duplicates are **not deleted** unless you set `PHR_SYNC_MERGE_DOCTORS=delete`, because doctors are shared
by every patient of a Health Assistant household and phr-sync only sees its own patient's visits: a
deleted doctor is unlinked from another patient's visits too. Delete also needs a Health Assistant account
that may delete doctors (the Manager role cannot). Without it the duplicates stay, on no visit.

### Providers with no data attached

A provider's FHIR server may serve far more Practitioners than your records use (NextGen served
17,774 for one patient). phr-sync sends a Practitioner only when a record in the export refers to
it, directly or through a `PractitionerRole` a record refers to. The unsent ones still name the
doctors on visits. Set `PHR_SYNC_IMPORT_UNREFERENCED_PRACTITIONERS=true` to send them all. A
Practitioner held back is not recorded as sent, so lifting the filter sends it on the next pass.

### Copies of another source's visits

One provider's record can list visits that happened at a practice you have connected separately,
so the same visit arrives twice. A `[[duplicate]]` table in the config file says which entries
are copies and where the originals live:

```toml
[[duplicate]]
name = "Visits the clinic lists for the practice"   # optional, for the log
provider = ["Example Ortho *"]    # Encounter.serviceProvider.display globs: these are copies
of = "Example Ortho"              # the source holding the originals (text in its name or URL)
in = "Example Health"             # optional: only look for copies in sources matching this
match = "date+doctor"             # same day and a doctor in common (default), or "date"
```

A copy is skipped only when its original is found in the other source, and each original accounts
for one copy, so two real visits on one day are not both swallowed. A labelled entry with no
original (the practice has not synced it yet, or its source is unreadable) is kept. Skipped
copies are not recorded as sent, so removing the rule sends them. Counts are in
`phr_sync_resources_filtered_total{reason="duplicate"|"unreferenced_practitioner"}` and the log.

## What it does, per source and pass

- **Change detection.** Exports the source from YourPHR, digests each resource and compares with
  the state directory; only new or changed resources are sent (Health Assistant writes a
  provenance row per updated entry, so re-sending everything would grow its database).
- **Stable ids.** Each resource gets a UUID derived from the provider's FHIR server, type and id;
  every reference is rewritten the same way, and each entry is a `PUT Type/<uuid>`. The provider's
  Patient resources are dropped and every patient reference points at `PHR_SYNC_HA_PATIENT_ID`.
- **The 11 types Health Assistant's bundle import stores** (Organization, Practitioner, Device,
  Encounter, Condition, AllergyIntolerance, MedicationRequest, MedicationStatement, Observation,
  DiagnosticReport, Communication), each fitted to what that import reads: a visit with only an
  end date gets it as its start, its visit type becomes its notes, a Condition gets `code.text` and
  an onset date, a medication named only by reference gets a concept, a dosage text longer than
  Health Assistant stores (255 characters) is shortened with the whole text kept on the
  medication's note, and items whose required reference phr-sync dropped are removed (one invalid
  resource fails a whole bundle). Results
  sharing a name and timestamp with different values are moved a second apart, since Health
  Assistant would merge them.
- **Body weight in kg.** FHIR lets a provider record body weight in g, kg, lb or oz, and some
  send grams. Health Assistant only converts to a biomarker's preferred unit and has no gram
  unit, so one weight trend would plot 80 (kg) next to 80000 (g). Every body weight (LOINC
  29463-7 and its measured / stated / estimated siblings) goes over in kg
  (`phr_sync_weights_converted_total`); other quantities keep their unit.
- **Blood pressure and heart rate.** Health Assistant files a reading under its first LOINC code
  alone. Epic lists the generic "vital signs" code (8716-3) first, so pulse and respirations
  landed in one trend; phr-sync drops it when the reading has a code of its own, and leads a
  reading with systolic / diastolic components with the blood pressure panel code
  (`phr_sync_vitals_recoded_total`). Health Assistant also ships no such biomarkers, so
  "Systolic blood pressure", "Diastolic blood pressure" and "Heart rate" are created when no
  biomarker has their LOINC code. A reading already linked to a biomarker keeps that link when
  it is re-sent: Health Assistant maps only unlinked ones.
- **Provider notes** (DocumentReference with HTML or text) are appended, as plain text, to the
  notes of their visit; a new note re-sends its visit.
- **Immunizations** go to Health Assistant's Vaccinations, matched to its vaccine catalog by CVX
  code; a CVX code missing from the catalog is added first. (Health Assistant 0.12.2 to 0.17.1
  refused that catalog create on row-level security; phr-sync then logged `cannot add CVX …` and
  the vaccination landed unlinked. 0.18.2 takes it.)
- **Everything else** becomes a Health Assistant clinical event: Procedure, ServiceRequest,
  MedicationAdministration, FamilyMemberHistory, CareTeam, Coverage, QuestionnaireResponse,
  Appointment (past and upcoming), and notes with no visit. Each is titled, dated, linked to its
  visit, and names its doctors. An event carries a SNOMED or LOINC code only (Health Assistant
  fails on any other system); every code is kept in `event_metadata.codes`. A coded event is
  created without its code, then updated with it: Health Assistant 0.17.1 and 0.18.2 save a new
  coded event and then answer 500.
  `event_metadata.phr_sync_key` keeps re-sends on the same event, and one deleted in Health
  Assistant comes back. Conditions are re-linked to their visit, which the import drops.
- **Doctors and facility on each visit**: added, never removed, and the facility only set on a
  visit that has none, so anything chosen by hand wins.
- **Documents.** YourPHR 3.28+ fetches each attachment's `Binary` and carries it in the export;
  phr-sync puts the bytes back into their attachment. HTML and text become visit notes; PDFs,
  images and DICOM files are uploaded to Health Assistant's Documents, on the patient and linked to
  the visit. The upload has no idempotency key, so the filename carries the stable id
  (`2024-05-02 Discharge Summary [phr-<uuid>].pdf`) and only ids Health Assistant does not list are
  uploaded, at most `PHR_SYNC_DOCUMENTS_PER_PASS` per source and pass.
- **Not carried**: attachments YourPHR could not fetch (counted in
  `phr_sync_attachments_unreachable`) and RTF notes. A reference to something not sent keeps its
  display text and loses the link.

## Commands

```bash
phr-sync                          # the service (same as `phr-sync serve`)
phr-sync once [--force [--status]]
phr-sync check
phr-sync import-fasten [--dry-run]
```

In the container, prefix with `docker exec phr-sync python -m phr_sync`.

- `once --force` re-sends everything: after upgrading phr-sync (its mapping changes are not in the
  per-record digests), or to retry entries that errored. It keeps the status of every medication
  Health Assistant already has (as set there); add `--status` to overwrite those with the
  provider's.
- Passes take a lock in the state directory, so a `once` started during the service's pass waits
  for it instead of uploading the same documents twice.

### Moving off Fasten OnPrem (once)

`import-fasten` copies a Fasten OnPrem instance's records into YourPHR, one manual source per
Fasten source (`fasten-<name>-<id>.json`); phr-sync then carries them on. Set `FASTEN_URL`,
`FASTEN_USERNAME` / `FASTEN_PASSWORD` (or `FASTEN_TOKEN`), `YOURPHR_URL` and the YourPHR
credentials; `FASTEN_VERIFY_TLS=false` for a self-signed certificate. Run `--dry-run` first, then
**once**: YourPHR treats each upload as new data.

## Running from source

```bash
mise bootstrap --only tools,task     # Python + uv from mise.toml, then .venv
YOURPHR_URL=https://yourphr.example.com HA_URL=https://health.example.com \
PHR_SYNC_STATE_DIR=.phr-sync-state ... uv run phr-sync once
```

It writes to the real Health Assistant. Stop the service first, so the two do not run at once
(they would not share a state directory, so each would send everything).

## Telemetry and privacy

- **OpenTelemetry**, configured by the standard variables (`OTEL_SERVICE_NAME`,
  `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_PROTOCOL`, `OTEL_TRACES_EXPORTER`,
  `OTEL_METRICS_EXPORTER`, `OTEL_SDK_DISABLED`); off when no endpoint is set. A trace per pass,
  with a span per source and step and a client span per HTTP call; every `phr_sync_*` metric;
  log lines end `trace_id=<hex>`.
- **`/metrics`** (Prometheus text) and `/healthz` on `PHR_SYNC_METRICS_PORT`.
- Logs, spans and metrics carry **counts, ids, statuses and doctors' names only**, never record
  content. HTTP errors carry the status and path, never a response body.

## Limits

- One YourPHR account to one Health Assistant patient. Another person needs another phr-sync with
  its own account, patient and state directory.
- A record deleted at the provider is not deleted in Health Assistant; phr-sync never deletes.
- Health Assistant's API changes between versions; phr-sync is tested against the version above.

## Development

[mise](https://mise.jdx.dev) pins the toolchain (Python, uv, arbitre) in `mise.toml`, and
CI runs the same tasks:

```bash
mise bootstrap --only tools,task   # tools, then .venv from uv.lock
mise run check                     # ruff, arbitre, tests at 100% branch coverage
mise run image                     # the image, built with the pinned Python and uv
mise run e2e                       # end to end, against YourPHR and Health Assistant (Docker)
```

### End-to-end test

`mise run e2e` (`scripts/e2e.sh`) builds the image and runs it against the YourPHR and Health
Assistant versions pinned in `tests/e2e/compose.yml`, each set up from scratch over its own
API: Health Assistant's first-run setup, its default catalog, a Manager account for phr-sync and a
patient; a YourPHR account with a synthetic record uploaded (`tests/e2e/data/alex-sample.json`,
made by `make_bundle.py`; invented people only, with one of every type phr-sync sends). Then:

- `tests/e2e/test_clients.py` calls each method of phr-sync's YourPHR and Health Assistant
  clients, with the payloads phr-sync sends, on a patient of its own.
- `tests/e2e/test_e2e.py` runs `phr-sync once` and checks each sync step: the bundle import
  (every type it stores, a dosage too long for Health Assistant), events, conditions linked to
  their visits, visits with their doctors (config file `ids` and `aliases`, exported
  Practitioners), facilities and notes, vaccinations (with and without a catalog entry) and
  documents. Then the passes after it: one that changes nothing; one after the record is revised
  (updated in place, nothing duplicated); `--force`, which keeps statuses set in Health
  Assistant, and `--force --status`, which does not; and the cleanup of old immunization events.

Every secret is generated per run, and everything is removed afterwards (`E2E_KEEP=1` leaves the stack up to look at; `PHR_SYNC_IMAGE=` tests an existing
image).

Moving to a newer YourPHR or Health Assistant starts here: bump the pins in
`tests/e2e/compose.yml` and run it. CI runs it on pull requests that change the test or the image
build (`e2e` workflow), and every release runs it before publishing. To test another branch,
tag or commit, run the `e2e` workflow by hand and name it in `ref`.

Coverage is held at 100% (lines and branches); `mise run test` fails below it, and Codecov and
SonarCloud report it on every PR. The tests use synthetic records only. Keep it that way: no real
names, ids, providers or medications in fixtures, issues or logs you paste.

### Pull requests and releases

PRs are squash-merged, and the PR title becomes the commit on `main`, so **a PR title must be a
[Conventional Commit](https://www.conventionalcommits.org/)** (checked on every PR):
`feat: ...`, `fix(visits): ...`, `docs: ...`; `feat!: ...` (or a `BREAKING CHANGE:` footer) for
a breaking change.

A release is run by hand: **Actions → release → Run workflow** on `main`. It computes the
version from the commits since the last tag (`scripts/release.py`; `mise run release:next`
previews it):

| Since the last release | Bump |
|---|---|
| a breaking change | major (minor while the version is 0.x) |
| `feat` | minor |
| `fix`, `perf`, `revert` | patch |
| only `docs`, `test`, `ci`, `build`, `chore`, `refactor`, `style` | no release |

It runs the end-to-end test on the image it is about to publish, and only if that passes
publishes `ghcr.io/wesleykirkland/yourphr-sync:X.Y.Z` (and `X.Y`, `latest`) for amd64
and arm64, tags `vX.Y.Z`, and writes the GitHub release with notes grouped from those commits.
A version can be given instead of computed (it must be later than the last tag), and a dry run
builds without publishing.

## License

Copyright (C) 2026 Wesley Kirkland

This program is free software: you can redistribute it and/or modify it under the terms of the
GNU General Public License as published by the Free Software Foundation, version 3 only
(`GPL-3.0-only`, the same license as YourPHR). It is distributed in the hope that it will be
useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
FOR A PARTICULAR PURPOSE. See [LICENSE](LICENSE) for the full text.
