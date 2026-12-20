"""The end-to-end stack, set up the way a person would set up their own.

scripts/e2e.sh starts tests/e2e/compose.yml and points E2E_ENV_FILE at its
generated secrets. These fixtures then, over each service's own API:

- Health Assistant: the first-run setup (a system admin and a tenant), the default
  catalog, a Manager account for phr-sync (admins must enrol MFA; phr-sync cannot
  sign in with it) and the patient the records belong to;
- YourPHR: an account, its consent, and an upload of data/alex-sample.json, waited on
  until the import has finished;

and run phr-sync (`docker compose run --rm phr-sync once`) as many times as a test asks.

test_clients.py checks phr-sync's API clients call by call, on a patient of their own;
test_e2e.py checks each sync step on the synthetic record's patient.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from phr_sync.clients import HealthAssistant, YourPHR

HERE = Path(__file__).resolve().parent
BUNDLE = HERE / "data" / "alex-sample.json"
HA_URL = f"http://127.0.0.1:{os.environ.get('E2E_HA_PORT', '18000')}"
HA_HOST = "health.e2e.test"
YOURPHR_URL = f"http://127.0.0.1:{os.environ.get('E2E_YOURPHR_PORT', '18080')}"

ADMIN = ("admin@example.com", "e2e-admin-password")
SYNC = ("sync@example.com", "e2e-sync-password")
YOURPHR = ("alex", "e2e-yourphr-password")


def _env_file() -> Path:
    path = os.environ.get("E2E_ENV_FILE")
    if not path:
        pytest.skip("the end-to-end stack is not up: run `mise run e2e`")
    return Path(path)


def _secrets(env_file: Path) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in env_file.read_text().splitlines() if "=" in line)
    return {k: v for k, v in pairs}


def _ok(r: httpx.Response, what: str) -> httpx.Response:
    assert r.status_code < 400, f"{what}: HTTP {r.status_code} {r.text[:500]}"
    return r


# ---- Health Assistant -----------------------------------------------------------


def _ha_http(token: str = "") -> httpx.Client:
    headers = {"Host": HA_HOST, "X-Forwarded-Proto": "https"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(base_url=f"{HA_URL}/api/v1", headers=headers, timeout=120)


def _set_up_health_assistant(setup_token: str) -> tuple[str, str]:
    """The first-run setup, the catalog, phr-sync's Manager and the patient. Returns
    the patient id and the admin's access token (the admin cannot sign in again
    without MFA)."""
    with _ha_http() as anon:
        r = _ok(
            anon.post(
                "/auth/setup",
                json={
                    "email": ADMIN[0],
                    "password": ADMIN[1],
                    "full_name": "E2E Admin",
                    "tenant_name": "E2E",
                    "setup_token": setup_token,
                },
            ),
            "Health Assistant setup",
        )
    with _ha_http(r.json()["access_token"]) as admin:
        # Clinical writes are refused until a catalog is installed.
        _ok(admin.post("/admin/seed-sources/install-default"), "install the default catalog")
        user = _ok(
            admin.post("/users", json={"email": SYNC[0], "password": SYNC[1], "full_name": "Sync"}),
            "create phr-sync's account",
        ).json()
        # The bundle import is gated on Manager; a role change needs the password again.
        _ok(
            admin.post("/auth/step-up", json={"action": "role_change", "password": ADMIN[1]}),
            "step up for the role change",
        )
        _ok(admin.put(f"/users/{user['id']}", params={"role": "MANAGER"}), "make it a Manager")
        patient = _ok(
            admin.post(
                "/patients",
                json={"name": {"given": ["Alex"], "family": "Sample"}, "birth_date": "1980-04-02"},
            ),
            "create the patient",
        ).json()
    return str(patient["id"]), str(r.json()["access_token"])


# ---- YourPHR --------------------------------------------------------------------


def _set_up_yourphr() -> int:
    """An account with the synthetic record uploaded and imported. Returns how many
    resources its export holds."""
    expected = len(json.loads(BUNDLE.read_text())["entry"])
    with httpx.Client(base_url=f"{YOURPHR_URL}/api", timeout=60) as http:
        user, password = YOURPHR
        _ok(http.post("/auth/signup", json={"username": user, "password": password}), "signup")
        token = _ok(
            http.post("/auth/signin", json={"username": user, "password": password}), "signin"
        ).json()["data"]
        http.headers["Authorization"] = f"Bearer {token}"
        _ok(http.post("/secure/account/legal-consent/grant"), "consent")
        source = _ok(
            http.post(
                "/secure/source/manual",
                files={"file": (BUNDLE.name, BUNDLE.read_bytes(), "application/json")},
            ),
            "upload",
        ).json()["source"]["id"]
        # The upload answers 202 and imports in the background.
        deadline = time.monotonic() + 120
        while True:
            entries = _ok(http.get(f"/secure/source/{source}/export"), "export").json()
            count = len(entries.get("entry") or [])
            if count >= expected or time.monotonic() > deadline:
                return count
            time.sleep(1)


# ---- phr-sync -------------------------------------------------------------------


@dataclass
class Stack:
    env_file: Path
    patient_id: str
    admin_token: str

    def sync(self, *args: str) -> subprocess.CompletedProcess[str]:
        """One `phr-sync once [args]`, with the accounts the fixtures made."""
        accounts = {
            "PHR_SYNC_YOURPHR_USERNAME": YOURPHR[0],
            "PHR_SYNC_YOURPHR_PASSWORD": YOURPHR[1],
            "PHR_SYNC_HA_USERNAME": SYNC[0],
            "PHR_SYNC_HA_PASSWORD": SYNC[1],
            "PHR_SYNC_HA_PATIENT_ID": self.patient_id,
        }
        flags = [arg for k, v in accounts.items() for arg in ("-e", f"{k}={v}")]
        return subprocess.run(
            [
                *("docker", "compose", "-f", str(HERE / "compose.yml")),
                *("--env-file", str(self.env_file), "--profile", "sync"),
                *("run", "--rm", "--no-deps", *flags, "phr-sync", "once", *args),
            ],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )

    def health_assistant(self) -> HealthAssistant:
        """phr-sync's own client, signed in as phr-sync, to read back what arrived."""
        ha = HealthAssistant(HA_URL, host=HA_HOST)
        ha.sign_in(*SYNC)
        return ha

    def health_assistant_admin(self) -> HealthAssistant:
        """phr-sync's client with the admin's token (deletes need an admin)."""
        return HealthAssistant(HA_URL, host=HA_HOST, token=self.admin_token)

    def yourphr(self) -> YourPHR:
        """phr-sync's YourPHR client, signed in as the record's owner."""
        yourphr = YourPHR(YOURPHR_URL)
        yourphr.sign_in(*YOURPHR)
        return yourphr


@pytest.fixture(scope="session")
def stack() -> Stack:
    # Nothing to tear down here: scripts/e2e.sh removes the whole stack afterwards.
    env_file = _env_file()
    patient_id, admin_token = _set_up_health_assistant(_secrets(env_file)["HA_SETUP_TOKEN"])
    imported = _set_up_yourphr()
    assert imported == len(json.loads(BUNDLE.read_text())["entry"]), "YourPHR import"
    return Stack(env_file, patient_id, admin_token)


@pytest.fixture(scope="session")
def ha(stack: Stack) -> Iterator[HealthAssistant]:
    client = stack.health_assistant()
    yield client
    client.close()


@pytest.fixture(scope="session")
def yourphr(stack: Stack) -> Iterator[YourPHR]:
    client = stack.yourphr()
    yield client
    client.close()
