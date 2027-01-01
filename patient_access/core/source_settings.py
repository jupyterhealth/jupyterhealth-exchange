"""SourceSettings: how we authenticate with one endpoint and what we pull from it.

    SourceSettings
      .registration  ClientRegistration   our app as registered with the vendor (phase 3)
      .fetch         FetchProfile         the query table, limits and document preferences (phase 4)

The query table is the engine's (`profiles.py`) and the same for every vendor. Everything that
differs between vendors comes from JHE's EhrVendor row and is put together by
`vendors.vendor_settings`: the client id, how the token request authenticates, the scopes added to
`BASE_SCOPES`, the scope version, the type choice and replacement searches for rows of the table.
Document *caps* are not here: they are runtime settings read once per attempt (`settings.py`).
"""

from __future__ import annotations

from typing import Self

from pydantic import model_validator

from .credentials import PUBLIC, AuthMethod
from .models import DocumentSource, Value
from .scopes import Access, Context, Permission, ScopeSet, constraints_of
from .vocab import Keep, ScopeVersion, TypeChoice

# The sign-in scopes SMART App Launch defines for a standalone patient launch; a vendor that needs
# more gets them added by JHE (EhrVendor.extra_scopes), never fewer. The same three JHE's browser
# flow asks for (EhrVendor.BASE_SCOPES).
BASE_SCOPES: tuple[str, ...] = ("openid", "fhirUser", "launch/patient")


def to_v2(scope: str) -> str:
    return scope.removesuffix(".read") + ".rs" if scope.endswith(".read") else scope


class QuerySpec(Value):
    """One row of the query table: what to GET and which scope gates it."""

    id: str  # stable: JHE stores it (a vendor's replacement search names its row by id)
    label: str
    resource_type: str
    query: str  # "Observation?category=laboratory"; "Patient" with single=True is an instance read
    scope: str  # the patient/<Type>.read scope that gates it
    single: bool = False  # an instance read of the patient's own id (Patient)
    # Other ways to ask for the same thing, tried in order after `query` until one answers with
    # something the row keeps. For what vendors expose under different searches (the generated
    # C-CDA): the row is the same everywhere and the server's answer picks the route.
    alternatives: tuple[str, ...] = ()
    keep: Keep | None = None  # which resources of the answer the row keeps (all, when None)

    @model_validator(mode="after")
    def _alternatives_name_what_they_keep(self) -> Self:
        # Without `keep`, the first route that returns anything wins, which at a server that
        # ignores an unknown filter is the whole record.
        if self.alternatives and self.keep is None:
            raise ValueError(f"{self.label}: a row with alternatives needs `keep`")
        return self

    @property
    def routes(self) -> tuple[str, ...]:
        return (self.query, *self.alternatives)

    @property
    def access(self) -> Access:
        """What running this row needs: a search under its parameters, or a read for `single`."""
        _, _, query = self.query.partition("?")
        return Access(
            context=Context.PATIENT,
            resource_type=self.resource_type,
            permission=Permission.READ if self.single else Permission.SEARCH,
            parameters=constraints_of(query),
        )


class DocumentProfile(Value):
    """Vendor knowledge about documents: where to look and which format to prefer."""

    sources: frozenset[DocumentSource] = frozenset(DocumentSource)
    # Preference order when a DocumentReference offers one document in several formats.
    prefer: tuple[str, ...] = ("text/plain", "text/html", "application/pdf", "text/rtf", "application/xml")
    # How long to wait for a document's first byte. Longer than a search's: a generated C-CDA is
    # built when it is asked for, and Oracle Health takes 20 to 30 seconds over a large record.
    timeout_seconds: float = 1200.0  # 10x for slow EHRs; temporary, until timeouts are per vendor


class FetchProfile(Value):
    name: str
    queries: tuple[QuerySpec, ...]
    # Searches are paged: one request for a large record's whole list can take minutes (Oracle
    # Health's sandbox: 4,409 Conditions in one 162-second answer), and a page is saved as it
    # comes. The cap is per row: page_cap x page_size resources at most.
    page_cap: int = 1000
    page_size: int | None = 100  # adds _count, unless the row's query sets its own
    # 10x for slow EHRs (Oracle Health's sandbox ran Condition searches past 30 s); temporary,
    # until timeouts are set per vendor.
    timeout_seconds: float = 300.0
    max_retries: int = 8  # with waits growing to 5 minutes: a slow EHR is waited for
    documents: DocumentProfile = DocumentProfile()

    @model_validator(mode="after")
    def _row_ids_are_unique(self) -> Self:
        ids = [q.id for q in self.queries]
        if len(ids) != len(set(ids)):
            raise ValueError(f"profile {self.name!r} repeats a row id")
        return self

    def with_query(self, row_id: str, query: str) -> FetchProfile:
        """This profile with one row's search replaced. The row keeps its fallback routes, less any
        the same as the new search, which would only send the same request twice."""
        if row_id not in {q.id for q in self.queries}:
            raise KeyError(f"profile {self.name!r} has no row {row_id!r}")
        rows = tuple(
            q.model_copy(update={"query": query, "alternatives": tuple(a for a in q.alternatives if a != query)})
            if q.id == row_id
            else q
            for q in self.queries
        )
        return self.model_copy(update={"queries": rows})


class ClientRegistration(Value):
    """Our app as registered with one vendor in one environment. PKCE always; `methods` says how
    the token request authenticates, in preference order (a public client sends only its id)."""

    vendor: str
    client_id: str
    methods: tuple[AuthMethod, ...] = (PUBLIC,)
    base_scopes: tuple[str, ...] = BASE_SCOPES
    scope_version: ScopeVersion = ScopeVersion.V1

    def spelled(self, scope: str) -> str:
        """`scope` in this registration's scope form (`.read` becomes `.rs` under v2)."""
        return to_v2(scope) if self.scope_version is ScopeVersion.V2 else scope

    def scopes(self, resource_scopes: list[str] | tuple[str, ...]) -> tuple[str, ...]:
        """Base scopes plus the given resource scopes, all in this registration's scope form (a
        vendor row's extra scopes are among the base ones, and `patient/Binary.read` is one)."""
        out: list[str] = []
        for s in map(self.spelled, (*self.base_scopes, *resource_scopes)):
            if s not in out:
                out.append(s)
        return tuple(out)


class SourceSettings(Value):
    registration: ClientRegistration
    fetch: FetchProfile
    type_choice: TypeChoice = TypeChoice.HOST  # where the patient picks record types (vendor knowledge)

    def scopes(self, resource_scopes: list[str] | tuple[str, ...] | None = None) -> tuple[str, ...]:
        """Base scopes plus the resource scopes asked for (every row's, when None)."""
        wanted = resource_scopes if resource_scopes is not None else [q.scope for q in self.fetch.queries]
        return self.registration.scopes(wanted)

    def queries_for(self, scopes: tuple[str, ...]) -> tuple[QuerySpec, ...]:
        """Rows whose access these scopes cover, in any SMART spelling (see `scopes.py`)."""
        covered = ScopeSet.parse(scopes)
        return tuple(q for q in self.fetch.queries if covered.covers(q.access))
