"""Explicit local-only listener policy; no domain or certificate required."""
from __future__ import annotations

from ipaddress import IPv4Address, IPv4Network

PRIVATE_NETWORKS = tuple(IPv4Network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def private_ipv4(value: str) -> bool:
    try:
        address = IPv4Address(value)
    except ValueError:
        return False
    return any(address in network for network in PRIVATE_NETWORKS)


def listener_address(lan: str | None = None) -> str:
    """Default loopback; only a specifically selected RFC1918 interface for LAN."""
    if lan is None:
        return "127.0.0.1"
    if not private_ipv4(lan):
        raise ValueError("--lan requires one private IPv4 interface address (RFC1918); wildcard/public addresses are not allowed")
    return str(IPv4Address(lan))


def allowed_peer(bind: str, peer: str) -> bool:
    if bind == "127.0.0.1":
        return peer == "127.0.0.1"
    return private_ipv4(bind) and private_ipv4(peer)


def authority(host: str, port: int) -> str:
    return host if port == 80 else f"{host}:{port}"
