"""The pull's JheSetting rows: registered with the registry, refused when wrong, and read as the
snapshot a worker starts an attempt with."""

import pytest
from django.core.cache import cache
from django.core.exceptions import ValidationError
from pydantic import ValidationError as PydanticValidationError

from core.models import JheSetting
from core.patient_access.settings import PREFIX, SPECS, enabled_backends, read_patient_access_settings
from core.services.jhe_settings import registered_settings
from patient_access.core.settings import DEFAULT_LAYOUT, DocumentCaps
from patient_access.core.vocab import BackendName

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def saved(key: str, value_type: str, value) -> JheSetting:
    """Save a row as the settings page would: validated, and replacing an existing row's value."""
    setting = JheSetting.objects.filter(key=f"{PREFIX}.{key}").first() or JheSetting(key=f"{PREFIX}.{key}")
    setting.set_value(value_type, value)
    setting.full_clean()
    setting.save()
    cache.clear()
    return setting


def test_every_key_is_registered_with_the_registry():
    registered = registered_settings()
    assert {spec.key for spec in SPECS} <= set(registered)
    assert all(registered[spec.key].help_text.startswith("USCDI Patient Access:") for spec in SPECS)


def test_with_no_rows_jhes_own_store_is_the_one_backend():
    settings = read_patient_access_settings()
    assert settings.backends == (BackendName.JHE,) and settings.s3 is None
    assert settings.documents == DocumentCaps()
    assert settings.bundle.host_name == "jupyterhealth-exchange" and settings.bundle.host_version


def test_turning_s3_on_needs_a_bucket_and_then_reads_every_s3_row():
    saved("s3.enabled", "bool", True)
    with pytest.raises(ValueError, match="s3.bucket is not set"):
        read_patient_access_settings()
    saved("s3.bucket", "string", "study-ehr-pulls")
    saved("s3.region", "string", "us-east-1")
    saved("s3.layout", "string", "{attrs.patient_id}/{source.id}")
    saved("documents.max_count", "int", 5)
    settings = read_patient_access_settings()
    assert settings.backends == (BackendName.JHE, BackendName.S3)
    assert settings.s3.bucket == "study-ehr-pulls" and settings.s3.region == "us-east-1"
    assert settings.s3.layout == "{attrs.patient_id}/{source.id}" and settings.documents.max_count == 5


def test_a_bucket_only_install_turns_jhes_store_off():
    saved("jhe.enabled", "bool", False)
    saved("s3.enabled", "bool", True)
    saved("s3.bucket", "string", "study-ehr-pulls")
    assert enabled_backends() == (BackendName.S3,)
    assert read_patient_access_settings().backends == (BackendName.S3,)


def test_no_backend_at_all_is_refused_as_a_configuration():
    saved("jhe.enabled", "bool", False)
    with pytest.raises(ValueError, match="no storage backend is enabled"):
        read_patient_access_settings()


def test_a_rule_across_keys_is_refused_when_read():
    saved("s3.enabled", "bool", True)
    saved("s3.bucket", "string", "study-ehr-pulls")
    saved("s3.access_key_id", "string", "AKIAEXAMPLE")  # without its secret
    with pytest.raises(PydanticValidationError, match="both the access key id and the secret"):
        read_patient_access_settings()


@pytest.mark.parametrize(
    ("key", "value_type", "bad"),
    [
        ("s3.bucket", "string", "Not A Bucket"),
        ("s3.encryption", "string", "rot13"),
        ("s3.region", "string", "Mars!"),
        ("s3.layout", "string", "{job.__init__.__globals__}"),
        ("s3.layout", "string", "{attrs.study}"),
        ("documents.max_count", "int", -1),
        ("documents.max_bytes_each", "int", 2**31 - 1 + 0),  # at the limit: fine, see below
        ("fhir.extension_base_url", "string", "http://not-https.example/"),
    ],
)
def test_a_bad_value_is_refused_on_save(key, value_type, bad):
    if key == "documents.max_bytes_each":
        saved(key, value_type, bad)  # exactly the 32-bit limit is allowed
        return
    with pytest.raises(ValidationError):
        saved(key, value_type, bad)


def test_the_default_layout_and_a_layout_naming_every_field_pass():
    saved("s3.layout", "string", DEFAULT_LAYOUT)
    saved("s3.layout", "string", "{participant.ref}/{attrs.data_source_id}/{source.brand_name}/{source.facility_id}")


def test_a_row_can_only_lower_the_total_document_cap():
    """The default is 20 GiB in code; a JheSetting int is 32-bit, so a row holds at most 2 GiB."""
    saved("documents.max_total_bytes", "int", 2**31 - 1)
    assert read_patient_access_settings().documents.max_total_bytes == 2**31 - 1
    with pytest.raises(ValidationError):
        saved("documents.max_total_bytes", "int", 2**31)
