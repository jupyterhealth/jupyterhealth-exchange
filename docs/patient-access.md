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
| `PATIENT_ACCESS_ENCRYPTION_KEYS` | Required when on. Comma-separated Fernet keys (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`). The first encrypts the hospital's tokens, the PKCE verifiers and each pull's working key at rest; any decrypts. See "Rotating the keys" below. |
| `PATIENT_ACCESS_WORKING_DIR` | Where a pull waits between fetch and delivery, encrypted with its own key and deleted when it ends. Default: `jhe-patient-access` under the system's temporary directory; an empty value means the default. See "The working directory" below. |

### The working directory

Each process that runs pulls (the web container, the cron container) keeps a pull's files on its
own disk, in a folder named `job-<id>` under the working directory, and deletes them when the
pull ends. Nothing is shared between processes or containers, so there is no volume to mount or
share.

- **Size it for the largest pull.** The directory needs room for one pull's documents, and for
  as many pulls as run at once. Documents are downloaded only when a backend keeps them (S3),
  up to `patient_access.documents.max_total_bytes` per pull (20 GiB unless a row lowers it). On
  Fargate, that is the task's ephemeral storage.
- **A pull stays with the process that fetched it.** When a delivery fails, the same process
  waits and retries from the files it already has. If that process dies or is restarted first,
  another one takes the pull over, finds no files on its own disk, and fetches again while the
  hospital's token is still valid; once it has expired the pull fails and the patient connects
  again. That is expected, not a fault.
- **Leftovers are deleted.** A folder no running pull refers to is deleted six hours after it
  was last touched, by the process whose disk it is on: the sweep each time it runs, the web
  process after each pull and hourly. A leftover folder is unreadable in the meantime: its key
  was on the pull's row and is cleared when the pull ends.

Because cleanup deletes folders, JHE refuses to start with the pull on and a working directory
that is a relative path, or the application's own directory or one above it (`/` included).
Cleanup only ever touches folders named `job-...`.

### Rotating the keys

Prepend the new key and keep the old ones; drop an old key once the sign-ins and pulls written
with it have ended (a sign-in lives ten minutes, a pull rarely more than an hour). **Give every
process the new key before any process puts it first**: a process encrypts with the first key
in its list, and a process that does not have that key yet cannot read what was written with
it. So roll out in two steps: add the new key at the end of the list everywhere, then move it
to the front.

What happens to anything written with a key that is no longer in the list:

- a pending sign-in is treated as expired, and the patient starts again;
- a running pull is ended at once as failed, cause `configuration` (its token and its files
  cannot be read any more), and the patient connects again;
- the list of a patient's pulls is unaffected: it reads nothing encrypted.

Everything else is a `JheSetting` row under `patient_access.`, editable on the settings page and
validated on save:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `patient_access.jhe.enabled` | bool | true | Deliver into JHE's own store. |
| `patient_access.s3.enabled` | bool | false | Deliver to the bucket. |
| `patient_access.s3.bucket` | string | | Required when S3 is on. |
| `patient_access.s3.endpoint_url`, `.region`, `.access_key_id`, `.secret_access_key` | string | | Empty: AWS itself, the default region, the machine's IAM role. |
| `patient_access.s3.encryption` | string | AES256 | `AES256`, `aws:kms` (with `.kms_key_id`) or `bucket-default`. |
| `patient_access.s3.layout` | string | `{attrs.patient_id}/{attrs.fhir_source_id}` | The object key's prefix; JHE appends `<start>-<job>/bundle.json`. Fields: `attrs.patient_id`, `attrs.data_source_id`, `attrs.fhir_source_id`, `attrs.fhir_source_uri`, `participant.ref`, `participant.provider`, `source.id`, `source.vendor`, `source.brand_id`, `source.brand_name`, `source.facility_id`, and no others. The hospital's own patient id is not available: object keys are written to access logs, inventories and event notifications. |
| `patient_access.documents.max_count`, `.max_bytes_each`, `.max_total_bytes` | int | 10000, 2 GiB, 20 GiB | Caps on the documents a pull downloads (only when a backend keeps documents: S3). A row can only lower the total. |
| `patient_access.fhir.extension_base_url` | string | `https://jupyterhealth.org/fhir/StructureDefinition/` | The namespace of the bundle's extensions. |

A pull records the backends that were on when it started; a switch flipped while it runs does not
change what that pull delivers to. The switches decide what a new pull gets and nothing else: a
pull that recorded S3 reads the S3 rows when it delivers there, even after S3 is switched off,
and a pull that did not record S3 never reads them, so a missing bucket fails S3 deliveries
(cause `configuration`) and holds up no other pull. Every backend on a pull is required: a
failed one is tried three times (a minute, then five minutes apart) while the others keep what
they received. The process that fetched the pull keeps it for those six minutes and retries
from the files it has.

After changing the settings:

    python manage.py patient_access_check

reads them as a new pull would, names the backends that are on, and when S3 is on dry-renders the
key layout and probes the bucket (a zero-byte marker under `_probe/`, written and deleted).

## The sweep

A pull runs in a thread of the web process right after the patient returns from the hospital,
and that thread also waits out and runs the pull's delivery retries. The sweep picks up what the
web process cannot: a pull a restart, deploy or crash dropped (its lease lapses within a minute),
and the cron container's own orphaned working directories and expired sign-in attempts.

The sweep runs up to four pulls at once. It lasts as long as its pulls do: a pull whose delivery
fails in the sweep is kept there, with its files, until its retries are done (about six
minutes), and the sweep keeps taking pulls that come due in the meantime. The cron runner
(supercronic) does not start a second sweep while one is running, and it does not need to; it
logs that the job is behind schedule while that lasts, which is expected.

    * * * * * cd /code && python manage.py patient_access_run_jobs

`deploy/crontab` has this line, so a deployment that runs the `jhe_cron` sidecar runs it (the compose stack does). **The upstream Helm
chart does not run the crontab**: a chart install needs a CronJob for the command (as it has
for `ow_poll`), or dropped pulls are never resumed. The command exits at once when the pull is
off or nothing is due.

## What is kept, and what is not

The pull's record (`core_patientaccessjob`, visible read-only in the Django admin) keeps the
hospital, the scopes, per-record-type counts, statuses and timings, per-backend receipts, and a
failure cause from a fixed list: `hospital`, `authorization`, `storage_backend`,
`configuration`, `jhe`, `consent_withdrawn`. When a pull ends, done or failed for good or ended
because it kept crashing, the hospital's token and the pull's key are cleared (which makes any
leftover working file unreadable), and the hospital's patient id and the list of documents are
erased, leaving counts. While a pull runs its row does hold those two; the admin page shows the
pull as chosen fields (status, health system, deliveries, failure, counts, timings), never the
row's raw content.

A pending sign-in (`core_patientaccessauthattempt`) is stored without its OAuth `state`: the
row is found by the state's SHA-256, so a read of the table is not enough to complete someone
else's sign-in. The PKCE verifier is encrypted.

Deleting a patient deletes their pulls and sign-ins, including a pull that is running: its
worker stops and deletes the pull's files, at its next step, or within about half a minute when
it is waiting between two delivery attempts. A running pull cannot be deleted on its own from
the admin; one that has ended can.

Nothing the hospital's server wrote reaches the record or a log line: a failed row carries the
HTTP status and fixed text. The hospital's own words are kept in the encrypted working directory
and reach only the S3 bundle, which already holds the patient's data. Logs carry ids, statuses,
counts and exception types; never tokens, request URLs with a query, response bodies or the
hospital's patient id. The HTTP library's and the AWS SDK's own request lines (`urllib3`,
`botocore`, `boto3`, `s3transfer`) are pinned to `WARNING` whenever the pull is on. Each hospital
sign-in uses an HTTP session of its own, so nothing one sign-in received (a cookie) is sent with
another's.

A withdrawal of consent (the patient no longer shares with any study for the data source) is
checked before each backend's delivery and ends the pull with nothing more delivered; what an
earlier backend already holds stays, since nothing is rolled back.
