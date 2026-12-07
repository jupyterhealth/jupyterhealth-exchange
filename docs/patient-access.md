# USCDI Patient Access: the server-side EHR pull

A patient signs in at their hospital's SMART on FHIR server; JHE fetches their record on the
server and delivers it to the storage backends the deployment has turned on: JHE's own FHIR
store (under the patient's `FhirSource`, where the EHR Patient Portal also writes), an S3 bucket
(one FHIR document Bundle per pull, specified in `patient_access/docs/patient-access-bundle.md`),
or both. RFC #861 is the design; the engine is the `patient_access/` package, JHE's side of it is
`core/patient_access/`.

## Turning it on

The pull is off until the deployment turns it on in the environment. Off, JHE runs as before, with
two empty tables. On, the encryption keys must be set: JHE refuses to start without them, rather
than run with the pull silently off.

| Environment variable | Meaning |
|---|---|
| `PATIENT_ACCESS_ENABLED` | `true` turns the pull on. Default: off. |
| `PATIENT_ACCESS_ENCRYPTION_KEYS` | Required when on. Comma-separated Fernet keys (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`). The first encrypts the hospital's tokens, the PKCE verifiers and each pull's working key at rest; any decrypts. Rotate by prepending a new key and dropping the old one once pulls have drained. |
| `PATIENT_ACCESS_WORKING_DIR` | Where a pull waits between fetch and delivery, encrypted with its own key and deleted when it ends. Default: `jhe-patient-access` under the system's temporary directory. An install that stores documents in S3 should mount a volume here and name it; a pull's documents can run to gigabytes. |

Everything else is a `JheSetting` row under `patient_access.`, editable on the settings page and
validated on save:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `patient_access.jhe.enabled` | bool | true | Deliver into JHE's own store. |
| `patient_access.s3.enabled` | bool | false | Deliver to the bucket. |
| `patient_access.s3.bucket` | string | | Required when S3 is on. |
| `patient_access.s3.endpoint_url`, `.region`, `.access_key_id`, `.secret_access_key` | string | | Empty: AWS itself, the default region, the machine's IAM role. |
| `patient_access.s3.encryption` | string | AES256 | `AES256`, `aws:kms` (with `.kms_key_id`) or `bucket-default`. |
| `patient_access.s3.layout` | string | `{attrs.patient_id}/{attrs.fhir_source_id}` | The object key's prefix; JHE appends `<start>-<job>/bundle.json`. |
| `patient_access.documents.max_count`, `.max_bytes_each`, `.max_total_bytes` | int | 10000, 2 GiB, 20 GiB | Caps on the documents a pull downloads (only when a backend keeps documents: S3). A row can only lower the total. |
| `patient_access.fhir.extension_base_url` | string | `https://jupyterhealth.org/fhir/StructureDefinition/` | The namespace of the bundle's extensions. |

A pull records the backends that were on when it started; a switch flipped while it runs does not
change what that pull delivers to. Every backend on a pull is required: a failed one is retried
three times (a minute, then five minutes apart) while the others keep what they received.

After changing the settings:

    python manage.py patient_access_check

reads them as a pull would, names the backends that are on, and when S3 is on dry-renders the
key layout and probes the bucket (a zero-byte marker under `_probe/`, written and deleted).

## The sweep

A pull runs in a thread of the web process right after the patient returns from the hospital.
The sweep picks up what that cannot: a pull a restart, deploy or crash dropped (its lease lapses
within a minute), a failed delivery due a retry, and orphaned working directories and expired
sign-in attempts.

    * * * * * cd /code && python manage.py patient_access_run_jobs

`deploy/crontab` has this line, so a deployment that runs the `jhe_cron` sidecar runs it (the compose stack does). **The upstream Helm
chart does not run the crontab**: a chart install needs a CronJob for the command (as it has
for `ow_poll`), or dropped pulls are never resumed and failed deliveries never retried. The
command exits at once when the pull is off or nothing is due.

## What is kept, and what is not

The pull's record (`core_patientaccessjob`, visible read-only in the Django admin) keeps the
hospital, the scopes, per-record-type counts, statuses and timings, per-backend receipts, and a
failure cause from a fixed list: `hospital`, `authorization`, `storage_backend`,
`configuration`, `jhe`, `consent_withdrawn`. When a pull ends, done or failed for good, the
hospital's token and the pull's key are cleared (which makes any leftover working file
unreadable), and the hospital's patient id and the list of documents are erased, leaving counts.

Nothing the hospital's server wrote reaches the record or a log line: a failed row carries the
HTTP status and fixed text. The hospital's own words are kept in the encrypted working directory
and reach only the S3 bundle, which already holds the patient's data. Logs carry ids, statuses,
counts and exception types; never tokens, request URLs with a query, response bodies or the
hospital's patient id. The HTTP library's own request lines are pinned to `WARNING` whenever the
pull is on.

A withdrawal of consent (the patient no longer shares with any study for the data source) is
checked before each backend's delivery and ends the pull with nothing more delivered; what an
earlier backend already holds stays, since nothing is rolled back.
