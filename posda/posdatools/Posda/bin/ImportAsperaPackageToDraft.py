#!/usr/bin/python3 -u
ABOUT = """\
Import an Aspera (Faspex) package in place into a recordset draft.

Each file in the package folder under /nas/faspex is imported in place (link
stubs resolve to their targets under /nas) and added to the draft under its
path inside the package, recording the import event. A same-named different
non-DICOM file already in the draft is replaced. The draft's lock, set when
this job was launched, is released at the end, success or not.
Expects nothing on STDIN.
"""
import argparse
import hashlib
import sys
from pathlib import Path

import requests

from posda.background.process import BackgroundProcess
from posda.config import Config
from posda.database import Database
from posda.faspex import PACKAGES_ROOT, package_files

URL = Config.get("internal_api_url") + "/v1/import/"
HASH_CHUNK_BYTES = 8 * 1024 * 1024
TIMEOUT_SECONDS = 300


def printe(*args) -> None:
    """Print, but to STDERR"""
    print(*args, file=sys.stderr)


def md5_of(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_import_event(comment: str, origin: str, expected_count: int) -> int:
    r = requests.put(
        URL + "event",
        params={
            "source": comment,
            "origin": origin,
            "expected_count": expected_count,
        },
        timeout=TIMEOUT_SECONDS,
    )
    r.raise_for_status()
    return r.json()["import_event_id"]


def close_import_event(import_event_id: int) -> None:
    r = requests.post(URL + f"event/{import_event_id}/close", timeout=TIMEOUT_SECONDS)
    r.raise_for_status()


def import_in_place(path: Path, file_name: str, import_event_id: int) -> int:
    """Import one file in place under its package name; return its file_id."""
    r = requests.post(
        URL + "file_in_place",
        params={
            "localpath": str(path),
            "file_name": file_name,
            "digest": md5_of(path),
            "import_event_id": import_event_id,
        },
        timeout=TIMEOUT_SECONDS,
    )
    r.raise_for_status()
    return r.json()["file_id"]


def add_to_draft(
    db: Database, draft_id: int, file_id: int, file_name: str, import_event_id: int
) -> None:
    """Add the file to the draft, replacing a same-named different file."""
    with db.cursor() as cur:
        cur.execute(
            """
            delete from recordset_draft_file rdf
            using file f
            where f.file_id = rdf.file_id
              and rdf.recordset_draft_id = %s
              and rdf.file_name = %s
              and rdf.file_id <> %s
              and coalesce(f.is_dicom_file, false) = false
            """,
            [draft_id, file_name, file_id],
        )
        cur.execute(
            """
            insert into recordset_draft_file
                (recordset_draft_id, file_id, file_name, import_event_id)
            values (%s, %s, %s, %s)
            on conflict (recordset_draft_id, file_id, file_name) do nothing
            """,
            [draft_id, file_id, file_name, import_event_id],
        )


def release_draft(db: Database, draft_id: int, invocation_id: int) -> None:
    """Mark the draft updated and clear its lock, if the lock is this job's."""
    with db.cursor() as cur:
        cur.execute(
            """
            update recordset_draft
            set when_updated = now(),
                locked_by_invocation_id = case
                    when locked_by_invocation_id = %s then null
                    else locked_by_invocation_id end
            where recordset_draft_id = %s
            """,
            [invocation_id, draft_id],
        )


def import_package(db: Database, draft_id: int, folder: Path) -> str:
    files = list(package_files(folder))
    print(f"Package {folder.name} has {len(files)} files.")
    import_event_id = create_import_event(
        f"Aspera package into recordset draft {draft_id}", str(folder), len(files)
    )
    print(f"import_event_id is {import_event_id}")

    failed = 0
    for file_name, path in files:
        try:
            file_id = import_in_place(path, file_name, import_event_id)
            add_to_draft(db, draft_id, file_id, file_name, import_event_id)
            print(f"{file_name}: file_id {file_id}")
        except requests.RequestException as e:
            failed += 1
            printe(f"{file_name} ({path}): {e}")
            print(f"{file_name}: FAILED ({e})")

    close_import_event(import_event_id)
    return (
        f"Added {len(files) - failed} of {len(files)} files to draft {draft_id} "
        f"(import_event_id {import_event_id}, {failed} failed)"
    )


def main(args: argparse.Namespace) -> None:
    background = BackgroundProcess(args.background_id, args.notify)
    background.daemonize()
    db = Database("posda_files")

    folder = PACKAGES_ROOT / args.package_folder
    print(f"Importing {folder} into recordset draft {args.draft_id}.")
    try:
        summary = import_package(db, args.draft_id, folder)
    finally:
        release_draft(db, args.draft_id, int(args.background_id))
    print(summary)
    background.finish(summary)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=ABOUT)
    parser.add_argument("background_id", help="the subprocess_invocation_id")
    parser.add_argument("draft_id", type=int, help="the recordset draft to fill")
    parser.add_argument(
        "package_folder", help="the package's folder name under /nas/faspex"
    )
    parser.add_argument("notify", help="user to notify when complete")
    return parser.parse_args()


if __name__ == "__main__":
    main(parse_args())
