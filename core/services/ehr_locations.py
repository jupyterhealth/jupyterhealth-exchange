"""Searching the imported EHR facilities (`EhrBrandLocation`): the hospital picker's query, shared
by the patient-facing clients that have one. Each client's view decides what a result carries."""

from django.db.models import Q, QuerySet

from core.models import EhrBrandLocation

DEFAULT_LIMIT = 25
MAX_LIMIT = 100

# Full state/territory name (lowercase) -> USPS abbreviation, so the free-text `q` search can match either ("Wisconsin" or "WI") against EhrBrandLocation.state.
US_STATES = {
    "alabama": "AL",
    "alaska": "AK",
    "arizona": "AZ",
    "arkansas": "AR",
    "california": "CA",
    "colorado": "CO",
    "connecticut": "CT",
    "delaware": "DE",
    "district of columbia": "DC",
    "florida": "FL",
    "georgia": "GA",
    "hawaii": "HI",
    "idaho": "ID",
    "illinois": "IL",
    "indiana": "IN",
    "iowa": "IA",
    "kansas": "KS",
    "kentucky": "KY",
    "louisiana": "LA",
    "maine": "ME",
    "maryland": "MD",
    "massachusetts": "MA",
    "michigan": "MI",
    "minnesota": "MN",
    "mississippi": "MS",
    "missouri": "MO",
    "montana": "MT",
    "nebraska": "NE",
    "nevada": "NV",
    "new hampshire": "NH",
    "new jersey": "NJ",
    "new mexico": "NM",
    "new york": "NY",
    "north carolina": "NC",
    "north dakota": "ND",
    "ohio": "OH",
    "oklahoma": "OK",
    "oregon": "OR",
    "pennsylvania": "PA",
    "rhode island": "RI",
    "south carolina": "SC",
    "south dakota": "SD",
    "tennessee": "TN",
    "texas": "TX",
    "utah": "UT",
    "vermont": "VT",
    "virginia": "VA",
    "washington": "WA",
    "west virginia": "WV",
    "wisconsin": "WI",
    "wyoming": "WY",
}


def search_locations(
    q: str = "", state: str = "", postal: str = "", limit: int = DEFAULT_LIMIT
) -> QuerySet[EhrBrandLocation]:
    """Facilities matching the free text `q` (name, city, brand, state by name or abbreviation, or
    a ZIP prefix), narrowed by `state` and a `postal` prefix when given: at most `limit` of them
    (1 to `MAX_LIMIT`), by brand then facility name, each with its brand and vendor loaded."""
    found = EhrBrandLocation.objects.select_related("brand__vendor")
    q = q.strip()
    if q:
        # Also match state by full name or abbreviation and by ZIP prefix, so "WI", "Wisconsin" and "53593" all find a facility, not just its name/city/brand.
        state_filter = Q(state__iexact=q)
        if q.lower() in US_STATES:
            state_filter |= Q(state__iexact=US_STATES[q.lower()])
        found = found.filter(
            Q(name__icontains=q)
            | Q(city__icontains=q)
            | Q(brand__name__icontains=q)
            | state_filter
            | Q(postal_code__istartswith=q)
        )
    state = state.strip()
    if state:
        found = found.filter(state__iexact=state)
    postal = postal.strip()
    if postal:
        found = found.filter(postal_code__istartswith=postal)
    return found.order_by("brand__name", "name")[: max(1, min(limit, MAX_LIMIT))]
