"""Maps of where eBird users reported a bird, drawn as SVG from data stored by load_sightings."""

import json
import math
import struct
from collections.abc import Iterable
from functools import cache
from pathlib import Path

from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import cache_control
from django.views.decorators.gzip import gzip_page

from .models import Bird, SightingsMap

DATA = Path(__file__).parent / "data"
CELL = 1.5  # degrees
COLS, ROWS = 240, 120
SQUARE_COLS, SQUARE_ROWS = 720, 360  # the explore map's 0.5 degree grid, 3 by 3 to a cell

# The countries eBird puts in each region (ref/region/list/country/{code}, December 2026).
# lower48 is part of a country, so regions_of() handles it separately.
COUNTRIES = {
    "na": "AG AI BB BL BQ BS BZ CA CR CU DM DO GD GL GP GT HN HT JM KN KY LC MF MQ MS MX NI PA PM "
    "PR SV SX TC US VC VG VI",
    "ca": "BZ CR GT HN NI PA SV",
    "sa": "AR AW BO BR CL CO CW EC GF GY PE PY SR TT UY VE",
    "eu": "AD AL AT BA BE BG BY CH CZ DE DK EE ES FI FO FR GB GG GI GR HR HU IE IM IS IT JE LI LT "
    "LU LV MC MD ME MK MT NL NO PL PT RO RS SE SI SJ SK SM UA VA XK",
    "af": "AO BF BI BJ BW CD CF CG CI CM CV DJ DZ EG EH ER ET GA GH GM GN GQ GW KE LR LS LY MA ML "
    "MR MW MZ NA NE NG RW SD SL SN SO SS ST SZ TD TG TN TZ UG ZA ZM ZW",
    "as": "AE AF AM AZ BD BH BN BT CN CY GE HK ID IL IN IQ IR JO JP KG KH KP KR KW KZ LA LB LK MM "
    "MN MO MY NP OM PH PK PS QA SA SG SY TH TJ TL TM TR TW UZ VN YE",
    "aut": "AC AU CC CS CX HM NF",
}
COUNTRY_REGIONS = {
    country: [region for region, codes in COUNTRIES.items() if country in codes.split()]
    for country in " ".join(COUNTRIES.values()).split()
}
# Each region is one bit of a cell's mask, so don't reorder without reloading
REGION_BITS = {code: 1 << i for i, code in enumerate(["lower48", *COUNTRIES])}
ALASKA_AND_HAWAII = {"USA.2_1", "USA.12_1"}

# What each map shows: west, south, east, north
WINDOWS = {
    "world": (-180, -58, 180, 84),
    "lower48": (-126, 23.5, -66, 50.5),
    "na": (-170, 7, -52, 74),
    "ca": (-93.5, 6.5, -76.5, 19),
    "sa": (-93, -56, -34, 14),
    "eu": (-25, 34, 42, 72),
    "af": (-26, -36, 54, 38),
    "as": (25, -11, 147, 56),
    "aut": (110, -45, 156, -9),
}
PLACES = {
    "world": "worldwide",
    "lower48": "in the Lower 48",
    "na": "in North America",
    "ca": "in Central America",
    "sa": "in South America",
    "eu": "in Europe",
    "af": "in Africa",
    "as": "in Asia",
    "aut": "in Australia and its territories",
}

COLORS = ["#a9d3bb", "#6fb591", "#3d8f69", "#17603f"]  # under 10, 100, 1,000 sightings, and more
# Two bolder shades in the inset, where a square is barely a pixel
INSET_COLORS = ["#8cc4a5", "#2f7d5b", "#2f7d5b", "#2f7d5b"]
WIDTH, HEIGHT, WORLD_HEIGHT = 300, 200, 150
INSET_WIDTH, INSET_HEIGHT = 96, 48
CLOSEST = 26  # degrees of latitude; any closer and it is hard to tell where you are
CLOSEST_WORLD = 36  # further out than in a region, which already narrows down where you are
STRAYS, STRAYS_WORLD = 0.02, 0.01  # share of sightings on each side that may fall off the map

# Fewer sightings than this and a hidden bird's map would mislead more than it shows
HIDDEN_BELOW = 50


def regions_of(country: str, state: str) -> list[str]:
    """The regions, besides world, that a sighting belongs to."""
    regions = COUNTRY_REGIONS.get(country, [])
    if country == "US" and state.startswith("USA.") and state not in ALASKA_AND_HAWAII:
        return ["lower48", *regions]
    return regions


def cell_index(gy: int, gx: int) -> int:
    return min(gy + ROWS // 2, ROWS - 1) * COLS + (gx + COLS // 2) % COLS


def square_index(gy: int, gx: int) -> int:
    return (
        min(gy + SQUARE_ROWS // 2, SQUARE_ROWS - 1) * SQUARE_COLS
        + (gx + SQUARE_COLS // 2) % SQUARE_COLS
    )


def cell_of(square: int) -> int:
    """The index of the cell that a square is in."""
    return square // SQUARE_COLS // 3 * COLS + square % SQUARE_COLS // 3


def pack_squares(squares: dict[int, int]) -> str:
    """Pack {square index: sightings} into a JSON list for explore.js, which has the reverse.

    Each number is (steps from the previous square) * 16 + log2(sightings), rounded.
    """
    packed, previous = [], 0
    for index, count in sorted(squares.items()):
        packed.append((index - previous) * 16 + min(15, round(math.log2(count))))
        previous = index
    return json.dumps(packed, separators=(",", ":")) if packed else ""


def pack_cells(cells: Iterable[tuple[int, int, int]]) -> bytes:
    """Pack (cell index, sightings, region mask) into 4 bytes a cell, keeping only the shade."""
    return b"".join(
        struct.pack("<HBB", index, min(len(str(count)), len(COLORS)) - 1, mask)
        for index, count, mask in cells
    )


def unpack_cells(data: bytes) -> list[tuple[float, float, int, int]]:
    """(west, south, shade, region mask) for each cell."""
    return [
        ((index % COLS) * CELL - 180, (index // COLS) * CELL - 90, shade, mask)
        for index, shade, mask in struct.iter_unpack("<HBB", bytes(data))
    ]


def rounded(count: int) -> str:
    """A short count, like 950, 1.2K, 35K or 2.1M."""
    for size, unit in ((1_000_000, "M"), (1_000, "K")):
        # Just under a million is 1M, not 1000K
        if count >= size * 0.9995:
            value = count / size
            return (f"{value:.1f}".removesuffix(".0") if value < 9.95 else f"{value:.0f}") + unit
    return str(count)


def caption(sightings: SightingsMap, region_code: str, where: str = "") -> str:
    region = sightings.regions.get(region_code, {})
    count = region.get("n", 0)
    # The still map already shows where, and which region this counts, so it leaves out where
    if count == 0:
        text = f"No sightings {where or 'here'}"
    else:
        text = f"{rounded(count)} sighting{'' if count == 1 else 's'} per year {where}".rstrip()
    if region.get("hidden"):
        text += ". eBird hides some of this bird's locations to protect it."
    return text


def map_image(bird: Bird, region_code: str) -> dict[str, str] | None:
    """The sightings map as an entry for the image carousel; None if the bird has no data."""
    sightings = (
        SightingsMap.objects.filter(bird=bird)
        .defer("cells", "squares")
        .annotate(has_squares=~Q(squares=""))
        .first()
    )
    if sightings is None:
        return None
    if region_code not in WINDOWS:
        region_code = "world"
    region = sightings.regions.get(region_code, {})
    if region.get("hidden") and region.get("n", 0) < HIDDEN_BELOW:
        return {"hidden": "eBird hides this bird's locations to protect it."}
    text = caption(sightings, region_code)
    # For players who can't see the map
    top = f", most often in {region['place']}" if region.get("place") else ""
    image = {
        "url": reverse("sightings_map", args=[sightings.token, region_code]),
        "alt": f"Map of eBird sightings {PLACES[region_code]}{top}. {text}",
        "caption": text,
    }
    if sightings.has_squares:
        image["explore_url"] = reverse("explore_map", args=[sightings.token, region_code])
        image["explore_caption"] = caption(sightings, region_code, PLACES[region_code])
    return image


@cache
def land() -> str:
    """Country outlines in tenths of a degree, from Natural Earth's 1:50m map (public domain)."""
    return (DATA / "land.txt").read_text()


def middle(sightings: Iterable[tuple[float, int]], strays: float) -> tuple[float, float]:
    """The span of (position, shade) pairs without the outermost strays on each side."""
    weighted = [(position, 10**shade) for position, shade in sorted(sightings)]
    spare = sum(weight for _, weight in weighted) * strays

    def edge(ordered: Iterable[tuple[float, int]]) -> float:
        seen = 0
        for position, weight in ordered:
            seen += weight
            if seen > spare:
                break
        return position

    return edge(weighted), edge(reversed(weighted)) + CELL


def widest_gap(longitudes: Iterable[float]) -> float:
    """The middle of the widest stretch around the globe without any of these longitudes."""
    ordered = sorted(set(longitudes))
    following = [*ordered[1:], ordered[0] + 360]
    width, start = max((b - a, a) for a, b in zip(ordered, following))
    return start + width / 2


def fit(region_code: str, cells: list[tuple[float, float, int, int]]) -> dict[str, float]:
    """The part of the world to draw: the region, or closer in on where the bird is found there."""
    west, south, east, north = WINDOWS[region_code]
    world = whole_world = region_code == "world"
    # Regions and ranges can straddle the date line, so measure longitude from the region's middle,
    # or for the world from wherever splits the bird's range least
    left = widest_gap(x for x, *_ in cells) if world and cells else (west + east) / 2 - 180
    points = [
        ((x - left) % 360 + left, y, shade)
        for x, y, shade, mask in cells
        if world or mask & REGION_BITS[region_code]
    ]

    if points:
        strays = STRAYS_WORLD if world else STRAYS
        x1, x2 = middle(((x, shade) for x, _, shade in points), strays)
        if x1 + x2 > 360:
            points = [(x - 360, y, shade) for x, y, shade in points]
            x1, x2 = x1 - 360, x2 - 360
        y1, y2 = middle(((y, shade) for _, y, shade in points), strays)
        margin_x, margin_y = (max(2 * CELL, 0.15 * span) for span in (x2 - x1, y2 - y1))
        closest = CLOSEST_WORLD if world else CLOSEST
        margin_y = max(margin_y, (closest - (y2 - y1)) / 2)
        x1, x2, y1, y2 = x1 - margin_x, x2 + margin_x, y1 - margin_y, y2 + margin_y
        # Not worth it for a bird found across most of the region
        if (x2 - x1) * (y2 - y1) < 0.6 * (east - west) * (north - south):
            west, south, east, north = x1, y1, x2, y2
            whole_world = False

    def frame() -> dict[str, float]:
        """Pad the window to the picture's shape, at the scale that suits its latitude."""
        height = WORLD_HEIGHT if whole_world else HEIGHT
        squash = 0.79 if whole_world else math.cos(math.radians((south + north) / 2))
        scale = min(WIDTH / ((east - west) * squash), height / (north - south))
        spare_x = (WIDTH / scale / squash - (east - west)) / 2
        spare_y = (height / scale - (north - south)) / 2
        # Slide away from the poles rather than show what is beyond them
        beyond = max(north + spare_y - 90, 0) + min(south - spare_y + 90, 0) if world else 0
        return {
            "west": west - spare_x,
            "north": north + spare_y - beyond,
            "east": east + spare_x,
            "south": south - spare_y - beyond,
            "scale_x": scale * squash,
            "scale_y": scale,
            "height": height,
        }

    view = frame()
    _, bottom, _, top = WINDOWS["world"]
    if world and (
        view["north"] - view["south"] > top - bottom or view["east"] - view["west"] > 360
    ):
        # The bird is too widespread to gain anything
        west, south, east, north = WINDOWS["world"]
        whole_world = True
        view = frame()
    if points and not any(
        view["west"] <= x <= view["east"] - CELL and view["south"] <= y <= view["north"] - CELL
        for x, y, _ in points
    ):
        west = min(west, *(x - CELL for x, *_ in points))
        east = max(east, *(x + 2 * CELL for x, *_ in points))
        south = min(south, *(y - CELL for _, y, _ in points))
        north = max(north, *(y + 2 * CELL for _, y, _ in points))
        view = frame()
    if whole_world:
        return view

    # Put the world inset in the corner where it covers the fewest sightings
    def covered(corner: tuple[int, int]) -> int:
        return sum(
            corner[0] - CELL * view["scale_x"]
            < (x - view["west"]) * view["scale_x"]
            < corner[0] + INSET_WIDTH
            and corner[1]
            < (view["north"] - y) * view["scale_y"]
            < corner[1] + INSET_HEIGHT + CELL * view["scale_y"]
            for x, y, _ in points
        )

    right, bottom = WIDTH - INSET_WIDTH, HEIGHT - INSET_HEIGHT
    x, y = min([(0, bottom), (right, bottom), (0, 0), (right, 0)], key=covered)
    return {**view, "inset_x": x, "inset_y": y}


@gzip_page  # ty: ignore[invalid-argument-type]
@cache_control(public=True, max_age=60 * 60 * 24)
def sightings_map(request, token, region_code) -> HttpResponse:
    if region_code not in WINDOWS:
        raise Http404("Region not found")
    cells = unpack_cells(get_object_or_404(SightingsMap, token=token).cells)
    side = round(CELL * 10)
    shades = [
        {
            "color": COLORS[i],
            "inset_color": INSET_COLORS[i],
            "path": "".join(
                f"M{round(x * 10)} {round(-y * 10)}h{side}v-{side}h-{side}z"
                for x, y, shade, _ in cells
                if shade == i
            ),
        }
        for i in range(len(COLORS))
    ]
    view = fit(region_code, cells)
    west, north = round(view["west"] * 10), round(view["north"] * 10)
    context = {
        "land": land(),
        "shades": shades,
        "view": view,
        "width": WIDTH,
        "height": view["height"],
        "shift_x": -west,
        "shift_y": north,
        # Draw the world again on whichever side of the date line the view reaches
        "copies": [0]
        + ([-3600] if view["west"] < -180 else [])
        + ([3600] if view["east"] > 180 else []),
        # The part of the world shown, outlined in the inset
        "box": {
            "x": west,
            "y": -north,
            "width": round((view["east"] - view["west"]) * 10),
            "height": round((view["north"] - view["south"]) * 10),
        },
    }
    return render(request, "birdle/sightings_map.svg", context, content_type="image/svg+xml")


@gzip_page  # ty: ignore[invalid-argument-type]
@cache_control(public=True, max_age=60 * 60 * 24)
def explore_map(request, token, region_code) -> JsonResponse:
    """What explore.js draws: all the bird's squares, and the still map's view to start from."""
    if region_code not in WINDOWS:
        raise Http404("Region not found")
    sightings = get_object_or_404(SightingsMap.objects.exclude(squares=""), token=token)
    view = fit(region_code, unpack_cells(sightings.cells))
    return JsonResponse(
        {
            "view": [round(view[side], 2) for side in ("west", "south", "east", "north")],
            "squares": json.loads(sightings.squares),
        },
        json_dumps_params={"separators": (",", ":")},
    )
