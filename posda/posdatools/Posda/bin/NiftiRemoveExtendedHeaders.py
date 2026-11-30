#!/usr/bin/env python3
"""\
Remove the extended headers (NIfTI extensions) from every NIfTI file in the
latest timepoint of an activity.

Each NIfTI file that has extensions is rewritten without them and imported
as a new file, and a file_nifti row is created for it. A new timepoint is
then created containing every file from the latest timepoint, with the
edited NIfTI files replacing their originals. Files without extensions (and
all non-NIfTI files) are carried over unchanged.

If no file has any extensions, no new timepoint is created.
"""

import argparse
import gzip
import os
import tempfile

import nibabel as nib

from posda.background.process import BackgroundProcess
from posda.database import Database
from posda.main.file import insert_file
from posda.nifti.file_nifti import create_file_nifti_row
from posda.queries import Query

GZIP_MAGIC = b"\x1f\x8b"
NIFTI1_HEADER_SIZE = 348
NIFTI2_HEADER_SIZE = 540


class UnsupportedNiftiError(ValueError):
    pass


def read_file_bytes(path: str) -> tuple[bytes, bool]:
    """Return the (decompressed) contents of the file and whether it was gzipped.

    Posda storage paths have no file extension, so nibabel can't infer the
    format from the name; we detect gzip ourselves and work from bytes.
    """
    with open(path, "rb") as infile:
        raw = infile.read()
    if raw.startswith(GZIP_MAGIC):
        return gzip.decompress(raw), True
    return raw, False


def nifti_image_class(data: bytes) -> type[nib.Nifti1Image]:
    """Pick Nifti1Image or Nifti2Image based on sizeof_hdr (either endianness)."""
    header_sizes = {
        int.from_bytes(data[0:4], "little"),
        int.from_bytes(data[0:4], "big"),
    }
    if NIFTI1_HEADER_SIZE in header_sizes:
        return nib.Nifti1Image
    if NIFTI2_HEADER_SIZE in header_sizes:
        return nib.Nifti2Image
    raise UnsupportedNiftiError(f"Unrecognized sizeof_hdr: {header_sizes}")


def strip_extensions(path: str) -> str | None:
    """Write a copy of the nifti at path with its extensions removed.

    Returns the path of the temporary file, or None if the file had no
    extensions (so there is nothing to change). The caller deletes the file.
    """
    data, was_gzipped = read_file_bytes(path)
    img = nifti_image_class(data).from_bytes(data)
    if len(img.header.extensions) == 0:
        return None

    img.header.extensions.clear()
    output = img.to_bytes()
    if was_gzipped:
        # mtime=0 so that identical input produces identical output (same digest)
        output = gzip.compress(output, mtime=0)

    suffix = ".nii.gz" if was_gzipped else ".nii"
    with tempfile.NamedTemporaryFile(
        prefix="posdatmp", suffix=suffix, delete=False
    ) as outfile:
        outfile.write(output)
    return outfile.name


def import_stripped_file(stripped_path: str) -> int:
    """Import the stripped file into Posda and record its file_nifti row."""
    try:
        new_file_id = insert_file(stripped_path, comment="NiftiRemoveExtendedHeaders")
        create_file_nifti_row(new_file_id, stripped_path)
    finally:
        os.unlink(stripped_path)
    return new_file_id


def nifti_paths_in_activity(activity_id: int) -> dict[int, str]:
    return {
        row.file_id: os.path.join(row.root_path, row.rel_path)
        for row in Query("NiftiFilePathsFromActivity").run(activity_id=activity_id)
    }


def all_file_ids_in_activity(activity_id: int) -> list[int]:
    return [
        row.file_id
        for row in Query("FilesInLatestTimepointByActivity").run(
            activity_id=activity_id
        )
    ]


def remove_extensions_from_files(
    background: BackgroundProcess, nifti_paths: dict[int, str]
) -> dict[int, int]:
    """Strip extensions from each nifti; return a map of old to new file_id."""
    replacements = {}
    total = len(nifti_paths)
    for count, (file_id, path) in enumerate(nifti_paths.items(), start=1):
        background.set_activity_status(
            f"Processing {count} of {total}; edited {len(replacements)}"
        )
        stripped_path = strip_extensions(path)
        if stripped_path is None:
            continue
        new_file_id = import_stripped_file(stripped_path)
        replacements[file_id] = new_file_id
        print(f"File {file_id}: extensions removed, new file {new_file_id}")
    return replacements


def build_new_timepoint(activity_id: int, notify: str, file_ids: list[int]) -> int:
    Query("CreateActivityTimepoint").execute(
        actiity_id=activity_id,
        who_created=notify,
        comment="NiftiRemoveExtendedHeaders.py",
        creating_user=notify,
    )
    tp_id = Query("GetActivityTimepointId").get_single_value()

    with Database("posda_files").cursor() as cur:
        cur.executemany(
            "insert into activity_timepoint_file values (%s, %s)",
            [(tp_id, file_id) for file_id in file_ids],
        )
        cur.connection.commit()
    return tp_id


def main(args: argparse.Namespace) -> None:
    background = BackgroundProcess(args.background_id, args.notify, args.activity_id)
    background.print_to_email(
        f"Removing NIfTI extended headers for activity {args.activity_id}"
    )
    background.daemonize()
    background.set_activity_status("Starting")

    nifti_paths = nifti_paths_in_activity(args.activity_id)
    print(f"Found {len(nifti_paths)} NIfTI files in the latest timepoint")

    replacements = remove_extensions_from_files(background, nifti_paths)
    print(f"Removed extensions from {len(replacements)} files")

    if not replacements:
        print("No files had extensions, no new timepoint created")
        background.finish("Complete - no files had extensions")
        return

    new_file_ids = [
        replacements.get(file_id, file_id)
        for file_id in all_file_ids_in_activity(args.activity_id)
    ]
    tp_id = build_new_timepoint(args.activity_id, args.notify, new_file_ids)
    print(f"Created new timepoint {tp_id} with {len(new_file_ids)} files")

    background.finish(
        f"Complete - edited {len(replacements)} files, new timepoint {tp_id}"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "background_id",
        nargs="?",
        default="",
        help="the background_subprocess_id (blank for CL Mode)",
    )
    parser.add_argument("activity_id", help="the activity the nifti files are in")
    parser.add_argument("notify", help="user to notify when complete")
    return parser.parse_args()


if __name__ == "__main__":
    main(parse_args())
