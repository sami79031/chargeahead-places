#!/usr/bin/env python3
"""Numbered releases of a published list in the private bucket.

    python release.py publish BUCKET/LIST FOLDER --keep 3 [--first]
    python release.py fetch BUCKET/LIST SUBFOLDER DESTINATION
    python release.py restore BUCKET/LIST RELEASE
    python release.py show BUCKET/LIST

A list is a folder of the bucket:

    LIST/live.json                 the pointer: which release is live
    LIST/releases/<release>/...    one published folder, never changed after

`publish` uploads FOLDER as a new release and only then moves the pointer, so
a reader sees the old list or the whole new one, never half of one. Then it
deletes every release but the newest --keep and the one that was live before.
Nothing is deleted by age: a job that stops leaves the live list alone.

The pointer must be readable first. A list with no pointer yet takes --first,
so a wrong name, or a pointer lost, is never taken for a new list.

chargeahead-places and chargeahead-prices each have a copy of this file and
its tests: change both together.
"""
import argparse
import concurrent.futures
import datetime
import json
import os
import pathlib
import shutil
import sys
import tempfile

from google.api_core import exceptions
from google.cloud import storage
from google.cloud.storage import transfer_manager
from google.cloud.storage.retry import DEFAULT_RETRY

PROJECT = "chargeahead-512412"

# Uploads at a time: the client keeps 10 connections open.
WORKERS = 10


class Refused(Exception):
    """Nothing was published, and why."""


def new_release():
    """A name that sorts by time, and tells which Action run made it."""
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run = os.environ.get("GITHUB_RUN_ID")
    return f"{now}-{run}-{os.environ.get('GITHUB_RUN_ATTEMPT', '1')}" if run else now


class ReleasedList:
    """One list of the bucket: its pointer and its releases."""

    def __init__(self, bucket, name):
        self.bucket = bucket
        self.name = name.strip("/")

    def folder(self, release):
        return f"{self.name}/releases/{release}/"

    def pointer(self):
        """(the pointer, its generation), or (None, 0) when the list has none yet.

        Any other failure to read it is raised.
        """
        blob = self.bucket.get_blob(f"{self.name}/live.json")
        if blob is None:
            return None, 0
        pointer = json.loads(blob.download_as_bytes(if_generation_match=blob.generation))
        if not isinstance(pointer, dict) or not pointer.get("release"):
            raise Refused(f"{self.name}/live.json names no release")
        return pointer, blob.generation

    def point(self, release, kept, generation):
        """Makes `release` live, unless the pointer moved since `generation`."""
        blob = self.bucket.blob(f"{self.name}/live.json")
        blob.cache_control = "no-store"
        value = {"release": release, "kept": kept,
                 "movedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        try:
            blob.upload_from_string(json.dumps(value, separators=(",", ":")),
                                    content_type="application/json",
                                    if_generation_match=generation)
        except exceptions.PreconditionFailed:
            # A retry after an answer that got lost: it is our own move.
            now, _ = self.pointer()
            if now != value:
                raise Refused(f"{self.name}: another run moved the pointer meanwhile") from None

    def files(self, release):
        return {b.name: b.size for b in self.bucket.list_blobs(prefix=self.folder(release))}

    def publish(self, folder, release, keep, first=False):
        """Uploads `folder` as `release`, makes it live, deletes what isn't kept."""
        live, generation = self.pointer()
        if live is None and not first:
            raise Refused(f"{self.name} has no live release: --first starts a new list")
        if live is not None and first:
            raise Refused(f"{self.name} already has a live release: publish without --first")
        root = pathlib.Path(folder)
        files = {p.relative_to(root).as_posix(): p.stat().st_size
                 for p in root.rglob("*") if p.is_file()}
        if not files:
            raise Refused(f"{folder} is empty")
        if self.files(release):
            raise Refused(f"{self.folder(release)} is already there")
        transfer_manager.upload_many_from_filenames(
            self.bucket, sorted(files), source_directory=str(root),
            blob_name_prefix=self.folder(release), max_workers=WORKERS,
            worker_type=transfer_manager.THREAD, raise_exception=True,
            # Safe to send again: nothing else writes under this release.
            upload_kwargs={"retry": DEFAULT_RETRY, "checksum": "md5"})
        expected = {self.folder(release) + name: size for name, size in files.items()}
        if self.files(release) != expected:
            raise Refused(f"{self.folder(release)} isn't what was uploaded")

        before = [live["release"]] if live else []
        kept = [release, *before, *(live or {}).get("kept", [])]
        kept = list(dict.fromkeys(kept))[:max(keep, 2)]
        self.point(release, kept, generation)
        try:
            self.prune(kept)
        except Exception as problem:
            # The new list is live: that is no failed run. The next one
            # deletes what is left.
            print(("::warning::" if os.environ.get("GITHUB_ACTIONS") else "warning: ")
                  + f"{self.name}: {release} is live, but not every old release was deleted: {problem}")
        return len(files)

    def prune(self, kept):
        """Deletes every release not in `kept`, leftovers of a failed upload too."""
        folders = tuple(self.folder(release) for release in kept)
        old = [b for b in self.bucket.list_blobs(prefix=f"{self.name}/releases/")
               if not b.name.startswith(folders)]
        with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(self.delete, old))

    @staticmethod
    def delete(blob):
        try:
            blob.delete(retry=DEFAULT_RETRY)
        except exceptions.NotFound:
            pass  # a retry of a delete that went through

    def fetch(self, subfolder, destination):
        """The live release's `subfolder`, into `destination`: all of it or none.

        Returns how many files; 0 when the list has no live release yet.
        """
        live, _ = self.pointer()
        if live is None:
            return 0
        prefix = f"{self.folder(live['release'])}{subfolder.strip('/')}/"
        names = [b.name[len(prefix):] for b in self.bucket.list_blobs(prefix=prefix)]
        if not names:
            raise Refused(f"{prefix} is empty")
        out = pathlib.Path(destination)
        out.parent.mkdir(parents=True, exist_ok=True)
        new = tempfile.mkdtemp(prefix=f".{out.name}.new-", dir=out.parent)
        try:
            transfer_manager.download_many_to_path(
                self.bucket, names, destination_directory=new, blob_name_prefix=prefix,
                max_workers=WORKERS, worker_type=transfer_manager.THREAD, raise_exception=True)
            os.rename(new, out)
        except BaseException:
            shutil.rmtree(new, ignore_errors=True)
            raise
        return len(names)

    def restore(self, release):
        """Makes a kept release live again. The one it replaces stays."""
        live, generation = self.pointer()
        if live is None or release not in live.get("kept", []):
            raise Refused(f"{release} isn't one of the kept releases: "
                          f"{', '.join((live or {}).get('kept', [])) or 'none'}")
        if not self.files(release):
            raise Refused(f"{self.folder(release)} is empty")
        self.point(release, live["kept"], generation)


def main(argv=None, client=lambda: storage.Client(project=PROJECT)):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish")
    publish.add_argument("list", help="BUCKET/LIST")
    publish.add_argument("folder")
    publish.add_argument("--keep", type=int, required=True, help="releases kept, the new one included")
    publish.add_argument("--first", action="store_true", help="the list's very first release")
    fetch = commands.add_parser("fetch")
    fetch.add_argument("list")
    fetch.add_argument("subfolder")
    fetch.add_argument("destination")
    restore = commands.add_parser("restore")
    restore.add_argument("list")
    restore.add_argument("release")
    show = commands.add_parser("show")
    show.add_argument("list")
    args = parser.parse_args(argv)

    bucket, _, name = args.list.partition("/")
    if not bucket or not name.strip("/"):
        parser.error("give the list as BUCKET/LIST")
    released = ReleasedList(client().bucket(bucket), name)
    if args.command == "publish":
        release = new_release()
        total = released.publish(args.folder, release, args.keep, args.first)
        print(f"{released.name}: {release} is live, {total} files")
    elif args.command == "fetch":
        print(f"{released.name}: {released.fetch(args.subfolder, args.destination)} files fetched")
    elif args.command == "restore":
        released.restore(args.release)
        print(f"{released.name}: {args.release} is live again")
    else:
        print(json.dumps(released.pointer()[0], indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Refused as refused:
        sys.exit(f"release: {refused}")
