from django.core.management.base import BaseCommand
from django.db import transaction

from birdle import ebird
from birdle.models import Bird, Image

# When a species is split, its games and photos normally follow its scientific name. For these,
# most players knew the American bird, so that one inherits them: {new code: old code}
SUCCESSORS = {"yelwar1": "yelwar", "amhgul1": "hergul", "whimbr3": "whimbr"}


class Command(BaseCommand):
    help = "Sync bird names and taxonomy from the current eBird taxonomy"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Print changes, save nothing")

    def handle(self, *args, **options):
        with transaction.atomic():
            self.sync()
            if options["dry_run"]:
                transaction.set_rollback(True)
                self.stdout.write("Dry run: nothing was saved")

    def sync(self):
        taxonomy = {row["speciesCode"]: row for row in ebird.fetch_taxonomy()}
        birds = {bird.species_code: bird for bird in Bird.objects.all()}

        # Splits and lumps can give a species a new code while keeping its name;
        # re-key those birds rather than creating a twin with the same name.
        retired = {code: bird for code, bird in birds.items() if code not in taxonomy}
        chosen = {new: retired[old] for new, old in SUCCESSORS.items() if old in retired}
        others = [bird for code, bird in retired.items() if code not in SUCCESSORS.values()]
        retired_by_name = {bird.name: bird for bird in others}
        retired_by_sci = {bird.scientific_name: bird for bird in others}

        renamed = created = rekeyed = 0
        with transaction.atomic():
            for code, row in taxonomy.items():
                match = (
                    chosen.get(code)
                    or retired_by_name.get(row["comName"])
                    or retired_by_sci.get(row["sciName"])
                )
                if code not in birds and match is not None and match.species_code in retired:
                    bird = match
                    self.stdout.write(f"{bird.name}: {bird.species_code} -> {code}")
                    del retired[bird.species_code]
                    bird.species_code = code
                    bird.url = f"https://ebird.org/species/{code}"
                    birds[code] = bird
                    bird.save(update_fields=["species_code", "url"])
                    rekeyed += 1
                fields = {
                    "name": row["comName"],
                    "scientific_name": row["sciName"],
                    "order": row["order"],
                    "family": f"{row['familySciName']} ({row['familyComName']})",
                    "genus": row["sciName"].split(" ")[0],
                }
                bird = birds.get(code)
                if bird is None:
                    Bird.objects.create(
                        species_code=code, url=f"https://ebird.org/species/{code}", **fields
                    )
                    created += 1
                    continue
                changed = {k: v for k, v in fields.items() if getattr(bird, k) != v}
                if not changed:
                    continue
                if "name" in changed:
                    self.stdout.write(f"{bird.name} -> {changed['name']}")
                    renamed += 1
                for k, v in changed.items():
                    setattr(bird, k, v)
                bird.save()

        self.clean_images()
        for code, bird in sorted(retired.items()):
            self.stdout.write(self.style.WARNING(f"{code} ({bird.name}) not in taxonomy"))
        self.stdout.write(
            self.style.SUCCESS(
                f"{renamed} renamed, {rekeyed} re-keyed, {created} created, "
                f"{len(retired)} missing from taxonomy"
            )
        )

    def clean_images(self):
        """Strip current names from cached image labels and credits."""
        for image in Image.objects.exclude(label="Range").select_related("bird"):
            label = ebird.strip_bird_name(image.label, image.bird)
            photographer = ebird.strip_bird_name(image.photographer, image.bird)
            if (label, photographer) != (image.label, image.photographer):
                image.label, image.photographer = label, photographer
                image.save(update_fields=["label", "photographer"])
