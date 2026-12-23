"""Which birds belong in each region, from one year of eBird sightings.

A bird is in if, in some state or province, it was at least 1 in every 10,000 sightings
(at least 10 sightings, and 100 is always enough), or if it had 5+ sightings in each of 5+
states. Birds whose sightings eBird hides are judged on eBird's all-time lists instead, and
escapees are out.
"""

import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from .models import Bird

type Unit = tuple[str, str]  # country code, GADM state id (blank for offshore birds)
type Counts = dict[Unit, int]

# Species whose sightings eBird hides: None means everywhere, otherwise a list of countries
HIDDEN: dict[str, list[str] | None] = json.loads(
    (Path(__file__).parent / "data" / "hidden_species.json").read_text()
)["species"]
HIDDEN_MAX_SIGHTINGS = 50

EBIRD_API = "https://api.ebird.org/v2/"
EBIRD_ATTEMPTS = 20
ESCAPEE_LABELS = {"X", "P"}  # escapee, provisional


class EbirdError(Exception):
    pass


class Ebird:
    """eBird API client that remembers answers, since regions share countries."""

    def __init__(self, api_key: str):
        self.headers = {"X-eBirdApiToken": api_key}
        self.answers: dict[str, set] = {}

    def _get(self, path: str) -> list:
        # eBird allows 500 requests an hour, then about one every 7 seconds. Updating every region
        # takes nearly that many, so we may be told to wait.
        problem = ""
        wait = 0
        for attempt in range(EBIRD_ATTEMPTS):
            time.sleep(wait)
            wait = min(2 ** (attempt + 1), 32)
            try:
                response = requests.get(EBIRD_API + path, headers=self.headers, timeout=60)
                if response.ok:
                    return response.json()
                problem = f"status {response.status_code}"
                if response.status_code != 429 and response.status_code < 500:
                    break
                wait = max(wait, int(response.headers.get("Retry-After", 0)))
            except requests.RequestException as error:
                problem = type(error).__name__
        raise EbirdError(f"eBird request {path} failed: {problem}")

    def _get_all(self, paths: list[str], summarize: Callable[[list], set]) -> list[set]:
        missing = [path for path in paths if path not in self.answers]
        with ThreadPoolExecutor(3) as pool:
            for path, answer in zip(
                missing, pool.map(lambda path: summarize(self._get(path)), missing)
            ):
                self.answers[path] = answer
        return [self.answers[path] for path in paths]

    def places(self, kind: str, parent: str) -> set[str]:
        """Codes of the countries or states (subnational1) in a region."""
        [codes] = self._get_all(
            [f"ref/region/list/{kind}/{parent}"], lambda rows: {row["code"] for row in rows}
        )
        if not codes:
            raise EbirdError(f"eBird lists no {kind} places in {parent}")
        return codes

    def species_lists(self, places: set[str]) -> list[set[str]]:
        """The all-time species list of each place."""
        return self._get_all([f"product/spplist/{place}" for place in sorted(places)], set)

    def escapees(self, places: set[str]) -> set[str]:
        """Species labeled in the last 30 days, and only ever as an escapee or provisional."""
        # One place per request: combined requests return a single label per species
        labels = defaultdict(set)
        for answer in self._get_all(
            [f"data/obs/{place}/recent?back=30" for place in sorted(places)],
            lambda rows: {(row["speciesCode"], row.get("exoticCategory")) for row in rows},
        ):
            for species, label in answer:
                labels[species].add(label)
        return {species for species, seen in labels.items() if seen <= ESCAPEE_LABELS}


def _epithet(scientific_name: str) -> str:
    """The species part of a name without its gender ending (alba and albus both give alb)."""
    epithet = scientific_name.lower().split()[-1]
    return re.sub(r"(us|a|um|is|e)$", "", re.sub(r"(er|ra|rum)$", "r", epithet))


def match_names(names: Iterable[str], birds: Iterable[Bird]) -> dict[str, str]:
    """Map scientific names to species codes, leaving out those with no certain match."""
    # When a bird is split, one part keeps its scientific name, and the old entry may still be in
    # the database too. The newest entry is the current one, so it goes last and wins.
    birds = sorted(birds, key=lambda bird: bird.pk)
    names = set(names)
    exact = {bird.scientific_name.lower(): bird.species_code for bird in birds}
    matches = {name: exact[name.lower()] for name in names if name.lower() in exact}

    # Some birds have since moved to another genus. Look for the same epithet, but only in the
    # old genus's family, and only among birds that have no sightings under their own name.
    families = defaultdict(set)
    spare = defaultdict(set)
    taken = set(matches.values())
    for bird in birds:
        families[bird.genus.lower()].add(bird.family)
        if bird.species_code not in taken:
            spare[bird.family, _epithet(bird.scientific_name)].add(bird.species_code)
    for name in names - matches.keys():
        candidates = set()
        for family in families[name.lower().split()[0]]:
            candidates |= spare[family, _epithet(name)]
        if len(candidates) == 1:
            matches[name] = candidates.pop()
    return matches


class Sightings:
    """One year of sightings: per species and unit, and in total per unit."""

    def __init__(self, rows: Iterable[dict[str, str]], birds: Iterable[Bird]):
        self.totals: Counter[Unit] = Counter()
        by_name: dict[str, Counts] = defaultdict(dict)
        for row in rows:
            unit = (row["countrycode"], row["level1gid"])
            count = int(row["n"])
            self.totals[unit] += count
            by_name[row["species"]][unit] = by_name[row["species"]].get(unit, 0) + count

        matches = match_names(by_name, birds)
        self.unmatched = {
            name: sum(counts.values()) for name, counts in by_name.items() if name not in matches
        }
        self.species: dict[str, Counter[Unit]] = defaultdict(Counter)
        for name, code in matches.items():
            self.species[code].update(by_name.pop(name))

    def belongs(self, counts: Counts) -> bool:
        return (
            any(
                count >= min(100, max(10, self.totals[unit] / 10_000))
                for unit, count in counts.items()
            )
            or sum(count >= 5 for count in counts.values()) >= 5
        )


def _in_lower48(unit: Unit) -> bool:
    # Other ids, such as Midway's or blanks for offshore birds, are not lower 48 states
    country, state = unit
    return country == "US" and state.startswith("USA.") and state not in ("USA.2_1", "USA.12_1")


def _counts_in(region: str, sightings: Sightings, ebird: Ebird) -> dict[str, Counts]:
    """Each species' sightings within the region."""
    if region == "world":
        return dict(sightings.species)
    if region == "lower48":
        inside = {unit for unit in sightings.totals if _in_lower48(unit)}
    else:
        countries = ebird.places("country", region)
        inside = {unit for unit in sightings.totals if unit[0] in countries}
    return {
        species: {unit: count for unit, count in counts.items() if unit in inside}
        for species, counts in sightings.species.items()
    }


def _lower48_states(ebird: Ebird) -> set[str]:
    return ebird.places("subnational1", "US") - {"US-AK", "US-HI"}


def _hidden_birds(region: str, sightings: Sightings, ebird: Ebird) -> set[str]:
    """Birds that belong although eBird publishes few or no sightings of them."""
    countries = ebird.places("country", region)
    if region == "lower48":
        listed_in = _lower48_states(ebird)
    elif region == "aut":
        listed_in = ebird.places("subnational1", "AU")
    elif region == "world":
        # Many hidden birds live in only one country, so being on any country's list is enough
        listed_in = {"world"}
    else:
        listed_in = countries

    counts = _counts_in(region, sightings, ebird)
    listed = Counter(
        species for species_list in ebird.species_lists(listed_in) for species in species_list
    )
    return {
        species
        for species, hidden_in in HIDDEN.items()
        if (hidden_in is None or countries.intersection(hidden_in))
        and sum(counts.get(species, {}).values()) < HIDDEN_MAX_SIGHTINGS
        and listed[species] > len(listed_in) / 4
    }


def _escapees(region: str, ebird: Ebird) -> set[str]:
    if region == "world":
        return set()  # an escaped bird still lives wild somewhere
    if region == "lower48":
        return ebird.escapees(_lower48_states(ebird))
    return ebird.escapees(ebird.places("country", region))


def species_in(region: str, sightings: Sightings, ebird: Ebird) -> set[str]:
    """Codes of the species that belong in a region. Raises EbirdError if eBird fails."""
    species = {
        code
        for code, counts in _counts_in(region, sightings, ebird).items()
        if sightings.belongs(counts)
    }
    species |= _hidden_birds(region, sightings, ebird)
    species -= _escapees(region, ebird)
    if region == "na":
        # Hidden birds that belong in part of North America belong in all of it
        for part in ("lower48", "ca"):
            species |= _hidden_birds(part, sightings, ebird) - _escapees(part, ebird)
    return species
