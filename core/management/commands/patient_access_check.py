"""For operators after changing the USCDI Patient Access settings: can the next pull be delivered?

Reads the settings as a new pull would, names the backends that are on, dry-renders the key layout,
then probes the bucket when S3 is on: it must exist, and a zero-byte marker under `_probe/` must
be writable and deletable (the only delete the bucket policy needs to allow). Exits non-zero with
the reason when anything fails. Everything it reports is a `configuration` cause a pull would
otherwise hit on its first attempt.
"""

from __future__ import annotations

import uuid
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from pydantic import ValidationError

from core.patient_access.settings import (
    PREFIX,
    enabled_backends,
    read_patient_access_settings,
    read_s3_settings,
    validate_layout,
)
from core.patient_access.wiring import NotConfigured, get_module
from patient_access.core.vocab import BackendName
from patient_access.destinations.s3 import boto3_client, sse_arguments

PROBE_PREFIX = "_probe/"


class Command(BaseCommand):
    help = "Check that USCDI Patient Access can deliver: settings, the enabled backends, the key layout, the bucket."

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            get_module()
        except NotConfigured as e:
            raise CommandError(str(e)) from None
        backends = enabled_backends()
        if not backends:
            raise CommandError(
                f"settings: no storage backend is enabled: set {PREFIX}.jhe.enabled or {PREFIX}.s3.enabled"
            )
        try:
            read_patient_access_settings()
            s3 = read_s3_settings() if BackendName.S3 in backends else None
        except (ValueError, ValidationError) as e:
            raise CommandError(f"settings: {e}") from None
        self.stdout.write(f"settings: ok; backends on: {', '.join(b.value for b in backends)}")
        if s3 is None:
            self.stdout.write(self.style.SUCCESS("JHE's own store takes every pull; no bucket to check."))
            return
        try:
            validate_layout(s3.layout)
        except ValueError as e:
            raise CommandError(f"patient_access.s3.layout: {e}") from None
        client = boto3_client(s3)
        key = f"{PROBE_PREFIX}{uuid.uuid4().hex}"
        try:
            client.head_bucket(Bucket=s3.bucket)
            client.put_object(Bucket=s3.bucket, Key=key, Body=b"", **sse_arguments(s3))
            client.delete_object(Bucket=s3.bucket, Key=key)
        except Exception as e:  # noqa: BLE001 - every failure is the operator's answer
            raise CommandError(f"bucket {s3.bucket}: {type(e).__name__}: {e}") from None
        self.stdout.write(self.style.SUCCESS(f"bucket {s3.bucket}: writable"))
