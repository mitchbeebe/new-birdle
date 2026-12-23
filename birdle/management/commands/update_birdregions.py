import os
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from birdle.models import Bird, BirdRegion, Game, Region
from birdle.regions import Ebird, EbirdError, Sightings, species_in

REGION_CODES = ["lower48", "na", "ca", "sa", "eu", "af", "as", "aut", "world"]
MIN_SIGHTINGS = 1_000_000  # a year has over 200 million; far fewer would empty the lists


class Command(BaseCommand):
    help = "Update bird regions from the sightings saved by load_sightings"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Show changes, save nothing")

    def handle(self, *args, **options):
        ebird = Ebird(os.environ["EBIRD_API_KEY"])
        sightings = Sightings()
        total = sightings.totals.get("world", 0)
        if total < MIN_SIGHTINGS:
            raise CommandError(
                f"Nothing changed: only {total} sightings are saved. Run load_sightings first"
            )

        failed = []
        for code in REGION_CODES:
            try:
                species = species_in(code, sightings, ebird)
            except EbirdError as error:
                self.stderr.write(f"{code} left unchanged: {error}")
                failed.append(code)
                continue
            self.update_region(code, species, options["dry_run"])
        if failed:
            raise CommandError(f"Not updated: {', '.join(failed)}")

    @transaction.atomic
    def update_region(self, code, species, dry_run):
        region = Region.objects.get(code=code)
        new = set(Bird.objects.filter(species_code__in=species).values_list("id", flat=True))
        # Players must still be able to guess the bird of any game that is open somewhere
        yesterday = timezone.now().date() - timedelta(days=1)
        in_play = set(
            Game.objects.filter(region=region, date__gte=yesterday).values_list(
                "bird_id", flat=True
            )
        )
        old = set(BirdRegion.objects.filter(region=region).values_list("bird_id", flat=True))
        added = new - old
        removed = old - new - in_play

        self.stdout.write(
            self.style.SUCCESS(
                f"{region}: {len(old)} -> {len(old) + len(added) - len(removed)} birds, "
                f"{len(added)} added, {len(removed)} removed"
            )
        )
        if dry_run:
            for label, ids in (("Added", added), ("Removed", removed)):
                names = Bird.objects.filter(id__in=ids).order_by("name")
                self.stdout.write(f"  {label}: {', '.join(bird.name for bird in names)}")
            return
        BirdRegion.objects.filter(region=region, bird_id__in=removed).delete()
        BirdRegion.objects.bulk_create(BirdRegion(region=region, bird_id=id) for id in added)
