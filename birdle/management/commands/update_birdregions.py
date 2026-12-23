import os
import tempfile
from datetime import timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from birdle import gbif
from birdle.models import Bird, BirdRegion, Game, Region
from birdle.regions import Ebird, EbirdError, Sightings, species_in

REGION_CODES = ["lower48", "na", "ca", "sa", "eu", "af", "as", "aut", "world"]
MIN_SIGHTINGS = 1_000_000  # a year has over 200 million; far fewer would empty the lists


class Command(BaseCommand):
    help = "Update bird regions based on the last year of eBird sightings on GBIF"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Show changes, save nothing")
        parser.add_argument("--file", type=Path, help="Reuse an export instead of making one")

    def handle(self, *args, **options):
        ebird = Ebird(os.environ["EBIRD_API_KEY"])
        try:
            sightings = self.load_sightings(options["file"])
        except gbif.GbifError as error:
            raise CommandError(error) from error
        total = sum(sightings.totals.values())
        if total < MIN_SIGHTINGS:
            raise CommandError(f"The export has only {total} sightings, so nothing was changed")

        self.stdout.write(f"{len(sightings.unmatched)} names match no bird:")
        for name, count in sorted(sightings.unmatched.items(), key=lambda item: -item[1]):
            self.stdout.write(f"  {name} ({count} sightings)")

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

    def load_sightings(self, path):
        birds = Bird.objects.all()
        if path:
            return Sightings(gbif.read_rows(path), birds)
        year = gbif.latest_year()
        self.stdout.write(f"Exporting {year} sightings from GBIF, usually 7-10 minutes")
        sql = f"""
            SELECT v_scientificname AS species, countrycode, level1gid, COUNT(*) AS n
            FROM occurrence
            WHERE datasetkey = '{gbif.EBIRD_DATASET}' AND "year" = {year}
                AND occurrencestatus = 'DETECTED'
            GROUP BY v_scientificname, countrycode, level1gid
        """
        with tempfile.TemporaryDirectory() as folder:
            export = gbif.export(sql, Path(folder) / "sightings.zip")
            return Sightings(gbif.read_rows(export), birds)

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
