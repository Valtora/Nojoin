"""How the settings API shows and checks the per-user processing tuning values.

The values themselves, their bounds and how processing resolves them live in
backend/processing/processing_tuning.py. This module holds what the settings
routes add on top: the view GET gives of a stored value processing would
ignore, and the floor/merge check a save must pass.
"""

from __future__ import annotations

from typing import Any

from backend.processing.processing_tuning import (
    PHANTOM_EMBEDDING_FLOOR_KEY,
    PHANTOM_MERGE_THRESHOLD_KEY,
    TUNING_KEYS,
    PhantomThresholdConflict,
    normalise_tuning_value,
    phantom_thresholds_conflict,
    validate_tuning_candidate,
)

PHANTOM_PAIR_KEYS = (PHANTOM_EMBEDDING_FLOOR_KEY, PHANTOM_MERGE_THRESHOLD_KEY)
# The settings page's words for each half of the pair, used in its error.
PHANTOM_PAIR_NAMES = {
    PHANTOM_EMBEDDING_FLOOR_KEY: "the noise limit",
    PHANTOM_MERGE_THRESHOLD_KEY: "the merge limit",
}
# Read-only in GET: the install's flat config.json tuning values the settings
# page needs, keyed by tuning key (null where unset or unusable). Today that
# is the phantom pair, so the page runs the floor/merge check on the values
# processing will actually use.
PROCESSING_TUNING_INSTALL_KEY = "processing_tuning_install"


def phantom_pair_in_effect(
    install: dict[str, Any], user: dict[str, Any]
) -> dict[str, Any]:
    """The phantom pair as processing reads it: the user's values over the install's.

    The worker's settings are ``config.json`` overlaid with the user's non-null
    values, so checking the pair against anything else could accept a pair
    processing then discards, or reject one it would use.
    """
    return {
        key: user[key] if user.get(key) is not None else install.get(key)
        for key in PHANTOM_PAIR_KEYS
    }


def phantom_pair_as_shown(
    user: dict[str, Any], install: dict[str, Any]
) -> dict[str, Any]:
    """The user's phantom pair as GET shows it, with unset as ``None``.

    A half reads as unset when it is unusable, and both do when the pair in
    effect conflicts. Unusable values are cleared first, so the conflict check
    counts an unset half as the install's value, as processing does.
    """
    shown = {
        key: normalise_tuning_value(key, user.get(key)) for key in PHANTOM_PAIR_KEYS
    }
    if phantom_thresholds_conflict(phantom_pair_in_effect(install, shown)):
        return dict.fromkeys(PHANTOM_PAIR_KEYS)
    return shown


def normalise_processing_tuning(
    merged: dict[str, Any], install: dict[str, Any]
) -> None:
    """Show unusable stored tuning values as unset, and add the install's pair.

    Processing ignores a stored value that no longer validates (hand-edited,
    restored from a backup, or written before a bound tightened), and a stored
    phantom value that conflicts with the other half in effect, so neither is
    shown. A client that posts back the whole object it read would otherwise
    fail on such a value with every later save; with it shown as unset, the
    post-back always passes.
    """
    for key in TUNING_KEYS:
        merged[key] = normalise_tuning_value(key, merged.get(key))
    merged.update(phantom_pair_as_shown(merged, install))
    merged[PROCESSING_TUNING_INSTALL_KEY] = {
        key: normalise_tuning_value(key, install.get(key)) for key in PHANTOM_PAIR_KEYS
    }


def clear_hidden_phantom_half(
    current: dict[str, Any], update_data: dict[str, Any], install: dict[str, Any]
) -> None:
    """Clear the stored half of the phantom pair a save leaves out, if GET hides it.

    The settings page shows such a half as unset and sends only the keys it
    changed. Setting the other half would otherwise bring the hidden value back
    into force beside it, or refuse the save over a value the user cannot see.
    Clearing it leaves the pair as the page showed it, as a save that posts
    both halves does.
    """
    touched = [key for key in PHANTOM_PAIR_KEYS if key in update_data]
    if not touched or len(touched) == len(PHANTOM_PAIR_KEYS):
        return
    shown = phantom_pair_as_shown(current, install)
    for key in PHANTOM_PAIR_KEYS:
        hidden = shown[key] is None and current.get(key) is not None
        if key not in update_data and hidden:
            update_data[key] = None


def validate_processing_tuning(
    candidate: dict[str, Any], update_data: dict[str, Any], install: dict[str, Any]
) -> None:
    """Reject a save that would leave the phantom thresholds unusable.

    Checked on the pair processing would use: the user's values over the
    install's ``config.json`` ones. Skipped when the save does not touch the
    pair, so a conflict already stored on the row (which processing ignores)
    cannot block unrelated saves, and when the user sets neither half, since a
    conflict then lies in the install's own values, which processing also
    ignores.

    Raises:
        PhantomThresholdConflict: The floor would not be below the merge
            threshold; the message names each value and any that comes from
            the install.
    """
    if not set(PHANTOM_PAIR_KEYS).intersection(update_data):
        return
    if all(candidate.get(key) is None for key in PHANTOM_PAIR_KEYS):
        return
    try:
        validate_tuning_candidate(phantom_pair_in_effect(install, candidate))
    except PhantomThresholdConflict as exc:
        inherited = [
            f"{PHANTOM_PAIR_NAMES[key]} to {value}"
            for key in PHANTOM_PAIR_KEYS
            if candidate.get(key) is None
            and (value := normalise_tuning_value(key, install.get(key))) is not None
        ]
        if inherited:
            raise PhantomThresholdConflict(
                f"{exc} The installation sets {' and '.join(inherited)}."
            ) from exc
        raise
