import os
import socket
from unittest.mock import patch

import pytest
from fastapi import HTTPException, Request

from backend.utils import rate_limit as _rate_limit_module
from backend.utils.rate_limit import enforce_rate_limit, get_client_address


@pytest.fixture(autouse=True)
def _clear_trusted_proxy_dns_cache():
    # get_client_address caches DNS results for 60s at module scope; clear it
    # around every test so hostname-resolution mocks do not leak between tests.
    _rate_limit_module._dns_cache.clear()
    yield
    _rate_limit_module._dns_cache.clear()


def make_mock_request(client_ip: str | None, headers_dict: dict[str, str]) -> Request:
    headers_list = []
    for k, v in headers_dict.items():
        headers_list.append((k.lower().encode("latin1"), v.encode("latin1")))

    scope = {
        "type": "http",
        "headers": headers_list,
    }
    if client_ip is not None:
        scope["client"] = (client_ip, 12345)
    else:
        scope["client"] = None

    return Request(scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("first_address", "second_address", "same_count"),
    [
        ("203.0.113.5", "203.0.113.6", False),
        ("203.0.113.5:4000", "203.0.113.5:5000", True),
        ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9", True),
        ("2001:db8:1:2::1", "2001:db8:1:3::1", False),
        ("[fd7a:115c:a1e0::1]:4000", "[fd7a:115c:a1e0::1]:5000", True),
        # Local addresses, where one /64 holds many devices.
        ("fd7a:115c:a1e0:ab12::1", "fd7a:115c:a1e0:ab12::2", False),
        ("fe80::1", "fe80::2", False),
        ("64:ff9b:1::203.0.113.5", "64:ff9b:1::203.0.113.6", False),
        # IPv6 addresses that carry the client's IPv4 one: IPv4-mapped, NAT64,
        # 6to4 and Teredo, which stores it inverted.
        ("203.0.113.5", "::ffff:203.0.113.5", True),
        ("203.0.113.5", "64:ff9b::203.0.113.5", True),
        ("203.0.113.5", "2002:cb00:7105::1", True),
        ("203.0.113.5", "2001:0:c633:6401:8000:63bf:34ff:8efa", True),
    ],
)
async def test_what_the_limits_count_as_one_client(
    monkeypatch, first_address: str, second_address: str, same_count: bool
) -> None:
    monkeypatch.setenv("NOJOIN_TRUSTED_PROXIES", "127.0.0.1,::1")

    async def attempt(address: str) -> bool:
        try:
            await enforce_rate_limit(
                make_mock_request(address, {}),
                namespace="network",
                limit=1,
                window_seconds=60,
            )
        except HTTPException:
            return False
        return True

    assert await attempt(first_address)
    assert await attempt(second_address) is not same_count


@pytest.mark.anyio
async def test_a_redis_failure_logs_nothing_of_the_client(monkeypatch, caplog) -> None:
    class FailingRedis:
        async def incr(self, key: str) -> int:
            raise ConnectionError("Redis went away")

    async def failing_redis() -> FailingRedis:
        return FailingRedis()

    monkeypatch.setenv("NOJOIN_TRUSTED_PROXIES", "127.0.0.1,::1")
    monkeypatch.setattr(_rate_limit_module, "_get_redis", failing_redis)

    with caplog.at_level("WARNING"):
        await enforce_rate_limit(
            make_mock_request("203.0.113.77", {}),
            namespace="redis-failure",
            limit=1,
            window_seconds=60,
            discriminator="alice",
        )

    # The whole message, so neither the address nor the username's digest is in it.
    assert caplog.messages == ["Redis-backed rate limiting failed: Redis went away"]


def test_direct_access_untrusted_peer():
    # Direct peer is untrusted, headers must be ignored
    req = make_mock_request(
        client_ip="203.0.113.5",
        headers_dict={
            "X-Forwarded-For": "8.8.8.8",
            "X-Real-IP": "8.8.8.8",
        },
    )
    with patch.dict(os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,::1"}):
        assert get_client_address(req) == "203.0.113.5"


@pytest.mark.parametrize(
    ("trusted", "peer", "forwarded_for", "client"),
    [
        ("172.19.0.0/16", "::ffff:172.19.0.1", "203.0.113.5", "203.0.113.5"),
        ("::ffff:172.19.0.0/112", "::ffff:172.19.0.1", "203.0.113.5", "203.0.113.5"),
        ("127.0.0.1", "127.0.0.1", "203.0.113.5:4000, 127.0.0.1:80", "203.0.113.5"),
        ("127.0.0.1", "::ffff:198.51.100.7", "203.0.113.5", "198.51.100.7"),
    ],
    ids=["mapped peer", "mapped entry", "ports", "untrusted mapped peer"],
)
def test_the_trust_check_reads_an_address_in_any_form(
    monkeypatch, trusted: str, peer: str, forwarded_for: str, client: str
):
    monkeypatch.setenv("NOJOIN_TRUSTED_PROXIES", trusted)
    request = make_mock_request(peer, {"X-Forwarded-For": forwarded_for})
    assert get_client_address(request) == client


@pytest.mark.parametrize(
    "hop",
    [
        "127.0.0.1:",
        "127.0.0.1:http",
        "127.0.0.1:80:80",
        "[127.0.0.1]:80",
        "[::1",
        "::1]",
    ],
)
def test_text_that_is_no_address_is_never_trusted(monkeypatch, hop: str):
    monkeypatch.setenv("NOJOIN_TRUSTED_PROXIES", "127.0.0.1,::1")
    request = make_mock_request("127.0.0.1", {"X-Forwarded-For": f"203.0.113.5, {hop}"})
    assert get_client_address(request) == hop


def test_single_trusted_proxy():
    # Direct peer is trusted loopback, X-Forwarded-For contains one client IP
    req = make_mock_request(
        client_ip="127.0.0.1",
        headers_dict={
            "X-Forwarded-For": "203.0.113.5",
        },
    )
    with patch.dict(os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,::1"}):
        assert get_client_address(req) == "203.0.113.5"


def test_nested_trusted_proxies():
    # Direct peer is trusted, and there is a trusted proxy subnet.
    # The client IP is the first untrusted IP from the right.
    req = make_mock_request(
        client_ip="127.0.0.1",
        headers_dict={
            "X-Forwarded-For": "203.0.113.5, 192.168.1.10",
        },
    )
    # Trust 127.0.0.1 and the 192.168.1.0/24 network
    with patch.dict(
        os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,::1,192.168.1.0/24"}
    ):
        assert get_client_address(req) == "203.0.113.5"


def test_spoofed_headers_via_trusted_proxy():
    # Direct peer is trusted, but the header contains an untrusted proxy trying to spoof.
    req = make_mock_request(
        client_ip="127.0.0.1",
        headers_dict={
            "X-Forwarded-For": "8.8.8.8, 203.0.113.5",
        },
    )
    # Trust only 127.0.0.1
    with patch.dict(os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1"}):
        assert get_client_address(req) == "203.0.113.5"


def test_x_real_ip_fallback():
    # Direct peer is trusted, X-Forwarded-For is absent, X-Real-IP is trusted.
    req = make_mock_request(
        client_ip="127.0.0.1",
        headers_dict={
            "X-Real-IP": "203.0.113.5",
        },
    )
    with patch.dict(os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1"}):
        assert get_client_address(req) == "203.0.113.5"


def test_hostname_resolution_in_trusted_list():
    # Direct peer is 172.18.0.2. The hostname 'nginx' resolves to 172.18.0.2.
    req = make_mock_request(
        client_ip="172.18.0.2",
        headers_dict={
            "X-Forwarded-For": "203.0.113.5",
        },
    )

    def mock_getaddrinfo(host, port, *args, **kwargs):
        if host == "nginx":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.18.0.2", 80))]
        raise socket.gaierror(-2, "Name or service not known")

    with patch("socket.getaddrinfo", side_effect=mock_getaddrinfo):
        with patch.dict(os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,nginx"}):
            assert get_client_address(req) == "203.0.113.5"


def test_missing_client_info():
    req = make_mock_request(client_ip=None, headers_dict={})
    assert get_client_address(req) == "unknown"


def test_mask_hostname():
    from backend.utils.rate_limit import _mask_hostname

    assert _mask_hostname("") == ""
    assert _mask_hostname("a") == "***"
    assert _mask_hostname("ab") == "***"
    assert _mask_hostname("nginx") == "n***x"
    assert _mask_hostname("myproxy.internal") == "m***l"


def test_hostname_resolution_failure_logging(caplog):
    import logging

    from backend.utils.rate_limit import _resolve_hostname

    def mock_getaddrinfo(host, port, *args, **kwargs):
        raise socket.gaierror(-2, "Name or service not known")

    with patch("socket.getaddrinfo", side_effect=mock_getaddrinfo):
        with caplog.at_level(logging.WARNING):
            _resolve_hostname("nginx-failed-proxy")

    assert len(caplog.records) == 1
    assert "Failed to resolve trusted proxy hostname n***y" in caplog.text
    assert "[Errno -2] Name or service not known" in caplog.text


def test_two_proxy_chain_trusts_caddy_by_cidr():
    # Client -> Cloudflare -> Caddy (172.18.0.12) -> nginx (172.19.0.2) -> api.
    # nginx is the direct peer; Caddy's hop is trusted via its subnet CIDR, so
    # the real client is recovered even though 'caddy' does not resolve.
    req = make_mock_request(
        client_ip="172.19.0.2",
        headers_dict={"X-Forwarded-For": "203.0.113.9, 172.18.0.12"},
    )

    def mock_getaddrinfo(host, port, *args, **kwargs):
        if host == "nginx":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.19.0.2", 80))]
        raise socket.gaierror(-2, "Name or service not known")

    with patch("socket.getaddrinfo", side_effect=mock_getaddrinfo):
        with patch.dict(
            os.environ,
            {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,::1,nginx,172.18.0.0/16"},
        ):
            assert get_client_address(req) == "203.0.113.9"


def test_unresolvable_proxy_hostname_collapses_to_proxy_ip():
    # Regression documentation: trusting the second proxy only by an unresolvable
    # hostname ('caddy') stops the walk at that hop and collapses every client
    # onto Caddy's IP. This is the failure the CIDR entry above fixes.
    req = make_mock_request(
        client_ip="172.19.0.2",
        headers_dict={"X-Forwarded-For": "203.0.113.9, 172.18.0.12"},
    )

    def mock_getaddrinfo(host, port, *args, **kwargs):
        if host == "nginx":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.19.0.2", 80))]
        raise socket.gaierror(-2, "Name or service not known")

    with patch("socket.getaddrinfo", side_effect=mock_getaddrinfo):
        with patch.dict(
            os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,::1,nginx,caddy"}
        ):
            assert get_client_address(req) == "172.18.0.12"


def test_get_unresolvable_trusted_proxies_flags_only_bad_hostnames():
    from backend.utils.rate_limit import get_unresolvable_trusted_proxies

    def mock_getaddrinfo(host, port, *args, **kwargs):
        if host == "nginx":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.19.0.2", 80))]
        raise socket.gaierror(-2, "Name or service not known")

    with patch("socket.getaddrinfo", side_effect=mock_getaddrinfo):
        result = get_unresolvable_trusted_proxies(
            "127.0.0.1,::1,nginx,caddy,172.18.0.0/16"
        )

    # IPs and CIDRs never need DNS; 'nginx' resolves; only 'caddy' is unresolvable.
    assert result == ["caddy"]


def test_log_trusted_proxy_warnings_names_unresolvable_hostname(caplog):
    import logging

    from backend.utils.rate_limit import log_trusted_proxy_warnings

    def mock_getaddrinfo(host, port, *args, **kwargs):
        raise socket.gaierror(-2, "Name or service not known")

    with patch("socket.getaddrinfo", side_effect=mock_getaddrinfo):
        with patch.dict(
            os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,::1,nginx,caddy"}
        ):
            with caplog.at_level(logging.WARNING):
                flagged = log_trusted_proxy_warnings(startup_path="API startup")

    assert set(flagged) == {"nginx", "caddy"}
    # The warning logs a count and remediation only - never the raw or masked
    # NOJOIN_TRUSTED_PROXIES entries - so nothing sensitive is written in clear text.
    assert "could not be resolved" in caplog.text
    assert "IP or CIDR" in caplog.text
    assert "caddy" not in caplog.text
    assert "c***y" not in caplog.text


def test_log_trusted_proxy_warnings_silent_when_all_resolvable(caplog):
    import logging

    from backend.utils.rate_limit import log_trusted_proxy_warnings

    with patch.dict(
        os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,::1,172.18.0.0/16"}
    ):
        with caplog.at_level(logging.WARNING):
            flagged = log_trusted_proxy_warnings(startup_path="API startup")

    assert flagged == []
    assert "NOJOIN_TRUSTED_PROXIES" not in caplog.text


def _nginx_resolves_after(failures: int):
    """A getaddrinfo on which `nginx` fails ``failures`` times, then resolves."""
    calls = {"nginx": 0}

    def mock_getaddrinfo(host, port, *args, **kwargs):
        if host == "nginx":
            calls["nginx"] += 1
            if calls["nginx"] > failures:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.19.0.2", 80))]
        raise socket.gaierror(-2, "Name or service not known")

    return mock_getaddrinfo


@pytest.mark.anyio
async def test_startup_check_waits_for_the_bundled_proxy(caplog):
    # nginx starts only once the API is healthy, so its name resolves a few
    # seconds after the API starts. That is not worth a warning.
    import logging

    from backend.utils.rate_limit import warn_unresolvable_trusted_proxies

    with patch("socket.getaddrinfo", side_effect=_nginx_resolves_after(2)):
        with patch.dict(os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,::1,nginx"}):
            with caplog.at_level(logging.WARNING):
                flagged = await warn_unresolvable_trusted_proxies(
                    startup_path="API startup", grace_seconds=30, retry_seconds=0
                )

    assert flagged == []
    assert "NOJOIN_TRUSTED_PROXIES" not in caplog.text


@pytest.mark.anyio
async def test_startup_check_warns_once_the_grace_period_ends(caplog):
    import logging

    from backend.utils.rate_limit import warn_unresolvable_trusted_proxies

    with patch("socket.getaddrinfo", side_effect=_nginx_resolves_after(10**6)):
        with patch.dict(os.environ, {"NOJOIN_TRUSTED_PROXIES": "127.0.0.1,::1,nginx"}):
            with caplog.at_level(logging.WARNING):
                flagged = await warn_unresolvable_trusted_proxies(
                    startup_path="API startup", grace_seconds=0, retry_seconds=0
                )

    assert flagged == ["nginx"]
    assert "1 NOJOIN_TRUSTED_PROXIES entry could not be resolved" in caplog.text


@pytest.mark.anyio
async def test_api_startup_does_not_report_the_proxy_it_starts_before(
    monkeypatch, caplog
):
    """A full stack start brings the API up before nginx, so at that moment
    `nginx` cannot resolve. Startup must not report it then."""
    import logging

    from backend import main

    async def no_op_async(*args, **kwargs) -> None:
        return None

    def no_op(*args, **kwargs) -> None:
        return None

    for name in (
        "log_signing_keyring_status",
        "run_migrations",
        "log_deployment_warnings",
        "log_recordings_storage_warnings",
        "start_stall_watchdog",
    ):
        monkeypatch.setattr(main, name, no_op)
    for name in (
        "ensure_owner_exists",
        "log_first_run_setup_pointer",
        "ensure_recording_public_ids_on_startup",
        "ensure_recording_meeting_uids_on_startup",
        "carry_owner_transcription_choice_on_startup",
        "seed_demo_data",
        "enqueue_model_preparation",
    ):
        monkeypatch.setattr(main, name, no_op_async)
    monkeypatch.setattr(main, "is_mcp_enabled", lambda: False)
    # As at that moment: the bundled proxy's name does not resolve yet. Stubbed
    # above DNS, so no lookup can outlive the test.
    monkeypatch.setattr(
        _rate_limit_module, "get_unresolvable_trusted_proxies", lambda: ["nginx"]
    )

    with caplog.at_level(logging.WARNING):
        async with main.lifespan(main.app):
            pass

    assert "NOJOIN_TRUSTED_PROXIES" not in caplog.text
