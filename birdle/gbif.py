"""eBird sightings from GBIF, which republishes the eBird dataset about once a year (CC BY 4.0)."""

import csv
import io
import os
import time
import zipfile
from collections.abc import Iterator
from itertools import islice
from pathlib import Path

import requests

API = "https://api.gbif.org/v1/occurrence/"
EBIRD_DATASET = "4fa7b334-ce0d-4e88-aaae-2e0c138d049e"
MIN_ROWS = 10_000  # any real export is far bigger; fewer means the query went wrong
POLL_SECONDS = 20
MAX_WAIT_SECONDS = 2 * 60 * 60
FAILED = {"FAILED", "CANCELLED", "KILLED", "FILE_ERASED", "SUSPENDED"}


class GbifError(Exception):
    pass


def latest_year() -> int:
    """The newest year the eBird dataset covers."""
    params = {"datasetKey": EBIRD_DATASET, "limit": 0, "facet": "year", "facetLimit": 1000}
    try:
        response = requests.get(API + "search", params=params, timeout=60)
        response.raise_for_status()
        return max(int(count["name"]) for count in response.json()["facets"][0]["counts"])
    except (requests.RequestException, LookupError, ValueError) as error:
        raise GbifError(f"Could not find the latest year: {error}") from error


def export(sql: str, dest: Path) -> Path:
    """Run a SQL download (usually 7-10 minutes) and save its zip to dest.

    Two traps: "year" must be quoted, and sightings are occurrencestatus = 'DETECTED'
    ('PRESENT' silently matches nothing).
    """
    user, password = os.getenv("GBIF_USER"), os.getenv("GBIF_PASSWORD")
    if not user or not password:
        raise GbifError("GBIF_USER and GBIF_PASSWORD must be set")
    # Only a complete, checked file ever appears at dest
    partial = dest.with_name(dest.name + ".part")
    try:
        response = requests.post(
            API + "download/request",
            json={"sendNotification": False, "format": "SQL_TSV_ZIP", "sql": sql},
            auth=(user, password),
            timeout=60,
        )
        if response.status_code != 201:
            raise GbifError(f"Export refused ({response.status_code}): {response.text[:500]}")
        link = _wait_for(response.text.strip().strip('"'))
        with requests.get(link, stream=True, timeout=60) as download:
            download.raise_for_status()
            with partial.open("wb") as file:
                for chunk in download.iter_content(1 << 20):
                    file.write(chunk)
        rows = sum(1 for _ in islice(read_rows(partial), MIN_ROWS))
        if rows < MIN_ROWS:
            raise GbifError(f"Export has only {rows} rows, so something is wrong with it")
        return partial.replace(dest)
    except requests.RequestException as error:
        raise GbifError(f"Export failed: {error}") from error
    finally:
        partial.unlink(missing_ok=True)


def _wait_for(key: str) -> str:
    """Poll a download until it is ready and return its link."""
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    while time.monotonic() < deadline:
        try:
            response = requests.get(API + f"download/{key}", timeout=60)
            response.raise_for_status()
            download = response.json()
        except requests.RequestException:
            download = {}  # a blip; the export carries on without us
        if download.get("status") == "SUCCEEDED":
            return download["downloadLink"]
        if download.get("status") in FAILED:
            raise GbifError(f"Export {key} ended as {download['status']}")
        time.sleep(POLL_SECONDS)
    raise GbifError(f"Export {key} was not ready after {MAX_WAIT_SECONDS // 60} minutes")


def read_rows(path: Path) -> Iterator[dict[str, str]]:
    """Stream the rows of an export without unpacking it. Every value is a string."""
    try:
        with zipfile.ZipFile(path) as archive, archive.open(archive.namelist()[0]) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            # Bird names contain bare quote marks
            yield from csv.DictReader(text, delimiter="\t", quoting=csv.QUOTE_NONE)
    except (zipfile.BadZipFile, IndexError) as error:
        raise GbifError(f"{path} is not a readable export: {error}") from error
