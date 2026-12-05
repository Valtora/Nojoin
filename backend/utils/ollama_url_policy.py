from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

FORBIDDEN_INTERNAL_HOSTNAMES = frozenset(
    {
        "localhost",
        "socket-proxy",
        "db",
        "redis",
        "worker",
        "api",
        "frontend",
        "nginx",
    }
)
LOCALHOST_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})
SPECIAL_LOCAL_HOSTNAMES = frozenset({"host.docker.internal"})


class OllamaURLValidationError(ValueError):
    """Raised when an Ollama API URL fails outbound SSRF policy checks."""


def validate_ollama_api_url(
    url: str | None,
    *,
    allow_private: bool = False,
    trusted_url: str | None = None,
    service: str = "Ollama",
) -> str:
    """Validate and normalise an Ollama base URL.

    ``service`` names the server in the messages. The transcription endpoint
    (backend/utils/transcription_endpoint.py) applies the same policy under its
    own name.
    """
    if not url:
        raise OllamaURLValidationError(f"{service} API URL is required.")

    normalised_url, hostname = _normalise_url(url, service)
    trusted_normalised = _normalise_optional_url(trusted_url, service)

    if trusted_normalised and normalised_url == trusted_normalised:
        return normalised_url

    lowered_hostname = hostname.lower()
    if lowered_hostname in FORBIDDEN_INTERNAL_HOSTNAMES:
        raise OllamaURLValidationError(
            f"Internal Nojoin service hostnames are not allowed as the {service} address."
        )

    if lowered_hostname in LOCALHOST_HOSTNAMES:
        raise OllamaURLValidationError(f"Loopback {service} hostnames are not allowed.")

    if lowered_hostname in SPECIAL_LOCAL_HOSTNAMES:
        if allow_private:
            return normalised_url
        raise OllamaURLValidationError(
            f"This {service} hostname is only allowed when explicitly configured installation-wide."
        )

    addresses = _resolve_hostname(hostname, service)
    if not addresses:
        raise OllamaURLValidationError(f"Could not resolve {service} hostname.")

    for address in addresses:
        ip_obj = ipaddress.ip_address(address)
        if allow_private:
            if _is_never_allowed_address(ip_obj):
                raise OllamaURLValidationError(
                    f"Loopback, link-local, multicast, unspecified, and reserved {service} addresses are not allowed."
                )
            continue

        if not ip_obj.is_global:
            raise OllamaURLValidationError(
                f"Private or reserved {service} addresses are not allowed."
            )

    return normalised_url


def _normalise_optional_url(url: str | None, service: str = "Ollama") -> str | None:
    if not url:
        return None
    normalised_url, _ = _normalise_url(url, service)
    return normalised_url


def _normalise_url(url: str, service: str = "Ollama") -> tuple[str, str]:
    try:
        # urlparse raises a plain ValueError for an unbalanced or invalid
        # bracketed host and for a netloc that NFKC normalisation changes.
        parsed = urlparse(url)
        raw_hostname = parsed.hostname
    except ValueError as exc:
        raise OllamaURLValidationError(f"Invalid {service} API URL format.") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not raw_hostname:
        raise OllamaURLValidationError(f"Invalid {service} API URL format.")

    hostname = raw_hostname.strip()
    if not hostname:
        raise OllamaURLValidationError(f"Invalid {service} API URL format.")

    return url.rstrip("/"), hostname


def _resolve_hostname(hostname: str, service: str = "Ollama") -> list[str]:
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        try:
            addr_info = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
        except (socket.gaierror, UnicodeError) as exc:
            # UnicodeError: the IDNA codec refuses an empty or overlong label.
            raise OllamaURLValidationError(
                f"Could not resolve {service} hostname."
            ) from exc
        addresses = {item[4][0] for item in addr_info if item[4]}
        return sorted(addresses)

    return [str(ip_obj)]


def _is_never_allowed_address(ip_obj: ipaddress._BaseAddress) -> bool:
    if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast:
        return True
    if ip_obj.is_unspecified or ip_obj.is_reserved:
        return True
    if getattr(ip_obj, "is_site_local", False):
        return True
    return False
