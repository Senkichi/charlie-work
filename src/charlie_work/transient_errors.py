from __future__ import annotations

import re

__all__ = ["is_transient_network_error"]


def is_transient_network_error(error: str) -> bool:
    text = error.lower()

    if "bad credentials" in text:
        return False
    if "could not resolve to a" in text or "not_found" in text:
        return False
    if re.search(r"\bhttp 401\b", text):
        return False
    if re.search(r"\bhttp 403\b", text) and not (
        "rate limit" in text
        or "secondary rate limit" in text
        or "was submitted too quickly" in text
    ):
        return False
    if re.search(r"\bhttp 422\b", text):
        return False

    if "tls handshake timeout" in text:
        return True
    if "net/http:" in text:
        return True
    if "connection reset" in text or "connection was reset" in text:
        return True
    if "connection refused" in text:
        return True
    if "i/o timeout" in text:
        return True
    if re.search(r"\beof\b", text):
        return True
    if "timeout awaiting response headers" in text:
        return True
    if re.search(r"\bhttp (?:502|503|504|429)\b", text):
        return True
    if re.search(r"requested url returned error: (?:5\d\d|429)\b", text):
        return True
    if "was submitted too quickly" in text:
        return True
    if "you have exceeded a secondary rate limit" in text:
        return True
    if "rate limit" in text:
        return True
    if "error connecting to" in text:
        return True
    if "could not connect" in text or "couldn't connect" in text:
        return True
    if "could not resolve host" in text:
        return True
    if "recv failure" in text or "send failure" in text:
        return True
    if "ssl_read" in text or "ssl_connect" in text:
        return True
    if "schannel:" in text:
        return True
    if "remote end hung up" in text:
        return True
    if "operation timed out after" in text:
        return True
    if "empty reply from server" in text:
        return True
    if "gnutls_handshake" in text:
        return True
    if "connectex" in text:
        return True

    return False
