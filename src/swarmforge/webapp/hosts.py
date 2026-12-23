"""Which addresses the dashboard listens on and which browser addresses it trusts.

The dashboard has no login. By default it listens on loopback and only answers requests whose
Host header is a loopback name; that blocks DNS rebinding, where a hostile page points its own
domain at 127.0.0.1. A public address (for example behind Cloudflare Access) must be trusted
explicitly with --public-url, and nothing else is added.
"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]")
PUBLIC_URL_ENV = "SWARMFORGE_WEB_PUBLIC_URL"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def public_origin(text: str) -> str:
    """Normalize a trusted public address to the Origin a browser sends, e.g. https://demo.example.com."""
    raw = (text or "").strip()
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        raise ValueError(f"Not a valid address: {raw!r}") from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        raise ValueError(f"Public address must look like https://name.example.com, got {raw!r}")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError(f"Public address must be only a scheme, host name and optional port, got {raw!r}")
    host = parts.hostname.lower()
    if "*" in host:
        raise ValueError(f"Wildcard host names are not supported: {raw!r}")
    if ":" in host:
        host = f"[{host}]"
    origin = f"{scheme}://{host}"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        origin += f":{port}"
    return origin


def public_origins(values) -> tuple[str, ...]:
    """Normalize several addresses (each may hold comma-separated entries), keeping order, once each."""
    seen: list[str] = []
    for value in values or ():
        for entry in str(value).split(","):
            if entry.strip():
                origin = public_origin(entry)
                if origin not in seen:
                    seen.append(origin)
    return tuple(seen)


def host_name(origin: str) -> str:
    """The Host-header name (without port) that TrustedHostMiddleware compares for this origin."""
    name = urlsplit(origin).hostname or ""
    return f"[{name}]" if ":" in name else name


def allowed_hosts(origins=()) -> list[str]:
    hosts = list(LOOPBACK_HOSTS)
    for origin in origins:
        name = host_name(origin)
        if name not in hosts:
            hosts.append(name)
    return hosts


def is_loopback_bind(host: str) -> bool:
    name = (host or "").strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False
