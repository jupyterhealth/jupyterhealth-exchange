"""One sweep, for cron: delete this container's orphaned working directories and long-expired
sign-in attempts, then run every runnable pull (queued, or dropped by a process that died or
shut down), several at once. Pulls normally run in a thread of the web process, which also
waits out its own delivery retries; without this sweep, a pull a restart or a crash dropped is
never resumed.

A sweep lasts as long as its pulls: one that fails a delivery here is kept, with its files, until
its retries are done (about six minutes). The sweep keeps taking pulls that come due meanwhile,
so it does not matter that cron starts no second sweep while one is running."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from core.patient_access.wiring import NotConfigured, get_module
from patient_access.core.runner import sweep


class Command(BaseCommand):
    help = "Sweep orphaned working directories, then run every runnable patient access pull (cron, every minute)."

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            module = get_module()
        except NotConfigured:
            self.stdout.write("USCDI Patient Access is off (PATIENT_ACCESS_ENABLED is not set); nothing to do.")
            return
        dirs, attempts = sweep(module.jobs, module.spool, module.attempts)
        ran = module.runner.drain()
        if ran or dirs or attempts:
            self.stdout.write(f"ran {ran} pull(s); deleted {len(dirs)} working director(ies) and {attempts} attempt(s)")
