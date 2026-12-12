"""Which countries and regions a story is about, read from its headline and summary.

A story's stored country and region are its source's (a Global wire, a US magazine, a
British broadcaster), which says nothing about what most stories cover, so the country
and region filters match on the places a story names instead:

- a story naming listed countries or regions belongs to those;
- a story naming only other places (Somalia, Peru) belongs to "Global";
- a story naming no place at all ("Navy's top admiral says...") takes its source's
  country and region, which is where an unplaced story from a national outlet belongs.
"""

import re
from functools import lru_cache

GLOBAL = "Global"

# Regions each listed country belongs to. Country and region names match the ones
# seeded in app.core.reference_data.
_COUNTRY_REGIONS = {
    "United States": {"North America"},
    "United Kingdom": {"Europe"},
    "France": {"Europe"},
    "Russia": {"Europe"},
    "China": {"Asia", "Indo-Pacific"},
    "India": {"Asia", "South Asia"},
    "Pakistan": {"Asia", "South Asia"},
    "Israel": {"Middle East"},
    "Japan": {"Asia", "Indo-Pacific"},
}

# (places the terms imply, terms in any case, acronyms in exact case). A place is a
# listed country or region; an empty set means somewhere outside them all. Every term
# implies all of its entry's places, so a term shared by regions (Taiwan: Asia and
# Indo-Pacific) is listed once. Entries holding longer phrases come first: at a given
# position the first listed term wins, so "Asia-Pacific" must be tried before "Asia".
_PLACES: list[tuple[frozenset[str], list[str], list[str]]] = [
    (frozenset({"China", "Asia", "Indo-Pacific"}), [r"south china sea", r"east china sea"], []),
    (frozenset({"Asia", "Indo-Pacific"}), [
        r"asia-pacific", r"east asian?", r"southeast asian?", r"taiwan(?:ese)?", r"taipei", r"korean?s?",
        r"seoul", r"pyongyang", r"philippines?", r"filipinos?", r"manila", r"indonesian?", r"jakarta",
        r"vietnam(?:ese)?", r"hanoi", r"malaysian?", r"singapore(?:an)?", r"thai(?:land)?", r"myanmar",
        r"cambodian?", r"laos", r"brunei", r"okinawa",
    ], [r"DPRK"]),
    (frozenset({"Asia", "South Asia"}), [
        r"south asian?", r"bangladesh(?:i|is)?", r"dhaka", r"sri lankan?", r"colombo", r"nepal(?:i|ese)?",
        r"kathmandu", r"bhutan(?:ese)?", r"maldives", r"afghanistan", r"afghans?", r"kabul", r"taliban",
        r"kashmir(?:i|is)?", r"line of control",
    ], []),
    (frozenset({"Asia"}), [
        r"central asian?", r"kazakh(?:stan)?", r"uzbek(?:istan)?", r"kyrgyz(?:stan)?", r"tajik(?:istan)?",
        r"turkmen(?:istan)?", r"mongolian?", r"asian?s?",
    ], []),
    (frozenset({"Indo-Pacific"}), [
        r"indo-pacific", r"western pacific", r"south pacific", r"pacific (?:ocean|fleet|islands?)",
        r"australian?s?", r"canberra", r"new zealand", r"guam", r"aukus", r"papua new guinea",
        r"solomon islands", r"fiji",
    ], []),
    (frozenset({"Middle East"}), [
        r"middle east(?:ern)?", r"mideast", r"iran(?:ian|ians)?", r"tehran", r"iraq(?:i|is)?", r"baghdad",
        r"syrian?s?", r"damascus", r"lebanon", r"lebanese", r"beirut", r"hezbollah", r"yemen(?:i|is)?",
        r"houthis?", r"gaza", r"hamas", r"west bank", r"palestin(?:e|ian|ians)", r"saudis?(?: arabia)?",
        r"riyadh", r"emirat(?:es|i|is)", r"abu dhabi", r"dubai", r"qatar(?:i|is)?", r"doha", r"kuwait(?:i|is)?",
        r"bahrain(?:i|is)?", r"oman(?:i|is)?", r"jordan(?:ian|ians)?", r"egypt(?:ian|ians)?", r"cairo",
        r"red sea", r"persian gulf", r"strait of hormuz", r"turkey", r"t[üu]rkiye", r"turkish", r"ankara",
    ], [r"UAE", r"GCC"]),
    (frozenset({"Europe"}), [
        r"europe", r"european", r"nato", r"brussels", r"ukrain(?:e|ian|ians)", r"kyiv", r"kiev",
        r"german(?:y|s)?", r"berlin", r"bundeswehr", r"poland", r"polish", r"warsaw", r"ital(?:y|ian|ians)",
        r"spain", r"spanish", r"madrid", r"netherlands", r"dutch", r"belgi(?:um|an)", r"swed(?:en|ish)",
        r"finland", r"finnish", r"norw(?:ay|egian)", r"denmark", r"danish", r"baltics?", r"eston(?:ia|ian)",
        r"latvian?", r"lithuanian?", r"romanian?", r"bulgarian?", r"greece", r"greek", r"hungar(?:y|ian)",
        r"czech", r"slovak(?:ia)?", r"austrian?", r"switzerland", r"swiss", r"portug(?:al|uese)",
        r"ireland", r"irish", r"serbian?", r"croatian?", r"moldovan?", r"belarus(?:ian)?", r"black sea",
        r"crimea", r"donbas", r"kaliningrad", r"balkans?",
    ], [r"EU"]),
    (frozenset({"North America"}), [
        r"north americans?", r"canada", r"canadians?", r"ottawa", r"mexic(?:o|an|ans)", r"norad",
    ], []),
    # Outside every listed region: naming one of these makes a story "Global" rather
    # than letting it fall back to its source's country.
    (frozenset(), [
        r"latin americans?", r"south americans?", r"central americans?", r"africa", r"africans?",
        r"somali(?:a|an|s)?", r"eritrea(?:n|ns)?", r"ethiopian?s?", r"tigray", r"sudan(?:ese)?", r"nigerian?s?",
        r"niger", r"mali(?:an)?", r"burkina faso", r"sahel", r"libyan?s?", r"congo(?:lese)?", r"kenyan?s?",
        r"rwandan?", r"mozambique", r"brazil(?:ian)?", r"argentin(?:a|e|ian)", r"venezuelan?s?",
        r"colombian?s?", r"peru(?:vian)?", r"chilean?", r"cuban?s?", r"caribbean", r"arctic",
        r"antarctic(?:a)?", r"greenland", r"iceland",
    ], []),
    (frozenset({"United States", "North America"}), [
        r"united states", r"u\.s\.(?:a\.)?", r"americans?", r"pentagon", r"white house", r"washington",
        r"space force", r"trump", r"air force base", r"marine corps",
    ], [r"US", r"USA", r"USS", r"USAF", r"USMC", r"AFB", r"CENTCOM", r"INDOPACOM", r"EUCOM", r"NORTHCOM"]),
    (frozenset({"United Kingdom", "Europe"}), [
        r"united kingdom", r"u\.k\.", r"britain", r"british", r"england", r"scotland", r"scottish",
        r"royal navy", r"royal air force", r"royal marines", r"whitehall", r"downing street", r"london",
    ], [r"UK", r"RAF", r"HMS"]),
    (frozenset({"France", "Europe"}), [r"france", r"french", r"paris", r"[ée]lys[ée]e", r"macron"], []),
    (frozenset({"Russia", "Europe"}), [r"russia", r"russians?", r"moscow", r"kremlin", r"putin"], []),
    (frozenset({"China", "Asia", "Indo-Pacific"}), [
        r"china", r"chinese", r"beijing", r"xi jinping", r"people'?s liberation army",
    ], [r"PLA", r"PLAN", r"PLAAF", r"PLARF", r"PRC", r"CCP"]),
    (frozenset({"India", "Asia", "South Asia"}), [
        # "Indian Ocean" says nothing about India.
        r"india", r"indians?(?! ocean)", r"new delhi", r"delhi", r"modi",
    ], [r"DRDO", r"ISRO"]),
    (frozenset({"Pakistan", "Asia", "South Asia"}), [
        r"pakistan", r"pakistanis?", r"islamabad", r"rawalpindi", r"karachi", r"lahore",
    ], [r"ISPR"]),
    (frozenset({"Israel", "Middle East"}), [
        r"israel", r"israelis?", r"tel aviv", r"jerusalem", r"netanyahu", r"knesset",
    ], [r"IDF"]),
    (frozenset({"Japan", "Asia", "Indo-Pacific"}), [r"japan", r"japanese", r"tokyo"], [r"JSDF", r"JMSDF", r"JASDF", r"JGSDF"]),
]


def _combined(index: int, flags: int) -> re.Pattern:
    # One pattern with a named group per entry, so a story is scanned once rather than
    # once per place. Lookarounds instead of \b so that "U.S." still ends a match.
    groups = [
        f"(?P<p{i}>{'|'.join(terms[index])})" for i, terms in enumerate(_PLACES) if terms[index]
    ]
    return re.compile(r"(?<!\w)(?:" + "|".join(groups) + r")(?!\w)", flags)


_ANY_CASE = _combined(1, re.IGNORECASE)
# Acronyms are matched in their exact case so "US"/"PLA"/"EU" do not match "us"/"pla"/"eu".
_EXACT_CASE = _combined(2, 0)

_LISTED_COUNTRIES = set(_COUNTRY_REGIONS)
_LISTED_REGIONS = {place for places, _, _ in _PLACES for place in places} - _LISTED_COUNTRIES


@lru_cache(maxsize=64)
def _name_pattern(name: str) -> re.Pattern:
    return re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)", re.IGNORECASE)


# Each filtered request checks every story, and a story's text does not change once it
# is collected, so results are kept: at about 300 characters a story, 16k entries hold a
# month of news in roughly 10 MB.
@lru_cache(maxsize=16384)
def story_places(
    text: str, source_country: str | None = None, source_region: str | None = None
) -> tuple[frozenset[str], frozenset[str]]:
    """The listed countries and regions a story is about (see the module docstring)."""
    places: set[str] = set()
    named_any = False
    for pattern in (_ANY_CASE, _EXACT_CASE):
        for match in pattern.finditer(text):
            named_any = True
            places |= _PLACES[int(match.lastgroup[1:])][0]

    if not named_any:
        if source_country and source_country != GLOBAL:
            places.add(source_country)
            places |= _COUNTRY_REGIONS.get(source_country, set())
        if source_region and source_region != GLOBAL:
            places.add(source_region)
    countries = places & _LISTED_COUNTRIES
    # A source filed under a country or region added to the database after this list
    # counts as that place too.
    if not named_any and source_country and source_country not in _LISTED_COUNTRIES | {GLOBAL}:
        countries.add(source_country)
    return frozenset(countries), frozenset(places - countries)


def in_country(country: str, countries: frozenset[str], text: str) -> bool:
    if country == GLOBAL:
        return not countries
    # A country added to the database without terms here still matches by name.
    return country in countries or (country not in _LISTED_COUNTRIES and bool(_name_pattern(country).search(text)))


def in_region(region: str, regions: frozenset[str], text: str) -> bool:
    if region == GLOBAL:
        return not regions
    return region in regions or (region not in _LISTED_REGIONS and bool(_name_pattern(region).search(text)))
