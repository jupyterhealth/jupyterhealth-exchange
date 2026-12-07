"""JHE's side of the server-side EHR pull (USCDI Patient Access, RFC #861).

The engine, ``patient_access/``, is free of Django and knows nothing of JHE's tables. This package
is what joins the two: the stores over JHE's two tables, the settings read from ``JheSetting``
rows, the directory over the EhrVendor/EhrBrand rows, the consent check, the storage backend that
writes into JHE's own FHIR store, and the wiring that builds it all once per process.

Off unless ``PATIENT_ACCESS_ENABLED`` is true: a deployment that does not use it runs as before,
with two empty tables. On, ``PATIENT_ACCESS_ENCRYPTION_KEYS`` must be set or startup fails.
"""
