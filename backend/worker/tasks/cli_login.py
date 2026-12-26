"""ChatGPT (Codex) device-login in the io lane.

The connect endpoint dispatches here because only ``worker-io`` has the codex
binary and a pty. This drives ``codex login --device-auth`` (see
:mod:`backend.processing.cli.codex_login`), publishes the verification URL + code
to Redis for the API to relay to the browser, and on success stores the resulting
``auth.json`` encrypted, then wipes the plaintext copy (encrypted-at-rest).

Long-lived: the task blocks a worker-io slot until the user approves or the code
lapses (~15 min). Acceptable for an infrequent connect action, because a user has
one sign-in at a time: ``attempt`` names it, and a task whose attempt the user has
replaced by starting again ends within a few seconds, or before it begins.
"""

from backend.core.single_flight import release_claim
from backend.processing.cli.codex_login import (
    CodexLoginError,
    CodexLoginReplaced,
    codex_home_for,
    run_device_login,
)
from backend.processing.engines.errors import is_task_interruption
from backend.processing.live_ai_backoff import bump_epoch
from backend.services.cli_oauth import codex_oauth
from backend.services.cli_oauth.persistence import store_codex_auth_blob_sync

from .constants import *  # noqa: F401,F403 - shared task imports (celery_app, logger)


@celery_app.task(  # noqa: F405
    name="backend.worker.tasks.codex_device_login_task",
    bind=True,  # noqa: F405
)
def codex_device_login_task(self, user_id: int, attempt: str) -> None:
    def _is_current() -> bool:
        return codex_oauth.login_is_current(user_id, attempt)

    def _publish(state: dict) -> None:
        if _is_current():
            codex_oauth.publish_login_state(user_id, attempt, state)

    def _publish_code(verification_uri: str, user_code: str) -> None:
        _publish(
            {
                "status": codex_oauth.STATUS_AWAITING,
                "verification_uri": verification_uri,
                "user_code": user_code,
            }
        )

    if not _is_current():
        logger.info("Skipped a replaced Codex sign-in for user %s.", user_id)  # noqa: F405
        return
    try:
        auth_blob = run_device_login(user_id, _publish_code, is_current=_is_current)
        store_codex_auth_blob_sync(user_id, auth_blob)
        # A subscription stopped for a lost credential is tried again. Here,
        # not where the browser polls: the dialog may have closed before the
        # user approved on the other device.
        bump_epoch()
        # No plaintext credential left at rest: the driver re-materialises
        # auth.json per inference from the encrypted store.
        _wipe_auth_json(user_id)
        # Said whichever sign-in is current: the user approved this one, so it
        # takes the place of one started since, which then ends.
        codex_oauth.publish_login_state(
            user_id, attempt, {"status": codex_oauth.STATUS_CONNECTED}
        )
        logger.info("Codex device login connected for user %s.", user_id)  # noqa: F405
    except CodexLoginReplaced:
        _wipe_auth_json(user_id)
        logger.info("Ended a replaced Codex sign-in for user %s.", user_id)  # noqa: F405
    except CodexLoginError as exc:
        _wipe_auth_json(user_id)
        _publish({"status": codex_oauth.STATUS_FAILED, "detail": str(exc)[:200]})
        logger.warning(  # noqa: F405
            "Codex device login failed for user %s: %s", user_id, exc
        )
    except Exception as exc:  # noqa: BLE001 -- boundary: report any failure to the client
        _wipe_auth_json(user_id)
        _publish({"status": codex_oauth.STATUS_FAILED, "detail": "Sign-in failed."})
        logger.exception(  # noqa: F405
            "Codex device login errored for user %s: %s", user_id, exc
        )
        if is_task_interruption(exc):
            raise


def _wipe_auth_json(user_id: int) -> None:
    try:
        (codex_home_for(user_id) / "auth.json").unlink(missing_ok=True)
    except OSError:
        pass


@celery_app.task(  # noqa: F405
    name="backend.worker.tasks.refresh_codex_models_task",
    bind=True,  # noqa: F405
)
def refresh_codex_models_task(self, claim_token: str | None = None) -> None:
    """Fetch the codex model catalogue and cache it for the model picker.

    ``claim_token`` is the caller's hold on the one fetch allowed at a time,
    freed once there is a catalogue to serve."""
    from backend.processing.cli.codex_models import fetch_model_catalog

    models = fetch_model_catalog()
    if models:
        codex_oauth.publish_model_catalog(models)
        if claim_token:
            release_claim(codex_oauth.CATALOG_REFRESH_CLAIM, claim_token)
        logger.info(  # noqa: F405
            "Refreshed Codex model catalogue (%d models).", len(models)
        )
    else:
        logger.warning("Codex model catalogue refresh returned no models.")  # noqa: F405
