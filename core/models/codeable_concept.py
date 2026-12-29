import re

from django.db import models
from django.db.models import Q

_VERSIONED_SCHEMA_ID = re.compile(r"^((?:omh|ieee):[^:]+:)[^:]+$")


def measure_prefix(coding_code):
    """``omh:heart-rate:2.0`` -> ``omh:heart-rate:``; None when the code is not a versioned OMH/IEEE schema id.

    A schema version is not a different measure: ``omh:heart-rate:2.0`` and ``3.0`` are both
    heart rate, so a consent, a study scope or a search for one covers the other (#215).
    """
    match = _VERSIONED_SCHEMA_ID.match(coding_code or "")
    return match.group(1) if match else None


class CodeableConcept(models.Model):
    coding_system = models.CharField()
    coding_code = models.CharField()
    text = models.CharField()

    def __str__(self):
        return self.text or self.coding_code

    @staticmethod
    def same_measure(concepts):
        """Every concept naming the same measure as one of ``concepts``, in any schema version.

        Includes the given concepts themselves. A code that is not a versioned OMH/IEEE
        schema id (a FHIR resource type, a LOINC code) only ever matches itself.
        """
        concepts = list(concepts)
        condition = Q(pk__in=[concept.pk for concept in concepts])
        for concept in concepts:
            prefix = measure_prefix(concept.coding_code)
            if prefix:
                condition |= Q(coding_system=concept.coding_system, coding_code__startswith=prefix)
        return CodeableConcept.objects.filter(condition)

    def as_fhir_element(self):
        # FHIR Coding shape; the data-mapping engine calls this when fanning out
        # Observation.codeable_concepts into code.coding. Empty values are pruned upstream.
        return {
            "system": self.coding_system,
            "code": self.coding_code,
            "display": self.text,
        }

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["coding_system", "coding_code"],
                name="core_codeableconcept_coding_system_coding_code",
            )
        ]
