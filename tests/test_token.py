from __future__ import annotations

import base64
import re
from typing import Any, Dict, List

import pytest

import purpleume
from purpleume import AccessToken, Grants, ValidationError, create_token, decode_token, sign_claims
from purpleume import _ed25519
from purpleume.token import _encode_json

from conftest import KEY_ID, SECRET, load

VECTORS: List[Dict[str, Any]] = load("token_vectors.json")["vectors"]
EXTRA: List[Dict[str, Any]] = load("extra_token_vectors.json")["vectors"]


def _seg(token: str, i: int) -> bytes:
    s = token.split(".")[i]
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@pytest.mark.parametrize("v", VECTORS, ids=[v["name"] for v in VECTORS])
def test_canonical_vectors_byte_for_byte(v: Dict[str, Any]) -> None:
    assert purpleume.derive_token_key_material(v["secret"]).hex() == v["keyMaterialHex"]
    with pytest.deprecated_call():  # the old name gives the same bytes and warns
        assert purpleume.derive_verify_key(v["secret"]).hex() == v["keyMaterialHex"]
    assert purpleume.derive_signing_seed(v["secret"]).hex() == v["ed25519SeedHex"]
    assert purpleume.derive_public_key(v["secret"]) == v["publicKey"]
    assert AccessToken(v["secret"]).public_key == v["publicKey"]
    assert purpleume.key_id_from_secret(v["secret"]) == v["claims"]["iss"]
    token = sign_claims(v["secret"], v["claims"])
    assert _seg(token, 0).decode("utf-8") == v["headerJson"]
    assert _seg(token, 1).decode("utf-8") == v["payloadJson"]
    assert token == v["token"]
    # The signature verifies with the public key alone (what media nodes hold).
    h, p, sig = token.split(".")
    pub = base64.urlsafe_b64decode(v["publicKey"] + "=")
    assert _ed25519.verify(pub, (h + "." + p).encode("ascii"), _seg(token, 2))
    assert not _ed25519.verify(pub, (h + "." + p + "x").encode("ascii"), _seg(token, 2))


@pytest.mark.parametrize("v", EXTRA, ids=[v["name"] for v in EXTRA])
def test_escaping_vectors_from_go_sdk(v: Dict[str, Any]) -> None:
    token = sign_claims(v["secret"], v["claims"])
    assert _seg(token, 1).decode("utf-8") == v["payloadJson"]
    assert token == v["token"]


def test_signs_eddsa_only() -> None:
    at = AccessToken(SECRET)
    opts = dict(room="standup", identity="user-42", region="sjc", now=1794700800, jti="j1")
    assert decode_token(at.mint(**opts)).header["alg"] == "EdDSA"  # type: ignore[arg-type]
    assert decode_token(create_token(SECRET, **opts)).header["alg"] == "EdDSA"  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        AccessToken(SECRET, algorithm="HS256")  # type: ignore[call-arg]
    assert "AAECAwQF" not in repr(at) and purpleume.derive_signing_seed(SECRET).hex() not in repr(at)


def test_claim_order_does_not_depend_on_input_order() -> None:
    v = VECTORS[1]
    shuffled = dict(reversed(list(v["claims"].items())))
    assert sign_claims(v["secret"], shuffled) == v["token"]


def test_mint_reproduces_vectors_through_the_public_api() -> None:
    v = VECTORS[0]
    token = AccessToken(v["secret"]).mint(
        room="standup", identity="user-42", region="sjc", now=1794700800, jti=v["claims"]["jti"]
    )
    assert token == v["token"]

    v = VECTORS[1]
    token = create_token(
        v["secret"],
        room="standup",
        identity="user-42",
        region="sjc",
        ttl=3600,
        name="Aiko",
        metadata=v["claims"]["metadata"],
        grants=Grants(publish=True, subscribe=True, sources=["camera", "microphone"]),
        moderation=True,
        now=1794700800.9,  # fractions are truncated
        jti=v["claims"]["jti"],
    )
    assert token == v["token"]

    v = VECTORS[2]
    token = create_token(
        v["secret"],
        room="town.hall:2026-11_a",
        identity="viewer:7@example.com",
        region="ams1",
        ttl=86400,
        grants=Grants(publish=False),
        moderation=False,
        now=1794700800,
        jti=v["claims"]["jti"],
    )
    assert token == v["token"]


def test_line_and_paragraph_separators_are_escaped_like_go() -> None:
    out = _encode_json({"a": "x y z", "b": "\x00\x1f\x7f\b\f</&>"})
    assert out == b'{"a":"x\\u2028y\\u2029z","b":"\\u0000\\u001f\x7f\\b\\f</&>"}'


def test_defaults() -> None:
    token = AccessToken(SECRET).mint(room="r", identity="i", region="sjc", now=1_800_000_000)
    d = decode_token(token)
    assert d.header == {"alg": "EdDSA", "typ": "JWT", "kid": KEY_ID}
    c = d.claims
    assert list(c) == ["iss", "aud", "sub", "jti", "iat", "nbf", "exp", "room", "region"]
    assert (c["iss"], c["aud"], c["sub"], c["room"], c["region"]) == (KEY_ID, "rtc", "i", "r", "sjc")
    assert c["iat"] == c["nbf"] == 1_800_000_000
    assert c["exp"] - c["iat"] == 3600
    assert re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", c["jti"])


def test_region_defaults_to_global() -> None:
    c = decode_token(AccessToken(SECRET).mint(room="r", identity="i")).claims
    assert c["region"] == "global"
    assert decode_token(create_token(SECRET, room="r", identity="i")).claims["region"] == "global"
    assert purpleume.token.DEFAULT_REGION == "global"


@pytest.mark.parametrize("region", ["global", "sjc", "ams", "ams1"])
def test_region_ids_accepted(region: str) -> None:
    c = decode_token(AccessToken(SECRET).mint(room="r", identity="i", region=region)).claims
    assert c["region"] == region


def test_jti_is_unique_and_time_is_current() -> None:
    import time

    t = AccessToken(SECRET)
    a = decode_token(t.mint(room="r", identity="i", region="sjc")).claims
    b = decode_token(t.mint(room="r", identity="i", region="sjc")).claims
    assert a["jti"] != b["jti"]
    assert abs(a["iat"] - time.time()) < 5


def test_empty_optional_strings_are_omitted_and_empty_grants_kept() -> None:
    c = decode_token(
        create_token(SECRET, room="r", identity="i", region="sjc", name="", metadata="", grants=Grants())
    ).claims
    assert "name" not in c and "metadata" not in c
    assert c["grants"] == {}
    c = decode_token(create_token(SECRET, room="r", identity="i", region="sjc", grants=Grants(sources=[]))).claims
    assert c["grants"] == {"sources": []}


def test_limits_accept_the_boundaries() -> None:
    ok = dict(room="r" * 128, identity="i" * 128, region="sjc")
    create_token(SECRET, ttl=60, **ok)  # type: ignore[arg-type]
    create_token(SECRET, ttl=86400, **ok)  # type: ignore[arg-type]
    # Lengths are counted in characters (code points), not bytes.
    create_token(SECRET, name="\U0001f600" * 128, metadata="山" * 1024, **ok)  # type: ignore[arg-type]


BAD: List[Dict[str, Any]] = [
    {"room": ""},
    {"room": "r" * 129},
    {"room": "has space"},
    {"room": "café"},
    {"room": "a@b"},  # @ is legal in identities only
    {"room": "ok\n"},
    {"room": None},
    {"identity": ""},
    {"identity": "i" * 129},
    {"identity": "a/b"},
    {"identity": "ok\n"},
    {"identity": 42},
    {"region": ""},
    {"region": "SJC"},
    {"region": "sj"},
    {"region": "sjc12"},
    {"region": "sjc\n"},
    {"region": "glob"},
    {"region": "globals"},
    {"region": "Global"},
    {"region": "global\n"},
    {"ttl": 59},
    {"ttl": 86401},
    {"ttl": 0},
    {"ttl": 3600.0},
    {"ttl": True},
    {"ttl": "3600"},
    {"name": "n" * 129},
    {"name": 5},
    {"name": "\ud800"},  # lone surrogate: not encodable as UTF-8
    {"metadata": "m" * 1025},
    {"metadata": {"role": "host"}},
    {"grants": Grants(sources=["camera", "camera"])},
    {"grants": Grants(sources=["webcam"])},
    {"grants": Grants(sources="camera")},  # a bare string is not a list of sources
    {"grants": Grants(publish="yes")},  # type: ignore[arg-type]
    {"grants": {"publish": True, "admin": True}},
    {"grants": "all"},
    {"moderation": "true"},
    {"moderation": 1},
    {"jti": ""},
    {"jti": "has space"},
    {"jti": "j" * 129},
    {"now": 0},
    {"now": "now"},
]


@pytest.mark.parametrize("bad", BAD, ids=[repr(b)[:50] for b in BAD])
def test_input_validation(bad: Dict[str, Any]) -> None:
    args: Dict[str, Any] = dict(room="standup", identity="user-42", region="sjc")
    args.update(bad)
    with pytest.raises(ValidationError) as e:
        AccessToken(SECRET).mint(**args)
    assert isinstance(e.value, ValueError)
    assert e.value.code == "invalid_request"


@pytest.mark.parametrize(
    "secret",
    [
        "",
        "sk_live_abc",
        "pum_sk_",
        "pum_sk_01JCM4T8Z2Q0V7N3K5R9XB6DYE",
        "pum_sk_01JCM4T8Z2Q0V7N3K5R9XB6DYE_",
        "pum_sk_01JCM4T8Z2Q0V7N3K5R9XB6DY_abc",  # 25-character id
        "pum_sk_01JCM4T8Z2Q0V7N3K5R9XB6DYU_abc",  # U is not Crockford base32
        "pum_sk_01JCM4T8Z2Q0V7N3K5R9XB6DYE_abc def",
        "pum_sk_01JCM4T8Z2Q0V7N3K5R9XB6DYE_SUPERSECRETAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",  # random part of 42 characters (the server's is 43)
        "pum_sk_01JCM4T8Z2Q0V7N3K5R9XB6DYE_SUPERSECRETAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",  # random part of 44 characters
        "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSwXz0oG5uT1vE",
        None,
        b"pum_sk_01JCM4T8Z2Q0V7N3K5R9XB6DYE_abc",
    ],
)
def test_bad_secret_is_rejected_without_echoing_it(secret: Any) -> None:
    with pytest.raises(ValidationError) as e:
        AccessToken(secret)
    if isinstance(secret, str) and len(secret) > 8:
        assert secret not in str(e.value)


def test_sign_claims_validation() -> None:
    base = dict(VECTORS[0]["claims"])
    for change in (
        {"iss": "key_01JCM4W0X1Y2Z3A4B5C6D7E8F9"},  # another key
        {"aud": "api"},
        {"exp": base["iat"]},
        {"exp": base["iat"] + 86401},
        {"nbf": base["exp"] + 1},
        {"iat": 0},
        {"iat": 1.5},
        {"admin": True},
    ):
        with pytest.raises(ValidationError):
            sign_claims(SECRET, {**base, **change})
    for missing in ("sub", "jti", "iat", "exp", "room", "region"):
        claims = {k: v for k, v in base.items() if k != missing}
        with pytest.raises(ValidationError):
            sign_claims(SECRET, claims)


def test_repr_does_not_contain_the_secret() -> None:
    t = AccessToken(SECRET)
    assert t.key_id == KEY_ID
    assert KEY_ID in repr(t)
    assert SECRET not in repr(t) and SECRET.rsplit("_", 1)[1] not in repr(t)
    assert not hasattr(t, "__dict__")


def test_decode_token_does_not_verify_and_rejects_garbage() -> None:
    v = VECTORS[1]
    head, payload, _sig = v["token"].split(".")
    d = decode_token(head + "." + payload + ".AAAA")  # wrong signature is still decoded
    assert d.claims == v["claims"]
    for bad in ("", "a.b", "a.b.c.d", "!!!.###.$$$", "e30.W10.x", "x" * 20000, None):
        with pytest.raises(ValidationError):
            decode_token(bad)  # type: ignore[arg-type]


def test_max_resolution() -> None:
    v = next(x for x in VECTORS if x["name"] == "max-resolution-1080p")
    token = create_token(
        v["secret"], room="class-1080", identity="user-42", region="sjc", moderation=True,
        max_resolution="1080p", now=1794700800, jti=v["claims"]["jti"],
    )  # fmt: skip
    assert token == v["token"]
    with pytest.raises(purpleume.ValidationError):
        create_token(SECRET, room="r", identity="i", region="sjc", max_resolution="4k")
    token = create_token(SECRET, room="r", identity="i", region="sjc", max_resolution="2160p")
    assert decode_token(token).claims["maxResolution"] == "2160p"


def test_moderation_mode() -> None:
    v = next(x for x in VECTORS if x["name"] == "moderation-mode-fixed")
    token = create_token(
        v["secret"], room="proctored-exam", identity="user-42", region="sjc", moderation=True,
        moderation_mode="fixed", now=1794700800, jti=v["claims"]["jti"],
    )  # fmt: skip
    assert token == v["token"]
    assert decode_token(token).claims["moderationMode"] == "fixed"
    auto = create_token(SECRET, room="r", identity="i", region="sjc", moderation_mode="auto", now=1794700800, jti="j")
    assert decode_token(auto).claims["moderationMode"] == "auto"
    assert "moderationMode" not in decode_token(create_token(SECRET, room="r", identity="i", region="sjc")).claims
    for bad in ("adaptive", "FIXED", 1):
        with pytest.raises(purpleume.ValidationError):
            create_token(SECRET, room="r", identity="i", region="sjc", moderation_mode=bad)  # type: ignore[arg-type]


def test_empty_max_resolution_and_moderation_mode_are_left_out() -> None:
    # Like the server and the Go SDK (omitempty): "" means "not set".
    token = create_token(SECRET, room="r", identity="i", region="sjc", max_resolution="", moderation_mode="")
    claims = decode_token(token).claims
    assert "maxResolution" not in claims and "moderationMode" not in claims
    plain = create_token(SECRET, room="r", identity="i", region="sjc", now=1794700800, jti="j")
    assert create_token(
        SECRET, room="r", identity="i", region="sjc", now=1794700800, jti="j", max_resolution="", moderation_mode=""
    ) == plain
    v = VECTORS[0]
    assert sign_claims(v["secret"], {**v["claims"], "maxResolution": "", "moderationMode": ""}) == v["token"]


def test_new_vectors_2160p_and_grants_message() -> None:
    uhd = next(x for x in VECTORS if x["name"] == "max-resolution-2160p")
    assert create_token(
        uhd["secret"], room="stage-4k", identity="user-42", region="sjc",
        max_resolution="2160p", now=1794700800, jti=uhd["claims"]["jti"],
    ) == uhd["token"]  # fmt: skip
    chat = next(x for x in VECTORS if x["name"] == "grants-message")
    assert create_token(
        chat["secret"], room="standup", identity="viewer-chat", region="sjc",
        grants=Grants(publish=False, message=True), now=1794700800, jti=chat["claims"]["jti"],
    ) == chat["token"]  # fmt: skip
