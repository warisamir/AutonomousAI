"""Webhook signature verification for GitHub deliveries.

GitHub signs each delivery body with HMAC-SHA256 using the webhook secret and
sends the result as ``X-Hub-Signature-256: sha256=<hex>``. The comparison is
constant-time, and any malformed header is treated as a failed signature.
"""

from __future__ import annotations

import hashlib
import hmac
import re

from pydantic import SecretStr

SIGNATURE_PREFIX = "sha256="
# 1 MiB; GitHub payloads for the events we use are far smaller.
MAX_WEBHOOK_BYTES = 1 << 20
_DELIVERY_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,100}$")
_EVENT_RE = re.compile(r"^[a-z_]{1,64}$")


def verify_signature(
    secret: SecretStr, body: bytes, signature_header: str | None
) -> bool:
    """Return True only if the header is the HMAC-SHA256 of ``body`` under ``secret``."""
    if not signature_header or not signature_header.startswith(SIGNATURE_PREFIX):
        return False
    received_signature = signature_header[len(SIGNATURE_PREFIX) :]
    expected_signature = hmac.new(
        secret.get_secret_value().encode("utf-8"), body, hashlib.sha256
    ).hexdigest()
    # Compare bytes so that arbitrary header text (including non-ASCII) cannot raise.
    return hmac.compare_digest(
        expected_signature.encode("ascii"), received_signature.encode("utf-8")
    )


def is_valid_delivery_id(value: str) -> bool:
    return _DELIVERY_ID_RE.match(value) is not None


def is_valid_event_name(value: str) -> bool:
    return _EVENT_RE.match(value) is not None
