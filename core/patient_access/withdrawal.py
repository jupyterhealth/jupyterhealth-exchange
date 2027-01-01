"""Ending a patient's EHR connections when what they were for has gone.

A connection (the refresh token kept for a pull, see patient_access/core/connections.py) is for
one patient and one data source. It ends, and the sweep revokes its token at the EHR, as soon as
the patient no longer consents any study to that data source, or the patient is deleted. Checked
after the change commits, from the signals on the consent, study membership and patient rows; the
worker checks consent again before any repeat pull, so a change these signals miss (a queryset
`update`) still stops the next pull.
"""

from __future__ import annotations

import logging
from functools import partial

from django.db import transaction

from core.models import DataSource, Patient, StudyPatient
from core.patient_access.consent import consenting_study_ids
from core.patient_access.wiring import NotConfigured, get_module

log = logging.getLogger(__name__)


def end_unconsented_connections(patient_id: int) -> int:
    """End every connection of the patient whose data source no study is consented to any more.
    Returns how many ended."""
    try:
        connections = get_module().connections
    except NotConfigured:
        return 0
    active = connections.active_for(patient_id)
    if not active:
        return 0
    patient = Patient.objects.filter(id=patient_id).first()
    ended = 0
    for conn in active:
        data_source = DataSource.objects.filter(id=conn.participant.data_source_id).first()
        if patient is not None and data_source is not None and consenting_study_ids(patient, data_source):
            continue
        connections.end(conn.id, "patient deleted" if patient is None else "consent withdrawn")
        ended += 1
    if ended:
        log.info("ended %d EHR connection(s) of patient %s", ended, patient_id)
    return ended


def after_commit(patient_id: int | None = None, study_patient_id: int | None = None) -> None:
    """Check the patient's connections once the change that may have withdrawn consent commits.
    Nothing at all while the pull is off. A study membership is resolved to its patient now,
    while it may still exist."""
    try:
        get_module()
    except NotConfigured:
        return
    if patient_id is None and study_patient_id is not None:
        patient_id = StudyPatient.objects.filter(id=study_patient_id).values_list("patient_id", flat=True).first()
    if patient_id is not None:
        transaction.on_commit(partial(end_unconsented_connections, patient_id))
