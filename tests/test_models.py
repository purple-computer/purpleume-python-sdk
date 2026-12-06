from __future__ import annotations

import ast
import datetime as dt
from pathlib import Path

import pytest

import purpleume
from purpleume.models import _Malformed, parse_datetime

SRC = Path(purpleume.__file__).parent
UTC = dt.timezone.utc


@pytest.mark.parametrize(
    "text, want",
    [
        ("2026-11-15T10:00:00Z", dt.datetime(2026, 11, 15, 10, tzinfo=UTC)),
        ("2026-11-15T10:00:00z", dt.datetime(2026, 11, 15, 10, tzinfo=UTC)),
        ("2026-11-15T10:00:00+00:00", dt.datetime(2026, 11, 15, 10, tzinfo=UTC)),
        ("2026-11-15T10:00:00.5Z", dt.datetime(2026, 11, 15, 10, 0, 0, 500000, tzinfo=UTC)),
        ("2026-11-15T10:00:00.123Z", dt.datetime(2026, 11, 15, 10, 0, 0, 123000, tzinfo=UTC)),
        ("2026-11-15T10:00:00.123456789Z", dt.datetime(2026, 11, 15, 10, 0, 0, 123456, tzinfo=UTC)),
        ("2026-11-15T19:00:00+09:00", dt.datetime(2026, 11, 15, 10, tzinfo=UTC)),
        ("2026-11-15T02:30:00.25-07:30", dt.datetime(2026, 11, 15, 10, 0, 0, 250000, tzinfo=UTC)),
    ],
)
def test_parse_datetime(text: str, want: dt.datetime) -> None:
    got = parse_datetime(text)
    assert got == want and got.tzinfo is not None


@pytest.mark.parametrize("text", ["", "2026-11-15", "2026-11-15T10:00:00", "yesterday", "2026-13-40T10:00:00Z"])
def test_parse_datetime_rejects(text: str) -> None:
    with pytest.raises(_Malformed):
        parse_datetime(text)


def test_public_names_exist_and_py_typed_ships() -> None:
    for name in purpleume.__all__:
        assert hasattr(purpleume, name), name
    assert (SRC / "py.typed").is_file()


def test_importing_the_package_does_not_import_httpx() -> None:
    import subprocess
    import sys

    code = "import sys, purpleume; sys.exit(1 if 'httpx' in sys.modules else 0)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_source_stays_python_39_compatible() -> None:
    """Only 3.14 can be executed here, so at least parse every module as 3.9
    and require postponed annotations (X | None in annotations is then legal)."""
    for path in sorted(SRC.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path), feature_version=(3, 9))
        if path.name != "_version.py":
            assert "from __future__ import annotations" in text, path.name
        for node in ast.walk(tree):
            assert not isinstance(node, getattr(ast, "Match", ())), "%s uses match" % path.name
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "dataclass":
                kw = {k.arg for k in node.keywords}
                assert not kw & {"slots", "kw_only", "match_args"}, "%s: 3.10+ dataclass option" % path.name
