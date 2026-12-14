"""Confidential EHR client keys: the public JWK Sets JHE serves, and the EHRs admin API actions that
add and remove keys on a vendor or a brand (`EhrClientKey`).

The JWK Set URLs are fixed, not configurable, so the URL an admin registers with the EHR vendor
never moves:

    /.well-known/jwks/ehr-vendor/<vendor id>.json
    /.well-known/jwks/ehr-brand/<brand id>.json

A brand's URL carries only the brand id: import_ehr_brands can move a brand to another vendor, and
the URL registered for it must not change when that happens.
"""

from __future__ import annotations

from django.http import Http404, JsonResponse
from django.views.decorators.http import require_GET
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from core.models import EhrBrand, EhrClientKey, EhrVendor
from core.patient_access.client_keys import (
    ALGORITHMS,
    ClientKeyError,
    encrypt_private_key,
    generate,
    jwk_set,
    parse_jwk_set,
    parse_private_key,
    same_key,
)
from core.serializers import EhrClientKeySerializer

JWKS_MAX_AGE = 300  # seconds an EHR may cache a JWK Set; a key added or removed shows within this


def _jwk_set_response(keys) -> JsonResponse:
    response = JsonResponse(jwk_set(k.public_jwk for k in keys))
    response["Cache-Control"] = f"public, max-age={JWKS_MAX_AGE}"
    return response


@require_GET
def vendor_jwks(request, vendor_id: int):
    """The vendor's JWK Set. Served whatever the vendor's client type, so the URL can be registered
    with the EHR before the vendor is switched to confidential; public keys only."""
    try:
        vendor = EhrVendor.objects.get(pk=vendor_id)
    except EhrVendor.DoesNotExist:
        raise Http404 from None
    return _jwk_set_response(vendor.client_keys.all())


@require_GET
def brand_jwks(request, brand_id: int):
    """A brand's own JWK Set (empty unless the brand overrides its vendor with its own keys)."""
    try:
        brand = EhrBrand.objects.get(pk=brand_id)
    except EhrBrand.DoesNotExist:
        raise Http404 from None
    return _jwk_set_response(brand.client_keys.all())


class ClientKeyActions:
    """generate / import / remove for a ModelViewSet whose objects own EhrClientKeys through the
    `client_key_owner` foreign key ("vendor" or "brand")."""

    client_key_owner: str

    def _owner_keys(self, owner):
        return EhrClientKey.objects.filter(**{self.client_key_owner: owner})

    @action(detail=True, methods=["get"], url_path="client_keys")
    def list_client_keys(self, request, pk=None):
        """The owner's keys (no private keys), so the admin page can refresh its key list without
        fetching a vendor's brands."""
        owner = self.get_object()
        return Response(EhrClientKeySerializer(self._owner_keys(owner), many=True).data)

    @action(detail=True, methods=["post"], url_path="client_keys/generate")
    def generate_client_key(self, request, pk=None):
        """Generate a key pair and add its public key to the owner's JWK Set. The response is the
        only place the private key (PEM) is ever returned; JHE keeps it encrypted."""
        owner = self.get_object()
        alg = request.data.get("alg") or "RS384"
        if alg not in ALGORITHMS:
            raise ValidationError([f"Algorithm must be one of {', '.join(ALGORITHMS)}."])
        try:
            public_jwk, private_pem = generate(alg)
            encrypted = encrypt_private_key(private_pem)
        except ClientKeyError as e:
            raise ValidationError(e.messages) from None
        key = EhrClientKey.objects.create(
            **{self.client_key_owner: owner},
            kid=public_jwk["kid"],
            alg=alg,
            public_jwk=public_jwk,
            private_key_encrypted=encrypted,
        )
        response = Response(
            {**EhrClientKeySerializer(key).data, "private_key_pem": private_pem}, status=status.HTTP_201_CREATED
        )
        response["Cache-Control"] = "no-store"
        return response

    @action(detail=True, methods=["post"], url_path="client_keys/import")
    def import_client_keys(self, request, pk=None):
        """Add the public keys of a pasted JWK Set (`jwks`, as text) to the owner's JWK Set. All or
        nothing: one bad key, or a kid the owner already has, imports none of them."""
        owner = self.get_object()
        try:
            jwks = parse_jwk_set(request.data.get("jwks") or "")
        except ClientKeyError as e:
            raise ValidationError(e.messages) from None
        existing = set(self._owner_keys(owner).values_list("kid", flat=True))
        if clashes := sorted(existing & {k["kid"] for k in jwks}):
            raise ValidationError([f"This JWK Set already has a key with kid {kid}." for kid in clashes])
        keys = [
            EhrClientKey.objects.create(**{self.client_key_owner: owner}, kid=k["kid"], alg=k["alg"], public_jwk=k)
            for k in jwks
        ]
        return Response(EhrClientKeySerializer(keys, many=True).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="client_keys/import_private")
    def import_private_key(self, request, pk=None):
        """Give JHE an existing private key (`private_key`: PEM, or a private JWK alone or as the one
        key of a JWK Set), with an optional `kid` (the key ID it is registered under at the EHR). A
        JWK keeps its own kid; a PEM key without `kid` gets its thumbprint. If the owner's JWK Set already
        has its public key (pasted earlier), JHE attaches the private key to that entry and keeps its
        kid; otherwise it adds the key. The private key is stored encrypted and never returned."""
        owner = self.get_object()
        kid = request.data.get("kid") or None
        try:
            public_jwk, private_pem, kid_chosen = parse_private_key(request.data.get("private_key") or "", kid)
        except ClientKeyError as e:
            raise ValidationError(e.messages) from None
        keys = list(self._owner_keys(owner))
        match = next((k for k in keys if same_key(k.public_jwk, public_jwk)), None)
        if match and match.has_private_key:
            raise ValidationError([f"JHE already holds the private key for kid {match.kid}."])
        # A kid chosen (typed, or carried by the JWK) must agree with the entry it attaches to.
        if match and kid_chosen and public_jwk["kid"] != match.kid:
            raise ValidationError(
                [
                    f"This key is already in the JWK Set as kid {match.kid}, not {public_jwk['kid']}. "
                    f"Use key ID {match.kid}, or remove that entry first."
                ]
            )
        if not match and any(k.kid == public_jwk["kid"] for k in keys):
            raise ValidationError([f"This JWK Set already has a different key with kid {public_jwk['kid']}."])
        try:
            encrypted = encrypt_private_key(private_pem)
        except ClientKeyError as e:
            raise ValidationError(e.messages) from None
        if match:
            match.private_key_encrypted = encrypted
            match.save(update_fields=["private_key_encrypted"])
            return Response(EhrClientKeySerializer(match).data, status=status.HTTP_200_OK)
        key = EhrClientKey.objects.create(
            **{self.client_key_owner: owner},
            kid=public_jwk["kid"],
            alg=public_jwk["alg"],
            public_jwk=public_jwk,
            private_key_encrypted=encrypted,
        )
        return Response(EhrClientKeySerializer(key).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["delete"], url_path=r"client_keys/(?P<key_id>\d+)")
    def remove_client_key(self, request, pk=None, key_id=None):
        """Remove one key from the owner's JWK Set, with its encrypted private key."""
        owner = self.get_object()
        deleted, _ = self._owner_keys(owner).filter(pk=key_id).delete()
        if not deleted:
            raise Http404
        return Response(status=status.HTTP_204_NO_CONTENT)
