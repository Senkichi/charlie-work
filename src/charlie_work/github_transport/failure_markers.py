from __future__ import annotations

PRE_CONNECTION_MARKERS: tuple[str, ...] = (
    "tls handshake timeout",
    "connection refused",
    "could not connect",
    "error connecting to",
)

TRANSPORT_CLASS_MARKERS: tuple[str, ...] = (
    "tls handshake timeout",
    "connection refused",
    "connection reset",
    "connection was reset",
    "could not connect",
    "couldn't connect",
    "error connecting to",
    "i/o timeout",
    "remote end hung up",
    "empty reply from server",
    "no such host",
    "could not resolve host",
    "connectex",
)


def is_pre_connection_text(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in PRE_CONNECTION_MARKERS)


def is_transport_class_text(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in TRANSPORT_CLASS_MARKERS)
