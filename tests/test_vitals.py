"""Blood pressure and heart rate: which code leads, and the biomarkers they need."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from test_phr_sync import PATIENT, SRC, FakeServices, _pass

from phr_sync.metrics import Metrics
from phr_sync.sync import State
from phr_sync.transform import loinc_codes, to_ha_entries

LOINC = "http://loinc.org"
LOCAL = {"system": "urn:oid:1.2.3", "code": "5"}


def _concept(*codes: str) -> dict:
    return {"text": "x", "coding": [LOCAL, *({"system": LOINC, "code": c} for c in codes)]}


def _obs(rid: str, *codes: str, components: tuple[str, ...] = ()) -> dict:
    out = {"resourceType": "Observation", "id": rid, "code": _concept(*codes)}
    if components:
        out["component"] = [
            {"code": _concept(c), "valueQuantity": {"value": 100 + i, "unit": "mmHg"}}
            for i, c in enumerate(components)
        ]
    return out


BP = ("8480-6", "8462-4")


@pytest.mark.parametrize(
    ("obs", "expected", "recoded"),
    [
        # Epic: the generic vital-signs code before the real one.
        (_obs("o", "8716-3", "8867-4"), ["8867-4"], 1),
        (_obs("o", "8716-3", "9279-1"), ["9279-1"], 1),
        # Nothing else says what it is: kept.
        (_obs("o", "8716-3"), ["8716-3"], 0),
        (_obs("o", "8867-4", "8893-0"), ["8867-4", "8893-0"], 0),
        # A cuff reading, with and without the panel code.
        (_obs("o", "55284-4", "8716-3", components=BP), ["85354-9", "55284-4"], 1),
        (_obs("o", "55284-4", "85354-9", components=BP), ["85354-9", "55284-4"], 1),
        (_obs("o", "85354-9", components=BP), ["85354-9"], 0),
        # Components that are not a blood pressure.
        (_obs("o", "59408-5", components=("3151-8",)), ["59408-5"], 0),
    ],
)
def test_the_code_that_says_what_was_measured_leads(
    obs: dict, expected: list[str], recoded: int
) -> None:
    [entry], stats = to_ha_entries([obs], source_key=SRC, patient_id=PATIENT)
    code = entry["resource"]["code"]
    assert loinc_codes(code) == expected
    assert LOCAL in code["coding"]
    assert code["text"] == "x"
    assert entry["resource"].get("component") == obs.get("component")
    assert stats.vitals_recoded == recoded


def test_missing_vital_biomarkers_are_created_before_the_import(tmp_path: Path) -> None:
    fake = FakeServices([_obs("bp", "85354-9", components=BP), _obs("hr", "8867-4")])
    # Named by a provider, but it has the code: used as it is.
    fake.biomarkers = [{"name": "Peripheral Pulse Rate", "code": "8867-4"}]
    assert _pass(fake, State(tmp_path), Metrics())
    assert [(b["name"], b["code"]) for b in fake.biomarkers[1:]] == [
        ("Systolic blood pressure", "8480-6"),
        ("Diastolic blood pressure", "8462-4"),
    ]
    assert len(fake.imports) == 1


def test_no_vitals_asks_for_no_biomarkers(tmp_path: Path) -> None:
    fake = FakeServices([_obs("lab", "2345-7")])
    assert _pass(fake, State(tmp_path), Metrics())
    assert fake.biomarkers == []


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_records_still_go_over_when_biomarkers_cannot_be_added(tmp_path: Path, method: str) -> None:
    class Refusing(FakeServices):
        def ha(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/biomarkers/" and request.method == method:
                return httpx.Response(500)
            return super().ha(request)

    fake = Refusing([_obs("hr", "8867-4")])
    metrics = Metrics()
    assert _pass(fake, State(tmp_path), metrics)
    assert len(fake.imports) == 1
    assert 'phr_sync_failures_total{stage="biomarkers"} 1' in metrics.render()
