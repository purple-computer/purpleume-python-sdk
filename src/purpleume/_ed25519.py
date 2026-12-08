"""Ed25519 (RFC 8032, section 5.1), for signing connection tokens.

When the ``cryptography`` package is installed, signing and the public key
come from it (OpenSSL, constant time). The SDK itself has no runtime
dependencies and the standard library has no Ed25519, so without it this
module does the work in pure Python: the key pair of a 32-byte seed, signing,
and verification (used by the tests). That part follows the reference code of
RFC 8032 section 6 with extended coordinates. Both give the same bytes:
Ed25519 signatures are deterministic.

The pure-Python scalar multiplication of secret scalars (the key and the
per-signature nonce) is a Montgomery ladder: the same additions in the same
order for every scalar, with no branch on its bits. Python big integers are
not constant time, so a small timing difference can remain; a token endpoint
that anyone may call many times is the case ``cryptography`` is for.
Verification handles public data only and keeps the plain double-and-add.
"""

from __future__ import annotations

import hashlib
from typing import Any, Optional, Tuple

__all__ = ["public_key", "sign", "verify"]

try:  # optional: used when present
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as _Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding as _Encoding
    from cryptography.hazmat.primitives.serialization import PublicFormat as _PublicFormat

    _crypto: Any = _Ed25519PrivateKey
except Exception:  # not installed, or an installation that cannot load
    _crypto = None

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)

_Point = Tuple[int, int, int, int]  # extended coordinates (X, Y, Z, T), x = X/Z, y = Y/Z, xy = T/Z


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def _add(a: _Point, b: _Point) -> _Point:
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    aa = (y1 - x1) * (y2 - x2) % _P
    bb = (y1 + x1) * (y2 + x2) % _P
    cc = 2 * t1 * t2 * _D % _P
    dd = 2 * z1 * z2 % _P
    e, f, g, h = bb - aa, dd - cc, dd + cc, bb + aa
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(s: int, p: _Point) -> _Point:
    q: _Point = (0, 1, 1, 0)  # neutral element
    while s > 0:
        if s & 1:
            q = _add(q, p)
        p = _add(p, p)
        s >>= 1
    return q


def _cswap(bit: int, a: _Point, b: _Point) -> Tuple[_Point, _Point]:
    """``(b, a)`` when ``bit`` is 1, else ``(a, b)``, without a branch on ``bit``."""
    mask = -bit  # 0 or ...111 (all ones)
    t = [mask & (x ^ y) for x, y in zip(a, b)]
    return (
        (a[0] ^ t[0], a[1] ^ t[1], a[2] ^ t[2], a[3] ^ t[3]),
        (b[0] ^ t[0], b[1] ^ t[1], b[2] ^ t[2], b[3] ^ t[3]),
    )


def _mul_secret(s: int, p: _Point) -> _Point:
    """``s * p`` for a secret ``s`` < 2**255: a Montgomery ladder over all 255
    bits, so the work does not depend on the value of ``s``."""
    r0: _Point = (0, 1, 1, 0)  # neutral element
    r1 = p
    for i in range(254, -1, -1):
        bit = (s >> i) & 1
        r0, r1 = _cswap(bit, r0, r1)
        r0, r1 = _add(r0, r0), _add(r0, r1)
        r0, r1 = _cswap(bit, r0, r1)
    return r0


def _equal(a: _Point, b: _Point) -> bool:
    x1, y1, z1, _ = a
    x2, y2, z2, _ = b
    return (x1 * z2 - x2 * z1) % _P == 0 and (y1 * z2 - y2 * z1) % _P == 0


def _recover_x(y: int, sign: int) -> Optional[int]:
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_GY = 4 * pow(5, _P - 2, _P) % _P
_GX = 15112221349535400772501151409588531511454012693041857206046113283949847762202
_G: _Point = (_GX, _GY, 1, _GX * _GY % _P)
if _recover_x(_GY, 0) != _GX:  # the base point of RFC 8032 5.1
    raise RuntimeError("Ed25519 base point does not decode")


def _compress(p: _Point) -> bytes:
    x, y, z, _ = p
    zinv = pow(z, _P - 2, _P)
    x, y = x * zinv % _P, y * zinv % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _decompress(b: bytes) -> Optional[_Point]:
    if len(b) != 32:
        return None
    y = int.from_bytes(b, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


def _expand(seed: bytes) -> Tuple[int, bytes]:
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = _sha512(seed)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def public_key(seed: bytes) -> bytes:
    """Return the 32-byte public key of a 32-byte seed (RFC 8032 5.1.5)."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    if _crypto is not None:
        try:
            raw: bytes = _crypto.from_private_bytes(seed).public_key().public_bytes(_Encoding.Raw, _PublicFormat.Raw)
            return raw
        except Exception:  # an OpenSSL without Ed25519: the pure-Python way gives the same bytes
            pass
    return _pure_public_key(seed)


def sign(seed: bytes, message: bytes) -> bytes:
    """Return the 64-byte signature of ``message`` (RFC 8032 5.1.6). Deterministic."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    if _crypto is not None:
        try:
            sig: bytes = _crypto.from_private_bytes(seed).sign(message)
            return sig
        except Exception:  # an OpenSSL without Ed25519: the pure-Python way gives the same bytes
            pass
    return _pure_sign(seed, message)


def _pure_public_key(seed: bytes) -> bytes:
    a, _ = _expand(seed)
    return _compress(_mul_secret(a, _G))


def _pure_sign(seed: bytes, message: bytes) -> bytes:
    a, prefix = _expand(seed)
    pub = _compress(_mul_secret(a, _G))
    r = int.from_bytes(_sha512(prefix + message), "little") % _L
    big_r = _compress(_mul_secret(r, _G))
    k = int.from_bytes(_sha512(big_r + pub + message), "little") % _L
    s = (r + k * a) % _L
    return big_r + int.to_bytes(s, 32, "little")


def verify(public: bytes, message: bytes, signature: bytes) -> bool:
    """Report whether ``signature`` is valid for ``message`` (RFC 8032 5.1.7)."""
    if len(public) != 32 or len(signature) != 64:
        return False
    a = _decompress(public)
    if a is None:
        return False
    big_r = _decompress(signature[:32])
    if big_r is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    k = int.from_bytes(_sha512(signature[:32] + public + message), "little") % _L
    return _equal(_mul(s, _G), _add(big_r, _mul(k, a)))
