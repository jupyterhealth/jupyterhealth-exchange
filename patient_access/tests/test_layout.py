"""The key layout: the operator's prefix, the engine's appended part, and what a template may name."""

import pytest

from patient_access.destinations.layout import ATTRS_FIELDS, SOURCE_FIELDS, LayoutError, TemplateLayout

from .helpers import job


def test_the_default_layout_is_a_prefix_and_the_engine_appends_the_pulls_part():
    layout = TemplateLayout("{attrs.patient_id}/{attrs.fhir_source_id}")
    assert layout.render(job()) == "40001/7/20261104T120000Z-job-1/bundle.json"


def test_two_pulls_never_share_a_key_whatever_the_prefix():
    """The appended part carries the start time and the job id, so even an empty prefix or one
    naming only the patient keeps every pull."""
    a, b = job(job_id="aaaaaaaa-1"), job(job_id="bbbbbbbb-2")
    for template in ("", "{attrs.patient_id}", "static"):
        assert TemplateLayout(template).render(a) != TemplateLayout(template).render(b)
    assert TemplateLayout("").render(a) == "20261104T120000Z-aaaaaaaa/bundle.json"


def test_every_participant_and_source_field_a_prefix_may_name_renders():
    key = TemplateLayout(
        "{participant.ref}/{participant.provider}/{attrs.data_source_id}/{attrs.fhir_source_uri}/{source.id}/{source.brand_name}"
    ).render(job())
    assert (
        key
        == "40001/jhe_patient_token/3/https___jhe.example.org_fhir-source_7/npi-1234567890/Example_Health/20261104T120000Z-job-1/bundle.json"
    )


def test_values_cannot_escape_their_segment():
    j = job()
    j.source = j.source.model_copy(update={"brand_name": "../../etc/passwd"})
    key = TemplateLayout("{source.brand_name}").render(j)
    assert key.startswith(".._.._etc_passwd/") and len(key.split("/")) == 3
    j.source = j.source.model_copy(update={"brand_name": ".."})
    assert TemplateLayout("{source.brand_name}").render(j).startswith("_/")


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("{job.id}", "appended by the engine"),
        ("{attrs.patient_id}/{created_at:%Y}", "appended by the engine"),
        ("{created_at}", "appended by the engine"),
        ("{secrets.key}", "unknown"),
        ("{job.status}", "unknown"),
        ("{source.customer_id}", "unknown"),
        ("a//b", "empty segment"),
        ("{attrs.patient_id", "not a valid template"),
        ("{job.__init__.__globals__}", "private"),
        ("{job._secret}", "private"),
        ("{attrs[patient_id]}", "index"),
        ("{source.id!r}", "conversion"),
        ("{source.id:>40}", "format"),
    ],
)
def test_bad_layouts_are_refused_with_a_reason(template, message):
    with pytest.raises(LayoutError, match=message):
        TemplateLayout(template)


def test_the_traversal_that_reached_the_environment_is_refused():
    """The review's demonstration: a template walking from the job to os.environ."""
    template = "{job.__init__.__globals__[sys].modules[os].environ[PATIENT_ACCESS_ENCRYPTION_KEYS]}"
    with pytest.raises(LayoutError):
        TemplateLayout(template)


def test_a_field_the_job_lacks_fails_at_render():
    j = job()
    j.source = j.source.model_copy(update={"facility_id": None})
    with pytest.raises(LayoutError, match="not available"):
        TemplateLayout("{source.facility_id}").render(j)


def test_the_hospitals_patient_id_is_not_a_field_a_key_may_name():
    """An object key is written to access logs, inventories and event notifications."""
    assert job().source.ehr_patient_id == "p1"
    with pytest.raises(LayoutError, match="unknown"):
        TemplateLayout("{source.ehr_patient_id}")
    assert "ehr_patient_id" not in SOURCE_FIELDS


@pytest.mark.parametrize("name", ["study", "study_ids", "ehr_patient_id", "ref"])
def test_attrs_are_a_fixed_list_and_anything_else_is_refused_when_the_layout_is_saved(name):
    with pytest.raises(LayoutError, match="unknown"):
        TemplateLayout(f"{{attrs.{name}}}")


def test_every_listed_attr_renders():
    assert ATTRS_FIELDS == {"patient_id", "data_source_id", "fhir_source_id", "fhir_source_uri"}
    for name in ATTRS_FIELDS:
        TemplateLayout(f"{{attrs.{name}}}").render(job())
