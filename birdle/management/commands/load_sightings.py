import json
import sys
import tempfile
from array import array
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
import requests.adapters
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from birdle.gbif import EBIRD_DATASET, export, latest_year, read_rows
from birdle.models import Bird, SightingsMap
from birdle.regions import match_names
from birdle.sightings import (
    COUNTRIES,
    DATA,
    REGION_BITS,
    cell_of,
    pack_cells,
    pack_squares,
    regions_of,
    square_index,
)

# The grid is finer than any map shows, so map squares can change size without a new export
SQL = """SELECT v_scientificname AS species, countrycode, level1gid,
FLOOR(decimallatitude / 0.25) AS gy, FLOOR(decimallongitude / 0.25) AS gx, "year", COUNT(*) AS n
FROM occurrence
WHERE datasetkey = '{dataset}' AND "year" = {year} AND occurrencestatus = 'DETECTED'
AND hascoordinate = TRUE
GROUP BY v_scientificname, countrycode, level1gid,
FLOOR(decimallatitude / 0.25), FLOOR(decimallongitude / 0.25), "year\""""


def place_names(states: set[str]) -> dict[str, tuple[str, str]]:
    """(state, country) names for GADM ids, from GBIF's copy of GADM."""

    def browse(country: str) -> list[dict]:
        url = f"https://api.gbif.org/v1/geocode/gadm/browse/{country}"
        response = session.get(url, timeout=60)
        response.raise_for_status()
        return response.json()

    with requests.Session() as session, ThreadPoolExecutor(4) as pool:
        session.mount("https://", requests.adapters.HTTPAdapter(max_retries=3))
        countries = pool.map(browse, sorted({state.split(".")[0] for state in states}))
        return {
            state["id"]: (state["name"], state["higherRegions"][0]["name"])
            for country in countries
            for state in country
        }


class Command(BaseCommand):
    help = "Load the sightings behind each bird's map, from eBird's yearly dataset on GBIF"

    def add_arguments(self, parser):
        parser.add_argument("--file", type=Path, help="use this export instead of asking GBIF")
        parser.add_argument("--year", type=int, help="defaults to the newest year GBIF has")

    def handle(self, *args, **options):
        year = options["year"] or latest_year()
        if options["file"]:
            self.load(options["file"], year)
        else:
            with tempfile.TemporaryDirectory() as folder:
                sql = SQL.format(dataset=EBIRD_DATASET, year=year)
                self.load(export(sql, Path(folder) / "sightings.zip"), year)

    def load(self, path, year):
        all_birds = list(Bird.objects.all())
        ids = {bird.species_code: bird.pk for bird in all_birds}
        names = {row["species"] for row in read_rows(path)}
        birds = {name: ids[code] for name, code in match_names(names, all_birds).items()}
        # Per bird: its rows, each packed into one number to save memory (sightings << 32 |
        # square << 8 | region mask), then sightings by state and by region
        rows = defaultdict(lambda: array("Q"))
        states = defaultdict(Counter)
        totals = defaultdict(Counter)
        unmatched = Counter()
        for row in read_rows(path):
            if row["year"] != str(year):
                continue
            count = int(row["n"])
            bird = birds.get(row["species"])
            if bird is None:
                unmatched[row["species"]] += count
                continue
            # Interned because these few strings repeat a million times
            country, state = sys.intern(row["countrycode"]), sys.intern(row["level1gid"])
            regions = regions_of(country, state)
            index = square_index(int(row["gy"]) // 2, int(row["gx"]) // 2)
            mask = sum(REGION_BITS[region] for region in regions)
            rows[bird].append(count << 32 | index << 8 | mask)
            for region in ["world", *regions]:
                totals[bird][region] += count
            if state:
                states[bird][country, state] += count
        if not rows:
            raise CommandError(f"No sightings from {year} in {path}")

        # Each region's top state, biggest first so the first one seen in a region wins
        tops = defaultdict(dict)
        for bird, counts in states.items():
            for (country, state), _ in counts.most_common():
                for region in ["world", *regions_of(country, state)]:
                    tops[bird].setdefault(region, state)
        names = place_names({state for top in tops.values() for state in top.values()})

        hidden = self.hidden_regions()
        maps = []
        mapped = rows.keys() | hidden.keys()
        for bird in mapped:
            regions = {}
            for region in totals[bird].keys() | hidden.get(bird, set()):
                info = regions[region] = {"n": totals[bird][region]}
                if place := names.get(tops[bird].get(region, "")):
                    # The country goes without saying in regions that are mostly one
                    same = region in ("lower48", "aut") or place[0] == place[1]
                    info["place"] = place[0] if same else ", ".join(place)
                if region in hidden.get(bird, set()):
                    info["hidden"] = True
            squares, cells, masks = Counter(), Counter(), Counter()
            for packed in rows.pop(bird, ()):
                count, square, mask = packed >> 32, packed >> 8 & 0xFFFFFF, packed & 0xFF
                squares[square] += count
                cells[cell_of(square)] += count
                masks[cell_of(square)] |= mask
            maps.append(
                SightingsMap(
                    bird_id=bird,
                    year=year,
                    cells=pack_cells((cell, n, masks[cell]) for cell, n in cells.items()),
                    squares=pack_squares(squares),
                    regions=regions,
                )
            )

        with transaction.atomic():
            # Tokens stay the same, so open pages keep working
            SightingsMap.objects.bulk_create(
                maps,
                batch_size=500,
                update_conflicts=True,
                unique_fields=["bird"],
                update_fields=["year", "cells", "squares", "regions"],
            )
            SightingsMap.objects.exclude(bird__in=mapped).delete()

        self.stdout.write(self.style.SUCCESS(f"Loaded {len(maps)} maps for {year}"))
        if unmatched:
            self.stdout.write(
                f"{len(unmatched)} names match no bird: {', '.join(sorted(unmatched))}"
            )

    def hidden_regions(self):
        """{bird id: regions where eBird hides at least some of its sightings}"""
        species = json.loads((DATA / "hidden_species.json").read_text())["species"]
        ids = Bird.objects.filter(species_code__in=species).values_list("species_code", "id")
        everywhere = {"world", *REGION_BITS}
        return {
            id: everywhere
            if species[code] is None
            else {"world"}.union(
                ["lower48"] if "US" in species[code] else [],
                (r for r, codes in COUNTRIES.items() if set(species[code]) & set(codes.split())),
            )
            for code, id in ids
        }
