"""License keys of the enterprise features.

A key is `<payload>.<signature>`, both base64url without padding. The payload
is JSON, the signature is Ed25519 over the payload bytes.

"""

import base64
import json
from dataclasses import dataclass
from datetime import date

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PUBLIC_KEYS = ["ELnbUaB2xxOtaN47TeG_CvCz0bShye8Uj56GQBk6wIc"]


class InvalidLicense(Exception):
    pass


@dataclass
class License:
    id: str
    customer: str
    features: list[str]
    issued_at: date
    expires_at: date | None

    def expired(self) -> bool:
        return self.expires_at is not None and self.expires_at < date.today()

    def allows(self, feature: str) -> bool:
        return feature in self.features and not self.expired()


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _verify(signature: bytes, payload: bytes) -> bool:
    for public_key in PUBLIC_KEYS:
        try:
            Ed25519PublicKey.from_public_bytes(_b64decode(public_key)).verify(
                signature, payload
            )
            return True
        except InvalidSignature:
            continue
    return False


def parse_license(key: str) -> License:
    try:
        payload_b64, signature_b64 = key.strip().split(".")
        payload = _b64decode(payload_b64)
        signature = _b64decode(signature_b64)
    except ValueError:
        raise InvalidLicense("The license key is malformed")
    if not _verify(signature, payload):
        raise InvalidLicense("The license key is not valid")
    content = json.loads(payload)
    expires_at = content["expiresAt"]
    return License(
        id=content["id"],
        customer=content["customer"],
        features=content["features"],
        issued_at=date.fromisoformat(content["issuedAt"]),
        expires_at=date.fromisoformat(expires_at) if expires_at is not None else None,
    )


def require_license(key: str | None, feature: str) -> License:
    """The license of the key, if it allows the feature."""
    if key is None or len(key.strip()) == 0:
        raise InvalidLicense(f"A license key is required for '{feature}'")
    license = parse_license(key)
    if feature not in license.features:
        raise InvalidLicense(f"The license does not include '{feature}'")
    if license.expired():
        raise InvalidLicense(f"The license expired on {license.expires_at}")
    return license
