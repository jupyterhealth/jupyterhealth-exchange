"""The pull's JheSetting rows: registered with the registry, refused when wrong, and read as the
snapshot a worker starts an attempt with."""

import pytest
from django.core.cache import cache
from django.core.exceptions import ValidationError
from pydantic import ValidationError as PydanticValidationError

from core.models import JheSetting
from core.patient_access import settings as pull_settings
from core.patient_access.settings import (
    PREFIX,
    SPECS,
    backends_for_new_pull,
    enabled_backends,
    read_patient_access_settings,
    read_s3_settings,
)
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
    assert enabled_backends() == (BackendName.JHE,)
    settings = read_patient_access_settings()
    assert settings.documents == DocumentCaps()
    assert settings.bundle.host_name == "jupyterhealth-exchange" and settings.bundle.host_version


def test_the_s3_rows_need_a_bucket_and_are_read_for_a_delivery_to_s3():
    saved("s3.enabled", "bool", True)
    assert enabled_backends() == (BackendName.JHE, BackendName.S3)
    with pytest.raises(ValueError, match="s3.bucket is not set"):
        read_s3_settings()
    saved("s3.bucket", "string", "study-ehr-pulls")
    saved("s3.region", "string", "us-east-1")
    saved("s3.layout", "string", "{attrs.patient_id}/{source.id}")
    saved("documents.max_count", "int", 5)
    s3 = read_s3_settings()
    assert s3.bucket == "study-ehr-pulls" and s3.region == "us-east-1"
    assert s3.layout == "{attrs.patient_id}/{source.id}"
    assert read_patient_access_settings().documents.max_count == 5


def test_s3_switched_on_without_a_bucket_does_not_touch_what_every_pull_reads():
    """The settings a worker reads at the start of an attempt do not include the S3 rows, so
    a pull that does not deliver to S3 is not held up by them."""
    saved("s3.enabled", "bool", True)
    assert read_patient_access_settings().documents == DocumentCaps()


def test_the_s3_rows_are_read_whatever_the_switch_says():
    """A pull that recorded S3 when it started still delivers there after the switch goes off."""
    saved("s3.bucket", "string", "study-ehr-pulls")
    saved("s3.enabled", "bool", False)
    assert enabled_backends() == (BackendName.JHE,)
    assert read_s3_settings().bucket == "study-ehr-pulls"


def test_a_bucket_only_install_turns_jhes_store_off():
    saved("jhe.enabled", "bool", False)
    saved("s3.enabled", "bool", True)
    saved("s3.bucket", "string", "study-ehr-pulls")
    assert enabled_backends() == (BackendName.S3,)


def test_every_backend_switched_off_gives_a_new_pull_none_and_stalls_no_running_one():
    saved("jhe.enabled", "bool", False)
    assert enabled_backends() == ()
    assert read_patient_access_settings().documents == DocumentCaps()


def test_a_rule_across_keys_is_refused_when_the_s3_rows_are_read():
    saved("s3.enabled", "bool", True)
    saved("s3.bucket", "string", "study-ehr-pulls")
    saved("s3.access_key_id", "string", "AKIAEXAMPLE")  # without its secret
    with pytest.raises(PydanticValidationError, match="both the access key id and the secret"):
        read_s3_settings()
    read_patient_access_settings()  # and only there


# --- the backends a new pull gets ------------------------------------------------------------


def test_a_new_pull_with_s3_off_never_reads_the_s3_rows(monkeypatch):
    def read():
        raise AssertionError("the S3 rows were read")

    monkeypatch.setattr(pull_settings, "read_s3_settings", read)
    assert backends_for_new_pull() == (BackendName.JHE,)


def test_a_new_pull_gets_s3_when_it_is_on_and_its_rows_can_be_read():
    saved("s3.enabled", "bool", True)
    saved("s3.bucket", "string", "study-ehr-pulls")
    assert backends_for_new_pull() == (BackendName.JHE, BackendName.S3)
    saved("jhe.enabled", "bool", False)
    assert backends_for_new_pull() == (BackendName.S3,)


def test_a_new_pull_is_refused_when_s3_is_on_without_a_bucket():
    """Not started, so nobody signs in at a hospital for a pull that cannot be delivered."""
    saved("s3.enabled", "bool", True)
    with pytest.raises(ValueError, match=r"^patient_access\.s3\.bucket is not set$"):
        backends_for_new_pull()


def test_a_new_pull_is_refused_when_a_rule_across_the_s3_keys_is_broken():
    """By the settings' names and the rule's own text: pydantic's message would quote the
    access key id."""
    saved("s3.enabled", "bool", True)
    saved("s3.bucket", "string", "study-ehr-pulls")
    saved("s3.access_key_id", "string", "AKIAEXAMPLE")  # without its secret
    with pytest.raises(ValueError, match="both the access key id and the secret") as e:
        backends_for_new_pull()
    assert not isinstance(e.value, PydanticValidationError)
    assert str(e.value).startswith("the patient_access.s3 settings cannot be used together: ")
    assert "AKIAEXAMPLE" not in str(e.value)


def test_a_new_pull_is_refused_when_an_s3_row_holds_a_value_its_check_would_refuse():
    """A row written around the settings page's validation is named like any other."""
    saved("s3.enabled", "bool", True)
    saved("s3.bucket", "string", "study-ehr-pulls")
    JheSetting.objects.create(key=f"{PREFIX}.s3.encryption", value_type="string", value_string="rot13")
    cache.clear()
    with pytest.raises(ValueError, match=r"^patient_access\.s3\.encryption must be one of "):
        backends_for_new_pull()
    JheSetting.objects.filter(key=f"{PREFIX}.s3.encryption").delete()
    JheSetting.objects.filter(key=f"{PREFIX}.s3.bucket").update(value_string="x")  # shorter than a bucket name
    cache.clear()
    with pytest.raises(ValueError, match=r"^patient_access\.s3\.bucket: ") as e:
        backends_for_new_pull()
    assert not isinstance(e.value, PydanticValidationError)


def test_a_new_pull_is_refused_when_no_backend_is_on():
    saved("jhe.enabled", "bool", False)
    with pytest.raises(ValueError, match=r"set patient_access\.jhe\.enabled or patient_access\.s3\.enabled"):
        backends_for_new_pull()


@pytest.mark.parametrize(
    ("key", "value_type", "bad"),
    [
        ("s3.bucket", "string", "Not A Bucket"),
        ("s3.encryption", "string", "rot13"),
        ("s3.region", "string", "Mars!"),
        ("s3.layout", "string", "{job.__init__.__globals__}"),
        ("s3.layout", "string", "{attrs.study}"),
        ("s3.layout", "string", "{source.ehr_patient_id}"),  # the hospital's patient id, never in a key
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
