from __future__ import annotations

import sys
from typing import cast

import keyring
import keyring.errors

from freecode.observability.events import DecisionEvent, emit_decision

SERVICE_NAME = "freecode"


class KeyringUnavailable(RuntimeError):
    ...


_PLATFORM_REMEDIATION: dict[str, str] = {
    "win32": (
        "Windows Credential Manager unavailable. Verify the 'Credential Manager' "
        "service is running. If you are on Windows Server Core, install a keyring "
        "backend (`pip install keyrings.alt` for an encrypted file backend) and "
        "configure it before retrying."
    ),
    "darwin": (
        "macOS Keychain unavailable. Run `security list-keychains` to confirm a "
        "keychain is present and unlocked. If running over SSH, log in to a GUI "
        "session first to unlock the login keychain."
    ),
    "linux": (
        "No Secret Service backend available. Install `gnome-keyring` (or any "
        "other Secret-Service-compatible daemon), or `pip install keyrings.alt` "
        "for an encrypted file backend. Headless servers can use `keyring-pass`."
    ),
}


def _platform_remediation() -> str:
    if sys.platform.startswith("linux"):
        return _PLATFORM_REMEDIATION["linux"]
    return _PLATFORM_REMEDIATION.get(sys.platform, _PLATFORM_REMEDIATION["linux"])


def _wrap_keyring_failure(operation: str, exc: BaseException) -> KeyringUnavailable:
    return KeyringUnavailable(
        f"freecode {operation} failed: {exc.__class__.__name__}: {exc}\n"
        f"Remediation: {_platform_remediation()}"
    )


def _win_vault_get_password(provider_id: str) -> str | None:
    try:
        from keyring.backends.Windows import DecodingCredential, WinVaultKeyring
    except ImportError:
        return None
    try:
        vault = WinVaultKeyring()  # type: ignore[no-untyped-call]
    except RuntimeError:
        return None
    compound = vault._compound_name(provider_id, SERVICE_NAME)  # type: ignore[no-untyped-call]
    for target in (compound, SERVICE_NAME):
        try:
            res = vault._read_credential(target)  # type: ignore[no-untyped-call]
        except Exception:
            continue
        if res is None or res.get("UserName") != provider_id:
            continue
        return cast(str | None, DecodingCredential(res).value)
    return None


_win_vault_reader = _win_vault_get_password


def store_api_key(provider_id: str, api_key: str) -> None:
    if not provider_id:
        raise ValueError("provider_id must be non-empty")
    if not api_key:
        raise ValueError("api_key must be non-empty")
    try:
        keyring.set_password(SERVICE_NAME, provider_id, api_key)
    except keyring.errors.KeyringError as exc:
        raise _wrap_keyring_failure("set_password", exc) from exc
    except Exception as exc:
        raise _wrap_keyring_failure("set_password", exc) from exc


def get_api_key(provider_id: str) -> str | None:
    if not provider_id:
        raise ValueError("provider_id must be non-empty")
    try:
        value: str | None = None
        if sys.platform == "win32":
            value = _win_vault_reader(provider_id)
        if value is None:
            value = keyring.get_password(SERVICE_NAME, provider_id)
    except keyring.errors.KeyringError as exc:
        raise _wrap_keyring_failure("get_password", exc) from exc
    except Exception as exc:
        raise _wrap_keyring_failure("get_password", exc) from exc
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    emit_decision(
        DecisionEvent(
            "security.key.accessed",
            {"provider_id": provider_id, "present": True},
        )
    )
    return value


def delete_api_key(provider_id: str) -> None:
    if not provider_id:
        raise ValueError("provider_id must be non-empty")
    try:
        keyring.delete_password(SERVICE_NAME, provider_id)
    except keyring.errors.PasswordDeleteError:
        return
    except keyring.errors.KeyringError as exc:
        raise _wrap_keyring_failure("delete_password", exc) from exc
    except Exception as exc:
        raise _wrap_keyring_failure("delete_password", exc) from exc
