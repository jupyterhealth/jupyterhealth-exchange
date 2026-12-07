"""One sweep, for cron: run every runnable pull (queued, abandoned by a dead process, or a failed
delivery due a retry), then delete orphaned working directories and long-expired sign-in
attempts. Pulls normally run in a thread of the web process; without this sweep, a pull a
restart or a crash dropped is never resumed and a failed delivery is never retried."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from core.patient_access.wiring import NotConfigured, get_module
from patient_access.core.runner import sweep


class Command(BaseCommand):
    help = "Run every runnable patient access pull, then sweep orphaned working directories (cron, every minute)."

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            module = get_module()
        except NotConfigured:
            self.stdout.write("USCDI Patient Access is off (PATIENT_ACCESS_ENABLED is not set); nothing to do.")
            return
        ran = module.runner.drain()
        dirs, attempts = sweep(module.jobs, module.spool, module.attempts)
        if ran or dirs or attempts:
            self.stdout.write(f"ran {ran} pull(s); deleted {len(dirs)} working director(ies) and {attempts} attempt(s)")
