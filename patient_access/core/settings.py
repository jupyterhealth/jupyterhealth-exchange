"""Runtime settings the fetch reads: the document caps.

The engine never reads a settings store itself. JHE reads its `JheSetting` rows once at the start
of an attempt and hands the values in, so a bad value fails the attempt in its first second and
the next attempt picks up a fix.
"""

from __future__ import annotations

from pydantic import Field

from .models import Value

KiB = 1024
MiB = 1024 * KiB
GiB = 1024 * MiB

MAX_ATTACHMENT_SIZE = 2**31 - 1
"""FHIR R4's `Attachment.size` is an unsignedInt and a `valueInteger` is 32-bit signed: one
document may be at most this many bytes, or a bundle carrying it is not valid R4."""


class DocumentCaps(Value):
    """How much document content a pull may carry. Set very high by default: a site that stores
    documents wants all of them, and the streaming write keeps memory flat at any size."""

    max_count: int = Field(default=10_000, ge=0)
    max_bytes_each: int = Field(default=MAX_ATTACHMENT_SIZE, ge=0, le=MAX_ATTACHMENT_SIZE)
    max_total_bytes: int = Field(default=20 * GiB, ge=0)
    # A server that answers with a FHIR Binary JSON instead of raw bytes is parsed in memory, so
    # that path has its own, lower cap.
    max_binary_json_bytes: int = Field(default=16 * MiB, ge=0)
    # One document's download may take at most this long, however slowly the server sends it
    # (a read timeout alone never ends a server that drips a byte at a time).
    max_seconds_each: float = Field(default=600.0, gt=0)
