import csv
import io
import re
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Bird, BirdRegion, Image, Region, SightingsMap
from .sightings import (
    CELL,
    HEIGHT,
    INSET_HEIGHT,
    INSET_WIDTH,
    REGION_BITS,
    WIDTH,
    caption,
    cell_index,
    fit,
    map_image,
    pack_cells,
    regions_of,
    unpack_cells,
)
from .views import get_bird_images, todays_game

LOAD = "birdle.management.commands.load_sightings."
NAMES = {
    "USA.44_1": ("Texas", "United States"),
    "USA.12_1": ("Hawaii", "United States"),
    "BRA.25_1": ("São Paulo", "Brazil"),
}


def make_bird(code, name="Secret Warbler", scientific_name="Secretus warblerus"):
    return Bird.objects.create(
        species_code=code,
        name=name,
        scientific_name=scientific_name,
        order="Order",
        family="Family",
        genus="Genus",
        url=f"https://ebird.org/species/{code}",
    )


def add_photos(bird, count=2):
    for i in range(count):
        Image.objects.create(bird=bird, label=f"Version {i}", url=f"https://example.com/{i}.jpg")


def add_map(bird, cells=((cell_index(20, -66), 50, REGION_BITS["lower48"]),), regions=None):
    return SightingsMap.objects.create(
        bird=bird,
        year=2025,
        cells=pack_cells(cells),
        regions=regions or {"lower48": {"n": 50, "place": "Texas"}, "world": {"n": 50}},
    )


def shown(region, cells):
    """The region's cells that are drawn whole, inside the picture and clear of the inset."""
    view = fit(region, cells)
    width, height = CELL * view["scale_x"], CELL * view["scale_y"]
    found = []
    for cell in cells:
        if not cell[3] & REGION_BITS[region]:
            continue
        for turn in (-360, 0, 360):
            x = (cell[0] + turn - view["west"]) * view["scale_x"]
            y = (view["north"] - cell[1] - CELL) * view["scale_y"]
            inside = x >= 0 and y >= 0 and x + width <= WIDTH and y + height <= HEIGHT
            under_inset = (
                view["inset_x"] - width < x < view["inset_x"] + INSET_WIDTH
                and view["inset_y"] - height < y < view["inset_y"] + INSET_HEIGHT
            )
            if inside and not under_inset:
                found.append(cell)
    return found


class CellTests(TestCase):
    def test_regions_of(self):
        self.assertEqual(regions_of("US", "USA.44_1"), ["lower48", "na"])
        self.assertEqual(regions_of("US", "USA.12_1"), ["na"])
        self.assertEqual(regions_of("US", ""), ["na"])
        self.assertEqual(regions_of("PA", "PAN.1_1"), ["na", "ca"])
        self.assertEqual(regions_of("NZ", "NZL.1_1"), [])

    def test_pack_round_trip_and_shades(self):
        counts = [1, 9, 10, 100, 1000, 5_000_000]
        cells = unpack_cells(pack_cells((cell_index(20, -66), n, 3) for n in counts))
        self.assertEqual([shade for *_, shade, _ in cells], [0, 0, 1, 2, 3, 3])
        self.assertEqual(cells[0], (-99, 30, 0, 3))

    def test_poles_and_date_line_stay_on_the_grid(self):
        self.assertEqual(cell_index(60, 0), cell_index(59, 0))
        self.assertEqual(cell_index(0, 120), cell_index(0, -120))

    def test_any_sighting_in_a_region_is_visible(self):
        # A bird seen in just one square, anywhere on Earth, must show it
        for region, bit in REGION_BITS.items():
            for gy in range(-60, 60, 3):
                for gx in range(-120, 120, 3):
                    cells = unpack_cells(pack_cells([(cell_index(gy, gx), 1, bit)]))
                    self.assertTrue(shown(region, cells), (region, gy, gx))

    def test_map_closes_in_on_the_bird(self):
        def height(*cells, region="lower48"):
            bit = REGION_BITS["lower48"]
            packed = pack_cells((cell_index(gy, gx), n, bit) for gy, gx, n in cells)
            view = fit(region, unpack_cells(packed))
            return round(view["north"] - view["south"])

        florida = [(gy, -55, 500) for gy in (17, 18, 19)]
        self.assertEqual(height(*florida), 26)
        # One stray far away doesn't zoom the map back out
        self.assertEqual(height(*florida, (30, -80, 1)), 26)
        everywhere = [(gy, gx, 500) for gy in range(17, 33) for gx in range(-82, -46)]
        self.assertEqual(height(*everywhere), height())
        # The world map stays further out, for a player with no region to go on
        self.assertEqual(height(*florida, region="world"), 36)

    def test_world_map(self):
        def world(*cells):
            return fit("world", unpack_cells(pack_cells((cell_index(*c), 500, 0) for c in cells)))

        everywhere = world(*((gy, gx) for gy in range(-35, 45, 5) for gx in range(-120, 120, 5)))
        self.assertEqual(everywhere, fit("world", []))
        self.assertNotIn("inset_x", everywhere)

        # A range across the date line stays in one piece: 177 to -177 degrees
        pacific = world((-12, 118), (-12, 119), (-12, -120), (-12, -119))
        self.assertIn("inset_x", pacific)
        self.assertLess(pacific["east"] - pacific["west"], 90)
        self.assertAlmostEqual((pacific["west"] + pacific["east"]) / 2, 180)

        # Nothing beyond the poles, and a bird anywhere on Earth can be seen
        for gy in range(-60, 60, 3):
            for gx in range(-120, 120, 3):
                view = world((gy, gx))
                self.assertLessEqual(view["north"], 90.001)
                self.assertGreaterEqual(view["south"], -90.001)
                x, y = gx * CELL, gy * CELL
                self.assertTrue(
                    view["south"] <= y <= view["north"] - CELL
                    and any(
                        view["west"] <= x + turn <= view["east"] - CELL for turn in (-360, 0, 360)
                    ),
                    (gy, gx),
                )


@override_settings(
    STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}},
)
class GameTests(TestCase):
    def setUp(self):
        # Django 5.0's test client can't copy template contexts on Python 3.14
        patcher = patch("django.test.client.copy", lambda context: context)
        patcher.start()
        self.addCleanup(patcher.stop)
        Region.objects.get_or_create(code="world", name="World")
        self.region, _ = Region.objects.get_or_create(code="lower48", name="USA Lower 48")
        self.bird = make_bird("secwar1")
        BirdRegion.objects.create(bird=self.bird, region=self.region)
        add_photos(self.bird)

    def play(self):
        page = self.client.get("/lower48/")
        self.assertEqual(page.status_code, 200)
        return page.content.decode()

    def assert_secret(self, text):
        for secret in (self.bird.name, self.bird.species_code, self.bird.scientific_name):
            self.assertNotIn(secret.lower(), text.lower())

    def test_unsolved_game_never_names_the_bird(self):
        add_map(self.bird)
        page = self.play()
        self.assertIn(">50 sightings per year<", page)
        self.assertIn("in the Lower 48, most often in Texas. 50 sightings per year", page)
        self.assertIn("eBird via GBIF", page)
        self.assert_secret(page)

        url = re.findall(r'src="(/map/[^"]+)"', page)[0]
        svg = self.client.get(url)
        self.assertEqual(svg["Content-Type"], "image/svg+xml")
        self.assert_secret(url + svg.content.decode() + str(svg.headers))
        self.assertNotIn(f"/{self.bird.id}", url)

    def test_answer_is_sent_once_the_game_is_over(self):
        add_map(self.bird)
        other = make_bird("other1", "Other Bird", "Other bird")
        self.play()
        wrong = self.client.post("/lower48/", {"guess-input": other.name}).json()
        self.assertNotIn("bird", wrong)
        self.assert_secret(str(wrong))
        self.assert_secret(self.play())
        right = self.client.post("/lower48/", {"guess-input": self.bird.name}).json()
        self.assertEqual(right["bird"], {"name": self.bird.name, "url": self.bird.url})
        self.assertIn(self.bird.name, self.play())

    def test_answer_is_sent_after_six_wrong_guesses(self):
        other = make_bird("other1", "Other Bird", "Other bird")
        self.play()
        for _ in range(6):
            reply = self.client.post("/lower48/", {"guess-input": other.name}).json()
        self.assertEqual(reply["bird"]["name"], self.bird.name)

    def test_map_replaces_saved_range(self):
        Image.objects.create(bird=self.bird, label="Range", url="https://example.com/range.jpg")
        self.assertEqual(get_bird_images(self.bird, "lower48")[-1].label, "Range")
        add_map(self.bird)
        images = get_bird_images(self.bird, "lower48")
        self.assertEqual(len(images), 3)
        self.assertIn("caption", images[-1])
        self.assertEqual(Image.objects.filter(label="Range").count(), 1)

    def test_one_photo_and_a_hidden_map_do_not(self):
        Image.objects.filter(url__endswith="1.jpg").delete()
        add_map(self.bird, [], {"lower48": {"n": 0, "hidden": True}})
        other = make_bird("other1", "Other Bird", "Other bird")
        add_photos(other)
        BirdRegion.objects.create(bird=other, region=self.region)
        with patch("birdle.views.random_bird", side_effect=[self.bird, other]):
            self.assertEqual(todays_game("lower48").bird, other)

    def test_hidden_bird_shows_message(self):
        add_map(self.bird, [], {"lower48": {"n": 3, "hidden": True}})
        page = self.play()
        self.assertIn("eBird hides this bird&#x27;s locations to protect it.", page)
        self.assertNotIn("/map/", page)
        self.assert_secret(page)

    def test_practice_answers_have_photos(self):
        other = make_bird("other1", "Other Bird", "Other bird")
        BirdRegion.objects.create(bird=other, region=self.region)
        for _ in range(10):
            page = self.client.get("/practice/Any/Any")
            self.assertEqual(page.context["answer"], self.bird)

    def test_practice(self):
        add_map(self.bird)
        page = self.client.get("/practice/USA%20Lower%2048/Any").content.decode()
        self.assertRegex(page, r"/map/[\w-]+/lower48.svg")
        page = self.client.get("/practice/Any/Any").content.decode()
        self.assertRegex(page, r"/map/[\w-]+/world.svg")

    def test_unknown_maps_are_404(self):
        token = add_map(self.bird).token
        for args in [(token, "nowhere"), ("00000000-0000-0000-0000-000000000000", "world")]:
            self.assertEqual(self.client.get(reverse("sightings_map", args=args)).status_code, 404)


class CaptionTests(TestCase):
    def text(self, region="lower48", **info):
        return caption(SightingsMap(year=2025, regions={region: info}), region)

    def test_wording(self):
        for count, text in {
            0: "No sightings here",
            1: "1 sighting per year",
            999: "999 sightings per year",
            1_000: "1K sightings per year",
            1_234: "1.2K sightings per year",
            9_990: "10K sightings per year",
            34_567: "35K sightings per year",
            999_999: "1M sightings per year",
            2_149_000: "2.1M sightings per year",
        }.items():
            with self.subTest(count=count):
                self.assertEqual(self.text(n=count, place="Texas"), text)
        self.assertIn("eBird hides some of this bird's locations", self.text(n=900, hidden=True))

    def test_no_data_and_unknown_region(self):
        bird = make_bird("secwar1")
        self.assertIsNone(map_image(bird, "lower48"))
        add_map(bird)
        self.assertIn("/world.svg", (map_image(bird, "near-me-1") or {})["url"])


class LoadTests(TestCase):
    def setUp(self):
        self.bird = make_bird("secwar1")
        self.owl = make_bird("loeowl", "Long-eared Owl", "Asio otus")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "export.zip"

    def load(self, *rows, year=2025):
        text = io.StringIO()
        writer = csv.writer(text, delimiter="\t")
        writer.writerow(["species", "countrycode", "level1gid", "gy", "gx", "year", "n"])
        writer.writerows(rows)
        with zipfile.ZipFile(self.path, "w") as archive:
            archive.writestr("export.csv", text.getvalue())
        with patch(LOAD + "place_names", return_value=NAMES):
            out = io.StringIO()
            call_command("load_sightings", file=self.path, year=year, stdout=out)
            return out.getvalue()

    def test_load(self):
        name = "SECRETUS warblerus"
        out = self.load(
            (name, "US", "USA.44_1", 20, -66, 2025, 7),
            (name, "US", "", 20, -66, 2025, 5),
            (name, "US", "USA.12_1", 13, -105, 2025, 30),
            (name, "BR", "BRA.25_1", -16, -31, 2025, 20),
            (name, "BR", "BRA.25_1", -16, -31, 2024, 999),
            ("Nomen nescio", "US", "USA.44_1", 20, -66, 2025, 7),
        )
        self.assertIn("1 names match no bird: Nomen nescio", out)
        sightings = SightingsMap.objects.get(bird=self.bird)
        self.assertEqual(
            sightings.regions,
            {
                "world": {"n": 62, "place": "Hawaii, United States"},
                "na": {"n": 42, "place": "Hawaii, United States"},
                "lower48": {"n": 7, "place": "Texas"},
                "sa": {"n": 20, "place": "São Paulo, Brazil"},
            },
        )
        cells = {cell[:2]: cell[2:] for cell in unpack_cells(sightings.cells)}
        self.assertEqual(cells[(-99, 30)], (1, REGION_BITS["lower48"] | REGION_BITS["na"]))
        self.assertEqual(len(cells), 3)

    def test_load_finds_birds_that_changed_genus(self):
        self.bird.genus = "Secretus"
        self.bird.scientific_name = "Secretus warblerus"
        self.bird.save()
        Bird.objects.filter(pk=self.owl.pk).update(genus="Oldus", scientific_name="Oldus alius")
        self.load(("Oldus warblera", "US", "USA.44_1", 20, -66, 2025, 7))
        self.assertEqual(SightingsMap.objects.get(bird=self.bird).regions["world"]["n"], 7)

    def test_hidden_bird_gets_a_row_without_sightings(self):
        self.load(("Secretus warblerus", "US", "USA.44_1", 20, -66, 2025, 7))
        self.assertEqual(
            map_image(self.owl, "lower48"),
            {"hidden": "eBird hides this bird's locations to protect it."},
        )

    def test_reload_keeps_urls_and_drops_birds_without_data(self):
        row = ("Secretus warblerus", "US", "USA.44_1", 20, -66, 2025, 7)
        gone = make_bird("gone1", "Gone", "Gone gone")
        self.load(row, ("Gone gone", *row[1:]))
        token = SightingsMap.objects.get(bird=self.bird).token
        self.load(row)
        self.assertEqual(SightingsMap.objects.get(bird=self.bird).token, token)
        self.assertFalse(SightingsMap.objects.filter(bird=gone).exists())

    def test_empty_year_changes_nothing(self):
        row = ("Secretus warblerus", "US", "USA.44_1", 20, -66, 2025, 7)
        self.load(row)
        with self.assertRaises(CommandError):
            self.load(row, year=2026)
        self.assertTrue(SightingsMap.objects.filter(bird=self.bird).exists())
