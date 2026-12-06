"""What purpleume.rtc needs: the extra, and the right versions of two packages
whose private parts it touches."""

from __future__ import annotations

import asyncio
import inspect
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def python(code: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)


def test_the_base_package_needs_nothing() -> None:
    r = python(
        "import sys\n"
        "for m in ('av', 'aiortc', 'aioice', 'websockets', 'httpx'): sys.modules[m] = None\n"
        "import purpleume\n"
        "assert not any(m.startswith('purpleume.rtc') for m in sys.modules)"
    )
    assert r.returncode == 0, r.stderr


def test_without_the_extra() -> None:
    r = python("import sys; sys.modules['aiortc'] = None; import purpleume.rtc")
    assert r.returncode == 1
    last = r.stderr.strip().splitlines()[-1]
    if sys.version_info < (3, 11):
        assert "Python 3.11" in last
    else:
        assert last.startswith("ImportError: ") and 'pip install "purpleume[rtc]"' in last


def _wanted() -> Dict[str, List[str]]:
    """The extra "rtc" of pyproject.toml: package -> [lowest, below]."""
    text = PYPROJECT.read_text(encoding="utf-8")
    block = re.search(r"^rtc = \[(.*?)^\]", text, re.M | re.S)
    assert block is not None
    return {m[1]: [m[2], m[3]] for m in re.finditer(r'"(\w+)>=([\d.]+),<([\d.]+)"', block[1])}


def test_ranges_match() -> None:
    pytest.importorskip("aiortc")
    from purpleume.rtc import _aiortc

    wanted = _wanted()
    assert set(wanted) == {"aiortc", "aioice", "av", "websockets", "httpx"}
    assert {k: tuple(wanted[k]) for k in _aiortc.SUPPORTED} == _aiortc.SUPPORTED


def test_wrong_versions_are_named() -> None:
    pytest.importorskip("aiortc")
    from purpleume.rtc import _aiortc

    good = {"aiortc": "1.17.9", "aioice": "0.15.1"}
    _aiortc.check_versions(good.__getitem__)
    for name, version in (("aiortc", "1.17.1"), ("aiortc", "1.18.0"), ("aioice", "0.15.0"), ("aioice", "1.0")):
        with pytest.raises(ImportError) as e:
            _aiortc.check_versions({**good, name: version}.__getitem__)
        assert name in str(e.value) and version in str(e.value) and "purpleume[rtc]" in str(e.value)


def test_private_parts_exist() -> None:
    """Every private name that _aiortc.py relies on, and how it is used."""
    pytest.importorskip("aiortc")
    import aioice.ice
    import aioice.turn
    import aiortc.jitterbuffer
    import aiortc.rtcicetransport
    import aiortc.rtcrtpreceiver
    import aiortc.rtp

    def source(x: Any) -> str:
        return inspect.getsource(x)

    receiver = source(aiortc.rtcrtpreceiver.RTCRtpReceiver)
    for name in ("self.__jitter_buffer.add(", "packet, retransmitted=retransmitted", "self.__codecs.get(packet.payload_type)"):
        assert name in receiver
    assert "packet._data = depayload(codec, packet.payload)" in receiver
    assert "self._connection = " in source(aiortc.rtcicetransport)
    connection = source(aioice.ice.Connection)
    for name in ("self._nominated", "self._protocols", "self._closing = True", "create_task(self.query_consent())"):
        assert name in connection
    pair_request = inspect.signature(aioice.ice.Connection._pair_request)
    assert list(pair_request.parameters) == ["self", "pair", "request", "consent"]
    assert "nominate" in inspect.signature(aioice.ice.Connection.build_request).parameters
    for name in ("self.__close_task", "self.__inner_protocol.transport"):
        assert name in source(aioice.turn.TurnTransport)
    assert list(inspect.signature(aiortc.jitterbuffer.JitterBuffer.add).parameters) == ["self", "packet", "retransmitted"]


def test_closing_during_a_write() -> None:
    """On Windows such a socket never says that it is closed (see _finish_closing)."""
    pytest.importorskip("aiortc")
    import aiortc

    from purpleume.rtc import _aiortc

    async def main() -> None:
        pc = aiortc.RTCPeerConnection()
        transceiver = pc.addTransceiver("audio")
        await pc.setLocalDescription(await pc.createOffer())
        protocols = list(_aiortc._connection(transceiver)._protocols)
        assert protocols
        for p in protocols:
            for _ in range(20):
                p.transport.sendto(b"x" * 1000, p.transport.get_extra_info("sockname")[:2])
        await asyncio.wait_for(_aiortc.close_peer(pc), 1.5)
        await asyncio.sleep(0)
        assert len(asyncio.all_tasks()) == 1

    asyncio.run(main())


def test_private_parts_are_used_in_one_file() -> None:
    folder = PYPROJECT.parent / "src" / "purpleume" / "rtc"
    for path in folder.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        if path.name != "_aiortc.py":
            assert "_RTC" not in text and "query_consent" not in text and "._data" not in text, path.name
