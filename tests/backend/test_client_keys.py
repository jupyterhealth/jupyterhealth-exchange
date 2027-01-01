"""Unit tests for core.patient_access.client_keys: generating, importing and serving the keys of a
confidential (private_key_jwt) EHR client. No database."""

import json

import jwt
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from core.patient_access import client_keys
from core.patient_access.client_keys import ClientKeyError


@pytest.fixture
def fernet_key(monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(client_keys, "encryption_keys", lambda: [key])
    return key


@pytest.mark.parametrize("alg", ["RS384", "ES384"])
def test_a_generated_key_signs_what_its_public_jwk_verifies(alg):
    public_jwk, pem = client_keys.generate(alg)
    assert pem.startswith("-----BEGIN PRIVATE KEY-----")
    assert public_jwk["alg"] == alg and public_jwk["use"] == "sig"
    assert public_jwk["kid"] == client_keys.thumbprint(public_jwk)
    assert not client_keys.PRIVATE_MEMBERS & public_jwk.keys()
    assert "key_ops" not in public_jwk
    token = jwt.encode({"iss": "client-1"}, pem, algorithm=alg, headers={"kid": public_jwk["kid"]})
    assert jwt.decode(token, jwt.PyJWK(public_jwk).key, algorithms=[alg]) == {"iss": "client-1"}


def test_an_unknown_algorithm_is_refused():
    with pytest.raises(ClientKeyError):
        client_keys.generate("HS256")


def test_the_thumbprint_is_rfc_7638():
    # RFC 7638 section 3.1's worked example.
    jwk = {
        "kty": "RSA",
        "n": "0vx7agoebGcQSuuPiLJXZptN9nndrQmbXEps2aiAFbWhM78LhWx4cbbfAAtVT86zwu1RK7aPFFxuhDR1L6tSoc_BJECP"
        "ebWKRXjBZCiFV4n3oknjhMstn64tZ_2W-5JsGY4Hc5n9yBXArwl93lqt7_RN5w6Cf0h4QyQ5v-65YGjQR0_FDW2QvzqY368"
        "QQMicAtaSqzs8KJZgnYb9c7d0zgdAZHzu6qMQvRL5hajrn1n91CbOpbISD08qNLyrdkt-bFTWhAI4vMQFh6WeZu0fM4lFd2N"
        "cRwr3XPksINHaQ-G_xBniIqbw0Ls1jF44-csFCur-kEgU8awapJzKnqDKgw",
        "e": "AQAB",
        "alg": "RS256",
        "kid": "2011-04-29",
    }
    assert client_keys.thumbprint(jwk) == "NzbLsXh8uDCcd-6MNwXF4W_7noWXFZAfHkxZsRGC9Xs"


def test_a_pasted_set_is_stored_as_its_public_members():
    public_jwk, _ = client_keys.generate("RS384")
    pasted = {**public_jwk, "key_ops": ["verify"]}
    del pasted["alg"]  # alg is filled in from the key type
    [key] = client_keys.parse_jwk_set(json.dumps({"keys": [pasted]}))
    assert key == public_jwk


def test_a_single_jwk_without_kid_gets_its_thumbprint():
    public_jwk, _ = client_keys.generate("ES384")
    del public_jwk["kid"]
    [key] = client_keys.parse_jwk_set(public_jwk)
    assert key["kid"] == client_keys.thumbprint(public_jwk)


def _private_rsa_jwk(bits=2048):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    return RSAAlgorithm.to_jwk(private_key, as_dict=True)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("not json", "not valid JSON"),
        ([], "Paste a JWK Set"),
        ({"keys": []}, "no keys"),
        ({"keys": "x"}, "must be a list"),
        ({"keys": [_private_rsa_jwk()]}, "private key members"),
        ({"keys": [{"kty": "oct", "k": "c2VjcmV0"}]}, "private key members"),
        ({"keys": [{"kty": "OKP", "crv": "Ed25519", "x": "abc"}]}, "kty must be RSA or EC"),
        ({"keys": [{"kty": "RSA", "n": "AQAB", "e": "AQAB", "alg": "RS256"}]}, "alg RS384"),
        ({"keys": [{"kty": "EC", "crv": "P-256", "x": "a", "y": "b"}]}, "P-384"),
        ({"keys": [{"kty": "RSA", "n": "!!", "e": "AQAB"}]}, "not a valid RSA public key"),
        ({"keys": [{"kty": "RSA", "n": "AQAB", "e": "AQAB", "use": "enc"}]}, "use must be sig"),
    ],
)
def test_a_bad_jwk_set_is_refused(value, message):
    with pytest.raises(ClientKeyError) as e:
        client_keys.parse_jwk_set(value)
    assert message in str(e.value)


def test_a_short_rsa_key_is_refused():
    private = _private_rsa_jwk(1024)
    public = {k: v for k, v in private.items() if k not in client_keys.PRIVATE_MEMBERS}
    with pytest.raises(ClientKeyError, match="at least 2048 bits"):
        client_keys.parse_jwk_set({"keys": [public]})


def test_a_set_reusing_a_kid_is_refused_whole():
    a, _ = client_keys.generate("RS384")
    b, _ = client_keys.generate("RS384")
    with pytest.raises(ClientKeyError, match="appears more than once"):
        client_keys.parse_jwk_set({"keys": [{**a, "kid": "k1"}, {**b, "kid": "k1"}]})


def test_the_private_key_round_trips_through_encryption(fernet_key):
    _, pem = client_keys.generate("RS384")
    token = client_keys.encrypt_private_key(pem)
    assert pem not in token
    assert client_keys.decrypt_private_key(token) == pem


def test_encryption_without_keys_says_how_to_fix_it(monkeypatch):
    monkeypatch.setattr(client_keys, "encryption_keys", lambda: [])
    with pytest.raises(ClientKeyError, match="PATIENT_ACCESS_ENCRYPTION_KEYS"):
        client_keys.encrypt_private_key("pem")


def test_a_jwk_set_never_serves_private_members():
    assert client_keys.jwk_set([{"kty": "RSA", "n": "x", "e": "AQAB", "d": "secret", "kid": "k"}]) == {
        "keys": [{"kty": "RSA", "n": "x", "e": "AQAB", "kid": "k"}]
    }


def _pem(private_key, fmt):
    from cryptography.hazmat.primitives import serialization

    return private_key.private_bytes(serialization.Encoding.PEM, fmt, serialization.NoEncryption()).decode()


@pytest.mark.parametrize("traditional", [False, True])
def test_an_rsa_private_key_imports_as_rs384(traditional):
    from cryptography.hazmat.primitives.serialization import PrivateFormat

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = _pem(private_key, PrivateFormat.TraditionalOpenSSL if traditional else PrivateFormat.PKCS8)
    public_jwk, pkcs8, chosen = client_keys.parse_private_key(pem)
    assert chosen is False
    assert public_jwk["alg"] == "RS384" and public_jwk["kid"] == client_keys.thumbprint(public_jwk)
    assert not client_keys.PRIVATE_MEMBERS & public_jwk.keys()
    assert pkcs8.startswith("-----BEGIN PRIVATE KEY-----")
    token = jwt.encode({"iss": "c"}, pkcs8, algorithm="RS384")
    assert jwt.decode(token, jwt.PyJWK(public_jwk).key, algorithms=["RS384"]) == {"iss": "c"}


def test_an_ec_private_key_imports_as_es384_with_the_kid_given():
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import PrivateFormat

    pem = _pem(ec.generate_private_key(ec.SECP384R1()), PrivateFormat.TraditionalOpenSSL)
    public_jwk, _, chosen = client_keys.parse_private_key(pem, " registered-1 ")
    assert chosen is True
    assert public_jwk["alg"] == "ES384" and public_jwk["kid"] == "registered-1"


def test_an_imported_key_matches_its_pasted_public_half():
    public_jwk, pem = client_keys.generate("RS384")
    imported, _, _ = client_keys.parse_private_key(pem, "other-kid")
    assert client_keys.same_key(public_jwk, imported)
    assert not client_keys.same_key(public_jwk, client_keys.generate("RS384")[0])


def _rejected(pem):
    with pytest.raises(ClientKeyError) as e:
        client_keys.parse_private_key(pem)
    return str(e.value)


def test_a_bad_private_key_is_refused():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519
    from cryptography.hazmat.primitives.serialization import PrivateFormat

    assert "not a private key" in _rejected("not a key")
    assert "not a private key" in _rejected(client_keys.generate("RS384")[0]["n"])
    assert "at least 2048 bits" in _rejected(
        _pem(rsa.generate_private_key(public_exponent=65537, key_size=1024), PrivateFormat.PKCS8)
    )
    assert "P-384" in _rejected(_pem(ec.generate_private_key(ec.SECP256R1()), PrivateFormat.PKCS8))
    assert "RSA (RS384) or EC P-384" in _rejected(_pem(ed25519.Ed25519PrivateKey.generate(), PrivateFormat.PKCS8))
    protected = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, PrivateFormat.PKCS8, serialization.BestAvailableEncryption(b"pw")
    )
    assert "password-protected" in _rejected(protected.decode())


def _private_jwk(alg="RS384", **extra):
    """A private JWK, shaped like a JWK Set entry from another tool, and its public JWK."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from jwt.algorithms import ECAlgorithm

    if alg == "RS384":
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = RSAAlgorithm.to_jwk(key, as_dict=True)
    else:
        key = ec.generate_private_key(ec.SECP384R1())
        jwk = ECAlgorithm.to_jwk(key, as_dict=True)
    return {**jwk, "use": "sig", "alg": alg, **extra}


@pytest.mark.parametrize("alg", ["RS384", "ES384"])
def test_a_private_jwk_set_imports_with_its_own_kid(alg):
    jwk = _private_jwk(alg, kid="epic-nonprod-20261212")
    public_jwk, pkcs8, chosen = client_keys.parse_private_key(json.dumps({"keys": [jwk]}))
    assert chosen is True and public_jwk["kid"] == "epic-nonprod-20261212" and public_jwk["alg"] == alg
    assert not client_keys.PRIVATE_MEMBERS & public_jwk.keys()
    token = jwt.encode({"iss": "c"}, pkcs8, algorithm=alg, headers={"kid": public_jwk["kid"]})
    assert jwt.decode(token, jwt.PyJWK(public_jwk).key, algorithms=[alg]) == {"iss": "c"}


def test_a_lone_private_jwk_without_kid_takes_the_one_given():
    jwk = _private_jwk()
    jwk.pop("kid", None)
    public_jwk, _, chosen = client_keys.parse_private_key(json.dumps(jwk), "typed-kid")
    assert chosen is True and public_jwk["kid"] == "typed-kid"
    public_jwk, _, chosen = client_keys.parse_private_key(json.dumps(jwk))
    assert chosen is False and public_jwk["kid"] == client_keys.thumbprint(public_jwk)


def test_a_private_jwk_with_only_d_and_no_crt_members_imports():
    jwk = {k: v for k, v in _private_jwk(kid="k").items() if k not in ("p", "q", "dp", "dq", "qi")}
    public_jwk, _, _ = client_keys.parse_private_key(json.dumps(jwk))
    assert public_jwk["kid"] == "k"


@pytest.mark.parametrize(
    ("value", "kid", "message"),
    [
        ('{"keys": [', None, "not valid JSON"),
        ({"keys": []}, None, "exactly one key"),
        ({"keys": [_private_jwk(), _private_jwk()]}, None, "exactly one key"),
        ({"kty": "RSA", "n": "AQAB", "e": "AQAB", "kid": "k"}, None, "no private key"),
        (_private_jwk(kid="jwk-kid"), "typed-kid", "The JWK's kid is jwk-kid"),
        (_private_jwk(alg="RS384") | {"alg": "RS256"}, None, "alg RS384"),
        (_private_jwk(alg="ES384") | {"crv": "P-256"}, None, "P-384"),
        (_private_jwk() | {"use": "enc"}, None, "use must be sig"),
        (_private_jwk() | {"d": "!!"}, None, "not a valid RSA private key"),
        ({"kty": "oct", "k": "c2VjcmV0", "d": "x"}, None, "kty must be RSA or EC"),
    ],
)
def test_a_bad_private_jwk_is_refused(value, kid, message):
    text = value if isinstance(value, str) else json.dumps(value)
    with pytest.raises(ClientKeyError) as e:
        client_keys.parse_private_key(text, kid)
    assert message in str(e.value)
