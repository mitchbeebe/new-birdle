from datetime import date
from io import StringIO
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from . import ebird
from .models import Bird, BirdRegion, Game, Guess, Image, Region, UserGame
from .views import get_bird_images


class StripBirdNameTests(TestCase):
    def setUp(self):
        self.bird = Bird.objects.create(
            species_code="wemhar1",
            name="Western Marsh Harrier",
            scientific_name="Circus aeruginosus",
            order="Accipitriformes",
            family="Accipitridae (Hawks, Eagles, and Kites)",
            genus="Circus",
            url="https://ebird.org/species/wemhar1",
        )

    def test_strips_species_from_middle_of_credit(self):
        self.assertEqual(
            ebird.strip_bird_name("Western Marsh Harrier - Jeffrey Wang", self.bird),
            "Jeffrey Wang",
        )

    def test_matches_hyphenated_variant(self):
        self.assertEqual(
            ebird.strip_bird_name("Western Marsh-Harrier - Jeffrey Wang", self.bird),
            "Jeffrey Wang",
        )

    def test_strips_scientific_name(self):
        self.assertEqual(ebird.strip_bird_name("Circus aeruginosus - Jane", self.bird), "Jane")

    def test_leaves_dashed_photographer_alone(self):
        self.assertEqual(
            ebird.strip_bird_name("David Brito - Dana Tours LLC", self.bird),
            "David Brito - Dana Tours LLC",
        )

    def test_strips_subspecies_group_fragment(self):
        self.assertEqual(ebird.strip_bird_name("Adult (Marsh)", self.bird), "Adult")
        self.assertEqual(
            ebird.strip_bird_name("Western Marsh Harrier (Western) - Jane", self.bird), "Jane"
        )

    def test_keeps_parenthetical_naming_another_species(self):
        self.assertEqual(
            ebird.strip_bird_name("Adult (with Hen Harrier)", self.bird), "Adult (with Hen Harrier)"
        )

    def test_none_passthrough(self):
        self.assertIsNone(ebird.strip_bird_name(None, self.bird))


class SyncTaxonomyTests(TestCase):
    def setUp(self):
        self.bird = Bird.objects.create(
            species_code="wemhar1",
            name="Eurasian Marsh-Harrier",
            scientific_name="Circus aeruginosus",
            order="Accipitriformes",
            family="Accipitridae (Hawks, Eagles, and Kites)",
            genus="Circus",
            url="https://ebird.org/species/wemhar1",
        )
        Image.objects.create(
            url="u", label="Adult", photographer="Western Marsh Harrier - Jane", bird=self.bird
        )
        self.row = {
            "speciesCode": "wemhar1",
            "comName": "Western Marsh Harrier",
            "sciName": "Circus aeruginosus",
            "order": "Accipitriformes",
            "familySciName": "Accipitridae",
            "familyComName": "Hawks, Eagles, and Kites",
        }

    def run_sync(self, rows, **options):
        out = StringIO()
        with patch("birdle.ebird.fetch_taxonomy", return_value=rows):
            call_command("sync_taxonomy", stdout=out, **options)
        return out.getvalue()

    def test_rename_updates_name_and_cleans_images(self):
        self.run_sync([self.row])
        self.bird.refresh_from_db()
        self.assertEqual(self.bird.name, "Western Marsh Harrier")
        self.assertEqual(Image.objects.get(bird=self.bird).photographer, "Jane")

    def test_unchanged_bird_still_cleans_images(self):
        self.row["comName"] = "Eurasian Marsh-Harrier"
        Image.objects.filter(bird=self.bird).update(photographer="Eurasian Marsh-Harrier - Jo")
        self.run_sync([self.row])
        self.assertEqual(Image.objects.get(bird=self.bird).photographer, "Jo")

    def test_rekeys_bird_whose_code_changed(self):
        self.row["speciesCode"] = "wemhar2"
        self.row["comName"] = "Eurasian Marsh-Harrier"
        out = self.run_sync([self.row])
        self.bird.refresh_from_db()
        self.assertEqual(self.bird.species_code, "wemhar2")
        self.assertEqual(self.bird.url, "https://ebird.org/species/wemhar2")
        self.assertEqual(Bird.objects.count(), 1)
        self.assertIn("0 missing", out)

    def test_rekeys_by_scientific_name_when_split_and_renamed(self):
        self.row["speciesCode"] = "wemhar2"
        out = self.run_sync([self.row])
        self.bird.refresh_from_db()
        self.assertEqual(
            (self.bird.species_code, self.bird.name), ("wemhar2", "Western Marsh Harrier")
        )
        self.assertEqual(Bird.objects.count(), 1)
        self.assertIn("1 renamed, 1 re-keyed", out)

    def test_american_half_of_a_known_split_inherits_the_old_bird(self):
        Bird.objects.filter(pk=self.bird.pk).update(
            species_code="yelwar", name="Yellow Warbler", scientific_name="Setophaga petechia"
        )
        mangrove = dict(
            self.row,
            speciesCode="manwar1",
            comName="Mangrove Yellow Warbler",
            sciName="Setophaga petechia",
        )
        northern = dict(
            self.row,
            speciesCode="yelwar1",
            comName="Northern Yellow Warbler",
            sciName="Setophaga aestiva",
        )
        self.run_sync([mangrove, northern])
        self.bird.refresh_from_db()
        self.assertEqual(
            (self.bird.species_code, self.bird.name, self.bird.scientific_name),
            ("yelwar1", "Northern Yellow Warbler", "Setophaga aestiva"),
        )
        self.assertNotEqual(Bird.objects.get(species_code="manwar1").pk, self.bird.pk)

    def test_creates_new_and_reports_missing(self):
        new = dict(self.row, speciesCode="newbird1", comName="New Bird", sciName="Novus avis")
        out = self.run_sync([new])
        self.assertTrue(Bird.objects.filter(species_code="newbird1", genus="Novus").exists())
        self.assertIn("wemhar1", out)
        self.assertIn("1 missing", out)

    def test_game_history_survives_new_code_and_retirement(self):
        gone = Bird.objects.create(
            species_code="gone1",
            name="Gone Bird",
            scientific_name="Abiit avis",
            order="o",
            family="f",
            genus="Abiit",
            url="https://ebird.org/species/gone1",
        )
        region = Region.objects.get(code="world")
        BirdRegion.objects.create(bird=gone, region=region)
        user = User.objects.create(username="u")
        for day, bird in ((1, self.bird), (2, gone)):
            game = Game.objects.create(date=date(2024, 1, day), bird=bird, region=region)
            Guess.objects.create(usergame=UserGame.objects.create(user=user, game=game), bird=bird)
        models = (Game, UserGame, Guess, Image, BirdRegion)
        before = [list(m.objects.order_by("id").values_list("id", flat=True)) for m in models]

        self.run_sync([dict(self.row, speciesCode="wemhar2")])

        after = [list(m.objects.order_by("id").values_list("id", flat=True)) for m in models]
        self.assertEqual(before, after)
        self.assertTrue(all(usergame.is_winner for usergame in UserGame.objects.all()))
        self.assertTrue(Bird.objects.filter(species_code="gone1").exists())

    def test_second_run_changes_nothing(self):
        new = dict(self.row, speciesCode="newbird1", comName="New Bird", sciName="Novus avis")
        rows = [dict(self.row, speciesCode="wemhar2"), new]
        self.run_sync(rows)
        before = list(Bird.objects.order_by("id").values())
        out = self.run_sync(rows)
        self.assertEqual(before, list(Bird.objects.order_by("id").values()))
        self.assertIn("0 renamed, 0 re-keyed, 0 created", out)

    def test_dry_run_reports_but_saves_nothing(self):
        out = self.run_sync([self.row], dry_run=True)
        self.bird.refresh_from_db()
        self.assertEqual(self.bird.name, "Eurasian Marsh-Harrier")
        self.assertEqual(
            Image.objects.get(bird=self.bird).photographer, "Western Marsh Harrier - Jane"
        )
        self.assertIn("1 renamed", out)


class FetchTaxonomyTests(TestCase):
    def test_http_error_raises(self):
        with patch("birdle.ebird.requests.get", return_value=Mock(status_code=503)):
            with self.assertRaises(ebird.EbirdError):
                ebird.fetch_taxonomy()


class BirdImageCreditTests(TestCase):
    def test_scraped_text_never_names_the_bird(self):
        bird = Bird.objects.create(
            species_code="wemhar1",
            name="Western Marsh Harrier",
            scientific_name="Circus aeruginosus",
            order="o",
            family="f",
            genus="Circus",
            url="https://ebird.org/species/wemhar1",
        )
        src = "https://cdn.download.ams.birds.cornell.edu/api/v1/asset/1/1800"
        page = Mock(
            content=f"""<div class="CarouselResponsive-slide--photo">
            <img class="Species-media-image" srcset="{src}"
             alt="Adult (Western) - Western Marsh-Harrier Jane"></div>"""
        )
        with (
            patch("birdle.views.requests.Session.get", return_value=page),
            patch("birdle.views.requests.get", return_value=Mock(content="")),
        ):
            (image,) = get_bird_images(bird)
        self.assertEqual((image.label, image.photographer), ("Adult", "Jane"))
