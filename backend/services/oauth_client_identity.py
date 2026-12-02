"""How the web app names an app connected through the MCP connector.

Registration is open, so the ``client_name`` an app registered with is its own
choice and can be anything, "Claude" included. The consent page therefore names
an app only from the host its redirect URI sends the browser to
(``describe_redirect_uri`` in ``api/services/oauth_service.py``), and every
other place the web app names one (Connected apps, Pending approvals and the
change log of what assistants did) classifies it the same way, from the
redirect URIs its client registered.

A client may register several redirect URIs, and a grant may have come back
through any of them, since the authorisation code that started it is not tied
to the grant. So a client takes the label of its least trusted URI: verified
only when every URI is a verified host of one product, an app on this computer
when the least trusted is a loopback address, and unverified otherwise. A URI
the consent page would refuse to show, or a grant whose client can no longer be
found, reads as unverified.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from backend.api.services.oauth_service import (
    OAuthError,
    RedirectDestination,
    RedirectKind,
    client_redirect_uris,
    describe_redirect_uri,
)
from backend.models.oauth import OAuthClient, OAuthRefreshToken

_TRUST: dict[RedirectKind, int] = {"unverified": 0, "local": 1, "verified": 2}


@dataclass(frozen=True)
class ClientIdentity:
    """What the web app may call a connected app, as the consent page would."""

    kind: RedirectKind
    # The product key from VERIFIED_REDIRECT_HOSTS, set only when kind is
    # "verified".
    verified_app: Optional[str] = None
    # The host of the redirect URI the label came from; None when unknown.
    host: Optional[str] = None


UNKNOWN_CLIENT = ClientIdentity(kind="unverified")


def identify_redirect_uris(uris: Sequence[str]) -> ClientIdentity:
    """Label a client by the least trusted of its registered redirect URIs."""
    weakest: Optional[RedirectDestination] = None
    apps: set[str] = set()
    for uri in uris:
        try:
            destination = describe_redirect_uri(uri)
        except OAuthError:
            return UNKNOWN_CLIENT
        if destination.verified_app is not None:
            apps.add(destination.verified_app)
        if weakest is None or _TRUST[destination.kind] < _TRUST[weakest.kind]:
            weakest = destination
    if weakest is None:
        return UNKNOWN_CLIENT
    if weakest.kind == "verified":
        if len(apps) != 1:
            # Hosts of two different products on one registration name neither.
            return UNKNOWN_CLIENT
        return ClientIdentity("verified", weakest.verified_app, weakest.host)
    return ClientIdentity(weakest.kind, None, weakest.host)


def identify_client(client: Optional[OAuthClient]) -> ClientIdentity:
    if client is None:
        return UNKNOWN_CLIENT
    return identify_redirect_uris(client_redirect_uris(client))


async def identities_for_grants(
    db: AsyncSession, grant_ids: Iterable[Optional[str]]
) -> dict[str, ClientIdentity]:
    """The label of the app behind each grant, in one query.

    A grant missing from the answer has no client left to classify; callers
    read it as :data:`UNKNOWN_CLIENT`.
    """
    wanted = {grant_id for grant_id in grant_ids if grant_id}
    if not wanted:
        return {}
    rows = await db.execute(
        select(OAuthRefreshToken.grant_id, OAuthClient)
        .join(
            OAuthClient, col(OAuthClient.client_id) == col(OAuthRefreshToken.client_id)
        )
        .where(col(OAuthRefreshToken.grant_id).in_(sorted(wanted)))
    )
    identities: dict[str, ClientIdentity] = {}
    for grant_id, client in rows.all():
        if grant_id not in identities:
            identities[grant_id] = identify_client(client)
    return identities


def identity_for(
    identities: dict[str, ClientIdentity], grant_id: Optional[str]
) -> ClientIdentity:
    return identities.get(grant_id or "", UNKNOWN_CLIENT)
