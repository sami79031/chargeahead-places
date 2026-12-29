"""Tests for release.py, against a bucket held in memory."""
import base64
import contextlib
import hashlib
import io
import json
import pathlib
import shutil
import tempfile
import unittest
from unittest import mock

from google.api_core import exceptions

import release


class Blob:
    def __init__(self, bucket, name):
        self.bucket, self.name, self.cache_control = bucket, name, None

    @property
    def size(self):
        return len(self.bucket.objects[self.name][0])

    @property
    def md5_hash(self):
        return base64.b64encode(hashlib.md5(self.bucket.objects[self.name][0]).digest()).decode()

    @property
    def generation(self):
        return self.bucket.objects[self.name][1]

    def download_as_bytes(self, if_generation_match=None):
        return self.bucket.objects[self.name][0]

    def upload_from_string(self, text, content_type, if_generation_match):
        if self.bucket.objects.get(self.name, (b"", 0))[1] != if_generation_match:
            raise exceptions.PreconditionFailed("moved")
        self.bucket.put(self.name, text.encode())
        if self.bucket.answer_lost:
            raise exceptions.PreconditionFailed("the retry of a write that went through")

    def delete(self, retry):
        if self.name in self.bucket.stuck:
            raise exceptions.ServiceUnavailable("later")
        del self.bucket.objects[self.name]
        if self.bucket.answer_lost:
            raise exceptions.NotFound("the retry of a delete that went through")


class Bucket:
    def __init__(self):
        self.objects, self.writes, self.answer_lost, self.stuck = {}, 0, False, ()

    def put(self, name, data):
        self.writes += 1
        self.objects[name] = (data, self.writes)

    def blob(self, name):
        return Blob(self, name)

    def get_blob(self, name):
        return Blob(self, name) if name in self.objects else None

    def list_blobs(self, prefix):
        return [Blob(self, n) for n in sorted(self.objects) if n.startswith(prefix)]


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.bucket = Bucket()
        self.list = release.ReleasedList(self.bucket, "places")
        self.fails_after = None

        def upload(bucket, names, source_directory, blob_name_prefix, **_):
            for i, name in enumerate(names):
                if i == self.fails_after:
                    raise OSError("the network went")
                bucket.put(blob_name_prefix + name, (pathlib.Path(source_directory) / name).read_bytes())

        def download(bucket, names, destination_directory, blob_name_prefix, **_):
            for i, name in enumerate(names):
                if i == self.fails_after:
                    raise OSError("the network went")
                path = pathlib.Path(destination_directory) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(bucket.objects[blob_name_prefix + name][0])

        for name, fake in (("upload_many_from_filenames", upload), ("download_many_to_path", download)):
            patch = mock.patch.object(release.transfer_manager, name, fake)
            patch.start()
            self.addCleanup(patch.stop)

    def folder(self, text):
        folder = self.dir / text
        (folder / "cells").mkdir(parents=True, exist_ok=True)
        (folder / "cells" / "1_1.json").write_text(text)
        (folder / "index.json").write_text(text)
        return folder

    def publish(self, name, keep=3, first=False):
        return self.list.publish(self.folder(name), name, keep, first)

    def live(self):
        return json.loads(self.bucket.objects["places/live.json"][0])

    def releases(self):
        return sorted({n.split("/")[2] for n in self.bucket.objects if "/releases/" in n})

    def test_a_release_is_uploaded_whole_and_pointed_to(self):
        self.assertEqual(self.publish("r1", first=True), 2)
        self.assertEqual(self.live()["release"], "r1")
        self.assertEqual(self.bucket.objects["places/releases/r1/cells/1_1.json"][0], b"r1")
        # The pointer was the last thing written.
        self.assertEqual(self.bucket.objects["places/live.json"][1], self.bucket.writes)

    def test_a_list_without_a_pointer_needs_first_and_one_with_it_refuses_it(self):
        with self.assertRaisesRegex(release.Refused, "--first"):
            self.publish("r1")
        self.assertEqual(self.bucket.objects, {})
        self.publish("r1", first=True)
        with self.assertRaisesRegex(release.Refused, "without --first"):
            self.publish("r2", first=True)

    def test_a_pointer_that_cannot_be_read_publishes_nothing(self):
        with mock.patch.object(self.bucket, "get_blob", side_effect=exceptions.Forbidden("no")), \
                self.assertRaises(exceptions.Forbidden):
            self.publish("r1", first=True)
        self.assertEqual(self.bucket.objects, {})

    def test_an_upload_that_fails_leaves_the_live_list_and_is_cleaned_up_by_the_next(self):
        self.publish("r1", first=True)
        self.fails_after = 1
        with self.assertRaises(OSError):
            self.publish("r2")
        self.assertEqual(self.live()["release"], "r1")
        self.assertEqual(self.releases(), ["r1", "r2"])
        self.fails_after = None
        self.publish("r3")
        self.assertEqual(self.live()["kept"], ["r3", "r1"])
        self.assertEqual(self.releases(), ["r1", "r3"])

    def test_an_upload_that_lost_a_file_is_not_pointed_to(self):
        self.publish("r1", first=True)
        with mock.patch.object(release.transfer_manager, "upload_many_from_filenames"), \
                self.assertRaisesRegex(release.Refused, "isn't what was uploaded"):
            self.publish("r2")
        self.assertEqual(self.live()["release"], "r1")

    def test_the_newest_releases_are_kept(self):
        self.publish("r1", first=True)
        for name in ("r2", "r3", "r4"):
            self.publish(name)
        self.assertEqual(self.live()["kept"], ["r4", "r3", "r2"])
        self.assertEqual(self.releases(), ["r2", "r3", "r4"])

    def test_an_old_release_that_cannot_be_deleted_fails_nothing_and_goes_next_time(self):
        for name in ("r1", "r2"):
            self.publish(name, keep=2, first=name == "r1")
        self.bucket.stuck = ("places/releases/r1/index.json",)
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            self.publish("r3", keep=2)
        self.assertIn("r3 is live, but not every old release was deleted", printed.getvalue())
        self.assertEqual(self.live()["release"], "r3")
        self.bucket.stuck = ()
        self.publish("r4", keep=2)
        self.assertEqual(self.releases(), ["r3", "r4"])

    def test_a_delete_whose_answer_was_lost_counts(self):
        self.publish("r1", keep=2, first=True)
        self.publish("r2", keep=2)
        self.bucket.answer_lost = True
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            self.publish("r3", keep=2)
        self.assertEqual((printed.getvalue(), self.releases()), ("", ["r2", "r3"]))

    def test_another_list_is_never_touched(self):
        self.bucket.put("places-old/releases/x/a", b"")
        self.bucket.put("prices/releases/x/a", b"")
        self.publish("r1", first=True)
        self.publish("r2")
        self.assertIn("places-old/releases/x/a", self.bucket.objects)
        self.assertIn("prices/releases/x/a", self.bucket.objects)

    def test_two_runs_at_once_the_second_to_finish_publishes_nothing(self):
        self.publish("r1", first=True)
        real = self.list.files

        def meanwhile(name):
            if real(name):  # uploaded, about to be pointed to
                self.bucket.put("places/live.json", b'{"release":"other","kept":["other","r1"]}')
            return real(name)
        with mock.patch.object(self.list, "files", meanwhile), \
                self.assertRaisesRegex(release.Refused, "another run"):
            self.publish("r2")
        self.assertEqual(self.live()["release"], "other")
        self.assertIn("r1", self.releases())

    def test_a_move_whose_answer_was_lost_counts(self):
        self.bucket.answer_lost = True
        self.publish("r1", first=True)
        self.assertEqual(self.live()["release"], "r1")

    def test_restore_moves_the_pointer_back_and_the_next_release_keeps_it(self):
        self.publish("r1", first=True)
        for name in ("r2", "r3"):
            self.publish(name)
        self.list.restore("r1")
        self.assertEqual(self.live()["release"], "r1")
        self.assertEqual(self.releases(), ["r1", "r2", "r3"])
        self.publish("r4")
        self.assertEqual(self.live()["kept"], ["r4", "r1", "r3"])
        with self.assertRaisesRegex(release.Refused, "r2 isn't one of the kept"):
            self.list.restore("r2")

    def test_fetch_takes_the_live_releases_folder(self):
        self.publish("r1", first=True)
        self.publish("r2")
        self.assertEqual(self.list.fetch("cells", self.dir / "last"), 1)
        self.assertEqual((self.dir / "last" / "1_1.json").read_text(), "r2")

    def test_fetch_before_the_first_release_is_nothing(self):
        self.assertEqual(self.list.fetch("cells", self.dir / "last"), 0)
        self.assertFalse((self.dir / "last").exists())

    def test_a_fetch_cut_short_leaves_nothing(self):
        self.publish("r1", first=True)
        self.fails_after = 0
        with self.assertRaises(OSError):
            self.list.fetch("cells", self.dir / "last")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["r1"])

    def sync(self, folder, keep=3):
        """(whether it published again, the waits between tries, what it said)"""
        waits, printed = [], io.StringIO()
        names = mock.patch.object(release, "new_release", side_effect=("s1", "s2", "s3"))
        with contextlib.redirect_stdout(printed), names:
            again = self.list.sync(folder, keep, wait=waits.append)
        return again, waits, printed.getvalue()

    def test_sync_of_the_same_files_publishes_nothing(self):
        self.publish("r1", first=True)
        writes = self.bucket.writes
        self.assertEqual(self.sync(self.folder("r1")), (False, [], ""))
        self.assertEqual(self.bucket.writes, writes)

    def test_sync_publishes_again_what_an_upload_left_behind(self):
        self.publish("r1", first=True)
        github = self.folder("r2")
        (github / "cells" / "2_2.json").write_text("new")
        again, waits, said = self.sync(github)
        self.assertEqual((again, waits), (True, []))
        self.assertIn("3 files differ from GitHub's, such as cells/1_1.json, cells/2_2.json", said)
        self.assertEqual(self.list.differences(github), [])
        self.assertIn("r1", self.live()["kept"])

    def test_a_file_only_in_the_bucket_or_only_changed_is_a_difference(self):
        self.publish("r1", first=True)
        github = self.folder("r1")
        (github / "index.json").write_text("R1")  # the same size
        (github / "cells" / "1_1.json").unlink()
        self.assertEqual(self.list.differences(github), ["cells/1_1.json", "index.json"])

    def test_sync_tries_again_after_a_failure(self):
        self.publish("r1", first=True)
        real, calls = self.list.differences, []

        def flaky(folder):
            calls.append(1)
            if len(calls) == 1:
                raise exceptions.ServiceUnavailable("later")
            return real(folder)
        with mock.patch.object(self.list, "differences", flaky):
            again, waits, _ = self.sync(self.folder("r2"))
        self.assertEqual((again, waits), (True, [release.SYNC_WAIT]))

    def test_sync_that_never_gets_there_fails_and_leaves_the_live_list(self):
        self.publish("r1", first=True)
        self.fails_after = 1
        with self.assertRaisesRegex(release.Refused, "NOT the same as GitHub's: OSError"):
            self.sync(self.folder("r2"))
        self.assertEqual(self.live()["release"], "r1")

    def test_sync_with_nothing_from_github_publishes_nothing(self):
        self.publish("r1", first=True)
        (self.dir / "empty").mkdir()
        with self.assertRaisesRegex(release.Refused, "is empty"):
            self.sync(self.dir / "empty")
        self.assertEqual(self.live()["release"], "r1")


if __name__ == "__main__":
    unittest.main()
