"""Which birds belong in each region, from the year of eBird sightings behind the maps.

A bird is in if it is common there, if much of its world range is there, or if it is spread
widely there. Birds whose sightings eBird hides are judged on eBird's all-time lists instead,
and escapees are out.
"""

import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from .models import Bird, SightingsMap
from .sightings import COUNTRIES, REGION_BITS, unpack_cells

# Species whose sightings eBird hides: None means everywhere, otherwise a list of countries
HIDDEN: dict[str, list[str] | None] = json.loads(
    (Path(__file__).parent / "data" / "hidden_species.json").read_text()
)["species"]
HIDDEN_MAX_SIGHTINGS = 50

COMMON_ONE_IN = 100_000  # of all the region's bird sightings
HOME_SHARE = 0.1  # of the bird's sightings worldwide
WIDESPREAD_SQUARES = 15  # squares of the map's grid
WIDESPREAD_SHARE = 0.02
MIN_SIGHTINGS = 10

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

    def states(self, country: str) -> set[str]:
        """eBird's codes for a country's states or provinces."""
        [codes] = self._get_all(
            [f"ref/region/list/subnational1/{country}"], lambda rows: {row["code"] for row in rows}
        )
        if not codes:
            raise EbirdError(f"eBird lists no states in {country}")
        return codes

    def species_lists(self, places: set[str]) -> list[set[str]]:
        """The all-time species list of each place."""
        return self._get_all([f"product/spplist/{place}" for place in sorted(places)], set)

    def _labels(self, paths: list[str]) -> list[set[tuple[str, str | None]]]:
        return self._get_all(
            paths, lambda rows: {(row["speciesCode"], row.get("exoticCategory")) for row in rows}
        )

    def escapees(self, places: set[str], species: set[str]) -> set[str]:
        """Which of the species eBird currently labels only as escapees or provisional."""
        # One place per request: combined requests return a single label per species
        ordered = sorted(places)
        seen_in = defaultdict(set)
        cleared = set()
        for place, answer in zip(
            ordered, self._labels([f"data/obs/{place}/recent?back=30" for place in ordered])
        ):
            for code, label in answer:
                seen_in[code].add(place)
                if label not in ESCAPEE_LABELS:
                    cleared.add(code)

        # Those labels are only from each bird's latest sighting, and a native bird's can be
        # provisional, so look through all its sightings for a native or naturalized one
        suspects = species & seen_in.keys() - cleared
        paths = [
            f"data/obs/{place}/recent/{code}?back=30"
            for code in sorted(suspects)
            for place in sorted(seen_in[code])
        ]
        for answer in self._labels(paths):
            cleared |= {code for code, label in answer if label not in ESCAPEE_LABELS}
        return suspects - cleared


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
    """Each region's sightings and map squares per species, from the stored maps."""

    def __init__(self):
        self.counts: dict[str, dict[str, int]] = defaultdict(dict)
        self.squares: dict[str, Counter[str]] = defaultdict(Counter)
        maps = SightingsMap.objects.values_list("bird__species_code", "regions", "cells")
        for species, regions, cells in maps:
            for region, info in regions.items():
                self.counts[region][species] = info["n"]
            for *_, mask in unpack_cells(cells):
                for region, bit in REGION_BITS.items():
                    if mask & bit:
                        self.squares[region][species] += 1
        self.totals = {region: sum(counts.values()) for region, counts in self.counts.items()}

    def belongs(self, species: str, region: str) -> bool:
        count = self.counts[region][species]
        share = count / max(self.counts["world"][species], 1)
        return count >= MIN_SIGHTINGS and (
            count >= self.totals[region] / COMMON_ONE_IN
            or share >= HOME_SHARE
            or (self.squares[region][species] >= WIDESPREAD_SQUARES and share >= WIDESPREAD_SHARE)
        )


def _countries(region: str) -> set[str]:
    return {"US"} if region == "lower48" else set(COUNTRIES[region].split())


def _lower48_states(ebird: Ebird) -> set[str]:
    return ebird.states("US") - {"US-AK", "US-HI"}


def _hidden_birds(region: str, sightings: Sightings, ebird: Ebird) -> set[str]:
    """Birds that belong although eBird publishes few or no sightings of them."""
    if region == "world":
        # Many hidden birds live in only one country, so being on eBird's world list is enough
        listed_in = {"world"}
    elif region == "lower48":
        listed_in = _lower48_states(ebird)
    elif region == "aut":
        listed_in = ebird.states("AU")
    else:
        listed_in = _countries(region)

    listed = Counter(
        species for species_list in ebird.species_lists(listed_in) for species in species_list
    )
    return {
        species
        for species, hidden_in in HIDDEN.items()
        if (hidden_in is None or region == "world" or _countries(region).intersection(hidden_in))
        and sightings.counts[region].get(species, 0) < HIDDEN_MAX_SIGHTINGS
        and listed[species] > len(listed_in) / 4
    }


def _escapees(region: str, species: set[str], ebird: Ebird) -> set[str]:
    if region == "world":
        return set()  # an escaped bird still lives wild somewhere
    places = _lower48_states(ebird) if region == "lower48" else _countries(region)
    return ebird.escapees(places, species)


def species_in(region: str, sightings: Sightings, ebird: Ebird) -> set[str]:
    """Codes of the species that belong in a region. Raises EbirdError if eBird fails."""
    species = {code for code in sightings.counts[region] if sightings.belongs(code, region)}
    species |= _hidden_birds(region, sightings, ebird)
    species -= _escapees(region, species, ebird)
    if region == "na":
        # Birds that belong in part of North America belong in all of it
        species |= species_in("lower48", sightings, ebird) | species_in("ca", sightings, ebird)
    return species
