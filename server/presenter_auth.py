"""Certificate issuance and one-use presenter WebSocket grants."""
import base64
import calendar
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
import secrets
import time

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .control import ApiError


PROOF_LIFETIME = 30
PROOF_LIMIT = 4096
ROOM_PATH = re.compile(r"/ingest/[A-Za-z0-9_-]{1,32}")
DEVICE_ID = re.compile(r"[a-f0-9]{32}")
HEX_DIGEST = re.compile(r"[a-f0-9]{64}")
BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
SIGNATURE_BYTES = 4627
DEFAULT_VALIDITY = {"value": 5, "unit": "years"}
VALIDITY_ENV = "PRESENTER_CERT_MAX_VALIDITY"
VALIDITY_TEXT = re.compile(r"([1-9][0-9]{0,9})\s+(minute|hour|day|week|month|year)s?")


def b64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def add_months(date, months):
    year, month = divmod(date.year * 12 + date.month - 1 + months, 12)
    return date.replace(year=year, month=month + 1,
                        day=min(date.day, calendar.monthrange(year, month + 1)[1]))


def validity_expiry(now, validity):
    value = validity.get("value") if isinstance(validity, dict) else None
    unit = validity.get("unit") if isinstance(validity, dict) else None
    if type(value) is not int or value < 1:
        raise ValueError("Choose a positive whole-number certificate lifetime")
    if unit in ("months", "years"):
        return add_months(now, value * (12 if unit == "years" else 1))
    if unit in ("minutes", "hours", "days", "weeks"):
        return now + timedelta(**{unit: value})
    raise ValueError("Choose minutes, hours, days, weeks, months, or years")


def certificate_expiry(now, validity, maximum=DEFAULT_VALIDITY):
    try:
        return min(validity_expiry(now, DEFAULT_VALIDITY if validity is None else validity),
                   validity_expiry(now, maximum))
    except (ValueError, OverflowError):
        raise ApiError(400, "invalid_validity", "Choose a valid certificate lifetime") from None


def configured_maximum():
    raw = os.environ.get(VALIDITY_ENV, "").strip()
    if not raw:
        return DEFAULT_VALIDITY.copy()
    match = VALIDITY_TEXT.fullmatch(raw)
    if match:
        policy = {"value": int(match[1]), "unit": match[2] + "s"}
        try:
            validity_expiry(datetime.now(timezone.utc), policy)
            return policy
        except (ValueError, OverflowError):
            pass
    raise ValueError(f"{VALIDITY_ENV} must be a positive duration such as '90 days' or '5 years'")


def common_name(value):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, value)])


def key_usage(ca):
    return x509.KeyUsage(digital_signature=not ca, content_commitment=False, key_encipherment=False,
                         data_encipherment=False, key_agreement=False, key_cert_sign=ca, crl_sign=ca,
                         encipher_only=False, decipher_only=False)


def certificate_bytes(certificate):
    return certificate.public_bytes(serialization.Encoding.PEM)


class PresenterAuth:
    def __init__(self, hub):
        self.hub = hub
        self.max_validity = configured_maximum()
        self.ca_path = hub.directory / "presenter-ca.pem"
        self.challenges = {}
        self.grants = {}

    def enrollment_policy(self):
        now = datetime.now(timezone.utc)
        default = min((DEFAULT_VALIDITY, self.max_validity), key=lambda period: validity_expiry(now, period))
        return {"default_validity": default, "max_validity": self.max_validity}

    def issuer(self, now, expiry):
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey

        if self.ca_path.exists():
            saved = self.ca_path.read_bytes()
            ca = x509.load_pem_x509_certificate(saved)
            if ca.not_valid_after_utc >= expiry:
                # The certificate and its private key are one atomic file.
                private_pem = saved.split(b"-----END CERTIFICATE-----\n", 1)[1]
                return ca, serialization.load_pem_private_key(private_pem, password=None)
        private_key = MLDSA87PrivateKey.generate()
        name = common_name("Gameroom presenter CA")
        # Leave room to issue another long-lived certificate without rotating
        # the issuer as soon as the next enrollment arrives.
        latest = datetime.max.replace(tzinfo=timezone.utc, microsecond=0)
        renewal = min(timedelta(days=365), latest - expiry)
        issuer_expiry = max(add_months(now, 120), expiry + renewal)
        ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
              .public_key(private_key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now - timedelta(minutes=5)).not_valid_after(issuer_expiry)
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .add_extension(key_usage(ca=True), critical=True)
              .sign(private_key, None))
        private_pem = private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        self.hub.write_private(self.ca_path, (certificate_bytes(ca) + private_pem).decode("ascii"))
        return ca, private_key

    def issue(self, device_id, csr_pem, validity):
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PublicKey

        now = datetime.now(timezone.utc).replace(microsecond=0)
        expiry = certificate_expiry(now, validity, self.max_validity)
        invalid = ApiError(400, "invalid_csr", "Submit a signed ML-DSA-87 certificate request")
        if not isinstance(csr_pem, str) or not 1 <= len(csr_pem) <= 16_384:
            raise invalid
        try:
            csr = x509.load_pem_x509_csr(csr_pem.encode("ascii"))
            key = csr.public_key()
            if not isinstance(key, MLDSA87PublicKey) or not csr.is_signature_valid:
                raise invalid
        except (ValueError, UnsupportedAlgorithm):
            raise invalid from None
        ca, private_key = self.issuer(now, expiry)
        leaf = (x509.CertificateBuilder().subject_name(common_name(device_id)).issuer_name(ca.subject)
                .public_key(key).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5)).not_valid_after(expiry)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(key_usage(ca=False), critical=True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
                .sign(private_key, None))
        certificate = {"certificate_pem": certificate_bytes(leaf).decode("ascii"),
                       "certificate_fingerprint": leaf.fingerprint(hashes.SHA256()).hex(),
                       "expires_at": int(expiry.timestamp())}
        return certificate, certificate_bytes(ca).decode("ascii")

    @staticmethod
    def check(device):
        if not device or device.get("revoked"):
            raise ApiError(401, "credential_revoked", "Pair this presenter again")
        if "certificate_pem" not in device or (device.get("discord_user_id") and device.get("name_locked")):
            raise ApiError(401, "pairing_required", "Pair this presenter again")
        if device["expires_at"] <= time.time():
            raise ApiError(401, "credential_expired", "Pair this presenter again")
        return device

    @staticmethod
    def expire(records, now):
        for key in [key for key, record in records.items() if record["expires_at"] <= now]:
            del records[key]

    def reserve(self, records):
        now = int(time.time())
        self.expire(records, now)
        if len(records) >= PROOF_LIMIT:
            raise ApiError(429, "proof_limit", "Try connecting again shortly")
        return now + PROOF_LIFETIME

    def challenge(self, body, origin):
        device_id, fingerprint, path = (body.get(key) for key in ("device_id", "certificate_fingerprint", "path"))
        if (
            not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id)
            or not isinstance(fingerprint, str) or not HEX_DIGEST.fullmatch(fingerprint)
            or not isinstance(path, str) or (path != "/control" and not ROOM_PATH.fullmatch(path))
        ):
            raise ApiError(400, "invalid_challenge", "Choose a presenter WebSocket route")
        device = self.check(self.hub.devices.get(device_id))
        if device["certificate_fingerprint"] != fingerprint or device.get("credential_origin", origin) != origin:
            raise ApiError(401, "pairing_required", "Pair this presenter again")
        expires_at = self.reserve(self.challenges)
        identifier = secrets.token_urlsafe(24)
        signing_input = json.dumps(
            ["gameroom-presenter-v1", origin, device_id, fingerprint,
             "GET", path, identifier, expires_at], separators=(",", ":"), ensure_ascii=True).encode("ascii")
        self.challenges[identifier] = {
            "device": device, "path": path, "origin": origin, "signing_input": signing_input, "expires_at": expires_at,
        }
        return {"challenge_id": identifier, "signing_input": b64url(signing_input), "expires_at": expires_at}

    def prove(self, body, origin):
        identifier, encoded = body.get("challenge_id"), body.get("signature")
        error = ApiError(401, "invalid_challenge", "Request a fresh connection challenge")
        if (
            not isinstance(identifier, str) or len(identifier) != 32
            or not isinstance(encoded, str) or len(encoded) != (SIGNATURE_BYTES * 8 + 5) // 6
            or not BASE64URL.fullmatch(encoded)
        ):
            raise error
        challenge = self.challenges.pop(identifier, None)
        if not challenge or challenge["expires_at"] <= time.time() or challenge["origin"] != origin:
            raise error
        device = self.check(challenge["device"])
        signature = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        cert = x509.load_pem_x509_certificate(device["certificate_pem"].encode("ascii"))
        try:
            cert.public_key().verify(signature, challenge["signing_input"])
        except InvalidSignature:
            raise error from None
        expires_at = self.reserve(self.grants)
        token = secrets.token_urlsafe(32)
        self.grants[hashlib.sha256(token.encode()).digest()] = {
            "device": device, "path": challenge["path"], "origin": origin, "expires_at": expires_at,
        }
        return {"upgrade_token": token, "expires_at": expires_at}

    def consume(self, token, method, path, origin):
        error = ApiError(401, "invalid_grant", "Request a fresh connection grant")
        if len(token) != 43 or not BASE64URL.fullmatch(token):
            raise error
        grant = self.grants.pop(hashlib.sha256(token.encode()).digest(), None)
        if (not grant or grant["expires_at"] <= time.time() or method != "GET"
                or path != grant["path"] or origin != grant["origin"]):
            raise error
        return self.check(grant["device"])
