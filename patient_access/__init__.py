"""Patient Access: a server-side SMART on FHIR patient-access pull.

    core/      framework-free: models, the store interfaces, the SMART flow, the fetch
    spool/     the working directory a pull waits in between fetch and delivery (local disk, encrypted)
    dispatch/  how a job is started
    testing/   in-memory stores for tests

Nothing here imports Django or boto3 (import-linter contracts in pyproject.toml). JHE's own side
of the pull, the tables, the settings and the storage backends, lives in `core.patient_access`.
"""

__version__ = "0.1.0"
