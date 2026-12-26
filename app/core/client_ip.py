"""Work out which address a request really came from.

``request.client`` is not safe for rate limiting here: Gunicorn runs with
``--forwarded-allow-ips "*"``, so uvicorn fills it from the *first* entry of
``X-Forwarded-For``, which the caller can write themselves. Our reverse proxy
appends the address it saw, so the *last* entry is the one to trust.
"""

from __future__ import annotations

import ipaddress
from typing import Optional

from fastapi import Request


def get_client_ip(request: Request) -> str:
    """Return the caller's address as seen by the nearest proxy.

    Falls back to the socket peer when there is no ``X-Forwarded-For``.
    """
    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    last = forwarded.rsplit(",", 1)[-1].strip()
    if last:
        return last
    return request.client.host if request.client else "unknown"


def public_ip_group(address: str) -> Optional[str]:
    """Return the key to count a public address under, or None.

    None means the address cannot tell callers apart (a private address, such
    as a proxy that forwards no client address, or not an address at all).
    IPv6 is grouped by /64 because one subscriber usually holds a whole /64.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    if not ip.is_global:
        return None
    if ip.version == 6:
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)
