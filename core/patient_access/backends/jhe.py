"""JheBackend: the pull written into JHE's own FHIR store, through the same import the R4 import
endpoint uses, as the patient's own user, under the pull's FhirSource.

Each resource is its own write (no surrounding transaction, as for the endpoint); a repeated
delivery is safe, since the import refreshes a record already stored in the general store. An
OMH / IEEE 1752-coded Observation would go to the mapped Observation model instead, which always
creates, but one from a hospital names the hospital's patient and no JHE device, so the import
rejects it every time and nothing is stored to duplicate. A resource the import
rejects is counted and the pull goes on; a store that cannot be written at all (the import
raises `django.db.Error` for that, rather than rejecting) is a delivery failure, retried.
Nothing is stripped: embedded document content is stored as it arrives. After
the last resource the reference pass runs for the source, so references between the stored
records point at their JHE copies. No document content is downloaded for this backend.

The lease is checked before every resource and before the reference pass (`progress.check()`),
so a pull whose job was deleted, with its patient say, stops writing within one heartbeat of the
delete rather than after the whole import. Until the heartbeat finds the job gone, writes go on:
a patient delete in that window can still fail on the foreign key and need running again.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from datetime import datetime

from django.db import Error as DatabaseFault
from rest_framework.exceptions import PermissionDenied

from core.fhir.ref_indexing import index_fhir_source_refs
from core.models import FhirSource, Patient
from core.services.fhir_import import Imported, Rejected, WriteContext, import_r4_resource
from patient_access.core.interfaces import DeliveryFailed, DeliveryProgress, SpoolHandle
from patient_access.core.models import Delivery, JheReceipt, Job, ReferenceCounts
from patient_access.core.vocab import BackendName, FailureCause
from patient_access.formatters.document_bundle import resource_types

log = logging.getLogger("patient_access.backends.jhe")


class JheBackend:
    name = BackendName.JHE

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self.clock = clock

    def deliver(self, job: Job, spool: SpoolHandle, progress: DeliveryProgress) -> JheReceipt:
        participant = job.participant
        patient = Patient.objects.select_related("jhe_user").filter(id=participant.patient_id).first()
        fhir_source = FhirSource.objects.filter(
            id=participant.fhir_source_id, patient_id=participant.patient_id
        ).first()
        if patient is None or fhir_source is None:
            raise DeliveryFailed(FailureCause.CONFIGURATION, "the pull's patient or FhirSource no longer exists")
        try:
            context = WriteContext.authorized(patient.jhe_user, fhir_source)
        except PermissionDenied as e:
            raise DeliveryFailed(FailureCause.JHE, type(e).__name__) from e

        created = updated = unchanged = 0
        rejected: Counter[str] = Counter()
        rejected_statuses: Counter[tuple[str, int, str]] = Counter()
        try:
            for resource_type in resource_types(job, spool.index()):
                for resource in spool.iter_type(resource_type):
                    progress.check()
                    result = import_r4_resource(resource_type, resource, context)
                    match result:
                        case Imported(created=True):
                            created += 1
                        case Imported(unchanged=True):
                            unchanged += 1
                        case Imported():
                            updated += 1
                        case Rejected(status=status, code=code):
                            rejected[resource_type] += 1
                            rejected_statuses[(resource_type, status, code)] += 1
            progress.check()
            references = index_fhir_source_refs(fhir_source)
        except DatabaseFault as e:  # django.db.Error: InterfaceError is beside DatabaseError, not under it
            raise DeliveryFailed(FailureCause.STORAGE_BACKEND, type(e).__name__) from e
        for (resource_type, status, code), n in sorted(rejected_statuses.items()):
            # Statuses and codes only: the import's own message can quote the resource.
            log.warning("pull %s: %d %s rejected by the import (%d %s)", job.id, n, resource_type, status, code)
        return JheReceipt(
            fhir_source_id=fhir_source.id,
            created=created,
            updated=updated,
            unchanged=unchanged,
            rejected=sum(rejected.values()),
            rejected_by_type=dict(sorted(rejected.items())),
            references=ReferenceCounts(**references),
        )

    def clean_up(self, delivery: Delivery) -> None:
        """Nothing is held open between attempts: every resource already written stays."""
        return None
