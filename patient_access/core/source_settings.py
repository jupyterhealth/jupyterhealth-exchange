"""SourceSettings: how we authenticate with one endpoint and what we pull from it.

    SourceSettings
      .registration  ClientRegistration   our app as registered with the vendor (phase 3)
      .fetch         FetchProfile         the query table, limits and document preferences (phase 4)

Vendor knowledge (the profile, the scope version) is the same in every deployment and lives in
code (`vendors.py`, `profiles.py`). The deployment's part is the client id, the scopes added to
`BASE_SCOPES` and the type choice, which JHE reads off its EhrVendor row. Document *caps* are not
here: they are runtime settings read once per attempt (`settings.py`).
"""

from __future__ import annotations

from typing import Self

from pydantic import model_validator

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
    timeout_seconds: float = 120.0


class FetchProfile(Value):
    name: str
    queries: tuple[QuerySpec, ...]
    page_cap: int = 200
    page_size: int | None = None  # adds _count when set
    timeout_seconds: float = 30.0
    max_retries: int = 3
    documents: DocumentProfile = DocumentProfile()

    def with_query(self, label: str, query: str, *, name: str) -> FetchProfile:
        """A derived profile with one row's query replaced."""
        if label not in {q.label for q in self.queries}:
            raise KeyError(f"profile {self.name!r} has no row {label!r}")
        rows = tuple(q.model_copy(update={"query": query}) if q.label == label else q for q in self.queries)
        return self.model_copy(update={"name": name, "queries": rows})


class ClientRegistration(Value):
    """Our app as registered with one vendor in one environment. A public client: PKCE, no secret."""

    vendor: str
    client_id: str
    base_scopes: tuple[str, ...] = BASE_SCOPES
    scope_version: ScopeVersion = ScopeVersion.V1

    def spelled(self, scope: str) -> str:
        """`scope` in this registration's scope form (`.read` becomes `.rs` under v2)."""
        return to_v2(scope) if self.scope_version is ScopeVersion.V2 else scope

    def scopes(self, resource_scopes: list[str] | tuple[str, ...]) -> tuple[str, ...]:
        """Base scopes plus the given resource scopes, in this registration's scope form."""
        out: list[str] = list(self.base_scopes)
        for s in map(self.spelled, resource_scopes):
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
