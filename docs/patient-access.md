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
| `PATIENT_ACCESS_ENCRYPTION_KEYS` | Required when on. Comma-separated Fernet keys (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`). The first encrypts the hospital's tokens (refresh tokens included), the PKCE verifiers, each pull's working key and the confidential clients' private signing keys at rest; any decrypts. See "Rotating the keys" below. |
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
- a connection's refresh token is treated as gone: no renewal, no repeat pull, and it is not
  revoked at the hospital (it expires there on its own);
- a confidential client's private signing key cannot sign, so sign-ins to that vendor fail as
  not set up until the key is generated or imported again;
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

## The patient's page

The client is `/clients/uscdi-patient-access/`: a patient-facing page on the same shell as the
EHR Patient Portal. Migration 0055 creates its rows on every install, whether or not the pull is
on: the OAuth application and `JheClient` "USCDI Patient Access" (a public client), the
`patient_app` data source of the same name scoped to every FHIR resource type (`*`), and the
link between them. They are matched by name and created only when missing, so an install that
made them by hand keeps its rows; the one change to an existing row is that a blank invitation
URL is filled in. So the client is listed on every install, and it works only once the pull is
on: until then the page says `Not available`, and its API starts no pull and lists nothing.

Its URLs start with the site's URL by JHE's usual rule: the `site.url` setting when it has a
value, else `SITE_URL`. That holds for the invitation URL the migration writes
(`<site>/clients/uscdi-patient-access/?code=CODE`) and for the redirect URI sent to the hospital
(`<site>/clients/uscdi-patient-access/callback`), which is never taken from the request's Host
header. When JHE is served below the root of its host, `site.url` includes that path
(`https://host/jhe`), as for every other URL JHE builds from it. If `site.url` changes later,
edit the client's invitation URL and re-register the redirect URI with each vendor.

To offer it to patients, in this order:

1. Turn the pull on: `PATIENT_ACCESS_ENABLED`, the encryption keys and the working directory
   ("Turning it on" above).
2. Choose the storage backends (the `patient_access.` settings above), then run
   `python manage.py patient_access_check`.
3. With each EHR vendor, register `<site>/clients/uscdi-patient-access/callback` as a redirect
   URI, and put the client id the vendor issued on the vendor's row (`ehr_client_id`).
   The same row, on the EHRs admin page, holds what the vendor needs beyond the standard: extra
   scopes, whether its own screen asks which record types to share, the SMART scope version it
   spells scopes in (v1 `patient/X.read` or v2 `patient/X.rs`), and replacement searches for rows
   of the query table it answers differently (a server whose documents carry no category gets
   `DocumentReference` for Documents). Every vendor is pulled with the same query table; nothing
   is matched by the row's name. Patients pick a location of one of the vendor's brands: load a
   vendor's published brands with `python manage.py import_ehr_brands`, or add a brand and its
   locations on the EHRs admin page (a vendor's view lists its brands; a brand's view, its
   locations). Deleting a brand there stops the pulls from it, as for an organization that is no
   longer set up.
4. For each study: add the client, add its data source, and request the `*` scope.
5. Invite the patients.

A patient then opens the invitation link, picks their hospital, ticks the record types (unless
the vendor's own screen asks), signs in at the hospital, and watches the pull's status.

### Confidential clients

A vendor row is a public client unless its client type says otherwise; a brand can override its
vendor's type. For a **confidential client (JWKS)**, JHE authenticates its token requests with
`private_key_jwt`: a client assertion signed with one of the keys on the EHRs admin page, whose
public halves JHE serves at `<site>/.well-known/jwks/ehr-vendor/<id>.json` (or
`.../ehr-brand/<id>.json` for a brand with its own). Register that URL with the vendor, and put
the confidential app's client id on the row.

- **Which key.** The newest key whose private half JHE holds (generated on the page, or
  imported); one with only a public half is published but never signs. A brand that overrides
  its vendor's type uses its own keys only. With no such key, the launch is refused as not set up.
- **The algorithm.** When the hospital's SMART configuration lists the signing algorithms it
  takes, a key it does not take refuses the launch, rather than fail at the token request.
- **The same way, every time.** The method and key chosen at the launch are recorded on the
  sign-in, and every request made with what it returned (the code exchange, each renewal, the
  revocation) authenticates with them.
- **Offline access.** A confidential client also asks for `offline_access`, so the hospital can
  issue a refresh token. What JHE does with one is "Connections" below.

### Connections

A refresh token the hospital returns at the callback is kept, encrypted, as a *connection*
(`core_patientaccessconnection`), for the patient and that brand. It is used for two things only:

- **Renewal within a pull.** A long pull outlives its access token (Oracle Health's last 570
  seconds). The fetch renews the token shortly before it runs out, or after a 401, instead of
  failing the pull. A rotated refresh token replaces the old one.
- **A repeat pull after a failed one.** A pull that fails in a way a new attempt can fix (the
  hospital's authorization ended, the download or a delivery kept failing) is run again by the
  sweep, without the patient: 5, 15 and 30 minutes, then hourly, up to ten times, counted from
  the last pull that succeeded. The patient is told it will be tried again, not asked to connect
  again. A repeat pull checks consent before it asks the hospital for anything. Nothing else
  starts a pull: a successful one schedules nothing.

A connection ends when the hospital refuses its refresh token, when a newer sign-in to the same
brand replaces it, or when the patient no longer consents any study to the data source, or is
deleted. The last two are checked as soon as the consent or the patient row changes, and the
sweep then revokes the token at the hospital (RFC 7009), when its SMART configuration lists a
revocation endpoint; a revocation the hospital cannot take now is tried at each sweep for a day.
An ended connection keeps its row for the record, without the token and without the hospital's
id for the patient. Since the row is not a foreign key to the patient, it outlives the patient
until its token is revoked.

What the server holds to:

- **The API is the client's own.** Every API route of the page (the hospital search, the
  launch, the pulls, sign-out) accepts only a token JHE issued to this client's OAuth
  application, which the invitation's token is. Another app's token for the same patient is
  refused with 403 `wrong_client`. Sign-out works with the pull off too, so a page left open
  can still revoke its token.
- **A pull that cannot be delivered is not started.** A launch is refused, before the patient
  is sent to the hospital, while no storage backend is on, or while S3 is on and its settings
  cannot be read (no bucket, or a rule across its keys broken): such a pull would download the
  record and then fail its delivery. The log line names the setting, and `patient_access_check`
  refuses the same things.
- **The hospital's code is spent last.** When the patient comes back, JHE reads again what may
  have changed since the launch (the data source, the patient's consent, the backends, the
  vendor's client id) and only then exchanges the code. A patient who stopped sharing in the
  meantime, or a backend switched off, ends the sign-in with no token asked for.
- **Nothing is cached.** Every response of the page and its API is `Cache-Control: no-store`.

What the page shows:

- **Status.** The page polls the pull every two seconds while its tab is showing, not at all
  while it is hidden. The pull does not depend on the page: after thirty minutes, or when the
  page cannot reach JHE, it says so in fixed words and offers to check again. Text from the
  server is never shown.
- **A failed pull** is worded by why it failed and by whether any of it was delivered. Every
  backend on a pull is required, so a pull to two backends can fail with one of them holding
  it; the page then says some of the records were sent, never that nothing was.
- **Manage** lists each connected hospital with how its latest pull went: sent (with the count
  and the date), sending now (with how far it has got and a link to its status screen, for a
  patient who came back through the invitation link), not finished with a repeat pull on its
  way, or not finished, with a way to connect again. It reads the patient's twenty newest pulls;
  a hospital with none among them is listed as connected.

## The sweep

A pull runs in a thread of the web process right after the patient returns from the hospital,
and that thread also waits out and runs the pull's delivery retries. The sweep picks up what the
web process cannot: a pull a restart, deploy or crash dropped (its lease lapses within a minute),
the cron container's own orphaned working directories and expired sign-in attempts, and the
connections: it revokes the refresh tokens of ended ones, and starts the repeat pulls that are
due (while no storage backend can be used, they wait for a later sweep).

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

## Timeouts and retries

Hospitals can be slow, so the fetch waits long: five minutes for a search page and twenty for a
document, with up to eight retries of a timeout, a dropped connection, a 429 or a 5xx, waiting 5
seconds and doubling up to five minutes (a `Retry-After` of up to ten minutes is honoured).
Searches ask for pages of 100 unless the row's own query sets `_count`; a server that refuses the
page size (a 400) is asked again without it. These are the engine's defaults for every vendor.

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
