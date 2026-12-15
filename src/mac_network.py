"""Opt-in routing for the local Mac service. No changes to the system VPN."""
from __future__ import annotations

import os
import smtplib
import socket
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager
from functools import lru_cache, wraps
from ipaddress import IPv4Address

from urllib3.util import connection

from .logger import app_logger


# Exact destinations only. Leave the LLM, local APIs and all other hosts alone.
DIRECT_HOSTS = frozenset({
    "www.pushplus.plus",
    "qt.gtimg.cn", "ifzq.gtimg.cn", "web.ifzq.gtimg.cn",
    "quotes.sina.cn", "finance.sina.com.cn", "hq.sinajs.cn", "suggest3.sinajs.cn",
    "push2his.eastmoney.com", "www.csindex.com.cn", "www.cninfo.com.cn",
})


def _interface() -> str:
    if sys.platform != "darwin":
        return ""
    return os.environ.get("KDJ_DIRECT_INTERFACE", "").strip()


def _bound_option(interface: str) -> tuple[int, int, int]:
    # macOS <netinet/in.h>. Python does not expose IP_BOUND_IF on all builds.
    return socket.IPPROTO_IP, getattr(socket, "IP_BOUND_IF", 25), socket.if_nametoindex(interface)


@lru_cache(maxsize=128)
def _wifi_host(interface: str, host: str, minute: int) -> str:
    """Prefer the Wi-Fi DHCP resolver. VPN DNS can return a different CDN.

    Only the TCP destination changes. HTTPS and SMTP still verify the hostname.
    The minute key bounds how long a changed Wi-Fi network can use an old answer.
    """
    try:
        servers = subprocess.check_output(
            ["/usr/sbin/ipconfig", "getoption", interface, "domain_name_server"],
            timeout=1, stderr=subprocess.DEVNULL, text=True,
        ).split()
        if not servers:
            return host
        server = IPv4Address(servers[0])
        answers = subprocess.check_output(
            ["/usr/bin/dig", "+short", "+time=1", "+tries=2", f"@{server}", "-q", host, "-t", "A"],
            timeout=3, stderr=subprocess.DEVNULL, text=True,
        )
        for line in answers.splitlines():
            try:
                address = IPv4Address(line.strip())
            except ValueError:  # CNAME record
                continue
            if address.is_global and not address.is_multicast:
                return str(address)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    # Missing DHCP (e.g. static Wi-Fi) must not disable interface binding.
    return host


def _destination(interface: str, host: str, port: int) -> tuple[str, int]:
    return _wifi_host(interface, host, int(time.monotonic() // 60)), port


@contextmanager
def domestic_routes():
    """Cover both Requests and AkShare's internal sessions during app lifespan."""
    interface = _interface()
    if not interface:
        yield
        return
    original = connection.create_connection

    @wraps(original)
    def connect(address, *args, **kwargs):
        host, port = address
        if host.lower() in DIRECT_HOSTS and port in (80, 443):
            options = list(kwargs.get("socket_options") or ())
            options.append(_bound_option(interface))
            kwargs["socket_options"] = options
            # IP_BOUND_IF is an IPv4 socket option. Keep dual-stack hosts on
            # the same route as IPv4-only feeds, without pinning a DHCP IP.
            kwargs["source_address"] = ("0.0.0.0", 0)
            address = _destination(interface, host, port)
        return original(address, *args, **kwargs)

    app_logger.info("Mac domestic market and notification route: %s", interface)
    connection.create_connection = connect
    try:
        yield
    finally:
        connection.create_connection = original


class _DirectSMTP(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        interface = _interface()
        sock = connection.create_connection(
            _destination(interface, host, port), timeout=timeout, source_address=("0.0.0.0", 0),
            socket_options=[_bound_option(interface)],
        )
        try:
            return self.context.wrap_socket(sock, server_hostname=host)
        except Exception:
            sock.close()
            raise


def smtp_client(host: str, port: int) -> smtplib.SMTP_SSL:
    client = _DirectSMTP if _interface() else smtplib.SMTP_SSL
    return client(host, port, timeout=40, context=ssl.create_default_context())
