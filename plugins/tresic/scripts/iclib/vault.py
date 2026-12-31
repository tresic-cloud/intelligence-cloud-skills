"""The operating system's own keychain, and nothing else: macOS Keychain, Windows Credential Manager, or the Secret Service
or KWallet on Linux. keyring settings that would choose another store (a plain file, say) are ignored. On Windows an entry stays
on this computer: it doesn't roam with the person's profile.
"""
import os, sys

BACKEND = None  # replaced by the offline checks
NONE = "The OS keychain isn't available to ic."


class VaultError(Exception):
    pass


def backend():
    global BACKEND
    if BACKEND is not None:
        return BACKEND
    try:
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
            BACKEND = Keyring()
        elif os.name == "nt":
            from keyring.backends.Windows import WinVaultKeyring
            WinVaultKeyring.priority  # raises when it can't work here
            BACKEND = WinVaultKeyring()
            BACKEND.persist = "local machine"
        else:
            from keyring.backends import SecretService, kwallet
            for cls in (SecretService.Keyring, kwallet.DBusKeyring):
                try:
                    cls.priority
                except Exception:  # noqa: BLE001  not running on this desktop
                    continue
                BACKEND = cls()
                break
    except Exception:  # noqa: BLE001
        BACKEND = None
    if BACKEND is None:
        raise VaultError(NONE)
    return BACKEND


def get(service, account):
    try:
        return backend().get_password(service, account)
    except Exception:  # noqa: BLE001
        raise VaultError(NONE) from None


def put(service, account, value):
    try:
        backend().set_password(service, account, value)
    except Exception:  # noqa: BLE001
        raise VaultError(NONE) from None


def remove(service, account):
    """Deletes an entry. Raises VaultError unless it is really gone (or was never there)."""
    try:
        backend().delete_password(service, account)
    except Exception:  # noqa: BLE001  not there, or couldn't be deleted: look
        if get(service, account) is not None:
            raise VaultError("The OS keychain didn't delete the key.") from None
