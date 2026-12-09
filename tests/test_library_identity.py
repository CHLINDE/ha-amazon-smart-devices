"""Source-identity and CLI secret-input regression tests."""

import getpass
from importlib.util import find_spec
from pathlib import Path
import shutil
from unittest.mock import patch

import pytest

from custom_components.amazon_smart_devices.library_identity import (
    SOURCE_HASHES,
    library_matches,
    require_reviewed_library,
)
from scripts import discover


def test_installed_reviewed_library() -> None:
    require_reviewed_library()
    assert len(SOURCE_HASHES) == 30


@pytest.mark.parametrize("change", ["missing", "modified", "extra"])
def test_source_mismatch(tmp_path: Path, change: str) -> None:
    spec = find_spec("aioamazondevices")
    assert spec is not None and spec.origin is not None
    root = tmp_path / "library"
    shutil.copytree(Path(spec.origin).parent, root)
    assert library_matches(root)
    path = root / "login.py"
    if change == "missing":
        path.unlink()
    elif change == "modified":
        path.write_bytes(path.read_bytes() + b"\n# changed\n")
    else:
        (root / "unexpected.py").write_text("# extra\n", encoding="utf-8")
    assert not library_matches(root)


def test_wrong_version_refused() -> None:
    with (
        patch(
            "custom_components.amazon_smart_devices.library_identity.version",
            return_value="99.0",
        ),
        pytest.raises(RuntimeError, match="Reviewed aioamazondevices build required"),
    ):
        require_reviewed_library()


@pytest.mark.parametrize("flag", ["--password", "--otp", "--no-redact", "--debug"])
def test_discovery_rejects_unsafe_options(flag: str) -> None:
    with pytest.raises(SystemExit):
        discover._parser().parse_args([flag])


def test_discovery_refuses_echoed_secret() -> None:
    with (
        patch("scripts.discover.getpass.getpass", side_effect=getpass.GetPassWarning),
        pytest.raises(getpass.GetPassWarning),
    ):
        discover._secret("Secret: ")


def test_qs01b_library_read_failure_is_rejected(tmp_path: Path) -> None:
    """A filesystem failure must never count as a matching source tree."""
    with patch.object(Path, "rglob", side_effect=OSError("synthetic")):
        assert not library_matches(tmp_path)


@pytest.mark.parametrize("error", [ImportError, OSError, TypeError, ValueError])
def test_qs01b_identity_lookup_failure_is_rejected(
    error: type[Exception],
) -> None:
    """An unavailable identity check fails closed without leaking error text."""
    marker = "SYNTHETIC_IDENTITY_ERROR"
    with (
        patch(
            "custom_components.amazon_smart_devices.library_identity.find_spec",
            side_effect=error(marker),
        ),
        pytest.raises(
            RuntimeError, match="Reviewed aioamazondevices build required"
        ) as caught,
    ):
        require_reviewed_library()
    assert marker not in str(caught.value)
