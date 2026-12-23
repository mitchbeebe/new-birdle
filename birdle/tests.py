from datetime import date, timedelta

from django.test import TestCase

from .models import Bird, BirdRegion, Game, Image, Region
from .views import random_bird


def make_bird(species_code, photos=2):
    bird = Bird.objects.create(
        species_code=species_code,
        name=species_code,
        scientific_name=species_code,
        order="order",
        family="family",
        genus="genus",
        url="https://example.com",
    )
    for i in range(photos):
        Image.objects.create(bird=bird, label=f"Version {i}", url="https://example.com")
    return bird


class RandomBirdTests(TestCase):
    def setUp(self):
        self.region = Region.objects.create(code="test-region", name="Test Region")

    def test_excludes_recently_used_birds(self):
        birds = [make_bird(f"bird-{i}") for i in range(3)]
        for bird in birds:
            BirdRegion.objects.create(bird=bird, region=self.region)

        today = date.today()
        Game.objects.create(date=today - timedelta(days=1), bird=birds[0], region=self.region)
        Game.objects.create(date=today - timedelta(days=2), bird=birds[1], region=self.region)

        for _ in range(10):
            self.assertEqual(random_bird(self.region.code), birds[2])

    def test_full_pool_available_with_no_history(self):
        birds = [make_bird(f"bird-{i}") for i in range(3)]
        for bird in birds:
            BirdRegion.objects.create(bird=bird, region=self.region)

        drawn_ids = {random_bird(self.region.code).id for _ in range(30)}
        self.assertEqual(drawn_ids, {bird.id for bird in birds})

    def test_birds_without_two_saved_photos_are_never_drawn(self):
        ready, one_photo = make_bird("ready"), make_bird("one-photo", photos=1)
        Image.objects.create(bird=one_photo, label="Range", url="https://example.com")
        for bird in (ready, one_photo, make_bird("no-photos", photos=0)):
            BirdRegion.objects.create(bird=bird, region=self.region)
        # Even right after its own game, the only bird with photos is drawn again
        Game.objects.create(date=date.today(), bird=ready, region=self.region)

        self.assertEqual({random_bird(self.region.code).id for _ in range(20)}, {ready.id})

    def test_full_cycle_before_repeat(self):
        n = 8
        birds = [make_bird(f"bird-{i}") for i in range(n)]
        for bird in birds:
            BirdRegion.objects.create(bird=bird, region=self.region)

        today = date.today()
        drawn = []
        for i in range(n):
            bird = random_bird(self.region.code)
            drawn.append(bird)
            Game.objects.create(date=today - timedelta(days=n - i), bird=bird, region=self.region)

        self.assertEqual(len({bird.id for bird in drawn}), n)

        next_bird = random_bird(self.region.code)
        self.assertIn(next_bird.id, {bird.id for bird in birds})
