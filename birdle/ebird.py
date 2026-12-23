"""eBird API client."""

import re

import requests


class EbirdError(Exception):
    pass


TAXONOMY_URL = "https://api.ebird.org/v2/ref/taxonomy/ebird"


def fetch_taxonomy() -> list[dict]:
    """Every species in the current eBird taxonomy. Public endpoint, no key required."""
    try:
        response = requests.get(TAXONOMY_URL, params={"fmt": "json", "cat": "species"}, timeout=60)
    except requests.RequestException as exc:
        raise EbirdError(f"Couldn't reach eBird: {exc}") from exc
    if response.status_code != 200:
        raise EbirdError(f"eBird returned HTTP {response.status_code}.")
    return response.json()


def strip_bird_name(text, bird):
    """Remove the bird's common or scientific name from scraped image text.

    eBird alt text sometimes embeds the species name ("Adult - Western Marsh Harrier - Jane"),
    which would give the answer away. Hyphens and spaces are treated as equivalent since
    eBird has dropped hyphens from many names.
    """
    if not text:
        return text
    for name in (bird.name, bird.scientific_name):
        pattern = r"[\s-]+".join(re.escape(part) for part in re.split(r"[\s-]+", name))
        text = re.sub(rf"\s*-?\s*{pattern}\s*-?\s*", " - ", text, flags=re.IGNORECASE)
    # Subspecies-group labels like "Adult (Balicassiao)" reuse part of the name.
    normalized = re.sub(r"[\s-]+", " ", bird.name.lower())
    text = re.sub(
        r"\s*\(([^)]*)\)",
        lambda m: "" if re.sub(r"[\s-]+", " ", m[1].lower()) in normalized else m[0],
        text,
    )
    return text.strip(" -")
