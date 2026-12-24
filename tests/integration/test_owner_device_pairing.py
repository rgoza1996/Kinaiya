"""Owner device pairing over the real Session app and credential files (#763)."""

import concurrent.futures
import hashlib
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from packages.contracts import owner_devices as contracts
from services.common.auth import Auth, load_or_create_tokens, rotate_owner_token
from services.common.owner_devices import MAX_PAIRING_ATTEMPTS, OwnerDevices
from services.common.owner_signin import LocalOwnerSignInBroker, LocalSignInError
from services.launcher import pair_device
from services.session.api import create_app
from services.session.store import Store

ORIGIN = "http://127.0.0.1:8780"
PAIRINGS, DEVICES = "/v1/owner/pairings", "/v1/owner/devices"


@pytest.fixture
def host(tmp_path):
    data = tmp_path / "data"
    tokens = load_or_create_tokens(data)
    now = [1_000_000.0]
    store = Store(tmp_path / "journal.sqlite")
    auth = Auth(tokens, (ORIGIN,), session_clock=lambda: now[0])
    with TestClient(create_app(store, auth), base_url="https://host.invalid") as client:
        yield SimpleNamespace(
            data=data,
            tokens=tokens,
            now=now,
            client=client,
            owner={"Authorization": "Bearer " + tokens["owner"]},
            devices=OwnerDevices(data, clock=lambda: now[0]),
        )
    store.close()


def code(host):
    response = host.client.post(PAIRINGS, json={}, headers=host.owner)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()["pairing_code"]


def redeem(host, value, name="Phone", **kwargs):
    return host.client.post(
        PAIRINGS + "/redeem", json={"code": value, "device_name": name}, **kwargs
    )


def paired(host, name="Phone"):
    response = redeem(host, code(host), name)
    assert response.status_code == 200, response.text
    return response.json()


def bearer(session):
    return {"Authorization": "Bearer " + session["session_token"]}


def renew(host, issued):
    return host.client.post(DEVICES + "/renew", json={"refresh_token": issued["refresh_token"]})


def sessions_status(host, session):
    """An ordinary owner route, not one of the pairing routes."""
    return host.client.get("/v1/sessions", headers=bearer(session)).status_code


def test_phone_pairs_once_and_renews_without_ever_seeing_the_owner_token(host):
    pending = code(host)
    issued = redeem(host, " " + pending.lower().replace("-", " ") + " ").json()
    assert host.tokens["owner"] not in json.dumps(issued)
    # No web host has ever run here, so there is no launch handoff to depend on.
    assert not (host.data / "local-owner-handoff.json").exists()
    assert sessions_status(host, issued) == 200

    # Later launches: the first session has expired, the device has not.
    host.now[0] += 9 * 3600
    assert sessions_status(host, issued) == 401
    renewed = renew(host, issued)
    assert renewed.status_code == 200
    assert renewed.json()["device_id"] == issued["device_id"]
    assert "refresh_token" not in renewed.json()
    assert sessions_status(host, renewed.json()) == 200

    # Only digests are stored, privately.
    for name in ("device-refresh-tokens.json", "local-owner-sessions.json"):
        path = host.data / name
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        raw = path.read_text()
        assert issued["refresh_token"] not in raw
        assert issued["session_token"] not in raw


def test_code_is_single_use_replaceable_and_expiring(host):
    first, second = code(host), code(host)
    assert redeem(host, first).status_code == 403
    assert redeem(host, second).status_code == 200
    assert redeem(host, second).status_code == 403

    late = code(host)
    assert late not in (host.data / "owner-pairing-code.json").read_text()
    host.now[0] += 300
    refused = redeem(host, late)
    assert (refused.status_code, refused.json()["code"]) == (403, "LocalSignInDenied")


def test_guessing_locks_the_code_and_survives_a_host_restart(host):
    pending = code(host)
    for _ in range(MAX_PAIRING_ATTEMPTS - 1):
        assert redeem(host, "2222-2222").status_code == 403
    restarted = OwnerDevices(host.data, clock=lambda: host.now[0])
    with pytest.raises(LocalSignInError):
        restarted.redeem("2222-2222", "Attacker")
    assert redeem(host, pending).status_code == 403


def test_concurrent_redemption_issues_one_device(host):
    pending = code(host)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: redeem(host, pending).status_code, range(8)))
    assert sorted(results) == [200] + [403] * 7
    assert len(host.devices.list()) == 1


def test_revoking_one_device_stops_its_live_session_only(host):
    phone, tablet = paired(host, "Phone"), paired(host, "Tablet")
    listed = host.client.get(DEVICES, headers=bearer(tablet)).json()["devices"]
    assert {d["device_name"] for d in listed} == {"Phone", "Tablet"}
    assert phone["refresh_token"] not in json.dumps(listed)

    url = f"{DEVICES}/{phone['device_id']}/revoke"
    for _ in range(2):  # idempotent
        remaining = host.client.post(url, json={}, headers=bearer(tablet)).json()["devices"]
        assert [d["device_name"] for d in remaining] == ["Tablet"]
    assert sessions_status(host, phone) == 401
    assert (renew(host, phone).status_code, renew(host, phone).json()["code"]) == (
        403,
        "LocalSignInDenied",
    )
    assert sessions_status(host, tablet) == 200


def test_rotation_revokes_every_device_session_and_pending_code(host):
    phone, pending = paired(host), code(host)
    rotate_owner_token(host.data)
    assert sessions_status(host, phone) == 401
    assert renew(host, phone).status_code in (401, 403)
    assert redeem(host, pending).status_code == 403


def test_web_restart_keeps_phones_signed_in_and_ends_browser_sessions(host):
    phone = paired(host)
    broker = LocalOwnerSignInBroker(host.data, allowed_origins=(ORIGIN,), clock=lambda: host.now[0])
    trusted = {"client_host": "127.0.0.1", "origin": ORIGIN}
    cookie = broker.seal_initial_launch_cookie(**trusted).split(";")[0].split("=", 1)[1]
    browser = broker.consume_handoff(cookie_seal=cookie, csrf_header="1", **trusted)
    assert sessions_status(host, phone) == sessions_status(host, browser) == 200

    broker.rotate_host_generation()
    assert sessions_status(host, phone) == 200
    assert sessions_status(host, browser) == 401
    # Browsers paired by the launch handoff are listed and revocable too.
    again = broker.refresh_session(
        refresh_token=browser["refresh_token"], csrf_header="1", **trusted
    )
    assert again["device_id"] == browser["device_id"]
    assert sessions_status(host, again) == 200
    host.devices.revoke(browser["device_id"])
    assert sessions_status(host, again) == 401


def test_frequent_app_restarts_do_not_evict_other_devices(host):
    tablet, phone = paired(host, "Tablet"), paired(host, "Phone")
    for _ in range(40):
        latest = renew(host, phone).json()
    assert sessions_status(host, tablet) == sessions_status(host, latest) == 200


def test_boundaries_refuse_wrong_authority_origin_and_cleartext(host):
    pending = code(host)
    agent = {"Authorization": "Bearer " + host.tokens["agent"]}
    assert host.client.post(PAIRINGS, json={}).status_code == 401
    for method, path in (("POST", PAIRINGS), ("GET", DEVICES)):
        body = {"json": {}} if method == "POST" else {}
        assert host.client.request(method, path, headers=agent, **body).status_code == 403
    evil = {"Origin": "https://evil.invalid"}
    assert redeem(host, pending, headers=evil).status_code == 403
    assert redeem(host, pending, headers=host.owner).status_code == 401
    cleartext = host.client.post(
        "http://host.invalid" + PAIRINGS + "/redeem", json={"code": pending, "device_name": "x"}
    )
    assert cleartext.status_code == 403
    for bad in ({"code": pending}, {"code": "x" * 33, "device_name": "p"}, {"code": 1}):
        invalid = host.client.post(PAIRINGS + "/redeem", json=bad)
        assert invalid.status_code == 422
        assert pending not in invalid.text
    # None of the refused requests consumed the code.
    assert redeem(host, pending).status_code == 200


def test_damaged_storage_is_reported_and_left_in_place(host):
    phone = paired(host)
    path = host.data / "device-refresh-tokens.json"
    path.write_text("not json")
    assert sessions_status(host, phone) == 401
    response = redeem(host, code(host))
    assert (response.status_code, response.json()["code"]) == (503, "StorageUnavailable")
    assert path.read_text() == "not json"


def test_full_device_store_with_escaped_names_stays_readable(host):
    for _ in range(52):
        last = paired(host, "\U0001f4f1" * 60)
    assert len(host.devices.list()) == 50
    assert sessions_status(host, last) == 200


def test_cli_pair_prints_only_the_code_and_never_creates_credentials(host, capsys):
    pair_device(SimpleNamespace(data_dir=host.data, json=True))
    printed = capsys.readouterr().out
    assert all(value not in printed for value in host.tokens.values())
    host.now[0] = json.loads(printed)["expires_at"] - 1
    assert redeem(host, json.loads(printed)["pairing_code"]).status_code == 200

    missing = host.data.parent / "elsewhere"
    with pytest.raises(SystemExit, match="No host credentials"):
        pair_device(SimpleNamespace(data_dir=missing, json=False))
    assert not missing.exists()


# Published 1.0 wire schemas: a change here is a contract change (#763).
SCHEMA_SHA256 = {
    "OwnerPairingIssued": "b3cc0ad247829315c0ef84c06c56ba8532cf1778a7aca763e29d8f2732627016",
    "OwnerPairingRedeem": "615118b3bbf674d11df033f641e701d1cb7cc22c465742a3ee6ff020c00f0c4c",
    "OwnerDeviceRenew": "c1a76c366fef09a0b2cf94219a7b692ffc8c8f7e7da8cb93559fa4092fe04f8c",
    "OwnerDeviceSession": "5bf546ccf35798a203ad9b509f8a8ceeac3dca29edba7a9255aaa9b0223fb59d",
    "OwnerDeviceIssued": "9fd3c7c83763b199850187567aee172a55e3c47816c0aab617deeb894c14ccbd",
    "OwnerDevice": "a1e37571c24b0e544b88437b9aa5329c3d5d7801eb892bd66ddf8e21d846b686",
    "OwnerDevicePage": "a64c0201a16c22e1681c70117a0ded6c37d1ad138d83a0e2ab861d9fa282ebdd",
}


@pytest.mark.parametrize("name", SCHEMA_SHA256)
def test_published_schemas_match_the_contracts(name):
    path = Path(__file__).resolve().parents[2] / "packages/contracts/schemas" / f"{name}.json"
    assert json.loads(path.read_bytes()) == getattr(contracts, name).model_json_schema()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == SCHEMA_SHA256[name]
