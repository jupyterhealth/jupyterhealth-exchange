"""The keys behind a confidential (private_key_jwt) EHR client: generating a key pair, importing an
existing private key or a public JWK Set, and the JWK Set JHE serves for a vendor or brand
(`EhrClientKey`).

Only SMART's asymmetric algorithms are offered: RS384 (RSA, at least 2048 bits) and ES384 (EC
P-384), the two a SMART server must accept. A private key JHE generates or is given is kept,
encrypted under the PATIENT_ACCESS encryption keys; a generated one is returned once as PEM, an
imported one never. A key from a pasted public JWK Set has no private key until one is imported.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterable
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from django.conf import settings
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from core.patient_access.crypto import ConfigError, Crypto

RSA_BITS = 2048
MIN_RSA_BITS = 2048
ALGORITHMS = ("RS384", "ES384")
# Members that make a JWK private (RFC 7518 sections 6.2.2 and 6.3.2) or symmetric (6.4).
PRIVATE_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth", "k"})


class ClientKeyError(Exception):
    """A key or JWK Set JHE will not take; `messages` says why, one line per problem."""

    def __init__(self, messages: str | list[str]):
        self.messages = [messages] if isinstance(messages, str) else messages
        super().__init__("; ".join(self.messages))


def thumbprint(jwk: dict[str, Any]) -> str:
    """The RFC 7638 SHA-256 thumbprint of a public JWK, base64url without padding: the kid JHE
    gives a key that arrives without one, and every key it generates."""
    required = ("e", "kty", "n") if jwk["kty"] == "RSA" else ("crv", "kty", "x", "y")
    canonical = json.dumps({k: jwk[k] for k in required}, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(canonical.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _public_jwk(public_key: Any, alg: str, kid: str | None) -> dict[str, Any]:
    """The JWK Set entry for `public_key`: its public members, plus kid, alg and use."""
    algorithm = RSAAlgorithm if alg == "RS384" else ECAlgorithm
    jwk = algorithm.to_jwk(public_key, as_dict=True)
    # key_ops is dropped because use is set, and RFC 7517 section 4.3 says not to send both.
    jwk = {k: v for k, v in jwk.items() if k not in PRIVATE_MEMBERS and k != "key_ops"}
    return {**jwk, "kid": kid or thumbprint(jwk), "alg": alg, "use": "sig"}


def generate(alg: str) -> tuple[dict[str, Any], str]:
    """A new key pair for `alg`: its public JWK (kid = thumbprint) and its private key as PKCS#8 PEM."""
    if alg == "RS384":
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=RSA_BITS)
    elif alg == "ES384":
        private_key = ec.generate_private_key(ec.SECP384R1())
    else:
        raise ClientKeyError(f"Algorithm must be one of {', '.join(ALGORITHMS)}.")
    pem = private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return _public_jwk(private_key.public_key(), alg, None), pem


def _private_key_from_jwk(text: str) -> tuple[Any, str | None]:
    """The private key in a pasted private JWK, or a JWK Set holding exactly one, and its kid."""
    try:
        value = json.loads(text)
    except ValueError:
        raise ClientKeyError("The private key is not valid JSON.") from None
    if isinstance(value, dict) and "keys" in value:
        items = value["keys"]
        if not isinstance(items, list) or len(items) != 1:
            raise ClientKeyError("Import one key at a time: the JWK Set must hold exactly one key.")
        value = items[0]
    if not isinstance(value, dict):
        raise ClientKeyError("Paste a private JWK, a JWK Set holding one, or a PEM private key.")
    if "d" not in value:
        raise ClientKeyError("That JWK has no private key (no d). Paste a public key in the public JWK Set box.")
    kid = value.get("kid")
    if kid is not None and (not isinstance(kid, str) or not kid.strip()):
        raise ClientKeyError("The JWK's kid must be a non-empty string.")
    if value.get("use") not in (None, "sig"):
        raise ClientKeyError("The JWK's use must be sig.")
    kty, alg = value.get("kty"), value.get("alg")
    if kty == "RSA":
        if alg not in (None, "RS384"):
            raise ClientKeyError("An RSA key must have alg RS384.")
        algorithm = RSAAlgorithm
    elif kty == "EC":
        if value.get("crv") != "P-384" or alg not in (None, "ES384"):
            raise ClientKeyError("An EC key must be curve P-384 with alg ES384.")
        algorithm = ECAlgorithm
    else:
        raise ClientKeyError("The JWK's kty must be RSA or EC.")
    try:
        private_key = algorithm.from_jwk(value)
    except Exception:  # PyJWT's InvalidKeyError, or a malformed member
        raise ClientKeyError(f"That is not a valid {kty} private key.") from None
    return private_key, kid.strip() if kid else None


def parse_private_key(text: str, kid: str | None = None) -> tuple[dict[str, Any], str, bool]:
    """An existing private key, pasted as PEM (PKCS#8, or the traditional RSA or EC form) or as a
    private JWK (alone or the only key of a JWK Set): its public JWK and the key re-encoded as PKCS#8
    PEM, and whether its kid was chosen (the JWK's own, or `kid`) rather than defaulted to the
    thumbprint. A `kid` contradicting the JWK's is refused. Refuses a password-protected PEM and any key other than RSA of at least 2048 bits
    or EC P-384."""
    if kid is not None:
        kid = kid.strip() or None
    text = (text or "").strip()
    if text.startswith("{"):
        private_key, jwk_kid = _private_key_from_jwk(text)
        if jwk_kid and kid and kid != jwk_kid:
            raise ClientKeyError(f"The JWK's kid is {jwk_kid}. Leave the key ID blank or use {jwk_kid}.")
        kid = jwk_kid or kid
    else:
        try:
            private_key = serialization.load_pem_private_key(text.encode(), password=None)
        except TypeError:
            raise ClientKeyError(
                "The private key is password-protected. Remove the password and paste it again."
            ) from None
        except Exception:  # cryptography raises ValueError or UnsupportedAlgorithm
            raise ClientKeyError(
                "That is not a private key. Paste a PEM key (-----BEGIN PRIVATE KEY----- ...) or a private JWK."
            ) from None
    if isinstance(private_key, rsa.RSAPrivateKey):
        if private_key.key_size < MIN_RSA_BITS:
            raise ClientKeyError(f"An RSA key must be at least {MIN_RSA_BITS} bits.")
        alg = "RS384"
    elif isinstance(private_key, ec.EllipticCurvePrivateKey):
        if not isinstance(private_key.curve, ec.SECP384R1):
            raise ClientKeyError("An EC key must be curve P-384 (ES384).")
        alg = "ES384"
    else:
        # PyJWT hands back a public key for a JWK it read without its private members.
        raise ClientKeyError("The private key must be an RSA (RS384) or EC P-384 (ES384) private key.")
    pkcs8 = private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return _public_jwk(private_key.public_key(), alg, kid), pkcs8, kid is not None


def same_key(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two public JWKs are the same key, whatever their kids."""
    return a.get("kty") == b.get("kty") and thumbprint(a) == thumbprint(b)


def _one_key(raw: object, n: int) -> dict[str, Any]:
    """One pasted JWK as the public JWK JHE stores, or ClientKeyError naming what is wrong."""
    where = f"Key {n}"
    if not isinstance(raw, dict):
        raise ClientKeyError(f"{where} is not a JSON object.")
    if private := sorted(PRIVATE_MEMBERS & raw.keys()):
        raise ClientKeyError(
            f"{where} contains private key members ({', '.join(private)}). Paste public keys here; give JHE a "
            "private key with Import Private Key."
        )
    kid = raw.get("kid")
    if kid is not None and (not isinstance(kid, str) or not kid.strip()):
        raise ClientKeyError(f"{where}: kid must be a non-empty string.")
    if raw.get("use") not in (None, "sig"):
        raise ClientKeyError(f"{where}: use must be sig.")
    kty, alg = raw.get("kty"), raw.get("alg")
    try:
        if kty == "RSA":
            if alg not in (None, "RS384"):
                raise ClientKeyError(f"{where}: an RSA key must have alg RS384.")
            public_key = RSAAlgorithm.from_jwk(raw)
            if public_key.key_size < MIN_RSA_BITS:
                raise ClientKeyError(f"{where}: an RSA key must be at least {MIN_RSA_BITS} bits.")
            alg = "RS384"
        elif kty == "EC":
            if raw.get("crv") != "P-384" or alg not in (None, "ES384"):
                raise ClientKeyError(f"{where}: an EC key must be curve P-384 with alg ES384.")
            public_key = ECAlgorithm.from_jwk(raw)
            alg = "ES384"
        else:
            raise ClientKeyError(f"{where}: kty must be RSA or EC.")
    except ClientKeyError:
        raise
    except Exception as e:  # PyJWT's InvalidKeyError, or a malformed member
        raise ClientKeyError(f"{where} is not a valid {kty} public key ({e}).") from None
    return _public_jwk(public_key, alg, kid.strip() if kid else None)


def parse_jwk_set(value: object) -> list[dict[str, Any]]:
    """The public JWKs in a pasted JWK Set ({"keys": [...]}) or single JWK, as text or parsed JSON.
    Raises ClientKeyError listing every problem; a set with any bad key imports nothing."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise ClientKeyError("The JWK Set is not valid JSON.") from None
    if isinstance(value, dict) and "keys" in value:
        items = value["keys"]
        if not isinstance(items, list):
            raise ClientKeyError('"keys" must be a list.')
    elif isinstance(value, dict):
        items = [value]
    else:
        raise ClientKeyError('Paste a JWK Set ({"keys": [...]}) or a single JWK.')
    if not items:
        raise ClientKeyError("The JWK Set has no keys.")
    keys, errors = [], []
    for n, raw in enumerate(items, start=1):
        try:
            keys.append(_one_key(raw, n))
        except ClientKeyError as e:
            errors.extend(e.messages)
    kids = [k["kid"] for k in keys]
    errors.extend(f"kid {kid} appears more than once." for kid in sorted({k for k in kids if kids.count(k) > 1}))
    if errors:
        raise ClientKeyError(errors)
    return keys


def encryption_keys() -> list[str]:
    """The Fernet keys a private key is encrypted under: USCDI Patient Access's, the same keys that
    protect its EHR tokens at rest (PATIENT_ACCESS_ENCRYPTION_KEYS; the first encrypts)."""
    return list(getattr(settings, "PATIENT_ACCESS_ENCRYPTION_KEYS", None) or [])


def _crypto() -> Crypto:
    """The encryption keys as a cipher, or ClientKeyError when there are none."""
    try:
        return Crypto(encryption_keys())
    except ConfigError:
        raise ClientKeyError(
            "JHE cannot store a private key: PATIENT_ACCESS_ENCRYPTION_KEYS is not set. "
            "Set it, or generate the key pair elsewhere and paste its public JWK Set."
        ) from None


def encrypt_private_key(pem: str) -> str:
    return _crypto().encrypt(pem)


def decrypt_private_key(token: str) -> str:
    return _crypto().decrypt(token)


def jwk_set(public_jwks: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """A JWK Set document. Private members are dropped again here, so a bad row cannot leak one."""
    return {"keys": [{k: v for k, v in jwk.items() if k not in PRIVATE_MEMBERS} for jwk in public_jwks]}
