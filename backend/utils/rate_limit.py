import asyncio
import contextlib
import hashlib
import logging
import os
import re
import time
import uuid
from collections import defaultdict, deque
from typing import Optional

import redis.asyncio as redis
from fastapi import HTTPException, Request, status

from backend.core.redis import REDIS_URL

logger = logging.getLogger(__name__)

RATE_LIMIT_KEY_PREFIX = "nojoin:ratelimit"

_redis_client: Optional[redis.Redis] = None
_fallback_lock = asyncio.Lock()
_fallback_windows: dict[str, deque[float]] = defaultdict(deque)


import ipaddress
import socket

_dns_cache: dict[
    str, tuple[list[ipaddress.IPv4Address | ipaddress.IPv6Address], float]
] = {}
DNS_CACHE_TTL = 60.0

# An address with a port after it, as some gateways forward it. IPv6 has to be
# in brackets, since its own last group reads like a port.
_ADDRESS_IN_BRACKETS_OR_WITH_PORT = re.compile(
    r"\[([^\[\]]*:[^\[\]]*)\](?::[0-9]{1,5})?|([0-9.]+):[0-9]{1,5}"
)

_Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _ipv4_if_mapped(address: _Address) -> _Address:
    """``address``, as the IPv4 one when it is IPv4 written as IPv6."""
    return getattr(address, "ipv4_mapped", None) or address


def _normalise_address(value: str) -> str:
    """The one way to write the address in ``value``, for the trust check and the count.

    Drops a port and its brackets, and writes an IPv4 address given as IPv6 as
    the IPv4 one. Text that is no address comes back as it was, so the trust
    check still refuses it.
    """
    match = _ADDRESS_IN_BRACKETS_OR_WITH_PORT.fullmatch(value)
    try:
        address = ipaddress.ip_address((match[1] or match[2]) if match else value)
    except ValueError:
        return value
    return str(_ipv4_if_mapped(address))


def _parse_trusted_network(cidr: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    """The network ``cidr`` names, as IPv4 when it is one written as IPv6."""
    network = ipaddress.ip_network(cidr, strict=False)
    first = _ipv4_if_mapped(network.network_address)
    if network.version == 4 or first.version == 6 or network.prefixlen < 96:
        return network
    return ipaddress.IPv4Network((int(first), network.prefixlen - 96))


def _parse_trusted_proxies(proxies_str: str) -> list:
    if not proxies_str:
        return []

    trusted = []
    for item in proxies_str.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            if "/" in item:
                trusted.append(_parse_trusted_network(item))
            else:
                trusted.append(_ipv4_if_mapped(ipaddress.ip_address(item)))
            continue
        except ValueError:
            pass
        trusted.append(item)
    return trusted


def _mask_hostname(hostname: str) -> str:
    if not hostname:
        return ""
    if len(hostname) <= 2:
        return "***"
    return f"{hostname[0]}***{hostname[-1]}"


def _resolve_hostname(hostname: str) -> list:
    now = time.time()
    if hostname in _dns_cache:
        cached_ips, expires = _dns_cache[hostname]
        if now < expires:
            return cached_ips

    ips = []
    try:
        infos = socket.getaddrinfo(hostname, None)
        for info in infos:
            ip_str = info[4][0]
            try:
                ips.append(ipaddress.ip_address(ip_str))
            except ValueError:
                pass
    except socket.gaierror as exc:
        masked = _mask_hostname(hostname)
        logger.warning(
            f"Failed to resolve trusted proxy hostname {masked}: "
            f"[Errno {exc.errno}] {exc.strerror}"
        )

    _dns_cache[hostname] = (ips, now + DNS_CACHE_TTL)
    return ips


def _is_ip_in_trusted(ip_str: str, trusted_list: list) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    for target in trusted_list:
        if isinstance(target, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            if ip == target:
                return True
        elif isinstance(target, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
            if ip in target:
                return True
        elif isinstance(target, str):
            resolved_ips = _resolve_hostname(target)
            if ip in resolved_ips:
                return True
    return False


def get_client_address(request: Request) -> str:
    if not request.client or not request.client.host:
        return "unknown"

    direct_peer = _normalise_address(request.client.host)

    trusted_proxies_env = os.getenv("NOJOIN_TRUSTED_PROXIES", "127.0.0.1,::1,nginx")
    trusted_list = _parse_trusted_proxies(trusted_proxies_env)

    if not _is_ip_in_trusted(direct_peer, trusted_list):
        return direct_peer

    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        ips = [
            _normalise_address(ip.strip())
            for ip in forwarded_for.split(",")
            if ip.strip()
        ]
        client_ip = direct_peer
        for hop in reversed(ips):
            if _is_ip_in_trusted(client_ip, trusted_list):
                client_ip = hop
            else:
                break
        return client_ip

    x_real_ip = request.headers.get("x-real-ip")
    if x_real_ip:
        return _normalise_address(x_real_ip.strip())

    return direct_peer


def get_unresolvable_trusted_proxies(
    trusted_proxies_env: Optional[str] = None,
) -> list[str]:
    """Return NOJOIN_TRUSTED_PROXIES hostname entries that do not currently resolve.

    IP and CIDR entries never need DNS, so only bare hostnames can fail - usually
    because the reverse proxy runs on a different Docker network than this
    container and is therefore not resolvable by name. An unresolvable proxy
    hostname is dropped from the trusted set in ``get_client_address``, which
    stops the X-Forwarded-For walk one hop early and collapses every client
    behind that proxy into a single rate-limit bucket. Surfacing it lets
    operators switch that entry to an IP/CIDR.
    """
    if trusted_proxies_env is None:
        trusted_proxies_env = os.getenv("NOJOIN_TRUSTED_PROXIES", "127.0.0.1,::1,nginx")

    unresolvable: list[str] = []
    for entry in _parse_trusted_proxies(trusted_proxies_env):
        if not isinstance(entry, str):
            # Already parsed to an IPv4/IPv6 address or network; no DNS needed.
            continue
        try:
            socket.getaddrinfo(entry, None)
        except socket.gaierror:
            unresolvable.append(entry)
    return unresolvable


def log_trusted_proxy_warnings(
    *,
    startup_path: str,
    logger_instance: Optional[logging.Logger] = None,
    unresolvable: Optional[list[str]] = None,
) -> list[str]:
    """Warn when a configured trusted proxy hostname will not resolve.

    Reached from API startup through ``warn_unresolvable_trusted_proxies``, so
    the misconfiguration is visible at deploy time rather than silently
    degrading per-request rate limiting under load.
    """
    if unresolvable is None:
        unresolvable = get_unresolvable_trusted_proxies()
    if not unresolvable:
        return unresolvable

    # Log only a count, never the entries themselves: NOJOIN_TRUSTED_PROXIES is
    # treated as sensitive by static analysis, and even a masked hostname stays
    # tainted, so we keep the value out of logs entirely and point operators at
    # the config to inspect.
    count = len(unresolvable)
    noun = "entry" if count == 1 else "entries"
    verb = "is" if count == 1 else "are"
    active_logger = logger_instance or logger
    active_logger.warning(
        "Nojoin %s: %d NOJOIN_TRUSTED_PROXIES %s could not be resolved to an IP and %s "
        "ignored when identifying client IPs for rate limiting. A reverse proxy on a "
        "separate Docker network is not resolvable by name from this container; trust it "
        "by IP or CIDR (for example its Docker subnet) instead. Until then, every client "
        "behind that proxy shares one rate-limit bucket. Review NOJOIN_TRUSTED_PROXIES and "
        "restart or redeploy Nojoin.",
        startup_path,
        count,
        noun,
        verb,
    )
    return unresolvable


# The bundled nginx is started only once the API reports healthy (its compose
# depends_on), so the default entry `nginx` cannot resolve while the API starts.
# A hostname gets this long to start resolving before it is reported.
TRUSTED_PROXY_RESOLVE_GRACE_SECONDS = 120.0
TRUSTED_PROXY_RESOLVE_RETRY_SECONDS = 5.0


async def warn_unresolvable_trusted_proxies(
    *,
    startup_path: str,
    logger_instance: Optional[logging.Logger] = None,
    grace_seconds: float = TRUSTED_PROXY_RESOLVE_GRACE_SECONDS,
    retry_seconds: float = TRUSTED_PROXY_RESOLVE_RETRY_SECONDS,
) -> list[str]:
    """Warn about trusted proxy hostnames still unresolvable after a grace period.

    Checked once at startup, the bundled `nginx` entry never resolved on a full
    stack start, so every fresh install was told to replace a correct entry.
    Requests are unaffected either way: ``_resolve_hostname`` looks a name up
    when a request needs it and keeps a failed lookup for DNS_CACHE_TTL only,
    and a request through the proxy arrives once the proxy is running. The
    lookups block, so they run on a worker thread.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + grace_seconds
    while True:
        unresolvable = await asyncio.to_thread(get_unresolvable_trusted_proxies)
        if not unresolvable or loop.time() >= deadline:
            break
        await asyncio.sleep(retry_seconds)
    return log_trusted_proxy_warnings(
        startup_path=startup_path,
        logger_instance=logger_instance,
        unresolvable=unresolvable,
    )


# The part of an IPv6 address a network is given; one home or device has every
# address inside it to pick from.
IPV6_CLIENT_PREFIX = 64

# Private, link-local and local-use NAT64 addresses. One /64 of these can hold
# every device on a site or a tailnet, and none of them works on the internet.
_LOCAL_IPV6_NETWORKS = (
    ipaddress.IPv6Network("fc00::/7"),
    ipaddress.IPv6Network("fe80::/10"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)
_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")


def _ipv4_client(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address of the client behind a NAT64, Teredo or 6to4 address."""
    if address in _NAT64_NETWORK:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if address.teredo is not None:
        return address.teredo[1]
    return address.sixtofour


def _counted_address(client_address: str) -> str:
    """What the limits count ``client_address``, a normalised address, as.

    An IPv6 client counts by its /64 network, so changing address inside it
    starts no new count. A local address counts by itself, and one that carries
    the client's IPv4 address counts as that. Text that is no address counts as
    it stands.
    """
    try:
        address = ipaddress.ip_address(client_address)
    except ValueError:
        return client_address
    if isinstance(address, ipaddress.IPv4Address):
        return str(address)
    ipv4_client = _ipv4_client(address)
    if ipv4_client is not None:
        return str(ipv4_client)
    is_local = any(address in network for network in _LOCAL_IPV6_NETWORKS)
    prefix = address.max_prefixlen if is_local else IPV6_CLIENT_PREFIX
    # From the number, which leaves out a zone such as %eth0.
    return str(ipaddress.IPv6Network((int(address), prefix), strict=False))


def _build_rate_limit_key(
    namespace: str,
    client_address: str,
    discriminator: Optional[str] = None,
) -> str:
    key = f"{RATE_LIMIT_KEY_PREFIX}:{namespace}:{_counted_address(client_address)}"
    if discriminator:
        digest = hashlib.sha256(
            discriminator.strip().lower().encode("utf-8")
        ).hexdigest()[:16]
        key = f"{key}:{digest}"
    return key


async def _get_redis() -> Optional[redis.Redis]:
    global _redis_client
    if _redis_client is None:
        try:
            _redis_client = redis.from_url(REDIS_URL, decode_responses=True)
            await _redis_client.ping()
        except Exception as exc:  # noqa: BLE001 -- boundary: Redis is optional for rate limiting; the in-memory window takes over
            logger.warning(f"Could not connect to Redis for rate limiting: {exc}")
            _redis_client = None
            return None
    return _redis_client


async def _consume_redis_window(
    key: str, window_seconds: int
) -> Optional[tuple[int, int]]:
    client = await _get_redis()
    if client is None:
        return None

    try:
        count = int(await client.incr(key))
        if count == 1:
            await client.expire(key, window_seconds)

        ttl = int(await client.ttl(key))
        if ttl < 0:
            ttl = window_seconds

        return count, ttl
    except Exception as exc:  # noqa: BLE001 -- boundary: Redis is optional for rate limiting; the in-memory window takes over
        # The key holds the client's address and a digest of what was submitted,
        # such as a username, so it stays out of the log.
        logger.warning(f"Redis-backed rate limiting failed: {exc}")
        return None


async def _consume_fallback_window(key: str, window_seconds: int) -> tuple[int, int]:
    now = time.time()

    async with _fallback_lock:
        window = _fallback_windows[key]
        cutoff = now - window_seconds

        while window and window[0] <= cutoff:
            window.popleft()

        window.append(now)
        retry_after = window_seconds
        if window:
            retry_after = max(1, int(window_seconds - (now - window[0])))

        if not window:
            _fallback_windows.pop(key, None)

        return len(window), retry_after


async def claim_once(key: str, window_seconds: int) -> bool:
    """Whether this call is the first for ``key`` within ``window_seconds``.

    A once-per-window claim for work that several requests could otherwise
    each start: the first caller gets True and the rest False until the window
    lapses. Redis-backed when it is reachable so every API process agrees,
    otherwise the per-process fallback window, which still stops one process
    repeating itself.
    """
    result = await _consume_redis_window(key, window_seconds)
    if result is None:
        result = await _consume_fallback_window(key, window_seconds)
    count, _retry_after = result
    return count == 1


async def enforce_rate_limit(
    request: Request,
    namespace: str,
    limit: int,
    window_seconds: int,
    *,
    discriminator: Optional[str] = None,
    detail: str = "Too many requests. Please try again later.",
) -> None:
    client_address = get_client_address(request)
    key = _build_rate_limit_key(namespace, client_address, discriminator)

    result = await _consume_redis_window(key, window_seconds)
    if result is None:
        result = await _consume_fallback_window(key, window_seconds)

    count, retry_after = result
    if count > limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail,
            headers={"Retry-After": str(retry_after)},
        )


# How long a slot lasts unless it is renewed. An upload under way renews its own
# every SLOT_RENEW_SECONDS, however slow it is, so only one whose process has
# stopped runs out, and the user's next uploads are not held up for good.
SLOT_SECONDS = 120
SLOT_RENEW_SECONDS = 30

# The slots taken, by key: each holder's token and when its slot runs out.
_fallback_slots: dict[str, dict[str, float]] = {}


async def acquire_concurrency_limit(key: str, limit: int) -> Optional[str]:
    """Take one of ``limit`` slots for ``key``. Returns its token, or None.

    The slot runs out after ``SLOT_SECONDS`` unless ``renew_concurrency_slot``
    is called with the token.
    """
    token = uuid.uuid4().hex
    now = time.time()
    client = await _get_redis()
    if client is not None:
        try:
            async with client.pipeline(transaction=True) as commands:
                commands.zremrangebyscore(key, "-inf", now)
                commands.zadd(key, {token: now + SLOT_SECONDS})
                commands.zcard(key)
                commands.expire(key, SLOT_SECONDS)
                taken = (await commands.execute())[2]
            if taken > limit:
                await client.zrem(key, token)
                return None
            return token
        except Exception as exc:  # noqa: BLE001 -- boundary: Redis is optional for concurrency limits; the in-memory slots take over
            logger.warning(f"Redis concurrency check failed: {exc}")
            # Fall through to in-memory fallback

    async with _fallback_lock:
        slots = {
            holder: runs_out
            for holder, runs_out in _fallback_slots.get(key, {}).items()
            if runs_out > now
        }
        if len(slots) < limit:
            slots[token] = now + SLOT_SECONDS
        _fallback_slots[key] = slots
        return token if token in slots else None


async def renew_concurrency_slot(key: str, token: str) -> None:
    """Let a slot last another ``SLOT_SECONDS``, unless it was given back."""
    runs_out = time.time() + SLOT_SECONDS
    async with _fallback_lock:
        if token in _fallback_slots.get(key, {}):
            _fallback_slots[key][token] = runs_out
            return
    client = await _get_redis()
    if client is None:
        return
    try:
        async with client.pipeline(transaction=True) as commands:
            commands.zadd(key, {token: runs_out}, xx=True)
            commands.expire(key, SLOT_SECONDS)
            await commands.execute()
    except Exception as exc:  # noqa: BLE001 -- boundary: Redis is optional for concurrency limits; the next renewal tries again
        logger.warning(f"Redis concurrency renewal failed: {exc}")


async def release_concurrency_limit(key: str, token: str) -> None:
    async with _fallback_lock:
        slots = _fallback_slots.get(key, {})
        taken_here = slots.pop(token, None) is not None
        if not slots:
            _fallback_slots.pop(key, None)
    if taken_here:
        return
    client = await _get_redis()
    if client is None:
        return
    try:
        await client.zrem(key, token)
    except Exception as exc:  # noqa: BLE001 -- boundary: Redis is optional for concurrency limits; the slot runs out by itself
        logger.warning(f"Redis concurrency release failed: {exc}")


async def _keep_slot(key: str, token: str) -> None:
    while True:
        await asyncio.sleep(SLOT_RENEW_SECONDS)
        await renew_concurrency_slot(key, token)


@contextlib.asynccontextmanager
async def enforce_upload_concurrency(
    request: Request,
    namespace: str,
    user_id: str,
    limit: int,
):
    """Hold one of the user's ``limit`` slots for uploads of this kind, or 429."""
    key = f"{RATE_LIMIT_KEY_PREFIX}:slots:{namespace}:{user_id}"
    token = await acquire_concurrency_limit(key, limit)
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many concurrent uploads. Please wait for active uploads to finish.",
        )
    renewing = asyncio.create_task(_keep_slot(key, token))
    try:
        yield
    finally:
        renewing.cancel()
        await release_concurrency_limit(key, token)
