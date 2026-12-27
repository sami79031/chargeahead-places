"""The monthly job: OpenStreetMap country files -> cells of places near chargers.

    python build_cells.py --out OUT_DIR COUNTRY.osm.pbf [MORE.osm.pbf ...]
    python build_cells.py --out OUT_DIR --download [bulgaria,romania]

or in parts, one country at a time (the monthly Action, one runner each):

    python build_cells.py --part bulgaria.places.gz --download bulgaria
    python build_cells.py --out OUT_DIR --merge *.places.gz

Every country goes into one set of 0.2 degree cells, the same grid as the
price cells (the backend's `priceCellKey`). The job writes OUT_DIR/<key>.json
for each cell that has a place, and OUT_DIR/index.json listing them; see
README.md for the contract. OUT_DIR is replaced only when every country was
read and every file written: a failed run publishes nothing. Nor does a run
that found no place, or fewer than 80% of the places last published (unless
--force: a deliberate drop). A merge also checks each country on its own, so
a small one can't go missing behind the big ones.
"""
import argparse
import collections
import datetime
import gzip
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

# The United States by Geofabrik's regions: one file of it all is 12 GB. The
# Pacific is Alaska and Hawaii; Puerto Rico is in none of them.
US = ("us-midwest", "us-northeast", "us-pacific", "us-south", "us-west")

# The countries published, by Geofabrik's names: all it has under europe/ (its
# "georgia" is the country; the state is in us-south), and the US.
COUNTRIES = (
    "albania", "andorra", "austria", "azores", "belarus", "belgium", "bosnia-herzegovina",
    "bulgaria", "croatia", "cyprus", "czech-republic", "denmark", "estonia", "faroe-islands",
    "finland", "france", "georgia", "germany", "great-britain", "greece", "guernsey-jersey",
    "hungary", "iceland", "ireland-and-northern-ireland", "isle-of-man", "italy", "kosovo",
    "latvia", "liechtenstein", "lithuania", "luxembourg", "macedonia", "malta", "moldova",
    "monaco", "montenegro", "netherlands", "norway", "poland", "portugal", "romania", "serbia",
    "slovakia", "slovenia", "spain", "sweden", "switzerland", "turkey", "ukraine",
    *US,
)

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
GEOFABRIK = "https://download.geofabrik.de/{}/{}-latest.osm.pbf"

# A run may publish no fewer places than this share of the last published count:
# a file cut short or a tag renamed upstream reads fine but finds too little.
KEEP_AT_LEAST = 0.8

# How often a download is tried: with this many countries one is bound to fail
# now and then, and one missing country publishes nothing.
DOWNLOAD_TRIES = 3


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


def add(places, found):
    """Puts `found` ((type, id), place) in `places`, by id.

    Neighbouring country files overlap at the border: a place in two counts once.
    """
    for osm_id, place in found:
        seen = places.get(osm_id)
        # The same either way round, whichever file came first.
        places[osm_id] = place if seen is None else min(seen, place, key=sort_key)


def in_cells(places):
    """The places by cell key, each cell's in a fixed order."""
    cells = collections.defaultdict(list)
    for place in places.values():
        cells[cell_key(place[1], place[2])].append(place)
    for cell in cells.values():
        cell.sort(key=sort_key)
    return dict(cells)


def build(sources):
    """All the sources' places, by cell key."""
    places = {}
    for source in sources:
        add(places, read(source))
    return in_cells(places)


def country_of(source):
    """The country a file is of: "bulgaria" for .../bulgaria-latest.osm.pbf."""
    return pathlib.Path(source).name.split(".")[0].removesuffix("-latest")


def write_part(path, country, found):
    """Writes one country's places, for merge(). Returns how many."""
    places = [[kind, osm_id, place] for (kind, osm_id), place in found]
    with gzip.open(path, "wt", encoding="utf-8") as part:
        json.dump({"country": country, "places": places}, part,
                  ensure_ascii=False, separators=(",", ":"))
    return len(places)


def merge(parts):
    """The parts' places by cell key, and how many places each country's file had."""
    places, countries = {}, {}
    for path in parts:
        with gzip.open(path, "rt", encoding="utf-8") as part:
            content = json.load(part)
        if content["country"] in countries:
            raise ValueError(f"two parts for {content['country']}")
        countries[content["country"]] = len(content["places"])
        add(places, (((kind, osm_id), place) for kind, osm_id, place in content["places"]))
    return in_cells(places), countries


def count(cells):
    return sum(len(places) for places in cells.values())


def last_index(out_dir):
    """The last published index.json; empty before there was one."""
    try:
        return json.loads((pathlib.Path(out_dir) / "index.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def last_count(out_dir):
    """The places the last published index.json counted; None before there was a count."""
    places = last_index(out_dir).get("places")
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


def check_countries(countries, expected, out_dir, force):
    """Raises TooFewPlaces for a country missing, empty, or below KEEP_AT_LEAST.

    Each is held against its own count in the last index (none yet: no floor).
    --force lets a drop through, never a country that is missing or empty.
    """
    missing = [c for c in expected if not countries.get(c)]
    if missing:
        raise TooFewPlaces(f"no places for {', '.join(missing)}: nothing published")
    last = last_index(out_dir).get("countries") or {}
    dropped = [f"{c} ({countries[c]} of {last[c]})" for c in expected
               if countries[c] < last.get(c, 0) * KEEP_AT_LEAST]
    if dropped and not force:
        raise TooFewPlaces(
            f"fewer than {KEEP_AT_LEAST:.0%} of the places last published for "
            f"{', '.join(dropped)}: nothing published (--force publishes a deliberate drop)")


def write_json(path, value):
    """Sorted keys, no spaces, UTF-8 as is: the same value is the same bytes."""
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    encoding="utf-8")


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def publish(cells, out_dir, built_at, countries=None):
    """Writes the cells into a new folder beside `out_dir`, then puts it in its place."""
    out = pathlib.Path(out_dir)
    out.parent.mkdir(parents=True, exist_ok=True)
    new = pathlib.Path(tempfile.mkdtemp(prefix=f".{out.name}.new-", dir=out.parent))
    try:
        os.chmod(new, 0o755)
        for key, places in cells.items():
            write_json(new / f"{key}.json", {"key": key, "places": places})
        index = {"builtAt": built_at, "cells": sorted(cells), "places": count(cells)}
        if countries:
            index["countries"] = countries
        write_json(new / "index.json", index)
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
    return GEOFABRIK.format("north-america" if country in US else "europe", country)


def download(country, work_dir):
    """Geofabrik's latest file for `country`, into `work_dir`."""
    path = os.path.join(work_dir, f"{country}-latest.osm.pbf")
    request = urllib.request.Request(download_url(country),
                                     headers={"User-Agent": "amenity-cells-job"})
    for attempt in range(1, DOWNLOAD_TRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as answer, \
                    open(path + ".part", "wb") as f:
                shutil.copyfileobj(answer, f, length=1 << 20)
                expected = answer.headers.get("Content-Length")
                # A connection closed early reads as the end of the file.
                if expected and f.tell() != int(expected):
                    raise OSError(f"{f.tell()} of {expected} bytes")
            break
        except OSError as problem:
            print(f"{country}: download {attempt} failed: {problem}", file=sys.stderr)
            if attempt == DOWNLOAD_TRIES:
                raise
            time.sleep(30 * attempt)
    os.rename(path + ".part", path)
    return path


def summary(cells):
    counts = collections.Counter(p[0] for places in cells.values() for p in places)
    return (f"places: {sum(counts.values())} {dict(sorted(counts.items()))} | "
            f"cells: {len(cells)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", help="the folder the cells go in")
    parser.add_argument("--part", help="write one country's places to this file, for --merge")
    parser.add_argument("--merge", action="store_true",
                        help="the files given are parts, one for each of --countries")
    parser.add_argument("--countries", default=",".join(COUNTRIES),
                        help="the countries a merge must have (default: all published)")
    parser.add_argument("--list-countries", action="store_true",
                        help="print the countries published, as JSON")
    parser.add_argument("--download", nargs="?", const=",".join(COUNTRIES),
                        help="countries to download from Geofabrik, comma-separated "
                             "(default: all published)")
    parser.add_argument("--work-dir", help="where downloads and shrunk files go "
                                           "(default: a temporary folder, removed after)")
    parser.add_argument("--force", action="store_true",
                        help=f"publish even with fewer than {KEEP_AT_LEAST * 100:.0f}%% of the places "
                             "last published (never with none)")
    parser.add_argument("sources", nargs="*", help="country .osm.pbf files, or parts")
    args = parser.parse_args(argv)
    if args.list_countries:
        print(json.dumps(COUNTRIES))
        return 0
    if bool(args.out) == bool(args.part):
        parser.error("give --out or --part")
    if args.merge and (args.part or args.download or not args.sources):
        parser.error("--merge takes part files and --out")
    if not args.sources and not args.download:
        parser.error("give country files or --download")
    if args.sources and args.download:
        parser.error("give country files or --download, not both")

    started = time.monotonic()
    if args.merge:
        cells, countries = merge(args.sources)
        expected = [c.strip() for c in args.countries.split(",") if c.strip()]
        check_countries(countries, expected, args.out, args.force)
        check_enough(cells, args.out, args.force)
        publish(cells, args.out, now(), countries)
        print(f"{summary(cells)} | {time.monotonic() - started:.0f} s", file=sys.stderr)
        return 0
    with tempfile.TemporaryDirectory() as temporary:
        work = args.work_dir or temporary
        os.makedirs(work, exist_ok=True)
        if args.download:
            sources = [download(c.strip(), work) for c in args.download.split(",") if c.strip()]
        else:
            sources = args.sources
        if args.part:
            if len(sources) != 1:
                parser.error("--part takes one country")
            downloaded = time.monotonic()
            country = country_of(sources[0])
            total = write_part(args.part, country, read(shrink(sources[0], work)))
            print(f"{country}: {total} places | download {downloaded - started:.0f} s, "
                  f"read {time.monotonic() - downloaded:.0f} s", file=sys.stderr)
            return 0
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
