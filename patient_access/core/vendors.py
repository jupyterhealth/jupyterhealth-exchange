"""One vendor's SourceSettings, built from what JHE's `EhrVendor` row says.

Every vendor is pulled with the one USCDI query table (`profiles.py`). What differs between vendors
is set on the row, so an operator can change it on the EHRs admin page without a release: the
client id, how the token request authenticates, scopes added to the base set, the SMART scope
version, whether the vendor's own screen asks the patient which record types to share, and
replacement searches for individual rows of the query table, keyed by the row's `id`.

A replacement search is free text an operator types, so `check_query_override` accepts only a
search that stays on its row's resource type, relative to the vendor's FHIR base, and is sent as
written. JHE calls it when the row is saved. `vendor_settings` calls it again, since a stored search
can stop passing (a row id retired, the check tightened, a row written without JHE's check): it
then drops that override, logs it and pulls the row's own search, so one bad value never stops a
vendor's sign-ins or pulls.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from urllib.parse import parse_qsl

from .credentials import PUBLIC, AuthMethod
from .profiles import USCDI_PROFILE
from .source_settings import BASE_SCOPES, ClientRegistration, FetchProfile, QuerySpec, SourceSettings
from .vocab import ScopeVersion, TypeChoice

log = logging.getLogger(__name__)

# What may follow the resource type in a replacement search's path: nothing, or one operation
# (`DocumentReference/$docref`). An allow-list, so no spelling of a step out of the path gets by.
_OPERATION = re.compile(r"(/\$[A-Za-z][A-Za-z0-9-]*)?")


def overridable_rows(profile: FetchProfile = USCDI_PROFILE) -> tuple[QuerySpec, ...]:
    """The rows a vendor row may give a replacement search, in table order. An instance read (the
    patient's own Patient resource) is left out: it has no search to replace."""
    return tuple(q for q in profile.queries if not q.single)


def check_query_override(row_id: str, query: str, profile: FetchProfile = USCDI_PROFILE) -> None:
    """Raise ValueError unless `query` may replace the search of the row whose id is `row_id`.

    - The path must be the row's resource type, optionally followed by one `/$operation`. The row's
      scope is what decides whether it runs, so `Observation` under the Documents row would pull
      Observations on a DocumentReference grant; and nothing else in the path can step out of the
      FHIR base, however it is encoded.
    - A parameter may appear only once, because the request carries one value per name (see
      `puller.search_url`) and the check must judge what is sent.
    The messages never repeat the input, so JHE can show them as they are."""
    row = next((q for q in overridable_rows(profile) if q.id == row_id), None)
    if row is None:
        raise ValueError("Unknown query row; pick one from the list.")
    if not query or any(c.isspace() for c in query) or "#" in query:
        raise ValueError(f"The {row.label} search must be non-empty, with no spaces or #.")
    path, _, params = query.partition("?")
    rest = path.removeprefix(row.resource_type)
    if rest == path or not _OPERATION.fullmatch(rest):
        raise ValueError(
            f"The {row.label} search must be {row.resource_type}, optionally followed by /$operation, "
            f"then the parameters (e.g. {row.query})."
        )
    names = [name for name, _ in parse_qsl(params, keep_blank_values=True)]
    if len(names) != len(set(names)):
        raise ValueError(f"The {row.label} search names a parameter more than once.")


def vendor_settings(
    *,
    vendor_name: str,
    client_id: str,
    extra_scopes: tuple[str, ...] = (),
    type_choice: TypeChoice = TypeChoice.HOST,
    scope_version: ScopeVersion = ScopeVersion.V1,
    query_overrides: Mapping[str, str] | None = None,
    profile: FetchProfile = USCDI_PROFILE,
    methods: tuple[AuthMethod, ...] = (PUBLIC,),
) -> SourceSettings:
    """One vendor's settings: its row (`query_overrides` is row id -> replacement search) applied
    to the query table. An override `check_query_override` refuses is dropped and logged, and its
    row keeps its own search."""
    fetch = profile
    for row_id, query in (query_overrides or {}).items():
        try:
            check_query_override(row_id, query, profile)
        except ValueError as e:
            log.warning("vendor %r: query override for row %r ignored: %s", vendor_name, row_id, e)
            continue
        fetch = fetch.with_query(row_id, query)
    return SourceSettings(
        registration=ClientRegistration(
            vendor=vendor_name,
            client_id=client_id,
            methods=methods,
            base_scopes=tuple(dict.fromkeys((*BASE_SCOPES, *extra_scopes))),
            scope_version=scope_version,
        ),
        fetch=fetch,
        type_choice=type_choice,
    )
