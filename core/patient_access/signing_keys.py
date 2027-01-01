"""The engine's SigningKeys over the EhrClientKey rows the EHRs admin page manages.

Read from the database on every call, so a key generated or imported on the admin page is used
at the next sign-in without a restart. Only keys whose private half JHE holds can sign. The kid
alone names the key (it is what the assertion's header carries), so two held keys under one kid
that are not the same key are refused rather than guessed between.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import jwt

from core.models import EhrClientKey
from core.patient_access import client_keys
from patient_access.core.credentials import CredentialError
from patient_access.core.models import JsonObject


def owner_methods_query(**owner: Any):
    """An owner's (`vendor=` or `brand=`) keys that can sign, newest first."""
    return EhrClientKey.objects.filter(**owner).exclude(private_key_encrypted="").order_by("-created", "-id")


class EhrClientSigningKeys:
    def kids(self) -> frozenset[str]:
        return frozenset(EhrClientKey.objects.exclude(private_key_encrypted="").values_list("kid", flat=True))

    def public_jwks(self) -> JsonObject:
        return client_keys.jwk_set(k.public_jwk for k in EhrClientKey.objects.all())

    def sign(self, kid: str, claims: Mapping[str, str | int], alg: str) -> str:
        rows = list(EhrClientKey.objects.filter(kid=kid).exclude(private_key_encrypted=""))
        if not rows:
            raise CredentialError(f"no signing key {kid!r}")
        first = rows[0]
        if any(not client_keys.same_key(first.public_jwk, r.public_jwk) for r in rows[1:]):
            raise CredentialError(f"kid {kid!r} names different keys on different EHR rows")
        if first.alg != alg:
            raise CredentialError(f"signing key {kid!r} is {first.alg}, not {alg}")
        try:
            pem = client_keys.decrypt_private_key(first.private_key_encrypted)
        except Exception as e:  # noqa: BLE001 - a wrong or rotated-away encryption key
            raise CredentialError(f"signing key {kid!r} cannot be decrypted ({type(e).__name__})") from None
        return jwt.encode(dict(claims), pem, algorithm=alg, headers={"kid": kid, "typ": "JWT"})
