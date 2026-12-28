"""Tests for build_cells.py. Run from tool/amenities/: python -m unittest"""
import contextlib
import io
import json
import os
import pathlib
import shutil
import tempfile
import unittest
from unittest import mock

import build_cells

# A tiny country: nodes and ways of our kinds, ones that aren't, and a relation.
COUNTRY = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <node id="1" version="1" lat="42.70001" lon="23.32001">
    <tag k="amenity" v="restaurant"/>
    <tag k="name" v="Хаджидраганов"/>
    <tag k="name:en" v="Hadjidraganov"/>
    <tag k="name:bg" v="Хаджидраганов"/>
    <tag k="name:it" v="Hadjidraganov IT"/>
  </node>
  <node id="2" version="1" lat="42.71" lon="23.33">
    <tag k="amenity" v="cafe"/>
  </node>
  <node id="3" version="1" lat="42.72" lon="23.34">
    <tag k="amenity" v="bank"/>
    <tag k="name" v="A bank"/>
  </node>
  <node id="4" version="1" lat="-33.9" lon="-0.1">
    <tag k="amenity" v="toilets"/>
  </node>
  <node id="10" version="1" lat="43.0"  lon="24.0"/>
  <node id="11" version="1" lat="43.0"  lon="24.1"/>
  <node id="12" version="1" lat="43.02" lon="24.1"/>
  <node id="13" version="1" lat="43.02" lon="24.0"/>
  <way id="100" version="1">
    <nd ref="10"/><nd ref="11"/><nd ref="12"/><nd ref="13"/><nd ref="10"/>
    <tag k="shop" v="supermarket"/>
    <tag k="name" v="Billa"/>
  </way>
  <way id="101" version="1">
    <nd ref="10"/><nd ref="11"/>
    <tag k="highway" v="service"/>
  </way>
  <relation id="200" version="1">
    <member type="way" ref="100" role="outer"/>
    <tag k="type" v="multipolygon"/>
    <tag k="tourism" v="hotel"/>
  </relation>
</osm>
"""

# A neighbour whose extract overlaps: node 2 is in both.
NEIGHBOUR = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <node id="2" version="1" lat="42.71" lon="23.33">
    <tag k="amenity" v="cafe"/>
  </node>
  <node id="5" version="1" lat="44.43" lon="26.1">
    <tag k="tourism" v="motel"/>
    <tag k="name" v="Motel"/>
    <tag k="name:ro" v="Motelul"/>
  </node>
</osm>
"""


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def file(self, name, text):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def places(self, *texts):
        cells = build_cells.build([self.file(f"c{i}.osm", t) for i, t in enumerate(texts)])
        return [p for places in cells.values() for p in places]

    def left_in_dir(self):
        """What is in the test folder besides the input files."""
        return sorted(n for n in os.listdir(self.dir) if not n.endswith(".osm"))


class KindsTest(unittest.TestCase):
    def test_kinds_from_tags(self):
        self.assertEqual(build_cells.kind_of({"amenity": "fast_food"}), "food")
        self.assertEqual(build_cells.kind_of({"amenity": "biergarten"}), "food")
        self.assertEqual(build_cells.kind_of({"amenity": "cafe"}), "coffee")
        self.assertEqual(build_cells.kind_of({"shop": "bakery"}), "shop")
        self.assertEqual(build_cells.kind_of({"shop": "mall"}), "shop")
        self.assertEqual(build_cells.kind_of({"tourism": "guest_house"}), "hotel")
        self.assertEqual(build_cells.kind_of({"amenity": "toilets"}), "toilets")

    def test_a_tag_that_is_not_ours_is_no_kind(self):
        self.assertIsNone(build_cells.kind_of({"amenity": "bank"}))
        self.assertIsNone(build_cells.kind_of({"shop": "clothes"}))
        self.assertIsNone(build_cells.kind_of({"tourism": "museum"}))
        self.assertIsNone(build_cells.kind_of({"cafe": "amenity"}))
        self.assertIsNone(build_cells.kind_of({}))


class CuisineTest(unittest.TestCase):
    def test_the_first_cuisine_we_know_under_one_word(self):
        cuisine = build_cells.cuisine_of
        self.assertEqual(cuisine({"cuisine": "burger"}), "burger")
        self.assertEqual(cuisine({"cuisine": "italian_pizza"}), "pizza")
        self.assertEqual(cuisine({"cuisine": "Pizza; italian"}), "pizza")
        self.assertEqual(cuisine({"cuisine": "international;kebab"}), "kebab")
        self.assertEqual(cuisine({"cuisine": "doner"}), "kebab")
        self.assertEqual(cuisine({"cuisine": "pasta"}), "italian")
        self.assertEqual(cuisine({"cuisine": "barbecue"}), "grill")
        self.assertEqual(cuisine({"cuisine": "steak_house"}), "grill")
        self.assertEqual(cuisine({"cuisine": "seafood"}), "fish")
        self.assertEqual(cuisine({"cuisine": "chinese"}), "asian")
        self.assertEqual(cuisine({"cuisine": "sushi"}), "sushi")
        self.assertEqual(cuisine({"cuisine": "chicken"}), "chicken")
        self.assertEqual(cuisine({"cuisine": "sandwich"}), "sandwich")
        self.assertEqual(cuisine({"cuisine": "regional"}), "local")
        self.assertEqual(cuisine({"cuisine": "bulgarian"}), "local")
        self.assertEqual(cuisine({"cuisine": "turkish"}), "local")

    def test_one_we_do_not_know_or_none_is_no_cuisine(self):
        self.assertIsNone(build_cells.cuisine_of({"cuisine": "international"}))
        self.assertIsNone(build_cells.cuisine_of({"cuisine": ""}))
        self.assertIsNone(build_cells.cuisine_of({}))

    def test_every_cuisine_is_a_word_the_backend_takes(self):
        for word in set(build_cells.CUISINES.values()):
            self.assertRegex(word, r"^[a-z_]{1,24}$")


class CellKeyTest(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(build_cells.cell_key(42.70001, 23.32001), "213_116")

    def test_negative_coordinates_round_down(self):
        self.assertEqual(build_cells.cell_key(-33.9, -0.1), "-170_-1")
        self.assertEqual(build_cells.cell_key(-0.00001, 0.0), "-1_0")

    def test_a_point_exactly_on_an_edge(self):
        # On the edge it belongs to the cell above and to the right.
        self.assertEqual(build_cells.cell_key(42.0, 0.0), "210_0")
        self.assertEqual(build_cells.cell_key(-0.2, -0.4), "-1_-2")

    def test_the_same_double_division_as_the_backend(self):
        # 23.4 / 0.2 is 116.99999999999999 in doubles: column 116, as in Dart.
        self.assertEqual(build_cells.cell_key(42.2, 23.4), "211_116")


class ReadTest(Files):
    def test_only_our_kinds_and_no_relations(self):
        kinds = sorted((p[0], p[3] or "") for p in self.places(COUNTRY))
        self.assertEqual(kinds, [("coffee", ""), ("food", "Хаджидраганов"),
                                 ("shop", "Billa"), ("toilets", "")])

    def test_a_way_is_at_the_middle_of_its_nodes_bounding_box(self):
        [shop] = [p for p in self.places(COUNTRY) if p[0] == "shop"]
        self.assertEqual(shop[1:3], [43.01, 24.05])

    def test_names_only_in_the_apps_languages_and_only_when_not_the_name(self):
        [food] = [p for p in self.places(COUNTRY) if p[0] == "food"]
        self.assertEqual(food[3], "Хаджидраганов")
        self.assertEqual(food[4], {"en": "Hadjidraganov"})

    def test_no_name_is_null_and_no_translations_are_empty(self):
        [coffee] = [p for p in self.places(COUNTRY) if p[0] == "coffee"]
        self.assertEqual(coffee, ["coffee", 42.71, 23.33, None, {}])

    def test_a_food_place_with_a_cuisine_we_know_carries_it_last(self):
        country = """<?xml version='1.0' encoding='UTF-8'?>
<osm version="0.6" generator="test">
  <node id="1" version="1" lat="42.1" lon="23.1">
    <tag k="amenity" v="fast_food"/><tag k="name" v="McDonald's"/>
    <tag k="cuisine" v="burger"/>
  </node>
  <node id="2" version="1" lat="42.2" lon="23.1">
    <tag k="amenity" v="restaurant"/><tag k="cuisine" v="international"/>
  </node>
  <node id="3" version="1" lat="42.3" lon="23.1">
    <tag k="amenity" v="cafe"/><tag k="cuisine" v="pizza"/>
  </node>
</osm>
"""
        self.assertEqual(sorted(self.places(country), key=lambda p: p[1]), [
            ["food", 42.1, 23.1, "McDonald's", {}, "burger"],
            ["food", 42.2, 23.1, None, {}],
            # Only food says what kind of food.
            ["coffee", 42.3, 23.1, None, {}],
        ])

    def test_positions_are_rounded_to_five_decimals(self):
        cells = build_cells.build([self.file("bg.osm", COUNTRY.replace(
            'lat="42.70001" lon="23.32001"', 'lat="42.7000149" lon="23.3200151"'))])
        [food] = [p for p in cells["213_116"] if p[0] == "food"]
        self.assertEqual(food[1:3], [42.70001, 23.32002])

    def test_countries_go_into_one_set_of_cells_and_overlaps_count_once(self):
        cells = build_cells.build([self.file("bg.osm", COUNTRY), self.file("ro.osm", NEIGHBOUR)])
        self.assertEqual(sorted(cells), ["-170_-1", "213_116", "215_120", "222_130"])
        self.assertEqual(sum(p[0] == "coffee" for p in cells["213_116"]), 1)
        self.assertEqual(cells["222_130"], [["hotel", 44.43, 26.1, "Motel", {"ro": "Motelul"}]])


class WriteTest(Files):
    def run_job(self, out, *sources, built_at="2026-12-06T00:00:00Z", flags=()):
        with mock.patch.object(build_cells, "now", return_value=built_at):
            return build_cells.main(["--out", str(out), *flags, *sources])

    def run_texts(self, out, *texts, built_at="2026-12-06T00:00:00Z", flags=()):
        sources = [self.file(f"c{i}.osm", t) for i, t in enumerate(texts)]
        return self.run_job(out, *sources, built_at=built_at, flags=flags)

    def contents(self, out):
        return {n: (out / n).read_bytes() for n in os.listdir(out)}

    def test_one_file_per_cell_and_an_index(self):
        out = self.dir / "cells"
        self.assertEqual(self.run_texts(out, COUNTRY), 0)
        self.assertEqual(sorted(os.listdir(out)),
                         ["-170_-1.json", "213_116.json", "215_120.json", "index.json"])
        index = json.loads((out / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(index, {"builtAt": "2026-12-06T00:00:00Z",
                                 "cells": ["-170_-1", "213_116", "215_120"], "places": 4})
        cell = json.loads((out / "213_116.json").read_text(encoding="utf-8"))
        self.assertEqual(cell, {"key": "213_116", "places": [
            ["coffee", 42.71, 23.33, None, {}],
            ["food", 42.70001, 23.32001, "Хаджидраганов", {"en": "Hadjidraganov"}],
        ]})
        # Unicode is written as is, not escaped.
        self.assertIn("Хаджидраганов", (out / "213_116.json").read_text(encoding="utf-8"))

    def test_the_same_input_gives_the_same_bytes(self):
        first, second = self.dir / "a", self.dir / "b"
        self.run_texts(first, COUNTRY, NEIGHBOUR, built_at="2026-11-01T00:00:00Z")
        self.run_texts(second, NEIGHBOUR, COUNTRY, built_at="2026-12-01T00:00:00Z")
        cells = sorted(n for n in os.listdir(first) if n != "index.json")
        self.assertEqual(cells, sorted(n for n in os.listdir(second) if n != "index.json"))
        for name in cells:
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes(), name)

    def test_a_new_run_replaces_the_cells(self):
        out = self.dir / "cells"
        self.run_texts(out, COUNTRY, NEIGHBOUR)
        self.run_texts(out, COUNTRY)
        self.assertEqual(sorted(os.listdir(out)),
                         ["-170_-1.json", "213_116.json", "215_120.json", "index.json"])
        self.assertEqual(self.left_in_dir(), ["cells"])

    def test_no_places_publishes_nothing_even_forced(self):
        out = self.dir / "cells"
        self.run_texts(out, COUNTRY)
        before = self.contents(out)
        nothing = COUNTRY.replace('v="restaurant"', 'v="bank"').replace('v="cafe"', 'v="bank"') \
            .replace('v="toilets"', 'v="bank"').replace('v="supermarket"', 'v="clothes"')
        for flags in ((), ("--force",)):
            with self.assertRaises(build_cells.TooFewPlaces):
                self.run_texts(out, nothing, flags=flags)
        self.assertEqual(self.contents(out), before)
        self.assertEqual(self.left_in_dir(), ["cells"])

    def test_no_places_on_a_first_run_publishes_nothing(self):
        out = self.dir / "cells"
        with self.assertRaises(build_cells.TooFewPlaces):
            self.run_texts(out, '<?xml version="1.0"?><osm version="0.6"></osm>')
        self.assertEqual(self.left_in_dir(), [])

    def test_a_drop_below_80_percent_of_the_last_count_publishes_nothing(self):
        out = self.dir / "cells"
        self.run_texts(out, COUNTRY, NEIGHBOUR)  # 5 places
        self.run_texts(out, COUNTRY)  # 4: exactly 80%, published
        self.assertEqual(json.loads((out / "index.json").read_text())["places"], 4)
        before = self.contents(out)
        with self.assertRaises(build_cells.TooFewPlaces) as refused:
            self.run_texts(out, NEIGHBOUR)  # 2 of 4
        self.assertIn("2", str(refused.exception))
        self.assertIn("4", str(refused.exception))
        self.assertEqual(self.contents(out), before)
        self.assertEqual(self.left_in_dir(), ["cells"])

    def test_force_publishes_a_deliberate_drop(self):
        out = self.dir / "cells"
        self.run_texts(out, COUNTRY, NEIGHBOUR)
        self.assertEqual(self.run_texts(out, NEIGHBOUR, flags=("--force",)), 0)
        self.assertEqual(sorted(os.listdir(out)), ["213_116.json", "222_130.json", "index.json"])
        self.assertEqual(json.loads((out / "index.json").read_text())["places"], 2)

    def test_an_index_without_a_count_sets_no_floor(self):
        out = self.dir / "cells"
        out.mkdir()
        (out / "index.json").write_text('{"builtAt":"2026-11-01T00:00:00Z","cells":["1_1"]}')
        self.assertEqual(self.run_texts(out, NEIGHBOUR), 0)
        self.assertEqual(json.loads((out / "index.json").read_text())["places"], 2)

    def test_a_failed_country_publishes_nothing(self):
        out = self.dir / "cells"
        self.run_texts(out, COUNTRY)
        before = self.contents(out)
        good = self.file("ro.osm", NEIGHBOUR)
        broken = self.file("broken.osm", "<osm><node id=")
        with self.assertRaises(Exception):
            self.run_job(out, good, broken)
        with self.assertRaises(Exception):
            self.run_job(out, good, str(self.dir / "missing.osm.pbf"))
        self.assertEqual(self.contents(out), before)
        self.assertEqual(self.left_in_dir(), ["cells"])

    def test_a_failed_first_run_leaves_no_folder(self):
        out = self.dir / "cells"
        with self.assertRaises(Exception):
            self.run_job(out, str(self.dir / "missing.osm.pbf"))
        self.assertEqual(self.left_in_dir(), [])

    def test_a_failed_write_publishes_nothing(self):
        out = self.dir / "cells"
        self.run_texts(out, COUNTRY)
        before = self.contents(out)
        with mock.patch.object(build_cells, "write_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_texts(out, COUNTRY, NEIGHBOUR)
        self.assertEqual(self.contents(out), before)
        self.assertEqual(self.left_in_dir(), ["cells"])


class ShrinkTest(Files):
    def test_without_the_osmium_command_the_file_is_read_as_it_is(self):
        source = self.file("bg.osm", COUNTRY)
        with mock.patch.object(build_cells.shutil, "which", return_value=None):
            self.assertEqual(build_cells.shrink(source, str(self.dir)), source)

    def test_with_the_osmium_command_only_our_tags_are_kept(self):
        source = self.file("bg.osm", COUNTRY)
        with mock.patch.object(build_cells.shutil, "which", return_value="/bin/osmium"), \
                mock.patch.object(build_cells.subprocess, "run") as run:
            shrunk = build_cells.shrink(source, str(self.dir))
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ["/bin/osmium", "tags-filter", source])
        self.assertIn("nw/amenity=restaurant,fast_food,pub,bar,food_court,biergarten,cafe,toilets",
                      command)
        self.assertIn("nw/shop=supermarket,convenience,mall,bakery", command)
        self.assertIn("nw/tourism=hotel,motel,guest_house,hostel", command)
        self.assertEqual(command[command.index("-o") + 1], shrunk)
        self.assertTrue(run.call_args.kwargs.get("check"))

    def test_two_files_of_the_same_name_shrink_to_different_files(self):
        (self.dir / "a").mkdir()
        (self.dir / "b").mkdir()
        sources = [str(self.dir / d / "europe-latest.osm.pbf") for d in ("a", "b")]
        with mock.patch.object(build_cells.shutil, "which", return_value="/bin/osmium"), \
                mock.patch.object(build_cells.subprocess, "run"):
            shrunk = [build_cells.shrink(s, str(self.dir)) for s in sources]
        self.assertNotEqual(shrunk[0], shrunk[1])
        for path in shrunk:
            self.assertEqual(os.path.dirname(path), str(self.dir))
            self.assertTrue(os.path.basename(path).startswith("europe"))

    def test_downloads_are_geofabriks_files(self):
        self.assertEqual(build_cells.download_url("turkey"),
                         "https://download.geofabrik.de/europe/turkey-latest.osm.pbf")
        self.assertEqual(build_cells.download_url("us-west"),
                         "https://download.geofabrik.de/north-america/us-west-latest.osm.pbf")
        # The country, not the state.
        self.assertEqual(build_cells.download_url("georgia"),
                         "https://download.geofabrik.de/europe/georgia-latest.osm.pbf")
        # Each once, and those published before Europe was added still there.
        self.assertEqual(len(set(build_cells.COUNTRIES)), len(build_cells.COUNTRIES))
        self.assertLessEqual({"bulgaria", "romania", "turkey", "greece", "france", "belgium",
                              "us-midwest", "us-northeast", "us-pacific", "us-south", "us-west"},
                             set(build_cells.COUNTRIES))


class UsageTest(unittest.TestCase):
    def usage_error(self, argv):
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            with self.assertRaises(SystemExit) as exit:
                build_cells.main(argv)
        self.assertEqual(exit.exception.code, 2)
        return stderr.getvalue()

    def test_neither_files_nor_download(self):
        error = self.usage_error(["--out", "x"])
        self.assertIn("give country files or --download", error)
        self.assertNotIn("not both", error)

    def test_both_files_and_download(self):
        self.assertIn("not both", self.usage_error(["--out", "x", "--download", "bulgaria",
                                                    "bg.osm.pbf"]))



class OnceTest(unittest.TestCase):
    def once(self, *places):
        return build_cells.once(places)

    # 0.0004 degrees of latitude is 44 m, 0.0005 is 56 m.
    A = ["food", 42.0, 23.0, "Happy", {}]

    def test_the_same_kind_and_name_within_50_m_is_one_place(self):
        near = ["food", 42.0004, 23.0, "happy ", {}]
        self.assertEqual(len(self.once(self.A, near)), 1)
        self.assertEqual(len(self.once(self.A, ["food", 42.0005, 23.0, "Happy", {}])), 2)

    def test_the_distance_along_a_parallel_shrinks_to_the_north(self):
        def pair(lat):
            return [["food", lat, 25.0, "Kota", {}], ["food", lat, 25.0009, "Kota", {}]]
        self.assertEqual(len(self.once(*pair(66.0))), 1)  # 41 m
        self.assertEqual(len(self.once(*pair(42.0))), 2)  # 74 m

    def test_another_kind_another_name_or_no_name_is_another_place(self):
        others = [["coffee", 42.0, 23.0, "Happy", {}], ["food", 42.0, 23.0, "Sushi", {}],
                  ["food", 42.0, 23.0, None, {}], ["food", 42.0001, 23.0, None, {}]]
        self.assertEqual(len(self.once(self.A, *others)), 5)

    def test_the_one_that_says_most_stays_whichever_comes_first(self):
        more = ["food", 42.0001, 23.0, "Happy", {"en": "Happy Grill"}, "grill"]
        for places in ((self.A, more), (more, self.A)):
            self.assertEqual(self.once(*places), [more])

    def test_two_either_side_of_a_cells_edge_are_one(self):
        cells = build_cells.in_cells({1: ["shop", 42.5999, 23.1, "Billa", {}],
                                      2: ["shop", 42.6001, 23.1, "Billa", {}]})
        self.assertEqual(build_cells.count(cells), 1)


class PartsTest(Files):
    def part(self, country, text):
        path = str(self.dir / f"{country}.places.gz.osm")  # .osm: an input file
        build_cells.write_part(path, country, build_cells.read(self.file(f"{country}.osm", text)))
        return path

    def index(self, countries, places=1):
        out = self.dir / "cells"
        out.mkdir(exist_ok=True)
        (out / "index.json").write_text(json.dumps({"places": places, "countries": countries}))
        return out

    def test_merged_parts_are_the_cells_of_one_run(self):
        whole = build_cells.build([self.file("a.osm", COUNTRY), self.file("b.osm", NEIGHBOUR)])
        merged = build_cells.merge([self.part("a", COUNTRY), self.part("b", NEIGHBOUR)], ["a", "b"])
        self.assertEqual(build_cells.in_cells(merged.places), whole)
        # Each file's own count: the café in both counts for each.
        self.assertEqual(merged.countries, {"a": 4, "b": 2})
        self.assertEqual(merged.missed, {})

    def test_two_parts_of_one_country_are_refused(self):
        part = self.part("a", COUNTRY)
        with self.assertRaises(ValueError):
            build_cells.merge([part, part], ["a"])

    def numbered(self, country, total, built_at, folder="new"):
        """A part of `total` cafés, a kilometre and more apart."""
        path = self.dir / folder / f"{country}.places.gz"
        path.parent.mkdir(exist_ok=True)
        start = sum(map(ord, country))
        with mock.patch("build_cells.now", return_value=built_at):
            build_cells.write_part(path, country, [
                (("n", start * 1000 + i), ["coffee", 40 + i * 0.02, start / 10, country, {}])
                for i in range(total)])
        return str(path)

    def test_a_country_missing_empty_or_shrunk_comes_from_its_last_good_part(self):
        new = [self.numbered("big", 10, "dec"), self.numbered("small", 7, "dec"),
               self.numbered("none", 0, "dec")]
        last = [self.numbered(c, 10, "nov", "last") for c in ("big", "small", "none", "gone")]
        merged = build_cells.merge(new, ["big", "small", "none", "gone"],
                                   {"big": 10, "small": 10, "none": 10, "gone": 10}, last)
        self.assertEqual(merged.countries, {"big": 10, "small": 10, "none": 10, "gone": 10})
        self.assertEqual(merged.built_at, {"big": "dec", "small": "nov", "none": "nov", "gone": "nov"})
        self.assertEqual(merged.missed,
                         {"small": "7 of 10 places", "none": "no places", "gone": "not built"})
        # Nothing of the part that was turned down is in it.
        self.assertEqual(len(merged.places), 40)
        self.assertEqual(merged.parts["big"], new[0])
        self.assertEqual(merged.parts["small"], last[1])

    def test_exactly_80_percent_is_enough(self):
        merged = build_cells.merge([self.numbered("a", 8, "dec")], ["a"], {"a": 10})
        self.assertEqual(merged.countries, {"a": 8})

    def test_a_country_with_no_last_good_part_publishes_nothing(self):
        new = [self.numbered("big", 10, "dec"), self.numbered("small", 7, "dec")]
        last = [self.numbered("empty", 0, "nov", "last")]
        with self.assertRaises(build_cells.TooFewPlaces) as refused:
            build_cells.merge(new, ["big", "small", "never", "empty"], {"big": 10, "small": 10}, last)
        self.assertIn("empty (not built), never (not built), small (7 of 10 places)",
                      str(refused.exception))

    def test_a_drop_is_accepted_for_the_country_named_only_and_never_an_empty_one(self):
        new = [self.numbered("a", 1, "dec"), self.numbered("b", 1, "dec")]
        published = {"a": 10, "b": 10}
        with self.assertRaisesRegex(build_cells.TooFewPlaces, r"for b \(1 of 10 places\)"):
            build_cells.merge(new, ["a", "b"], published, accept=["a"])
        self.assertEqual(build_cells.merge(new, ["a", "b"], published, accept=["a", "b"]).countries,
                         {"a": 1, "b": 1})
        with self.assertRaisesRegex(build_cells.TooFewPlaces, "no places"):
            build_cells.merge([self.numbered("c", 0, "dec")], ["c"], {}, accept=["c"])

    def test_a_country_new_since_the_last_index_has_no_floor(self):
        merged = build_cells.merge([self.numbered("a", 1, "dec"), self.numbered("new", 1, "dec")],
                                   ["a", "new"], {"a": 1})
        self.assertEqual(merged.countries, {"a": 1, "new": 1})

    def test_a_country_no_longer_wanted_is_left_out(self):
        merged = build_cells.merge([self.numbered("a", 1, "dec"), self.numbered("old", 5, "dec")], ["a"])
        self.assertEqual(merged.countries, {"a": 1})

    def test_a_missed_country_from_the_command_line(self):
        out, kept = self.index({"a": 10, "b": 10}, places=20), self.dir / "kept"
        new = self.numbered("a", 10, "dec")
        last = [self.numbered(c, 10, "nov", "last") for c in ("a", "b")]
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), mock.patch.dict(os.environ, GITHUB_ACTIONS="true"):
            build_cells.main(["--out", str(out), "--merge", "--countries", "a,b",
                              "--parts-out", str(kept), "--last", *last, "--", new])
        self.assertIn("::warning::b: not built; its last good build is used, of nov",
                      printed.getvalue())
        index = json.loads((out / "index.json").read_text())
        self.assertEqual(index["countriesBuiltAt"], {"a": "dec", "b": "nov"})
        self.assertEqual(index["countries"], {"a": 10, "b": 10})
        # The parts taken are the next run's last good ones.
        self.assertEqual((kept / "a.places.gz").read_bytes(), pathlib.Path(new).read_bytes())
        self.assertEqual((kept / "b.places.gz").read_bytes(), pathlib.Path(last[1]).read_bytes())

    def test_a_deliberate_drop_from_the_command_line(self):
        out = self.index({"a": 10}, places=10)
        merge = ["--out", str(out), "--merge", "--countries", "a"]
        new = self.numbered("a", 1, "dec")
        with self.assertRaises(build_cells.TooFewPlaces):
            build_cells.main([*merge, new])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            build_cells.main([*merge, "--accept-drop", "aa", new])  # a typo accepts nothing
        build_cells.main([*merge, "--accept-drop", "a", new])
        self.assertEqual(json.loads((out / "index.json").read_text())["places"], 1)

    def test_part_and_merge_from_the_command_line(self):
        parts = []
        for name, text in (("a-latest", COUNTRY), ("b-latest", NEIGHBOUR)):
            parts.append(str(self.dir / f"{name}.gz.osm"))
            build_cells.main(["--part", parts[-1], self.file(f"{name}.osm", text)])
        out = self.dir / "cells"
        with self.assertRaises(build_cells.TooFewPlaces):
            build_cells.main(["--out", str(out), "--merge", "--countries", "a,b,c", *parts])
        self.assertFalse(out.exists())
        build_cells.main(["--out", str(out), "--merge", "--countries", "a,b", *parts])
        index = json.loads((out / "index.json").read_text())
        self.assertEqual(index["countries"], {"a": 4, "b": 2})
        self.assertEqual(index["places"], 5)
        self.assertEqual(sorted(index["countriesBuiltAt"]), ["a", "b"])


class DownloadTest(Files):
    def answer(self, body, length):
        answer = io.BytesIO(body)
        answer.headers = {"Content-Length": str(length)}
        return answer

    def test_a_download_cut_short_is_tried_again(self):
        answers = [self.answer(b"ab", 4), self.answer(b"abcd", 4)]
        with mock.patch("urllib.request.urlopen", side_effect=answers), \
                mock.patch("time.sleep"):
            path = build_cells.download("x", str(self.dir))
        self.assertEqual(pathlib.Path(path).read_bytes(), b"abcd")

    def test_one_that_keeps_failing_fails(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")) as asked, \
                mock.patch("time.sleep"), self.assertRaises(OSError):
            build_cells.download("x", str(self.dir))
        self.assertEqual(asked.call_count, build_cells.DOWNLOAD_TRIES)


if __name__ == "__main__":
    unittest.main()
