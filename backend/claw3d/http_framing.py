"""Strict HTTP request framing checks for the local JSON API."""
from __future__ import annotations


class RequestFramingError(ValueError):
    """An HTTP request has ambiguous or unsafe body framing."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def parse_content_length(headers, max_body_bytes: int = 65_536) -> int:
    """Return the single safe Content-Length value, or reject ambiguous framing.

    Transfer-Encoding is deliberately unsupported. Rejecting it, including when
    Content-Length is also present, avoids request-smuggling ambiguity in this
    HTTP/1.0-style local server.
    """
    transfer_encodings = headers.get_all("Transfer-Encoding", [])
    if transfer_encodings:
        raise RequestFramingError("Transfer-Encoding is not supported")

    content_lengths = headers.get_all("Content-Length", [])
    if len(content_lengths) > 1:
        raise RequestFramingError("duplicate Content-Length headers")
    if not content_lengths:
        return 0

    raw = content_lengths[0].strip()
    if not raw or "," in raw or not raw.isascii() or not raw.isdecimal():
        raise RequestFramingError("invalid Content-Length")

    length = int(raw, 10)
    if length > max_body_bytes:
        raise RequestFramingError("request body too large", status_code=413)
    return length
