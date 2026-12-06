"""The monthly job: OpenStreetMap country files -> cells of places near chargers.

    python build_cells.py --out OUT_DIR COUNTRY.osm.pbf [MORE.osm.pbf ...]
    python build_cells.py --out OUT_DIR --download [bulgaria,romania,turkey,greece]

Every country goes into one set of 0.2 degree cells, the same grid as the
price cells (the backend's `priceCellKey`). The job writes OUT_DIR/<key>.json
for each cell that has a place, and OUT_DIR/index.json listing them; see
README.md for the contract. OUT_DIR is replaced only when every country was
read and every file written: a failed run publishes nothing. Nor does a run
that found no place, or fewer than 80% of the places last published (unless
--force: a deliberate drop).
"""
import argparse
import collections
import datetime
import json
import math
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

import osmium

# The countries --download takes when given no list.
COUNTRIES = ("bulgaria", "romania", "turkey", "greece")

# OSM key -> value -> kind. Nothing else is kept.
KINDS = {
    "amenity": {
        "restaurant": "food", "fast_food": "food", "pub": "food", "bar": "food",
        "food_court": "food", "biergarten": "food",
        "cafe": "coffee",
        "toilets": "toilets",
    },
    "shop": {"supermarket": "shop", "convenience": "shop", "mall": "shop", "bakery": "shop"},
    "tourism": {"hotel": "hotel", "motel": "hotel", "guest_house": "hotel", "hostel": "hotel"},
}

# OSM `cuisine` value -> the word a food place carries. The app has a
# translation for each word; any other cuisine is left out.
CUISINES = {
    "pizza": "pizza", "italian_pizza": "pizza",
    "burger": "burger",
    "kebab": "kebab", "doner": "kebab", "döner": "kebab", "shawarma": "kebab", "gyros": "kebab",
    "italian": "italian", "pasta": "italian",
    "barbecue": "grill", "bbq": "grill", "grill": "grill", "steak_house": "grill",
    "sandwich": "sandwich",
    "chinese": "asian", "asian": "asian", "japanese": "asian", "thai": "asian",
    "vietnamese": "asian", "korean": "asian",
    "sushi": "sushi",
    "fish": "fish", "seafood": "fish", "fish_and_chips": "fish",
    "chicken": "chicken", "fried_chicken": "chicken",
    "regional": "local", "local": "local", "balkan": "local", "bulgarian": "local",
    "romanian": "local", "turkish": "local", "greek": "local", "serbian": "local",
}

# The app's languages: only these `name:<lang>` tags are kept.
LANGUAGES = ("en", "bg", "de", "es", "fr", "ro", "tr")

CELL = 0.2
DECIMALS = 5
GEOFABRIK = "https://download.geofabrik.de/europe/{}-latest.osm.pbf"

# A run may publish no fewer places than this share of the last published count:
# a file cut short or a tag renamed upstream reads fine but finds too little.
KEEP_AT_LEAST = 0.8


class TooFewPlaces(Exception):
    """The run read fine but found too few places to publish."""


def kind_of(tags):
    """The kind of a place with these tags, or None when it is none of ours."""
    for key, values in KINDS.items():
        kind = values.get(tags.get(key, ""))
        if kind:
            return kind
    return None


def cuisine_of(tags):
    """The first of the place's cuisines we have a word for, or None."""
    for value in tags.get("cuisine", "").replace(",", ";").split(";"):
        word = CUISINES.get(value.strip().lower())
        if word:
            return word
    return None


def cell_key(lat, lon):
    """The cell a position is in: the same double division as `priceCellKey`."""
    return f"{math.floor(lat / CELL)}_{math.floor(lon / CELL)}"


def names_of(tags, name):
    """The place's name in the app's languages, leaving out those equal to `name`."""
    names = {}
    for language in LANGUAGES:
        translated = tags.get(f"name:{language}")
        if translated and translated != name:
            names[language] = translated
    return names


def position(o):
    """A node's position; a way's is the middle of its nodes' bounding box."""
    if o.is_node():
        return (o.lat, o.lon) if o.location.valid() else None
    points = [(n.lat, n.lon) for n in o.nodes if n.location.valid()]
    if not points:
        return None
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    return (min(lats) + max(lats)) / 2, (min(lons) + max(lons)) / 2


def read(source):
    """Yields ((type, id), place) for each node and way of our kinds in `source`.

    A place is [kind, lat, lon, name or None, {lang: name}], and for a food place
    whose cuisine we know, that word last. Relations are left out.
    """
    reader = (osmium.FileProcessor(source, osmium.osm.NODE | osmium.osm.WAY)
              .with_locations()
              .with_filter(osmium.filter.KeyFilter(*KINDS)))
    for o in reader:
        tags = {t.k: t.v for t in o.tags}
        kind = kind_of(tags)
        if not kind:
            continue
        where = position(o)
        if not where:
            continue
        name = tags.get("name") or None
        place = [kind, round(where[0], DECIMALS), round(where[1], DECIMALS), name,
                 names_of(tags, name)]
        cuisine = cuisine_of(tags) if kind == "food" else None
        if cuisine:
            place.append(cuisine)
        yield ("n" if o.is_node() else "w", o.id), place


def sort_key(place):
    kind, lat, lon, name, names = place[:5]
    return (kind, lat, lon, name or "", json.dumps(names, ensure_ascii=False, sort_keys=True),
            place[5] if len(place) > 5 else "")


def build(sources):
    """All the sources' places, by cell key, each cell's places in a fixed order.

    Neighbouring country files overlap at the border: a place in two counts once.
    """
    places = {}
    for source in sources:
        for osm_id, place in read(source):
            seen = places.get(osm_id)
            # The same either way round, whichever file came first.
            places[osm_id] = place if seen is None else min(seen, place, key=sort_key)
    cells = collections.defaultdict(list)
    for place in places.values():
        cells[cell_key(place[1], place[2])].append(place)
    for cell in cells.values():
        cell.sort(key=sort_key)
    return dict(cells)


def count(cells):
    return sum(len(places) for places in cells.values())


def last_count(out_dir):
    """The places the last published index.json counted; None before there was a count."""
    try:
        index = json.loads((pathlib.Path(out_dir) / "index.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    places = index.get("places")
    return places if isinstance(places, int) else None


def check_enough(cells, out_dir, force):
    """Raises TooFewPlaces for a run with no place, or a drop below KEEP_AT_LEAST.

    --force lets a drop through (a country taken out on purpose), never an empty run.
    """
    total = count(cells)
    if total == 0:
        raise TooFewPlaces("no places found: nothing published")
    last = last_count(out_dir)
    if not force and last and total < last * KEEP_AT_LEAST:
        raise TooFewPlaces(
            f"{total} places, fewer than {KEEP_AT_LEAST:.0%} of the {last} last published: "
            "nothing published (--force publishes a deliberate drop)")


def write_json(path, value):
    """Sorted keys, no spaces, UTF-8 as is: the same value is the same bytes."""
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    encoding="utf-8")


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def publish(cells, out_dir, built_at):
    """Writes the cells into a new folder beside `out_dir`, then puts it in its place."""
    out = pathlib.Path(out_dir)
    out.parent.mkdir(parents=True, exist_ok=True)
    new = pathlib.Path(tempfile.mkdtemp(prefix=f".{out.name}.new-", dir=out.parent))
    try:
        os.chmod(new, 0o755)
        for key, places in cells.items():
            write_json(new / f"{key}.json", {"key": key, "places": places})
        write_json(new / "index.json",
                   {"builtAt": built_at, "cells": sorted(cells), "places": count(cells)})
    except BaseException:
        shutil.rmtree(new, ignore_errors=True)
        raise
    old = new.with_name(new.name.replace(".new-", ".old-"))
    if out.exists():
        os.rename(out, old)
    try:
        os.rename(new, out)
    except BaseException:
        if old.exists():
            os.rename(old, out)
        shutil.rmtree(new, ignore_errors=True)
        raise
    shutil.rmtree(old, ignore_errors=True)


def filter_expressions():
    return [f"nw/{key}={','.join(values)}" for key, values in KINDS.items()]


def shrink(source, work_dir):
    """A smaller copy of `source` with only our places, when `osmium` is installed.

    Optional: without the command the whole file is read, which is slower.
    """
    command = shutil.which("osmium")
    if not command:
        return source
    # Unique: two inputs of the same name from different folders must not collide.
    stem = pathlib.Path(source).name.split(".")[0]
    handle, out = tempfile.mkstemp(dir=work_dir, prefix=f"{stem}-", suffix=".amenities.osm.pbf")
    os.close(handle)
    subprocess.run([command, "tags-filter", source, *filter_expressions(), "-o", out,
                    "--overwrite"], check=True)
    return out


def download_url(country):
    return GEOFABRIK.format(country)


def download(country, work_dir):
    """Geofabrik's latest file for `country`, into `work_dir`."""
    path = os.path.join(work_dir, f"{country}-latest.osm.pbf")
    request = urllib.request.Request(download_url(country),
                                     headers={"User-Agent": "amenity-cells-job"})
    with urllib.request.urlopen(request, timeout=60) as answer, open(path + ".part", "wb") as f:
        shutil.copyfileobj(answer, f, length=1 << 20)
    os.rename(path + ".part", path)
    return path


def summary(cells):
    counts = collections.Counter(p[0] for places in cells.values() for p in places)
    return (f"places: {sum(counts.values())} {dict(sorted(counts.items()))} | "
            f"cells: {len(cells)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", required=True, help="the folder the cells go in")
    parser.add_argument("--download", nargs="?", const=",".join(COUNTRIES),
                        help="countries to download from Geofabrik, comma-separated "
                             f"(default {','.join(COUNTRIES)})")
    parser.add_argument("--work-dir", help="where downloads and shrunk files go "
                                           "(default: a temporary folder, removed after)")
    parser.add_argument("--force", action="store_true",
                        help=f"publish even with fewer than {KEEP_AT_LEAST * 100:.0f}%% of the places "
                             "last published (never with none)")
    parser.add_argument("sources", nargs="*", help="country .osm.pbf files")
    args = parser.parse_args(argv)
    if not args.sources and not args.download:
        parser.error("give country files or --download")
    if args.sources and args.download:
        parser.error("give country files or --download, not both")

    started = time.monotonic()
    with tempfile.TemporaryDirectory() as temporary:
        work = args.work_dir or temporary
        os.makedirs(work, exist_ok=True)
        if args.download:
            sources = [download(c.strip(), work) for c in args.download.split(",") if c.strip()]
        else:
            sources = args.sources
        cells = build([shrink(source, work) for source in sources])
        check_enough(cells, args.out, args.force)
        publish(cells, args.out, now())
    print(f"{summary(cells)} | {time.monotonic() - started:.0f} s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except TooFewPlaces as refused:
        sys.exit(f"build_cells: {refused}")
