#!/usr/bin/env python3
"""Local Alexa discovery: aggregate counts only, no credential cache or raw export."""

from __future__ import annotations

import argparse
import asyncio
import getpass
from importlib import import_module, util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from typing import Any
import warnings

PKG_DIR = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "amazon_smart_devices"
)


def _load_module(name: str) -> Any:
    spec = util.spec_from_file_location(f"ast_{name}", PKG_DIR / f"{name}.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Discovery module unavailable")
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _secret(prompt: str) -> str:
    """Never fall back to echoed input when a terminal is unavailable."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", "-e", help="Amazon email (prompted if omitted)")
    return parser


async def _discover(email: str) -> dict[str, Any]:
    _load_module("library_identity").require_reviewed_library()
    api_mod = import_module("aioamazondevices.api")
    structures = import_module("aioamazondevices.structures")
    aiohttp = import_module("aiohttp")
    login_mod = _load_module("login")
    client_mod = _load_module("api")
    # The library needs a settings path. Never reuse an existing credential cache.
    with TemporaryDirectory(prefix="amazon-discovery-") as temp:
        async with aiohttp.ClientSession(trust_env=False) as session:
            password = _secret("Amazon password: ")
            try:
                api = api_mod.AmazonEchoApi(
                    session,
                    email,
                    password,
                    save_data=structures.AmazonSaveDataConfig(path=Path(temp)),
                )
            finally:
                del password
            attempt = None
            try:
                attempt = login_mod.create_login(api)
                await attempt.async_submit_credentials()
                for _ in range(3):
                    code = _secret("Amazon one-time code: ")
                    try:
                        await attempt.async_submit_otp(code)
                        break
                    except login_mod.InvalidOtp:
                        print("Code rejected; enter a new code.", file=sys.stderr)
                    finally:
                        del code
                else:
                    raise RuntimeError("Login attempt limit reached")
            finally:
                if attempt is not None:
                    attempt.discard()
                # The CLI owns this API instance and session.
                api._session_state_data.clear_login_password()  # noqa: SLF001
            client = client_mod.AlexaSmartHomeClient(api)
            endpoints = await client.async_list_endpoints()
            supported = [e for e in endpoints if client_mod.device_kind(e)]
            ids = [e["endpointId"] for e in supported]
            counts = {"thermostat": 0, "smart_plug": 0}
            for endpoint in supported:
                kind = client_mod.device_kind(endpoint)
                if kind in counts:
                    counts[kind] += 1
            try:
                rich_count = len(await client.async_get_states(ids, rich=True))
            except client_mod.AlexaGraphQLError as err:
                if not err.schema_incompatible:
                    raise
                rich_count = None
            result = {
                "library_devices": len(await api.get_devices_data()),
                "endpoints": len(endpoints),
                "supported": counts,
                "rich_states": rich_count,
                "minimal_states": len(await client.async_get_states(ids, rich=False)),
            }
            phoenix = client_mod.parse_phoenix(await client.async_get_phoenix())
            result["phoenix_supported"] = sum(
                client_mod.phoenix_is_supported(item) for item in phoenix
            )
            return result


def main() -> int:
    args = _parser().parse_args()
    try:
        email = args.email or input("Amazon email: ").strip()
        result = asyncio.run(_discover(email))
    except (Exception, KeyboardInterrupt):
        print(
            "Discovery failed or cancelled. No raw response is exported.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
