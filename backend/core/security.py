import json
import logging
import os
import secrets
import uuid
from datetime import timedelta
from functools import cache
from pathlib import Path
from threading import Lock
from typing import Any, Optional, Union

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from backend.utils.path_manager import path_manager
from backend.utils.time import utc_now

password_hasher = PasswordHasher()

logger = logging.getLogger(__name__)

MIN_PASSWORD_LENGTH = 8


SESSION_TOKEN_TYPE = "session"
API_TOKEN_TYPE = "api"
MCP_TOKEN_TYPE = "mcp"

WEB_SESSION_SCOPE = "session:web"
API_ACCESS_SCOPE = "api:full"
MCP_READ_SCOPE = "mcp:read"
# Grants the recoverable write tools on the MCP endpoint only; mcp-type
# tokens remain rejected by every general API route regardless of scope.
# There is deliberately no stronger scope: the connector's destructive
# ceiling is moving a recording to the bin, and permanent deletion exists
# only in the web app.
MCP_WRITE_SCOPE = "mcp:write"

ALGORITHM = "HS256"
DEFAULT_LEGACY_KID = "legacy"
_KEYRING_FILENAME = ".secret_keys.json"
_LEGACY_KEY_FILENAME = ".secret_key"
_keyring_lock = Lock()


def _keyring_path() -> Path:
    return path_manager.user_data_directory / _KEYRING_FILENAME


def _legacy_key_path() -> Path:
    return path_manager.user_data_directory / _LEGACY_KEY_FILENAME


def _new_kid() -> str:
    return f"k_{secrets.token_hex(4)}"


class SigningKeyUnavailableError(RuntimeError):
    """The JWT keyring cannot be loaded, so no token can be signed or verified.

    The message names the file at fault and how to fix it, for the api log.
    """


def _read_keyring_file() -> Optional[dict[str, Any]]:
    keyring_file = _keyring_path()
    try:
        if not keyring_file.exists():
            return None
        content = keyring_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise _key_file_access_error(keyring_file, exc) from exc
    except UnicodeDecodeError as exc:
        raise _malformed_key_file_error(keyring_file, str(exc)) from exc
    if not content.strip():
        # A write cut short, for example by a full disk, leaves the file blank.
        raise _empty_signing_key_error(keyring_file)
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise _malformed_key_file_error(keyring_file, str(exc)) from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("keys"), dict)
        or not isinstance(data.get("active"), str)
        or data["active"] not in data["keys"]
    ):
        raise _malformed_key_file_error(keyring_file, "no usable active key entry")
    if not all(isinstance(key, str) for key in data["keys"].values()):
        raise _malformed_key_file_error(keyring_file, "a key that is not a string")
    return data


def _replace_key_file_remedy(key_file: Path) -> str:
    return (
        f"Delete {key_file} and restart Nojoin to generate a new key (everyone "
        "signed in will have to sign in again), or set the SECRET_KEY "
        "environment variable."
    )


def _empty_signing_key_error(key_file: Path) -> SigningKeyUnavailableError:
    # PyJWT refuses an empty HMAC key, so an empty key would fail every
    # sign-in with a bare 500. Detecting it at load names the file instead.
    return SigningKeyUnavailableError(
        f"The JWT signing key in {key_file} is empty, so no token can be signed "
        f"or verified. {_replace_key_file_remedy(key_file)}"
    )


def _malformed_key_file_error(
    key_file: Path, reason: str
) -> SigningKeyUnavailableError:
    return SigningKeyUnavailableError(
        f"The JWT key file {key_file} is malformed ({reason}), so no token can "
        f"be signed or verified. {_replace_key_file_remedy(key_file)}"
    )


def _key_file_access_error(
    key_file: Path, exc: Union[OSError, UnicodeDecodeError]
) -> SigningKeyUnavailableError:
    if isinstance(exc, IsADirectoryError):
        return SigningKeyUnavailableError(
            f"The JWT key file {key_file} is a directory, so no token can be "
            "signed or verified. A Docker bind mount of a host file that does "
            "not exist creates a directory like this. Remove the directory and "
            "any bind mount of that file (the key lives in the data directory), "
            "then restart Nojoin to generate a new key (everyone signed in will "
            "have to sign in again), or set the SECRET_KEY environment variable."
        )
    return SigningKeyUnavailableError(
        f"Unable to read or write the JWT key file {key_file} ({exc}), so no "
        f"token can be signed or verified. Make sure the api can read and write "
        f"{key_file.parent}, or set the SECRET_KEY environment variable."
    )


def _write_keyring_file(data: dict[str, Any]) -> None:
    keyring_file = _keyring_path()
    keyring_file.parent.mkdir(parents=True, exist_ok=True)
    keyring_file.write_text(
        json.dumps(data, indent=2, sort_keys=True), encoding="utf-8"
    )
    try:
        keyring_file.chmod(0o600)
    except OSError as e:
        logger.warning(
            "Could not set owner-only permissions on keyring file %s: %s",
            keyring_file,
            e,
        )


def _read_legacy_key(legacy_file: Path) -> Optional[str]:
    try:
        if not legacy_file.exists():
            return None
        return legacy_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise _key_file_access_error(legacy_file, exc) from exc
    except UnicodeDecodeError as exc:
        raise _malformed_key_file_error(legacy_file, str(exc)) from exc


def _bootstrap_keyring() -> dict[str, Any]:
    legacy_file = _legacy_key_path()
    _migrate_legacy_secret_file(legacy_file)

    legacy_value = _read_legacy_key(legacy_file)
    if legacy_value is not None:
        if not legacy_value:
            raise _empty_signing_key_error(legacy_file)
        data = {
            "active": DEFAULT_LEGACY_KID,
            "keys": {DEFAULT_LEGACY_KID: legacy_value},
        }
        _write_keyring_file(data)
        try:
            legacy_file.replace(legacy_file.with_name(f"{legacy_file.name}.migrated"))
        except OSError:
            logger.warning(
                "Loaded legacy SECRET_KEY into keyring but could not move legacy file %s.",
                legacy_file,
            )
        else:
            logger.info(
                "Migrated legacy SECRET_KEY into JWT keyring at %s.", _keyring_path()
            )
        return data

    kid = _new_kid()
    data = {"active": kid, "keys": {kid: secrets.token_hex(32)}}
    _write_keyring_file(data)
    return data


def _load_keyring() -> dict[str, Any]:
    """Load the JWT signing keyring.

    Priority:
    1. SECRET_KEY environment variable (treated as a single static key with kid='env').
    2. Persistent keyring file at <user_data>/.secret_keys.json.
    3. Migrate legacy <user_data>/.secret_key into a new keyring, or auto-generate.
    """
    if env_key := os.getenv("SECRET_KEY"):
        return {"active": "env", "keys": {"env": env_key}}

    with _keyring_lock:
        keyring = _read_keyring_file()
        if keyring is None:
            try:
                keyring = _bootstrap_keyring()
            except (OSError, UnicodeDecodeError) as exc:
                # Writing the new keyring, or migrating a desktop-era key file.
                raise _key_file_access_error(_keyring_path(), exc) from exc
    # Checked here rather than in _read_keyring_file so that
    # rotate_signing_key() can still replace an empty active entry.
    if not keyring["keys"][keyring["active"]]:
        raise _empty_signing_key_error(_keyring_path())
    return keyring


def get_signing_keyring() -> dict[str, Any]:
    return _load_keyring()


def get_active_signing_key() -> tuple[str, str]:
    keyring = _load_keyring()
    active_kid = keyring["active"]
    return active_kid, keyring["keys"][active_kid]


def get_signing_key_for_kid(kid: Optional[str]) -> Optional[str]:
    keyring = _load_keyring()
    if not kid:
        # Tokens issued before kid was introduced: fall back to the active key.
        return keyring["keys"].get(keyring["active"])
    return keyring["keys"].get(kid)


def rotate_signing_key(*, retire_others: bool = False) -> str:
    """Generate a new active signing key. Returns the new kid.

    If ``retire_others`` is True, all previously stored keys are removed at
    once (use only when you are certain no live tokens reference them).
    Otherwise old keys are kept so existing tokens keep verifying until
    they expire and you call :func:`prune_signing_keys`.
    """
    if os.getenv("SECRET_KEY"):
        raise RuntimeError(
            "Cannot rotate keyring while SECRET_KEY environment variable is set."
        )
    with _keyring_lock:
        existing = _read_keyring_file() or _bootstrap_keyring()
        new_kid = _new_kid()
        while new_kid in existing["keys"]:
            new_kid = _new_kid()
        if retire_others:
            existing["keys"] = {}
        existing["keys"][new_kid] = secrets.token_hex(32)
        existing["active"] = new_kid
        _write_keyring_file(existing)
        logger.info("Rotated JWT signing key. New active kid=%s.", new_kid)
        return new_kid


def prune_signing_keys(keep_kids: set[str]) -> list[str]:
    """Remove all stored keys whose kid is not in ``keep_kids`` (active kid
    is always kept). Returns the list of removed kids."""
    if os.getenv("SECRET_KEY"):
        return []
    with _keyring_lock:
        existing = _read_keyring_file()
        if existing is None:
            return []
        kept = set(keep_kids) | {existing["active"]}
        removed = [kid for kid in list(existing["keys"]) if kid not in kept]
        for kid in removed:
            existing["keys"].pop(kid, None)
        if removed:
            _write_keyring_file(existing)
            logger.info("Pruned retired JWT signing keys: %s", removed)
        return removed


def _legacy_documents_secret_file(file_name: str) -> Path:
    return Path.home() / "Documents" / "Nojoin" / file_name


def _migrate_legacy_secret_file(
    current_key_file: Path,
    legacy_key_file: Optional[Path] = None,
) -> None:
    legacy_key_file = legacy_key_file or _legacy_documents_secret_file(
        current_key_file.name
    )
    if legacy_key_file == current_key_file or not legacy_key_file.exists():
        return

    legacy_value = legacy_key_file.read_text(encoding="utf-8").strip()
    current_value = None
    if current_key_file.exists():
        current_value = current_key_file.read_text(encoding="utf-8").strip()

    if current_value != legacy_value:
        current_key_file.parent.mkdir(parents=True, exist_ok=True)
        current_key_file.write_text(legacy_value, encoding="utf-8")
        try:
            current_key_file.chmod(0o600)
        except OSError as e:
            logger.warning(
                "Could not set owner-only permissions on migrated secret file %s: %s",
                current_key_file,
                e,
            )
        logger.warning(
            "Migrated legacy SECRET_KEY from %s to %s so tokens survive container restarts.",
            legacy_key_file,
            current_key_file,
        )

    migrated_key_file = legacy_key_file.with_name(f"{legacy_key_file.name}.migrated")
    try:
        legacy_key_file.replace(migrated_key_file)
    except OSError:
        logger.warning(
            "Unable to move legacy SECRET_KEY file %s out of the legacy path.",
            legacy_key_file,
        )


SESSION_TOKEN_EXPIRE_MINUTES = 12 * 60
API_TOKEN_EXPIRE_MINUTES = 60
MCP_TOKEN_EXPIRE_MINUTES = 60

TOKEN_EXPIRY_MINUTES = {
    SESSION_TOKEN_TYPE: SESSION_TOKEN_EXPIRE_MINUTES,
    API_TOKEN_TYPE: API_TOKEN_EXPIRE_MINUTES,
    MCP_TOKEN_TYPE: MCP_TOKEN_EXPIRE_MINUTES,
}

_REVOCABLE_TOKEN_TYPES = frozenset({SESSION_TOKEN_TYPE, API_TOKEN_TYPE, MCP_TOKEN_TYPE})

# The account a user token acts for, by its id, which is never reassigned. The
# username stays in ``sub`` for readers of the claims, but a username can
# change and pass to another account, so verification finds the account by
# this claim (backend.api.deps.resolve_token_user).
USER_ID_CLAIM = "uid"


def _new_jti() -> str:
    return uuid.uuid4().hex


def create_access_token(
    subject: Union[str, Any],
    *,
    token_type: str,
    scopes: Optional[list[str]] = None,
    expires_delta: Optional[timedelta] = None,
    extra_claims: Optional[dict[str, Any]] = None,
    token_version: Optional[int] = None,
    user_id: Optional[int] = None,
) -> str:
    if expires_delta:
        expire = utc_now() + expires_delta
    else:
        minutes = TOKEN_EXPIRY_MINUTES.get(token_type)
        if minutes is None:
            raise ValueError(f"Unsupported token type: {token_type}")
        expire = utc_now() + timedelta(minutes=minutes)

    issued_at = utc_now()
    to_encode: dict[str, Any] = {
        "exp": expire,
        "iat": issued_at,
        "sub": str(subject),
        "token_type": token_type,
        "scopes": sorted(set(scopes or [])),
    }
    if token_type in _REVOCABLE_TOKEN_TYPES:
        to_encode["jti"] = _new_jti()
        if token_version is None:
            raise ValueError(
                f"token_version is required when minting {token_type} tokens."
            )
        to_encode["tv"] = int(token_version)
        if user_id is None:
            raise ValueError(f"user_id is required when minting {token_type} tokens.")
        to_encode[USER_ID_CLAIM] = int(user_id)
    if extra_claims:
        to_encode.update(extra_claims)

    active_kid, signing_key = get_active_signing_key()
    return jwt.encode(
        to_encode,
        signing_key,
        algorithm=ALGORITHM,
        headers={"kid": active_kid},
    )


def decode_access_token(token: str) -> dict[str, Any]:
    """Decode and verify a JWT using the keyring entry indicated by its ``kid``.

    Raises :class:`jwt.PyJWTError` if the token is malformed or cannot be
    verified with any known key. Catch that base class: besides
    :class:`jwt.InvalidTokenError`, ``jwt.decode`` raises
    :class:`jwt.InvalidKeyError` (not an ``InvalidTokenError``) when the
    stored key for the token's ``kid`` is unusable as an HMAC secret. An
    unloadable keyring also raises ``InvalidTokenError``, so every token
    is refused until the keyring is fixed.
    """
    # PyJWT parses the header strictly: a malformed token or a non-string
    # ``kid`` raises InvalidTokenError here, before any key lookup.
    kid = jwt.get_unverified_header(token).get("kid")
    try:
        signing_key = get_signing_key_for_kid(kid)
    except SigningKeyUnavailableError as exc:
        # The api logs the cause at startup and on each sign-in attempt.
        raise jwt.InvalidTokenError("JWT keyring is unavailable") from exc
    if signing_key is None:
        raise jwt.InvalidTokenError("Unknown signing key id")
    return jwt.decode(token, signing_key, algorithms=[ALGORITHM])


def validate_password_policy(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."
        )
    if password.isspace():
        raise ValueError("Password cannot be all whitespace.")
    return password


def hash_user_password(password: str) -> str:
    return get_password_hash(validate_password_policy(password))


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return password_hasher.verify(hashed_password, plain_password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


@cache
def _sign_in_dummy_hash() -> str:
    # A hash of a secret nobody holds, made with the current parameters on
    # first use rather than at import, which would slow every process start.
    return get_password_hash(secrets.token_urlsafe(32))


def verify_sign_in_password(
    plain_password: str, hashed_password: Optional[str]
) -> bool:
    """Check a sign-in password, at the same cost whether the account exists.

    ``hashed_password`` is None when no account has the username given. The
    password is then checked against a hash nobody holds, so the answer takes
    as long as a wrong password for a real account and its timing does not
    tell which usernames exist.
    """
    if hashed_password is None:
        verify_password(plain_password, _sign_in_dummy_hash())
        return False
    return verify_password(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    return password_hasher.hash(password)
