import tempfile
import zipfile
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from . import gbif, regions
from .management.commands.update_birdregions import REGION_CODES
from .models import Bird, BirdRegion, Game, Region, SightingsMap
from .sightings import REGION_BITS, pack_cells

COMMAND = "birdle.management.commands.update_birdregions"


def make_bird(code, scientific_name=None, family="family"):
    scientific_name = scientific_name or f"Genus {code}"
    return Bird.objects.create(
        species_code=code,
        name=code,
        scientific_name=scientific_name,
        order="order",
        family=family,
        genus=scientific_name.split()[0],
        url="https://example.com",
    )


def write_export(folder, rows, header="species\tcountrycode\tlevel1gid\tn"):
    path = Path(folder) / "export.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("export.tsv", "\n".join([header, *("\t".join(row) for row in rows)]))
    return path


class FakeEbird:
    """Stands in for requests.get."""

    def __init__(self):
        self.labels = {}  # place -> {species: exoticCategory of its latest sighting}
        self.earlier = {}  # place -> {species: exoticCategory of an earlier sighting}
        self.lists = {}  # place -> [species]
        self.broken = None  # part of a path that fails

    def __call__(self, url, **kwargs):
        path = url.removeprefix(regions.EBIRD_API)
        if self.broken and self.broken in path:
            return Mock(ok=False, status_code=429, headers={"Retry-After": "40"})
        return Mock(ok=True, json=lambda: self.answer(path))

    def answer(self, path):
        parts = path.split("/")
        if path.startswith("ref/region/list/subnational1/"):
            states = {"US": ["AK", "HI", "TX", "NY", "CA", "FL"], "AU": ["NSW", "VIC"]}
            return [{"code": f"{parts[-1]}-{state}"} for state in states[parts[-1]]]
        if path.startswith("product/spplist/"):
            return self.lists.get(parts[-1], [])
        sightings = list(self.labels.get(parts[2], {}).items())
        if len(parts) == 5:  # every recent sighting of one species
            sightings += self.earlier.get(parts[2], {}).items()
            sightings = [row for row in sightings if row[0] == parts[4].split("?")[0]]
        return [
            {"speciesCode": species} | ({"exoticCategory": label} if label else {})
            for species, label in sightings
        ]


class UpdateBirdRegionsTests(TestCase):
    def setUp(self):
        self.ebird = FakeEbird()
        for code in REGION_CODES:
            Region.objects.get_or_create(code=code, defaults={"name": code})
        for patcher in (
            patch("birdle.regions.requests.get", self.ebird),
            patch("birdle.regions.time.sleep"),
            patch(f"{COMMAND}.MIN_SIGHTINGS", 0),
            patch.dict("os.environ", {"EBIRD_API_KEY": "test"}),
            patch.dict(regions.HIDDEN, {}, clear=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def see(self, bird, count, regions=("lower48", "na"), squares=1, world=None):
        mask = sum(REGION_BITS[region] for region in regions)
        SightingsMap.objects.create(
            bird=bird,
            year=2025,
            cells=pack_cells((index, 1, mask) for index in range(squares)),
            regions={region: {"n": count} for region in regions} | {"world": {"n": world or count}},
        )

    def update(self, *args):
        output = StringIO()
        call_command("update_birdregions", *args, stdout=output, stderr=StringIO())
        return output.getvalue()

    def birds_in(self, region):
        return set(
            BirdRegion.objects.filter(region__code=region).values_list(
                "bird__species_code", flat=True
            )
        )

    def test_common_birds(self):
        for code, count in (("common", 1_999_961), ("enough", 21), ("few", 18)):
            self.see(make_bird(code), count, world=1_000_000_000)
        self.update()
        self.assertEqual(self.birds_in("lower48"), {"common", "enough"})

    def test_birds_at_home_have_a_tenth_of_their_sightings_there(self):
        self.see(make_bird("common"), 10_000_000)
        self.see(make_bird("home"), 10, world=100)
        self.see(make_bird("stray"), 10, world=101)
        self.see(make_bird("nine"), 9)
        self.update()
        self.assertEqual(self.birds_in("lower48"), {"common", "home"})

    def test_widespread_birds(self):
        self.see(make_bird("common"), 10_000_000)
        self.see(make_bird("wide"), 20, squares=15, world=1000)
        self.see(make_bird("narrow"), 20, squares=14, world=1000)
        self.see(make_bird("wide-stray"), 20, squares=15, world=1001)
        self.update()
        self.assertEqual(self.birds_in("lower48"), {"common", "wide"})

    def test_north_america_includes_its_parts(self):
        self.see(make_bird("common"), 10_000_000, regions=["na"])
        self.see(make_bird("belize"), 20, regions=["ca", "na"], world=1000)
        self.see(make_bird("us"), 20, regions=["lower48", "na"], world=1000)
        self.update()
        self.assertEqual(self.birds_in("ca"), {"belize"})
        self.assertEqual(self.birds_in("na"), {"common", "belize", "us"})

    def test_escapees_are_out_unless_some_label_disagrees(self):
        for code in ("escapee", "provisional", "natural", "mixed", "unlabeled"):
            self.see(make_bird(code), 50)
        self.ebird.labels = {
            "US-TX": {"escapee": "X", "provisional": "P", "natural": "N", "mixed": "X"},
            "US-NY": {"escapee": "P", "mixed": None},
            "US-HI": {"escapee": None},  # not a lower 48 state
        }
        self.update()
        self.assertEqual(self.birds_in("lower48"), {"natural", "mixed", "unlabeled"})

    def test_hidden_birds_use_all_time_lists(self):
        codes = ("everywhere", "in-us", "in-mx", "one-state", "seen")
        birds = {code: make_bird(code) for code in codes}
        regions.HIDDEN.update(
            {"everywhere": None, "in-us": ["US"], "in-mx": ["MX"], "one-state": None, "seen": None}
        )
        # Two of the four lower 48 states is more than a quarter; one is not
        self.ebird.lists = {
            "US-TX": ["everywhere", "in-us", "in-mx", "one-state", "seen"],
            "US-NY": ["everywhere", "in-us", "in-mx", "seen"],
            "US-AK": ["one-state"],
        }
        # 50 published sightings are enough to judge a bird by the usual rule, which it fails
        self.see(make_bird("common"), 10_000_000)
        self.see(birds["seen"], 50, world=1000)
        self.update()
        self.assertEqual(self.birds_in("lower48"), {"common", "everywhere", "in-us"})
        # North America includes the lower 48's hidden birds
        self.assertEqual(self.birds_in("na"), {"common", "everywhere", "in-us"})

    def test_native_bird_whose_latest_sighting_is_provisional_is_in(self):
        for code in ("native", "escapee", "junglefowl"):
            self.see(make_bird(code), 50, ["na"])
        self.ebird.labels = {
            "MX": {"native": "P", "escapee": "P"},
            "US": {"native": "X", "junglefowl": "X"},
        }
        # Naturalized (N) in a few places isn't enough for a bird that is mostly an escapee
        self.ebird.earlier = {
            "MX": {"native": None, "escapee": "X"},
            "US": {"junglefowl": "N"},
        }
        self.update()
        self.assertEqual(self.birds_in("na"), {"native"})

    def test_hidden_bird_of_central_america_is_in_north_america_despite_escapees(self):
        make_bird("amazon")
        regions.HIDDEN["amazon"] = None
        self.ebird.lists = {"BZ": ["amazon"], "CR": ["amazon"]}  # two of the seven countries
        self.ebird.labels = {"US": {"amazon": "X"}}
        self.update()
        self.assertEqual(self.birds_in("ca"), {"amazon"})
        self.assertEqual(self.birds_in("na"), {"amazon"})

    def test_escapees_count_for_the_world(self):
        self.see(make_bird("escapee"), 50, ["na"])
        self.ebird.labels = {"MX": {"escapee": "X"}}
        self.update()
        self.assertEqual(self.birds_in("na"), set())
        self.assertEqual(self.birds_in("world"), {"escapee"})

    def test_hidden_bird_on_the_world_list_is_in_world(self):
        make_bird("hidden")
        make_bird("unlisted")
        regions.HIDDEN.update({"hidden": None, "unlisted": None})
        self.ebird.lists = {"world": ["hidden"]}
        self.update()
        self.assertEqual(self.birds_in("world"), {"hidden"})

    def test_birds_in_play_are_kept(self):
        region = Region.objects.get(code="lower48")
        today = timezone.now().date()
        for days_ago in (-1, 0, 1, 2):
            bird = make_bird(f"game-{days_ago}")
            BirdRegion.objects.create(bird=bird, region=region)
            Game.objects.create(bird=bird, region=region, date=today - timedelta(days=days_ago))
        elsewhere = make_bird("game-elsewhere")
        BirdRegion.objects.create(bird=elsewhere, region=region)
        Game.objects.create(bird=elsewhere, region=Region.objects.get(code="eu"), date=today)
        self.update()
        self.assertEqual(self.birds_in("lower48"), {"game--1", "game-0", "game-1"})

    def test_failed_request_leaves_only_that_region_unchanged(self):
        old, new = make_bird("old"), make_bird("new")
        for code in ("ca", "lower48"):
            BirdRegion.objects.create(bird=old, region=Region.objects.get(code=code))
        self.see(new, 50, ["lower48", "ca", "na"])
        self.ebird.broken = "data/obs/BZ/"
        with self.assertRaisesMessage(CommandError, "Not updated: na, ca"):
            self.update()
        self.assertEqual(self.birds_in("ca"), {"old"})
        self.assertEqual(self.birds_in("lower48"), {"new"})

    def test_dry_run_writes_nothing(self):
        old, new = make_bird("old"), make_bird("new")
        BirdRegion.objects.create(bird=old, region=Region.objects.get(code="lower48"))
        self.see(new, 50)
        output = self.update("--dry-run")
        self.assertEqual(self.birds_in("lower48"), {"old"})
        self.assertEqual(BirdRegion.objects.count(), 1)
        self.assertIn("lower48: 1 -> 1 birds, 1 added, 1 removed", output)
        self.assertIn("Added: new", output)
        self.assertIn("Removed: old", output)

    def test_too_few_sightings_change_nothing(self):
        BirdRegion.objects.create(bird=make_bird("old"), region=Region.objects.get(code="lower48"))
        with patch(f"{COMMAND}.MIN_SIGHTINGS", 1), self.assertRaises(CommandError):
            self.update()
        self.assertEqual(self.birds_in("lower48"), {"old"})


class MatchNamesTests(TestCase):
    def test_renamed_genus(self):
        make_bird("moved", "Novus albus", "Buntings")
        make_bird("stayed", "Emberiza citrinella", "Buntings")
        make_bird("lookalike", "Alienus melanurus", "Honeyeaters")
        names = ["emberiza Citrinella", "Emberiza alba", "Emberiza melanura", "Unknown alba"]
        self.assertEqual(
            regions.match_names(names, Bird.objects.all()),
            {"emberiza Citrinella": "stayed", "Emberiza alba": "moved"},
        )

    def test_newest_of_two_birds_with_one_name(self):
        make_bird("before-split", "Numenius phaeopus")
        make_bird("after-split", "Numenius phaeopus")
        Bird.objects.filter(species_code="before-split").update(name="touched")
        self.assertEqual(
            regions.match_names(["Numenius phaeopus"], Bird.objects.all()),
            {"Numenius phaeopus": "after-split"},
        )

    def test_does_not_guess_between_birds(self):
        make_bird("one", "Novus albus")
        make_bird("two", "Alter alba")
        make_bird("genus", "Emberiza citrinella")
        self.assertEqual(regions.match_names(["Emberiza alba"], Bird.objects.all()), {})


class EbirdTests(SimpleTestCase):
    def test_retries_rate_limits(self):
        answers = [
            Mock(ok=False, status_code=429, headers={"Retry-After": "40"}),
            Mock(ok=True, json=lambda: [{"code": "US-TX"}]),
        ]
        with (
            patch("birdle.regions.requests.get", side_effect=answers),
            patch("birdle.regions.time.sleep") as sleep,
        ):
            self.assertEqual(regions.Ebird("key").states("US"), {"US-TX"})
        sleep.assert_called_with(40)


class GbifTests(SimpleTestCase):
    def export(self, rows, status="SUCCEEDED", submitted=201):
        """Run an export against a fake GBIF and return what ends up on disk."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dest = Path(folder.name) / "saved.zip"
        content = write_export(folder.name, rows).read_bytes()
        poll = Mock(json=lambda: {"status": status, "downloadLink": "https://example.com/zip"})
        download = Mock(iter_content=lambda size: [content])
        download.__enter__ = lambda self: download
        download.__exit__ = lambda *args: None
        with (
            patch.dict("os.environ", {"GBIF_USER": "user", "GBIF_PASSWORD": "password"}),
            patch("birdle.gbif.MIN_ROWS", 2),
            patch("birdle.gbif.time.sleep"),
            patch(
                "birdle.gbif.requests.post", return_value=Mock(status_code=submitted, text="key")
            ) as self.post,
            patch(
                "birdle.gbif.requests.get",
                side_effect=[requests.ConnectionError(), poll, download],
            ),
        ):
            return gbif.export("SELECT 1", self.dest)

    def test_saves_and_reads_an_export(self):
        path = self.export([("Genus one", "US", "USA.1_1", "3"), ('"Genus two', "US", "", "4")])
        self.assertEqual(path, self.dest)
        self.assertIs(self.post.call_args.kwargs["json"]["sendNotification"], False)
        self.assertEqual(
            [(row["species"], row["level1gid"], row["n"]) for row in gbif.read_rows(path)],
            [("Genus one", "USA.1_1", "3"), ('"Genus two', "", "4")],
        )

    def test_bad_exports_raise_and_save_nothing(self):
        row = ("Genus one", "US", "USA.1_1", "3")
        for case in ({"rows": [row]}, {"rows": [row] * 3, "status": "FAILED"}):
            with self.subTest(case), self.assertRaises(gbif.GbifError):
                self.export(**case)
            self.assertFalse(self.dest.exists())
