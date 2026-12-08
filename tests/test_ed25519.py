"""Ed25519 against the test vectors of RFC 8032, section 7.1: the pure-Python
way and, when installed, the ``cryptography`` one."""

from __future__ import annotations

import hashlib

import pytest

from purpleume import _ed25519

# (secret key = seed, public key, message, signature), all hex.
RFC8032 = [
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
    (  # TEST SHA(abc): the message is SHA-512("abc")
        "833fe62409237b9d62ec77587520911e9a759cec1d19755b7da901b96dca3d42",
        "ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf",
        hashlib.sha512(b"abc").hexdigest(),
        "dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b58909351fc9ac90b3ecfdfbc7c66431e0303dca179c138ac17ad9bef1177331a704",
    ),
]


@pytest.mark.parametrize("seed, pub, msg, sig", RFC8032, ids=["test1", "test2", "test3", "sha-abc"])
def test_rfc8032_vectors(seed: str, pub: str, msg: str, sig: str) -> None:
    s, m = bytes.fromhex(seed), bytes.fromhex(msg)
    assert _ed25519.public_key(s).hex() == pub
    assert _ed25519.sign(s, m).hex() == sig
    assert _ed25519.verify(bytes.fromhex(pub), m, bytes.fromhex(sig))
    # The pure-Python way (the ladder) gives the same bytes as whatever sign() used.
    assert _ed25519._pure_public_key(s).hex() == pub
    assert _ed25519._pure_sign(s, m).hex() == sig


def test_without_cryptography(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_ed25519, "_crypto", None)
    seed, pub, msg, sig = RFC8032[1]
    assert _ed25519.public_key(bytes.fromhex(seed)).hex() == pub
    assert _ed25519.sign(bytes.fromhex(seed), bytes.fromhex(msg)).hex() == sig


def test_ladder_matches_double_and_add() -> None:
    for k in (0, 1, 2, 3, 2**254 + 12345, _ed25519._L - 1, 2**255 - 1):
        assert _ed25519._compress(_ed25519._mul_secret(k, _ed25519._G)) == _ed25519._compress(_ed25519._mul(k, _ed25519._G))


def test_verify_rejects_tampering() -> None:
    seed, pub, msg, sig = (bytes.fromhex(x) for x in RFC8032[2])
    assert not _ed25519.verify(pub, msg + b"x", sig)
    for i in (0, 31, 32, 63):
        bad = bytearray(sig)
        bad[i] ^= 1
        assert not _ed25519.verify(pub, msg, bytes(bad))
    # s >= L (a malleated signature) is refused.
    s = int.from_bytes(sig[32:], "little") + 2**252 + 27742317777372353535851937790883648493
    assert not _ed25519.verify(pub, msg, sig[:32] + s.to_bytes(32, "little"))
    assert not _ed25519.verify(pub[:31], msg, sig)
    assert not _ed25519.verify(pub, msg, sig[:63])
    other = _ed25519.public_key(bytes(32))
    assert not _ed25519.verify(other, msg, sig)


def test_seed_must_be_32_bytes() -> None:
    for bad in (b"", bytes(31), bytes(33)):
        with pytest.raises(ValueError):
            _ed25519.sign(bad, b"m")
        with pytest.raises(ValueError):
            _ed25519.public_key(bad)
