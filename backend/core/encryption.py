import base64
import contextlib
import hashlib
import logging
import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from backend.utils.key_file import create_key_file
from backend.utils.path_manager import path_manager

logger = logging.getLogger(__name__)

# What a person or an assistant is told. The log has the file and the remedy.
ENCRYPTION_KEY_UNAVAILABLE_DETAIL = (
    "Nojoin cannot use its encryption key, so calendars and AI subscriptions are "
    "unavailable. The log of the api or the worker names the file to fix."
)


class EncryptionKeyUnavailableError(RuntimeError):
    """The file that holds the encryption key cannot be used.

    Not a ``ValueError``: decrypt_secret raises that for a secret that another
    key encrypted, and callers answer it by discarding the secret. This says
    nothing about the secret, which is readable again once the file is right.
    """


def _get_encryption_seed() -> str:
    if env_seed := os.getenv("DATA_ENCRYPTION_KEY"):
        return env_seed

    key_file = path_manager.user_data_directory / ".data_encryption_key"
    # Logged here for every caller, since several answer the error with a
    # message of their own that does not name the file.
    try:
        return _key_file_seed(key_file)
    except EncryptionKeyUnavailableError as exc:
        logger.error("%s", exc)
        raise
    except OSError as exc:
        error = EncryptionKeyUnavailableError(
            f"Nojoin could not read or create the encryption key file {key_file}, so "
            f"it cannot read or store calendar and AI subscription credentials: {exc}"
        )
        logger.error("%s", error)
        raise error from exc


def _key_file_seed(key_file: Path) -> str:
    if seed := _read_key_file(key_file):
        return seed

    # First use, by whichever process gets here first. A key left in the legacy
    # folder is taken over, and otherwise a new one is made.
    legacy_key_file = _legacy_documents_key_file(key_file.name)
    legacy_seed = _read_key_file(legacy_key_file)
    create_key_file(key_file, legacy_seed or secrets.token_urlsafe(48))
    seed = _read_key_file(key_file)
    if seed is None:
        raise EncryptionKeyUnavailableError(
            f"The encryption key file {key_file} was removed while it was in use. "
            "Restart Nojoin."
        )
    if legacy_seed == seed and legacy_key_file != key_file:
        with contextlib.suppress(OSError):
            legacy_key_file.replace(
                legacy_key_file.with_name(f"{legacy_key_file.name}.migrated")
            )
    return seed


def _read_key_file(key_file: Path) -> str | None:
    """The key in ``key_file``, or None when there is no such file."""
    try:
        seed = key_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise _unusable_key_file_error(key_file, "is not text") from exc
    if not seed:
        raise _unusable_key_file_error(key_file, "is empty")
    return seed


def _unusable_key_file_error(
    key_file: Path, problem: str
) -> EncryptionKeyUnavailableError:
    return EncryptionKeyUnavailableError(
        f"The encryption key file {key_file} {problem}, so Nojoin cannot read or "
        "store calendar and AI subscription credentials. Put the key back from a "
        "copy of the file. If there is no copy, delete the file and restart: "
        "Nojoin makes a new key and removes the calendar credentials it cannot "
        "read. An administrator then enters the Google and Microsoft client IDs "
        "and secrets again, and people connect their calendars and "
        "subscriptions again."
    )


def _legacy_documents_key_file(file_name: str) -> Path:
    return Path.home() / "Documents" / "Nojoin" / file_name


def _build_fernet() -> Fernet:
    seed = _get_encryption_seed().encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str | None) -> str | None:
    if not value:
        return None
    return _build_fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return _build_fernet().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Stored secret could not be decrypted") from exc
