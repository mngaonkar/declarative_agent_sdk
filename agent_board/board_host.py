"""
Where the board listens, which is also where agents are told to find it.

One setting, ``--host``, does both jobs, so they cannot disagree. It takes an
IP or a DNS name; a name must resolve to an address of this machine, and the
board listens on that address while agents are given the name. "Every
interface" (0.0.0.0, ::) is refused: it is not an address anyone can connect
to, and an agent told to call back on it reached nothing (the board then fell
back to telling agents 127.0.0.1, which on their machine is themselves).
"""

from __future__ import annotations

import ipaddress
import re
import socket
import subprocess
from typing import List, Tuple

WILDCARDS = frozenset({"", "0.0.0.0", "::", "*", "[::]"})


class BoardHostError(ValueError):
    """--host cannot be listened on, or is not something an agent can dial."""


def board_url(host: str, port: int) -> str:
    """The address agents are given: the host exactly as configured."""
    bare = host.strip("[]")
    return f"http://[{bare}]:{port}" if ":" in bare else f"http://{bare}:{port}"


def is_loopback(host: str) -> bool:
    """127.x, ::1 or localhost: reachable from this machine only."""
    bare = host.strip("[]").lower()
    if bare == "localhost":
        return True
    try:
        return ipaddress.ip_address(bare).is_loopback
    except ValueError:
        return False


def local_addresses() -> List[Tuple[str, str]]:
    """
    This machine's non-loopback IPv4 addresses with their interface names,
    best effort (``ip`` on Linux, ``ifconfig`` elsewhere), for error messages.
    """
    found: List[Tuple[str, str]] = []
    try:
        out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True,
                             text=True, timeout=5).stdout
        for line in out.splitlines():
            match = re.match(r"\d+:\s+(\S+)\s+inet\s+([\d.]+)", line)
            if match:
                found.append((match.group(2), match.group(1)))
    except (OSError, subprocess.SubprocessError):
        pass
    if not found:
        try:
            out = subprocess.run(["ifconfig"], capture_output=True, text=True,
                                 timeout=5).stdout
            iface = ""
            for line in out.splitlines():
                head = re.match(r"^(\S+?):? ", line)
                if head and not line[0].isspace():
                    iface = head.group(1).rstrip(":")
                match = re.match(r"\s+inet\s+([\d.]+)", line)
                if match:
                    found.append((match.group(1), iface))
        except (OSError, subprocess.SubprocessError):
            pass
    return [(ip, name) for ip, name in found if not ip.startswith("127.")]


def _suggest() -> str:
    addresses = local_addresses()
    if not addresses:
        return "Use one of this machine's addresses, or a name that resolves to one."
    listed = ", ".join(f"{ip} ({name})" if name else ip for ip, name in addresses)
    return (f"This machine's addresses: {listed}. Use the one your agent machines "
            "reach it on (a Tailscale 100.x address, say), or a name that resolves to it.")


def _bindable(ip: str) -> bool:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.bind((ip, 0))
        return True
    except OSError:
        return False


def check_host(host: str) -> None:
    """Refuse what can never be an agent's way back, before resolving anything."""
    if host.strip() in WILDCARDS:
        raise BoardHostError(
            f"--host {host or '(empty)'} would listen on every interface, which is not "
            "an address agents can call back on. Give the one address (or a name for "
            f"it) that your agent machines reach this board on. {_suggest()}")


def check_listen(listen: str) -> str:
    """
    An explicit ``--listen`` address, for when the board cannot listen on
    ``--host`` itself: in a container, the host's address is not the
    container's. Only an IP literal, which may be every interface here, since
    agents are told ``--host``, never this. The IP is returned bare.
    """
    bare = listen.strip().strip("[]")
    if bare == "*":
        bare = "0.0.0.0"
    try:
        ipaddress.ip_address(bare)
    except ValueError as exc:
        raise BoardHostError(
            f"--listen {listen or '(empty)'} is not an IP address. Give the address "
            "to listen on inside this machine or container, e.g. 0.0.0.0.") from exc
    if not _bindable(bare):
        raise BoardHostError(
            f"--listen {listen} is not an address of this machine, so the board cannot "
            f"listen on it. {_suggest()}")
    return bare


def resolve_bind(host: str) -> str:
    """
    The IP to listen on for ``host``: itself for an IP, the first address of
    this machine it resolves to for a name (IPv4 before IPv6, as agents dial).
    """
    check_host(host)
    bare = host.strip("[]")
    try:
        infos = socket.getaddrinfo(bare, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise BoardHostError(f"--host {host} does not resolve ({exc}). {_suggest()}") from exc
    addresses: List[str] = []
    for family in (socket.AF_INET, socket.AF_INET6):
        for info in infos:
            ip = str(info[4][0])
            if info[0] == family and ip not in addresses:
                addresses.append(ip)
    for ip in addresses:
        if _bindable(ip):
            return ip
    raise BoardHostError(
        f"--host {host} resolves to {', '.join(addresses) or 'nothing'}, which is not an "
        f"address of this machine, so the board cannot listen on it. {_suggest()}")
