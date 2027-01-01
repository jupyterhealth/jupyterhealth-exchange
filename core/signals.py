# accounts/signals.py

import logging
from functools import partial
from typing import Any

from allauth.socialaccount.models import SocialApp
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from core.context_processors import SAML2_SINGLE_SOCIAL_APP_CACHE_KEY
from core.models import JheSetting, Patient, PatientAccessJob, Practitioner, StudyPatient, StudyPatientScopeConsent
from core.services.jhe_settings import setting_cache_key

User = get_user_model()
logger = logging.getLogger(__name__)


@receiver(post_save, sender=JheSetting)
@receiver(post_delete, sender=JheSetting)
def clear_jhe_setting_cache(sender: type[JheSetting], instance: JheSetting, **kwargs: Any) -> None:
    # get_setting() caches each key for DEFAULT_CACHE_TTL. Dropping the entry on save or delete
    # makes an operator's change visible at once in the process that made it; with the default
    # per-process LocMemCache, other workers still wait out the TTL. A row whose key was renamed
    # leaves the old key's entry to expire on its own.
    # The drop waits for the commit: the Django admin saves inside a transaction, and a read in
    # between would cache the old, still-committed row again.
    transaction.on_commit(partial(cache.delete, setting_cache_key(instance.key)))


@receiver(post_save, sender=SocialApp)
@receiver(post_delete, sender=SocialApp)
def clear_saml2_social_app_cache(sender, **kwargs):
    # The SAML login-button gate caches the "exactly one SAML SocialApp" count
    # (context_processors._saml2_enabled). Adding or removing an IdP row must
    # flip the button at once — this is the setup guide's back-out step — rather
    # than waiting out the cache TTL.
    cache.delete(SAML2_SINGLE_SOCIAL_APP_CACHE_KEY)


@receiver(pre_save, sender=User)
def before_superuser_created(sender, instance, **kwargs):
    if instance._state.adding and instance.is_superuser and not instance.user_type:
        logger.debug("pre_save: superuser %s - setting user_type=practitioner", instance.email)
        instance.user_type = "practitioner"


@receiver(post_save, sender=User)
def on_superuser_created(sender, instance, created, **kwargs):
    if created and instance.is_superuser:
        logger.debug("post_save: superuser %s - adding Practitioner", instance.email)
        Practitioner.objects.create(jhe_user=instance)


@receiver(post_delete, sender=PatientAccessJob)
def delete_patient_access_working_dir(
    sender: type[PatientAccessJob], instance: PatientAccessJob, **kwargs: Any
) -> None:
    # A pull deleted while it still had a working directory (with its patient, or by an
    # operator) leaves a folder only the row named. This process deletes it if its disk has it,
    # once the delete commits; a worker still running the pull deletes its own when it finds the
    # row gone, and a folder on any other disk goes by age. The folder is unreadable either way:
    # its key was on the row.
    from core.patient_access.wiring import NotConfigured, get_module

    try:
        spool = get_module().spool
    except NotConfigured:
        return
    transaction.on_commit(partial(spool.delete, instance.working_dir or instance.id))


# A patient's EHR connections (refresh tokens kept for repeat pulls) end when their consent does.
@receiver(post_save, sender=StudyPatientScopeConsent)
@receiver(post_delete, sender=StudyPatientScopeConsent)
def end_connections_on_consent_change(
    sender: type[StudyPatientScopeConsent], instance: StudyPatientScopeConsent, **kwargs: Any
) -> None:
    from core.patient_access.withdrawal import after_commit

    after_commit(study_patient_id=instance.study_patient_id)


@receiver(post_delete, sender=StudyPatient)
@receiver(post_delete, sender=Patient)
def end_connections_on_membership_change(sender: type, instance: StudyPatient | Patient, **kwargs: Any) -> None:
    from core.patient_access.withdrawal import after_commit

    after_commit(instance.patient_id if isinstance(instance, StudyPatient) else instance.id)
