# What's near a charger: places from OpenStreetMap for ChargeAhead

`build_cells.py` turns OpenStreetMap country files into small JSON files, one per
0.2° by 0.2° cell, listing the places a driver may want while charging: food,
coffee, shops, hotels and toilets. The backend reads the cells around a charger
and keeps the places within walking distance. Nothing here calls a paid API.

## What it keeps

Nodes and ways (relations are left out) with one of these tags:

| kind      | tag                                                                        |
|-----------|----------------------------------------------------------------------------|
| `food`    | `amenity` = restaurant, fast_food, pub, bar, food_court, biergarten        |
| `coffee`  | `amenity` = cafe                                                           |
| `shop`    | `shop` = supermarket, convenience, mall, bakery                            |
| `hotel`   | `tourism` = hotel, motel, guest_house, hostel                              |
| `toilets` | `amenity` = toilets                                                        |

A way's position is the middle of its nodes' bounding box. A place in two country
files (they overlap at the borders) counts once.

## The contract (the backend reads this: change both together)

- **Cell key:** `f"{math.floor(lat / 0.2)}_{math.floor(lon / 0.2)}"`, the same
  double division as the backend's `areaCellKey` (ChargeAhead's `backend/lib/src/core/area_cell_key.dart`),
  so a point on an edge, or a division such as 23.4 / 0.2 = 116.99999999999999,
  lands in the same cell on both sides.
- **One file per cell that has a place,** `OUT_DIR/<key>.json`:

  ```json
  {"key":"213_116","places":[["coffee",42.71,23.33,null,{}],["food",42.70001,23.32001,"Хаджидраганов",{"en":"Hadjidraganov"}]]}
  ```

  Each place is `[kind, lat, lon, name or null, {lang: name}]`: lat and lon rounded
  to 5 decimals; the map holds only `name:<lang>` for the app's languages (en, bg,
  de, es, fr, ro, tr), leaving out one that is the same as `name` (`{}` when none).
  A food place whose `cuisine` tag has a value we know carries one word more,
  last: `["food",42.1,23.1,"McDonald's",{},"burger"]`. The words are `CUISINES`'
  values (pizza, burger, kebab, italian, grill, sandwich, asian, sushi, fish,
  chicken, local); the first of the tag's values that maps is taken, and any
  other cuisine is left out. The app has a translation for each word, so a new
  word needs the app first.
- **Stable bytes:** places are sorted (kind, lat, lon, name, names, cuisine) and the JSON is
  written with sorted keys, no spaces and UTF-8 as is. A cell file carries no
  date, so the same data gives the same file, and a cell that didn't change is the
  same file next month.
- **`OUT_DIR/index.json`:** `{"builtAt": "<UTC ISO time>", "cells": [sorted keys], "places": <total>}`.
  A cell not listed has no places: the backend asks for no file there. `places`
  counts every place in the cells, and a merged run adds `countries`
  (`{"france": <places in its file>, …}`); the backend ignores both, the next run
  reads them (below).
- **All or nothing:** the job writes into a new folder beside `OUT_DIR` and puts it
  in `OUT_DIR`'s place only once every country was read and every file written. A
  failed run (a download, a broken file, a full disk) leaves the last cells as they
  were.
- **Too few places publish nothing:** a file cut short, or a tag renamed upstream,
  reads fine but finds too little. A run that finds no place, or fewer than 80% of
  the `places` in the last published `index.json`, stops with an error and leaves
  the last cells as they were. After a deliberate drop (a country taken out),
  `--force` publishes it anyway; it never publishes an empty run. An `index.json`
  with no `places` count (none yet) sets no floor. A merged run also holds each
  country to 80% of its own last count, so a small one can't go missing behind the
  big ones, and publishes nothing when one is missing or empty (even with `--force`).

## Running it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   # outside the repo is best

# Files already downloaded:
.venv/bin/python build_cells.py --out /path/to/cells bulgaria-latest.osm.pbf romania-latest.osm.pbf

# Or download from Geofabrik (europe/<name>-latest.osm.pbf, the US regions under north-america/):
.venv/bin/python build_cells.py --out /path/to/cells --download                  # every country: many hours
.venv/bin/python build_cells.py --out /path/to/cells --download bulgaria --work-dir /tmp/osm
```

In parts, as the Action runs it: one file per country, then all merged.

```bash
.venv/bin/python build_cells.py --part belgium.places.gz --download belgium
.venv/bin/python build_cells.py --part france.places.gz --download france
.venv/bin/python build_cells.py --out /path/to/cells --merge --countries belgium,france *.places.gz
```

Without `--countries` a merge wants every one of `COUNTRIES`.

The default countries are `COUNTRIES` in `build_cells.py`. Downloads (and shrunk
copies) go in a temporary folder, removed afterwards, unless `--work-dir` names one.

If the `osmium` command (osmium-tool) is on the PATH, each file is first shrunk to
our tags with `osmium tags-filter`, which is faster and needs far less memory;
without it the whole file is read, which gives the same cells. Install it where
the job runs (in the GitHub Action: `sudo apt-get install -y osmium-tool`): read
directly, Bulgaria took about 630 MB of RAM, and Turkey needs roughly 1–2 GB.

Tests (stdlib `unittest`, a tiny `.osm` file written by the test, no download):

```bash
/path/to/.venv/bin/python -m unittest
```

Never commit the output to `main`: the Action publishes it on the `feeds` branch.

## Licence

The data is © OpenStreetMap contributors, under the Open Database Licence (ODbL).
The cells are a derived database, so they are published openly under the ODbL and
credited "© OpenStreetMap contributors" wherever the places are shown.

## Where it runs

`.github/workflows/cells.yml` runs the job on the 3rd of each month (and by hand,
Actions › cells › Run workflow) for the countries in `COUNTRIES`, with
osmium-tool installed: each country on its own runner, four at a time (Geofabrik is
a free service), then one job merges them. A country that failed is built again on
a new runner, five minutes after the others are done, in up to four more rounds; if
one is still missing, the merge names it and publishes nothing. Only a run of every
country on `main` publishes; otherwise the merged cells are the run's `cells`
artifact. To try the job on a few countries, give them as the workflow's `countries`
(`monaco,malta`). It fetches the last published `index.json` first, so a run
that finds too few places publishes nothing. The cells go on the `feeds` branch
under `osm/`, one commit replaced each run so the repository doesn't grow:

`https://raw.githubusercontent.com/sami79031/chargeahead-places/feeds/osm/<key>.json`

The ChargeAhead backend reads them from there (`AMENITY_CELLS_URL`). To add a
country, add its Geofabrik name to `COUNTRIES` (outside Europe and the US,
`download_url` needs its folder too) and run the workflow.
