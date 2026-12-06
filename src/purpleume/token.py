"""Connection tokens, signed locally (no network call).

A connection token is an EdDSA (Ed25519) JWT. The signing key is not the API
secret but an Ed25519 key derived from it, the same derivation the server does
(``docs/protocol.md`` 2.1)::

    verify_key = HMAC-SHA256(key=secret, message="rtc-token-v1")
    seed       = HMAC-SHA256(key=verify_key, message="rtc-token-ed25519-v1")

purpleUMe's media nodes hold only the public key: it verifies tokens but can
neither create them nor call the REST API.

The output is byte-for-byte what the server's Go implementation produces for
the same claims (checked against ``internal/token/testdata/vectors.json``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
import warnings
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import _ed25519
from .errors import ValidationError

__all__ = [
    "AccessToken",
    "DecodedToken",
    "Grants",
    "create_token",
    "decode_token",
    "derive_public_key",
    "derive_signing_seed",
    "derive_token_key_material",
    "derive_verify_key",
    "key_id_from_secret",
    "sign_claims",
    "ALG_EDDSA",
    "AUDIENCE",
    "DEFAULT_TTL",
    "MIN_TTL",
    "MAX_TTL",
    "MAX_NAME_LENGTH",
    "MAX_METADATA_LENGTH",
    "TRACK_SOURCES",
]

AUDIENCE = "rtc"
#: Signing algorithm: Ed25519 with the key derived from the API secret.
ALG_EDDSA = "EdDSA"
MIN_TTL = 60
DEFAULT_TTL = 3600
MAX_TTL = 86400
MAX_NAME_LENGTH = 128
MAX_METADATA_LENGTH = 1024
TRACK_SOURCES = ("camera", "microphone", "screen")
#: Region of a locally signed token when none is given: purpleUme places the room.
DEFAULT_REGION = "global"

_DERIVE_LABEL = b"rtc-token-v1"
_SIGNING_KEY_LABEL = b"rtc-token-ed25519-v1"
_MAX_JTI_LENGTH = 128
_MAX_TOKEN_LENGTH = 16 << 10

# fullmatch() is used everywhere: "$" would also accept a trailing newline.
_ROOM_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_IDENTITY_RE = re.compile(r"[A-Za-z0-9_.:@-]{1,128}")
_REGION_RE = re.compile(r"[a-z]{3}[0-9]?|global")
_JTI_RE = re.compile(r"[\x21-\x7e]{1,%d}" % _MAX_JTI_LENGTH)
_ULID = r"[0-7][0-9A-HJKMNP-TV-Z]{25}"
_SECRET_RE = re.compile(r"pum_sk_(%s)_[A-Za-z0-9_-]{43}" % _ULID)
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _is_utf8(s: str) -> bool:
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:  # lone surrogate
        return False
    return True


def validate_room(room: object) -> str:
    """Return ``room`` if it is a legal room name, else raise ValidationError."""
    if not isinstance(room, str) or not _ROOM_RE.fullmatch(room):
        raise ValidationError("room must be 1-128 characters of A-Z a-z 0-9 _ . : -")
    return room


def validate_identity(identity: object) -> str:
    """Return ``identity`` if it is a legal participant identity, else raise ValidationError."""
    if not isinstance(identity, str) or not _IDENTITY_RE.fullmatch(identity):
        raise ValidationError("identity must be 1-128 characters of A-Z a-z 0-9 _ . : @ -")
    return identity


def validate_region(region: object) -> str:
    """Return ``region`` if it has the shape of a region id (``global``)."""
    if not isinstance(region, str) or not _REGION_RE.fullmatch(region):
        raise ValidationError("region must be a region id such as 'global'")
    return region


def validate_sources(sources: object) -> List[str]:
    """Return ``sources`` as a list if every item is a known, unrepeated track source."""
    if isinstance(sources, (str, bytes)) or not isinstance(sources, Sequence):
        raise ValidationError("sources must be a list of 'camera', 'microphone', 'screen'")
    out: List[str] = []
    for s in sources:
        if s not in TRACK_SOURCES or s in out:
            raise ValidationError("sources has an unknown or repeated source (allowed: camera, microphone, screen)")
        out.append(s)
    return out


def _validate_text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not _is_utf8(value) or len(value) > limit:
        raise ValidationError("%s must be a string of at most %d characters" % (field, limit))
    return value


def validate_name(name: object) -> str:
    """Return ``name`` if it is at most 128 characters (code points)."""
    return _validate_text(name, "name", MAX_NAME_LENGTH)


def validate_metadata(metadata: object) -> str:
    """Return ``metadata`` if it is at most 1024 characters (code points)."""
    return _validate_text(metadata, "metadata", MAX_METADATA_LENGTH)


def validate_ttl(ttl: object) -> int:
    """Return ``ttl`` if it is an integer number of seconds in 60..86400."""
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < MIN_TTL or ttl > MAX_TTL:
        raise ValidationError("ttl must be an integer between %d and %d seconds" % (MIN_TTL, MAX_TTL))
    return ttl


def _opt_bool(value: object, field: str) -> Optional[bool]:
    if value is not None and not isinstance(value, bool):
        raise ValidationError("%s must be a bool" % field)
    return value


@dataclass(frozen=True)
class Grants:
    """What the participant may do. Every omitted member means "allowed".

    ``sources=[]`` is different from ``sources=None``: the empty list is kept
    in the token and means no source may be published.
    """

    publish: Optional[bool] = None
    subscribe: Optional[bool] = None
    sources: Optional[Sequence[str]] = None
    #: The participant may send messages to the room. Receiving them needs no grant.
    message: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        """Validated wire form, members in the order the server writes them."""
        out: Dict[str, Any] = {}
        publish = _opt_bool(self.publish, "grants.publish")
        subscribe = _opt_bool(self.subscribe, "grants.subscribe")
        if publish is not None:
            out["publish"] = publish
        if subscribe is not None:
            out["subscribe"] = subscribe
        if self.sources is not None:
            out["sources"] = validate_sources(self.sources)
        message = _opt_bool(self.message, "grants.message")
        if message is not None:
            out["message"] = message
        return out


def grants_to_dict(grants: object) -> Dict[str, Any]:
    """Wire form of a ``Grants`` (a plain mapping with the same members is accepted too)."""
    if isinstance(grants, Grants):
        return grants.to_dict()
    if isinstance(grants, Mapping):
        unknown = set(grants) - {"publish", "subscribe", "sources", "message"}
        if unknown:
            raise ValidationError("grants has unknown members: %s" % ", ".join(sorted(map(str, unknown))))
        return Grants(grants.get("publish"), grants.get("subscribe"), grants.get("sources"), grants.get("message")).to_dict()
    raise ValidationError("grants must be a Grants instance")


def _check_secret(api_secret: object) -> str:
    # Never echo the value: error messages end up in logs.
    if not isinstance(api_secret, str) or not _SECRET_RE.fullmatch(api_secret):
        raise ValidationError("api_secret is not a purpleUMe API key secret (expected pum_sk_<id>_<random>)")
    return api_secret


def key_id_from_secret(api_secret: str) -> str:
    """Return the API key id (``key_<ULID>``) embedded in a secret."""
    m = _SECRET_RE.fullmatch(_check_secret(api_secret))
    assert m is not None
    return "key_" + m.group(1)


def derive_token_key_material(api_secret: str) -> bytes:
    """Return ``HMAC-SHA256(key=secret, message="rtc-token-v1")``: the input of the Ed25519 seed.

    Whoever has it can sign tokens, so keep it as secret as the API secret. It does not
    verify anything; to verify a token, use :func:`derive_public_key`.
    """
    return hmac.new(api_secret.encode("utf-8"), _DERIVE_LABEL, hashlib.sha256).digest()


def derive_verify_key(api_secret: str) -> bytes:
    """Deprecated: the old name of :func:`derive_token_key_material`.

    Despite the name, its result signs tokens and must be kept secret. This name will be
    removed in a later version.
    """
    warnings.warn(
        "derive_verify_key is deprecated: use derive_token_key_material (its result signs tokens; keep it secret)",
        DeprecationWarning,
        stacklevel=2,
    )
    return derive_token_key_material(api_secret)


def derive_signing_seed(api_secret: str) -> bytes:
    """Return the 32-byte Ed25519 seed tokens are signed with: ``HMAC-SHA256(key=key_material, message="rtc-token-ed25519-v1")``."""
    return hmac.new(derive_token_key_material(api_secret), _SIGNING_KEY_LABEL, hashlib.sha256).digest()


def derive_public_key(api_secret: str) -> str:
    """Return the Ed25519 public key that verifies the key's tokens, base64url without padding."""
    return _b64(_ed25519.public_key(derive_signing_seed(api_secret)))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _encode_json(value: Mapping[str, Any]) -> bytes:
    # Go's encoder (HTML escaping off) and json.dumps(ensure_ascii=False) agree
    # on everything except U+2028 / U+2029, which Go always writes escaped.
    # Those two characters can only occur inside strings, so a replace is safe.
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    text = text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return text.encode("utf-8")


def _unix(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationError("%s must be a positive integer (Unix seconds)" % field)
    return value


_CLAIM_ORDER = (
    "iss", "aud", "sub", "jti", "iat", "nbf", "exp", "room", "region",
    "name", "metadata", "grants", "moderation", "maxResolution", "moderationMode",
)  # fmt: skip

#: A room's maximum resolution (claim ``maxResolution``; ``720p`` when absent).
#: ``2160p`` is 4K, for the Enterprise plan.
RESOLUTIONS = ("audio", "720p", "1080p", "2160p")


def validate_max_resolution(value: object) -> str:
    """Return ``value`` if it is a maximum resolution; ``""`` means "not set" (720p), like the server."""
    if not isinstance(value, str) or (value != "" and value not in RESOLUTIONS):
        raise ValidationError('max_resolution must be "audio", "720p", "1080p" or "2160p"')
    return value


#: A room's moderation mode (claim ``moderationMode``; the project's setting
#: when absent): ``auto`` analyses one frame every 1-5 seconds, ``fixed`` one
#: frame every second.
MODERATION_MODES = ("auto", "fixed")


def validate_moderation_mode(value: object) -> str:
    """Return ``value`` if it is a moderation mode; ``""`` means "not set" (the project's setting), like the server."""
    if not isinstance(value, str) or (value != "" and value not in MODERATION_MODES):
        raise ValidationError('moderation_mode must be "auto" or "fixed"')
    return value


def _normalize_claims(key_id: str, claims: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate like the server does and return the claims in wire order."""
    unknown = set(claims) - set(_CLAIM_ORDER)
    if unknown:
        raise ValidationError("unknown claims: %s" % ", ".join(sorted(map(str, unknown))))
    if claims.get("iss", key_id) != key_id:
        raise ValidationError("iss must be the key id of the API secret")
    if claims.get("aud", AUDIENCE) != AUDIENCE:
        raise ValidationError('aud must be "rtc"')
    jti = claims.get("jti")
    if not isinstance(jti, str) or not _JTI_RE.fullmatch(jti):
        raise ValidationError("jti is required (1-128 printable ASCII characters)")
    iat = _unix(claims.get("iat"), "iat")
    nbf = _unix(claims.get("nbf", iat), "nbf")
    exp = _unix(claims.get("exp"), "exp")
    if exp <= iat:
        raise ValidationError("exp must be after iat")
    if exp - iat > MAX_TTL:
        raise ValidationError("exp - iat must not exceed %d seconds" % MAX_TTL)
    if nbf > exp:
        raise ValidationError("nbf must not be after exp")
    out: Dict[str, Any] = {
        "iss": key_id,
        "aud": AUDIENCE,
        "sub": validate_identity(claims.get("sub")),
        "jti": jti,
        "iat": iat,
        "nbf": nbf,
        "exp": exp,
        "room": validate_room(claims.get("room")),
        "region": validate_region(claims.get("region")),
    }
    # Like Go's omitempty: an empty name / metadata is left out.
    name = claims.get("name")
    if name is not None and validate_name(name) != "":
        out["name"] = name
    metadata = claims.get("metadata")
    if metadata is not None and validate_metadata(metadata) != "":
        out["metadata"] = metadata
    grants = claims.get("grants")
    if grants is not None:
        out["grants"] = grants_to_dict(grants)
    moderation = _opt_bool(claims.get("moderation"), "moderation")
    if moderation is not None:
        out["moderation"] = moderation
    # Like Go's omitempty: an empty maxResolution / moderationMode is left out.
    max_resolution = claims.get("maxResolution")
    if max_resolution is not None and validate_max_resolution(max_resolution) != "":
        out["maxResolution"] = max_resolution
    moderation_mode = claims.get("moderationMode")
    if moderation_mode is not None and validate_moderation_mode(moderation_mode) != "":
        out["moderationMode"] = moderation_mode
    return out


def sign_claims(api_secret: str, claims: Mapping[str, Any]) -> str:
    """Low level: sign a complete claim set (``sub``, ``jti``, ``iat``, ``exp``, ``room``, ``region``, ...).

    ``iss`` and ``aud`` are filled in; ``nbf`` defaults to ``iat``. The output
    is deterministic (Ed25519 signatures are). Most callers want
    :meth:`AccessToken.mint`.
    """
    key_id = key_id_from_secret(api_secret)
    ordered = _normalize_claims(key_id, claims)
    # The key id is validated (prefix + ULID), so it needs no JSON escaping.
    header = '{"alg":"%s","typ":"JWT","kid":"%s"}' % (ALG_EDDSA, key_id)
    signing_input = (_b64(header.encode("ascii")) + "." + _b64(_encode_json(ordered))).encode("ascii")
    sig = _ed25519.sign(derive_signing_seed(api_secret), signing_input)
    return signing_input.decode("ascii") + "." + _b64(sig)


def _new_jti(now: float) -> str:
    """A ULID: 48 bits of milliseconds, 80 random bits, Crockford base32."""
    n = ((int(now * 1000) & ((1 << 48) - 1)) << 80) | secrets.randbits(80)
    return "".join(_CROCKFORD[(n >> shift) & 31] for shift in range(125, -1, -5))


class AccessToken:
    """Mints connection tokens for one API key.

    >>> token = AccessToken(api_secret).mint(room="standup", identity="user-42")
    """

    __slots__ = ("_secret", "_key_id")

    def __init__(self, api_secret: str) -> None:
        self._key_id = key_id_from_secret(api_secret)
        self._secret = api_secret

    @property
    def public_key(self) -> str:
        """The Ed25519 public key that verifies this key's EdDSA tokens (base64url)."""
        return derive_public_key(self._secret)

    @property
    def key_id(self) -> str:
        """The API key id (``key_...``); it becomes the token's ``kid`` and ``iss``."""
        return self._key_id

    def __repr__(self) -> str:
        return "AccessToken(key_id=%r, api_secret='pum_sk_***')" % self._key_id

    def mint(
        self,
        *,
        room: str,
        identity: str,
        region: str = DEFAULT_REGION,
        ttl: int = DEFAULT_TTL,
        name: Optional[str] = None,
        metadata: Optional[str] = None,
        grants: Optional[Grants] = None,
        moderation: Optional[bool] = None,
        now: Optional[float] = None,
        jti: Optional[str] = None,
        max_resolution: Optional[str] = None,
        moderation_mode: Optional[str] = None,
    ) -> str:
        """Return a signed connection token for one participant in one room.

        ``region`` is normally left out: it defaults to ``"global"`` and
        purpleUme places the room. A locally signed token never falls back to
        the project's default region. ``ttl`` is in seconds (60..86400). ``now``
        (Unix seconds) and ``jti`` exist for tests; leave them out otherwise.
        ``max_resolution`` is the room's maximum resolution: ``"audio"``,
        ``"720p"`` (the default), ``"1080p"`` (Business plan) or ``"2160p"``
        (4K, Enterprise plan); it sets the price
        of the room's participant minutes and its bitrate caps, and the first
        participant who opens the room fixes it.
        ``moderation_mode`` is the room's moderation mode: ``"auto"`` (one
        frame every 1-5 seconds) or ``"fixed"`` (one frame every second);
        ``None`` keeps the project's setting. It is honoured only when the
        project allows token overrides, and the first participant who opens
        the room fixes it.
        """
        ttl = validate_ttl(ttl)
        t = time.time() if now is None else now
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not t >= 1:
            raise ValidationError("now must be Unix seconds")
        iat = int(t)
        claims: Dict[str, Any] = {
            "sub": identity,
            "jti": _new_jti(t) if jti is None else jti,
            "iat": iat,
            "nbf": iat,
            "exp": iat + ttl,
            "room": room,
            "region": region,
            "name": name,
            "metadata": metadata,
            "grants": grants,
            "moderation": moderation,
            "maxResolution": max_resolution,
            "moderationMode": moderation_mode,
        }
        return sign_claims(self._secret, claims)


def create_token(
    api_secret: str,
    *,
    room: str,
    identity: str,
    region: str = DEFAULT_REGION,
    ttl: int = DEFAULT_TTL,
    name: Optional[str] = None,
    metadata: Optional[str] = None,
    grants: Optional[Grants] = None,
    moderation: Optional[bool] = None,
    now: Optional[float] = None,
    jti: Optional[str] = None,
    max_resolution: Optional[str] = None,
    moderation_mode: Optional[str] = None,
) -> str:
    """Shorthand for ``AccessToken(api_secret).mint(...)``."""
    return AccessToken(api_secret).mint(
        room=room, identity=identity, region=region, ttl=ttl, name=name,
        metadata=metadata, grants=grants, moderation=moderation, now=now, jti=jti,
        max_resolution=max_resolution, moderation_mode=moderation_mode,
    )  # fmt: skip


@dataclass(frozen=True)
class DecodedToken:
    """The header and claims of a token, as decoded WITHOUT any verification."""

    header: Dict[str, Any]
    claims: Dict[str, Any]


def decode_token(token: str) -> DecodedToken:
    """Decode a token for debugging. Nothing is verified: never base a decision on the result."""
    if not isinstance(token, str) or not token or len(token) > _MAX_TOKEN_LENGTH:
        raise ValidationError("token is empty or too long")
    parts = token.split(".")
    if len(parts) != 3:
        raise ValidationError("token is not a compact JWS (three dot-separated segments)")
    try:
        header = json.loads(_unb64(parts[0]).decode("utf-8"))
        claims = json.loads(_unb64(parts[1]).decode("utf-8"))
    except ValueError:  # binascii.Error, UnicodeDecodeError and JSONDecodeError are ValueErrors
        raise ValidationError("token segments are not base64url-encoded JSON") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise ValidationError("token header and payload must be JSON objects")
    return DecodedToken(header=header, claims=claims)
