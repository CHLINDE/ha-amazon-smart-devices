"""Fail closed if the installed library differs from the reviewed source.

This is a compatibility and source-identity check, not a signature or a
sandbox. The interpreter, installed distribution and filesystem are trusted.
"""

from __future__ import annotations

import hashlib
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

LIBRARY_VERSION = "18.0.4+chlinde.beta3"
LIBRARY_COMMIT = "51028f239de0cf261d4b33e8ebf212fc9e9ef5f1"
SOURCE_HASHES = {
    "__init__.py": "3594fc0ce4e33c291672a3aaf597607caedaf13ff3f4d51a8c6992a1eade26c5",
    "api.py": "9b215961b279cf1da10cd57e34972b3544e6cb797167b91f176268679fc813cf",
    "capabilities.py": "569f383aca0f863e051d0209da136f3828ce6fef18c0742847ab3ab419a53902",
    "const/__init__.py": "ab27153bffbe6717d8a33f518a62e00baa346daaf6c0100cfb70e589cde849cc",
    "const/devices.py": "ea0d2f4bdd789d401a8e143eb3b8448de4be44c5fa3f2d4b65c7638cd84e1117",
    "const/http.py": "6b19780942ae9f2d35732dcc0b82b20e8dc10a67039f6b24a9b280337599da0a",
    "const/metadata.py": "763b0cdb57a2b5ca364441ba0cf71282ed45f6bd71f42dad0a8de6abdff5d167",
    "const/queries.py": "ccb32791932a8b6c23c15495745f83599a04124e74383307b59d79e0828f85e9",
    "const/schedules.py": "56de7786c3532c83cf04564d33b40e19b88fa76d11c669fbed2333efe43a59dc",
    "const/sensors.py": "5e2b441eda1b9b04898f59710bde4d4fca26dcf728ae8093700366882a5e13a9",
    "const/sounds.py": "ecbb69ef839db88c28c6a92399c97589bdc5e2a06a2a5f167ad0876068f5db46",
    "exceptions.py": "88d38ce4051d41a37941770802064fd571c42259f238f72b68e4bd6d7a4d41c9",
    "http_wrapper.py": "db3a4a34eb509f91eef5b9be1c3008b8ff542cd404f600298181502233f9cec8",
    "implementation/__init__.py": "e8d5bc3c52fb3075ca129ef234e3f68b2b4a423adca2decdc0bff9f6e1f9f81d",
    "implementation/communication.py": "2af58e6c17045d0d6c37e3334dd4c22d735f053387fcaf73c23939fec6cac806",
    "implementation/device.py": "d03c356f018d3814f3fec3e14d1ee9d5905b4cb9d1ce0f8d68549ced440cb610",
    "implementation/dnd.py": "8bc8fcfca03bd7c612b2ef1e5051c472c0984c1d19d8f743ed20c33f45a4b76e",
    "implementation/feature.py": "eeaae5e19b2761be74a16824fb24aa719506f82562893213547cb9ef472a61c6",
    "implementation/feature_property_definitions.py": "ad4a197841b0e3e16b0bfeafe9b65d528f53e633afa63011d842303b94af318c",
    "implementation/history.py": "c493b9c344df27cac657e05e7a43b23923a7bff68e7fbcf1667bfb58d63964a5",
    "implementation/http2.py": "13ecc051630283ea8a865a94ff096cb565af7a0d30520e82ccedc62c4049e993",
    "implementation/media.py": "98c5103de322f7065178b1b8ea39894668e24fc804ace3bd0b00d9dd19a93369",
    "implementation/notification.py": "3760381e399ebdc2af0af5e45d185e548bca41c4f2f548f31a89da4b83409d73",
    "implementation/sensor.py": "0db22510e115f12b6d008f55784b8bc7bd887d82e5c50af4270812b724ed2727",
    "implementation/sequence.py": "c4bf633bd5f18e0567f3c925a2dbeee50f8e02bf84544104ffcb85630fe879cf",
    "implementation/todo.py": "67925c9aff4c5e2bdab9cce5ea18360ed6de7c308e1d6d7323137299f7aa5e86",
    "login.py": "15c350e0f541aab76b906e0ab681a5fd4bbb6c4a24d909b796ce75ad83aca3c1",
    "security.py": "8ae305f288592be41b65d9bf5d9fdb66ed27d79cbfc50cd9425c690d944ff49d",
    "structures.py": "6db339d310ded6baf7d25b65ac70b28122bf8943e1dd08f7ba3eb32b941b4ef4",
    "utils.py": "72be7c0ac25a19581a257b7b7fbd051ad70297f1d36e0d497f1ffc90d647b64b",
}


class ReviewedLibraryError(RuntimeError):
    """The installed library does not match the reviewed build."""


def library_matches(root: Path) -> bool:
    """Check every Python source against the reviewed normalized digest."""
    try:
        files = {p.relative_to(root).as_posix(): p for p in root.rglob("*.py")}
        return files.keys() == SOURCE_HASHES.keys() and all(
            hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            == SOURCE_HASHES[name]
            for name, path in files.items()
        )
    except (OSError, ValueError):
        return False


def require_reviewed_library() -> None:
    """Refuse authentication with an unreviewed library build."""
    try:
        spec = find_spec("aioamazondevices")
        if (
            version("aioamazondevices") == LIBRARY_VERSION
            and spec is not None
            and spec.origin is not None
            and library_matches(Path(spec.origin).parent)
        ):
            return
    except (ImportError, OSError, TypeError, ValueError):
        pass
    raise ReviewedLibraryError(
        "Reviewed aioamazondevices build required; see development instructions"
    )
