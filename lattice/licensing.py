"""Offline license keys: signed by you, checked on the customer's machine, no network needed.

A license is a small JSON document (customer, plan, expiry, limits) signed with YOUR private key. The product holds
only your public key, so it can verify a license but nobody can mint one from the product.

    LATTICE1.<payload, base64url>.<signature, base64url>

Rules:
  * Fail to community, never crash and never open up: anything wrong with a license (no key, bad text, edited
    payload, wrong signature, expired, malformed limits) gives the COMMUNITY limits, with the reason.
  * Unknown fields are ignored; unknown versions are refused.

HONEST LIMIT: this is licensing, not copy protection. The product is Python source on the customer's machine, so a
determined person can edit the check out. A signed key stops casual sharing and gives a contract something concrete
to point at (customer name, plan, limits, expiry in every audit and usage report). It is not DRM, and it should not be
sold as such. Real enforcement is the contract plus, if you ever need it, a hosted service you control.

Vendor commands (on YOUR computer; never ship the private key):
    python -m lattice.licensing keygen --out vendor-private.key
    python -m lattice.licensing issue --key vendor-private.key --customer "Acme Ltd" --plan team --days 365 \
        --max-tenants 5 --monthly-tasks 5000 --feature external --feature jobs
    python -m lattice.licensing verify --license-file license.txt --public-key <hex>
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from . import ed25519

PREFIX = "LATTICE1"
VENDOR_PUBLIC_KEY_HEX = ""          # paste the public key printed by `keygen` here before you ship
MAX_TENANTS_CAP = 10_000
MAX_FEATURES = 50


@dataclass(frozen=True)
class Limits:
    max_tenants: int
    monthly_tasks: int | None       # None = unlimited
    features: frozenset[str]


# What you get with no (valid) license. These numbers are an EXAMPLE of a free tier: change them to your own.
COMMUNITY = Limits(max_tenants=1, monthly_tasks=100, features=frozenset())


@dataclass(frozen=True)
class License:
    status: str                     # "valid" or "community"
    reason: str                     # why it is community, or "ok"
    limits: Limits
    license_id: str = ""
    customer: str = ""
    plan: str = "community"
    expires: str | None = None

    @property
    def valid(self) -> bool:
        return self.status == "valid"

    def allows(self, feature: str) -> bool:
        return feature in self.limits.features

    def days_left(self, today: date | None = None) -> int | None:
        if not self.expires:
            return None
        return (date.fromisoformat(self.expires) - (today or date.today())).days


def _community(reason: str) -> License:
    return License("community", reason, COMMUNITY)


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _public_key(public_key: bytes | str | None) -> bytes | None:
    if public_key is None:
        public_key = VENDOR_PUBLIC_KEY_HEX
    if isinstance(public_key, str):
        try:
            public_key = bytes.fromhex(public_key.strip())
        except ValueError:
            return None
    return public_key if len(public_key) == 32 else None


def _parse_limits(raw) -> Limits | None:
    if not isinstance(raw, dict):
        return None
    mt, mq, feats = raw.get("max_tenants"), raw.get("monthly_tasks"), raw.get("features", [])
    if not (isinstance(mt, int) and not isinstance(mt, bool) and 1 <= mt <= MAX_TENANTS_CAP):
        return None
    if not (mq is None or (isinstance(mq, int) and not isinstance(mq, bool) and mq >= 0)):
        return None
    if not (isinstance(feats, list) and len(feats) <= MAX_FEATURES and all(isinstance(f, str) and 0 < len(f) <= 64 for f in feats)):
        return None
    return Limits(mt, mq, frozenset(feats))


def verify_license(text: str | None, public_key: bytes | str | None = None, today: date | None = None) -> License:
    """Check a license string. Never raises; any problem returns the community license with the reason."""
    try:
        if not text or not text.strip():
            return _community("no license")
        key = _public_key(public_key)
        if key is None:
            return _community("no vendor public key is configured, so licenses cannot be verified")
        parts = "".join(text.split()).split(".")
        if len(parts) != 3 or parts[0] != PREFIX:
            return _community("not a Lattice license")
        payload, sig = _b64d(parts[1]), _b64d(parts[2])
        if not ed25519.verify(key, payload, sig):
            return _community("the signature does not match (edited, or issued by someone else)")
        data = json.loads(payload.decode("utf-8"))
        if not isinstance(data, dict) or data.get("v") != 1:
            return _community("unsupported license version")
        limits = _parse_limits(data.get("limits"))
        if limits is None:
            return _community("the license limits are malformed")
        for k in ("license_id", "customer", "plan"):
            if not isinstance(data.get(k), str) or not data[k]:
                return _community(f"the license is missing {k}")
        issued, expires = date.fromisoformat(data["issued"]), date.fromisoformat(data["expires"])
        if (today or date.today()) > expires:
            return _community(f"the license expired on {expires.isoformat()}")
        if issued > expires:
            return _community("the license dates are inconsistent")
        return License("valid", "ok", limits, data["license_id"], data["customer"], data["plan"], expires.isoformat())
    except Exception:
        return _community("the license could not be read")


def issue_license(seed: bytes, customer: str, plan: str, days: int, max_tenants: int = 1,
                  monthly_tasks: int | None = None, features: list[str] | tuple[str, ...] = (),
                  today: date | None = None, license_id: str | None = None) -> str:
    """Vendor side: create a signed license string."""
    if days < 1:
        raise ValueError("days must be at least 1")
    start = today or date.today()
    limits = {"max_tenants": max_tenants, "monthly_tasks": monthly_tasks, "features": sorted(set(features))}
    if _parse_limits(limits) is None:
        raise ValueError("invalid limits")
    if not customer.strip() or not plan.strip():
        raise ValueError("customer and plan are required")
    payload = json.dumps({
        "v": 1, "license_id": license_id or secrets.token_hex(6), "customer": customer.strip(), "plan": plan.strip(),
        "issued": start.isoformat(), "expires": (start + timedelta(days=days)).isoformat(), "limits": limits,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"{PREFIX}.{_b64e(payload)}.{_b64e(ed25519.sign(seed, payload))}"


def load_license(public_key: bytes | str | None = None, today: date | None = None) -> License:
    """For the server: the license text comes from LATTICE_LICENSE or the file named by LATTICE_LICENSE_FILE."""
    text = os.environ.get("LATTICE_LICENSE", "")
    path = os.environ.get("LATTICE_LICENSE_FILE", "")
    if not text and path:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError:
            return _community("the license file could not be read")
    return verify_license(text, public_key, today)


# ---- vendor command line ------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lattice.licensing")
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen", help="make your vendor key pair")
    k.add_argument("--out", required=True, help="file to write the PRIVATE key to (keep it secret, never commit it)")
    i = sub.add_parser("issue", help="sign a license for a customer")
    i.add_argument("--key", required=True, help="the private key file from keygen")
    i.add_argument("--customer", required=True)
    i.add_argument("--plan", required=True)
    i.add_argument("--days", type=int, required=True)
    i.add_argument("--max-tenants", type=int, default=1)
    i.add_argument("--monthly-tasks", type=int, default=None, help="omit for unlimited")
    i.add_argument("--feature", action="append", default=[])
    v = sub.add_parser("verify", help="check a license")
    v.add_argument("--license-file", required=True)
    v.add_argument("--public-key", default=None, help="hex; defaults to the key built into the product")
    a = ap.parse_args(argv)

    try:
        if a.cmd == "keygen":
            out = Path(a.out)
            if out.exists():
                print(f"error: {out} already exists; refusing to overwrite a private key", file=sys.stderr)
                return 2
            seed = secrets.token_bytes(32)
            out.write_text(seed.hex() + "\n", encoding="utf-8")
            try:
                os.chmod(out, 0o600)
            except OSError:
                pass
            print(f"private key written to {out}  (SECRET: back it up, never commit or share it)")
            print(f"public key (paste into VENDOR_PUBLIC_KEY_HEX in lattice/licensing.py):\n{ed25519.public_key(seed).hex()}")
        elif a.cmd == "issue":
            seed = bytes.fromhex(Path(a.key).read_text(encoding="utf-8").strip())
            print(issue_license(seed, a.customer, a.plan, a.days, a.max_tenants, a.monthly_tasks, a.feature))
        else:
            lic = verify_license(Path(a.license_file).read_text(encoding="utf-8"), a.public_key)
            print(f"status: {lic.status} ({lic.reason})")
            if lic.valid:
                print(f"customer: {lic.customer}  plan: {lic.plan}  id: {lic.license_id}  expires: {lic.expires} "
                      f"({lic.days_left()} days left)")
                print(f"max tenants: {lic.limits.max_tenants}  monthly tasks: {lic.limits.monthly_tasks or 'unlimited'}  "
                      f"features: {sorted(lic.limits.features) or 'none'}")
            return 0 if lic.valid else 1
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
