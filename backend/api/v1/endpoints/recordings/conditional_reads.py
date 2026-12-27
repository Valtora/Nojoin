"""Replies a client can hold and check again with If-None-Match."""

import hashlib
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute


def holds_etag(if_none_match: str | None, etag: str) -> bool:
    return etag in {tag.strip() for tag in (if_none_match or "").split(",")}


def conditional_headers(etag: str) -> dict[str, str]:
    # no-store keeps browsers from revalidating ordinary reads with the tag:
    # only a client that asks for a 304 gets one.
    return {"ETag": etag, "Cache-Control": "no-store"}


class ContentETagRoute(APIRoute):
    """A read whose ETag is a digest of the reply it sends.

    The read runs in full each time, so a 304 saves the download and not the
    query. In return the tag moves with everything the reply shows, for this
    caller and these filters, with no list of what counts as a change to keep.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        read = super().get_route_handler()

        async def read_if_changed(request: Request) -> Response:
            response = await read(request)
            if response.status_code != 200:
                return response
            headers = conditional_headers(
                f'W/"{hashlib.sha256(response.body).hexdigest()}"'
            )
            if holds_etag(request.headers.get("if-none-match"), headers["ETag"]):
                return Response(
                    status_code=304, headers=headers, background=response.background
                )
            response.headers.update(headers)
            return response

        return read_if_changed
