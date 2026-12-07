import base64
import json
import os
import random
import string
from datetime import date, datetime, timezone

import pytest

from lattice import ed25519
from lattice import licensing as L
from lattice.licensing import COMMUNITY, issue_license, load_license, verify_license
from lattice.metering import UsageMeter

SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
PUB = ed25519.public_key(SEED)
DAY = date(2026, 12, 7)


def issue(**kw):
    kw.setdefault("customer", "Acme Ltd")
    kw.setdefault("plan", "team")
    kw.setdefault("days", 365)
    kw.setdefault("today", DAY)
    return issue_license(SEED, **kw)


# ---- the signature code itself -------------------------------------------------------------------
def test_rfc8032_test_vector_1():
    assert PUB.hex() == "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    sig = ed25519.sign(SEED, b"")
    assert sig.hex() == ("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701c"
                         "f9b46bd25bf5f0595bbe24655141438e7a100b")
    assert ed25519.verify(PUB, b"", sig)


def test_matches_the_cryptography_library():
    ed = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    ser = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    for n in range(4):
        seed, msg = os.urandom(32), os.urandom(n * 31)
        key = ed.Ed25519PrivateKey.from_private_bytes(seed)
        assert key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw) == ed25519.public_key(seed)
        assert key.sign(msg) == ed25519.sign(seed, msg)


def test_verify_rejects_bad_signatures_and_never_raises():
    sig = ed25519.sign(SEED, b"hello")
    assert ed25519.verify(PUB, b"hello", sig)
    assert not ed25519.verify(PUB, b"hellp", sig)
    assert not ed25519.verify(PUB, b"hello", sig[:-1] + bytes([sig[-1] ^ 1]))
    assert not ed25519.verify(ed25519.public_key(b"\x01" * 32), b"hello", sig)
    for junk in [(b"", b"", b""), (PUB, b"x", b"\x00" * 64), (b"\xff" * 32, b"x", sig), (PUB, b"x", b"\xff" * 64), (None, b"x", sig)]:
        assert ed25519.verify(*junk) is False


# ---- licenses -------------------------------------------------------------------------------------
def test_issue_and_verify_roundtrip():
    lic = verify_license(issue(max_tenants=5, monthly_tasks=5000, features=["jobs", "external"]), PUB, DAY)
    assert lic.valid and lic.reason == "ok" and lic.customer == "Acme Ltd" and lic.plan == "team"
    assert lic.limits.max_tenants == 5 and lic.limits.monthly_tasks == 5000
    assert lic.allows("external") and lic.allows("jobs") and not lic.allows("audit")
    assert lic.expires == "2027-12-07" and lic.days_left(DAY) == 365


def test_unlimited_tasks_and_hex_public_key():
    lic = verify_license(issue(monthly_tasks=None), PUB.hex(), DAY)
    assert lic.valid and lic.limits.monthly_tasks is None


@pytest.mark.parametrize("text", [None, "", "   ", "garbage", "LATTICE1.a.b", "LATTICE1.a.b.c", "LATTICE2.YQ.YQ", "..", "LATTICE1..", "\x00\x01"])
def test_garbage_is_community_and_never_raises(text):
    lic = verify_license(text, PUB, DAY)
    assert not lic.valid and lic.limits == COMMUNITY and lic.reason


def test_random_text_never_raises():
    rng = random.Random(1)
    for _ in range(300):
        text = "".join(rng.choice(string.printable) for _ in range(rng.randint(0, 200)))
        assert not verify_license(text, PUB, DAY).valid
        assert not verify_license(f"LATTICE1.{text}.{text}", PUB, DAY).valid


def test_without_a_vendor_key_nothing_verifies():
    lic = verify_license(issue(), None, DAY)
    assert not lic.valid and "public key" in lic.reason
    assert not verify_license(issue(), "not-hex", DAY).valid
    assert not verify_license(issue(), b"short", DAY).valid


def test_a_license_from_someone_elses_key_is_refused():
    other = ed25519.public_key(b"\x07" * 32)
    lic = verify_license(issue(), other, DAY)
    assert not lic.valid and "signature" in lic.reason


def test_editing_the_payload_breaks_the_signature():
    parts = issue(max_tenants=1).split(".")
    data = json.loads(base64.urlsafe_b64decode(parts[1] + "=="))
    data["limits"]["max_tenants"] = 999
    forged = base64.urlsafe_b64encode(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).rstrip(b"=").decode()
    lic = verify_license(f"{parts[0]}.{forged}.{parts[2]}", PUB, DAY)
    assert not lic.valid and lic.limits == COMMUNITY and "signature" in lic.reason


def test_expiry_is_inclusive_and_expired_falls_back_to_community():
    key = issue(days=10)
    assert verify_license(key, PUB, date(2026, 12, 17)).valid        # last day
    lic = verify_license(key, PUB, date(2026, 12, 18))
    assert not lic.valid and "expired" in lic.reason and lic.limits == COMMUNITY


def test_line_wrapped_or_padded_text_still_verifies():
    key = issue()
    wrapped = "\n".join(key[i:i + 40] for i in range(0, len(key), 40))
    assert verify_license("  " + wrapped + "\n", PUB, DAY).valid


def _signed(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    enc = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    return f"LATTICE1.{enc(raw)}.{enc(ed25519.sign(SEED, raw))}"


BASE = {"v": 1, "license_id": "x", "customer": "c", "plan": "p", "issued": "2026-12-01", "expires": "2027-12-01",
        "limits": {"max_tenants": 2, "monthly_tasks": 10, "features": ["a"]}}


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(v=2), lambda d: d.update(license_id=""), lambda d: d.pop("customer"), lambda d: d.update(plan=5),
    lambda d: d.update(expires="soon"), lambda d: d.update(issued="2028-01-01"),
    lambda d: d["limits"].update(max_tenants=0), lambda d: d["limits"].update(max_tenants=True),
    lambda d: d["limits"].update(max_tenants=10**9), lambda d: d["limits"].update(monthly_tasks=-1),
    lambda d: d["limits"].update(monthly_tasks="many"), lambda d: d["limits"].update(features="all"),
    lambda d: d["limits"].update(features=[1]), lambda d: d["limits"].update(features=["f"] * 51), lambda d: d.update(limits=[]),
])
def test_validly_signed_but_malformed_licenses_are_refused(mutate):
    data = json.loads(json.dumps(BASE))
    mutate(data)
    assert not verify_license(_signed(data), PUB, DAY).valid


def test_the_well_formed_base_license_is_accepted():
    assert verify_license(_signed(BASE), PUB, DAY).valid


def test_issue_refuses_bad_input():
    for kw in ({"days": 0}, {"customer": " "}, {"plan": ""}, {"max_tenants": 0}, {"monthly_tasks": -5}, {"features": [""]}):
        with pytest.raises(ValueError):
            issue(**kw)


def test_load_license_from_env_text_and_file(tmp_path, monkeypatch):
    key = issue()
    monkeypatch.delenv("LATTICE_LICENSE", raising=False)
    monkeypatch.delenv("LATTICE_LICENSE_FILE", raising=False)
    assert not load_license(PUB, DAY).valid
    monkeypatch.setenv("LATTICE_LICENSE", key)
    assert load_license(PUB, DAY).valid
    monkeypatch.delenv("LATTICE_LICENSE")
    f = tmp_path / "license.txt"
    f.write_text(key)
    monkeypatch.setenv("LATTICE_LICENSE_FILE", str(f))
    assert load_license(PUB, DAY).valid
    monkeypatch.setenv("LATTICE_LICENSE_FILE", str(tmp_path / "missing.txt"))
    assert "could not be read" in load_license(PUB, DAY).reason


# ---- the vendor command line ------------------------------------------------------------------------
def test_cli_keygen_issue_verify_and_overwrite_protection(tmp_path, capsys):
    priv = tmp_path / "vendor.key"
    assert L.main(["keygen", "--out", str(priv)]) == 0
    out = capsys.readouterr().out
    seed = bytes.fromhex(priv.read_text().strip())
    assert ed25519.public_key(seed).hex() in out and seed.hex() not in out        # the private key is never printed
    assert L.main(["keygen", "--out", str(priv)]) == 2                              # refuses to overwrite
    capsys.readouterr()

    assert L.main(["issue", "--key", str(priv), "--customer", "Acme", "--plan", "team", "--days", "30",
                   "--max-tenants", "3", "--monthly-tasks", "100", "--feature", "jobs"]) == 0
    key = capsys.readouterr().out.strip()
    f = tmp_path / "license.txt"
    f.write_text(key)
    assert L.main(["verify", "--license-file", str(f), "--public-key", ed25519.public_key(seed).hex()]) == 0
    assert "status: valid" in capsys.readouterr().out
    assert L.main(["verify", "--license-file", str(f), "--public-key", PUB.hex()]) == 1       # wrong vendor key
    assert L.main(["issue", "--key", str(tmp_path / "nope.key"), "--customer", "A", "--plan", "p", "--days", "1"]) == 2
