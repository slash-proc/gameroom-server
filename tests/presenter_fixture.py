"""Certificate client shared by the test publisher and generated media fixtures."""
import base64
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
from cryptography.x509.oid import NameOID


def enrollment_request(token):
    key = MLDSA87PrivateKey.generate()
    request = (x509.CertificateSigningRequestBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test presenter")]))
               .sign(key, None))
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode("ascii")
    return {"enrollment_token": token, "csr_pem": request.public_bytes(serialization.Encoding.PEM).decode("ascii")}, pem


def local_device(hub, origin, invitation=None, name="Test presenter"):
    invitation = invitation or hub.issue_enrollment(name)
    body, key = enrollment_request(invitation["enrollment_token"])
    return hub.enroll(body["enrollment_token"], body["csr_pem"], origin=hub.public_url or origin) | {"private_key_pem": key}


async def require_json(session, url, body, tls):
    async with session.post(url, json=body, ssl=tls, allow_redirects=False) as response:
        result = await response.json()
        if response.status >= 300:
            raise ValueError(f"{result.get('message', 'Presenter request failed')} (HTTP {response.status})")
        return result


async def enroll(origin, tls, token):
    body, key = enrollment_request(token)
    async with ClientSession(timeout=ClientTimeout(total=15)) as session:
        device = await require_json(session, origin + "/api/devices", body, tls)
    return device | {"private_key_pem": key}


async def grant_headers(uri, tls, device):
    parsed = urlsplit(uri)
    origin = f"https://{parsed.netloc}"
    leaf = x509.load_pem_x509_certificate(device["certificate_pem"].encode("ascii"))
    key = serialization.load_pem_private_key(device["private_key_pem"].encode("ascii"), password=None)
    async with ClientSession(timeout=ClientTimeout(total=15)) as session:
        challenge = await require_json(session, origin + "/api/presenter/auth/challenge", {
            "device_id": device["device_id"], "certificate_fingerprint": leaf.fingerprint(hashes.SHA256()).hex(),
            "path": parsed.path,
        }, tls)
        encoded = challenge["signing_input"]
        signed = key.sign(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        grant = await require_json(session, origin + "/api/presenter/auth/prove", {
            "challenge_id": challenge["challenge_id"], "signature": base64.urlsafe_b64encode(signed).rstrip(b"=").decode(),
        }, tls)
    return {"Authorization": f'GameroomGrantV1 {grant["upgrade_token"]}'}
