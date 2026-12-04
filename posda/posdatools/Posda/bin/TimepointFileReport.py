#!/usr/bin/env python3
"""\
Report on every file in an activity timepoint, split into parts of at most
max_rows rows without splitting any patient across parts.

Every option may be blank, which means "use the default":
  * --activity_timepoint_id: the newest timepoint in the activity
  * --activity_id: the activity the timepoint belongs to
  * --max_rows: 750000
  * --notify: system
At least one of activity_id and activity_timepoint_id must be given. If both
are given, the timepoint must belong to the activity. The reports attach to
the activity.

Options are written as --name=<value> in the operation's command line so that
a blank value stays in place instead of dropping out of the command line.

Produces:
  * "tp_patient_summary_act<A>_tp<T>": one row per patient with file, study and
    series counts, and the part of the file report that holds the patient.
  * "tp_file_report_act<A>_tp<T>" (with _0001, _0002, ... when split): one
    row per file with the same columns as the AllFilesInActivityTimepointReport
    query (activity, file, patient, study, series and SOP details).

Patients are packed into parts in patient_id order. A patient with more files
than max_rows gets a part of their own, which is then larger than max_rows.
Files with no patient (e.g. non-DICOM files) are grouped together as one
"patient" with a blank patient_id, after all the others.
"""

import argparse
import csv
from itertools import groupby

from posda.background.process import BackgroundProcess
from posda.database import Database

DEFAULT_MAX_ROWS = 750000
DEFAULT_NOTIFY = "system"

LATEST_TIMEPOINT_SQL = """
    select max(activity_timepoint_id)
    from activity_timepoint
    where activity_id = %s
"""

TIMEPOINT_ACTIVITY_SQL = """
    select activity_id
    from activity_timepoint
    where activity_timepoint_id = %s
"""


class InputError(ValueError):
    """A problem with the operation's inputs, reported as the job's status."""

# Same columns as the AllFilesInActivityTimepointReport query. Rows must come
# back grouped by patient_id (nulls last) for the patient-preserving split.
FILES_SQL = """
    select a.activity_id,
           atf.activity_timepoint_id,
           f.file_id,
           f.file_type,
           fp.patient_id,
           fst.study_instance_uid,
           fst.study_description,
           fst.study_date,
           fst.study_time,
           fse.series_instance_uid,
           fse.series_number,
           fse.series_date,
           fse.series_time,
           fse.series_description,
           fse.protocol_name,
           fse.modality,
           fse.laterality,
           fse.patient_position,
           fse.body_part_examined,
           fsc.sop_instance_uid,
           fsc.sop_class_uid,
           fsc.instance_number,
           fsc.specific_character_set
    from activity_timepoint_file atf
    left join activity_timepoint atp on atp.activity_timepoint_id = atf.activity_timepoint_id
    left join activity a             on a.activity_id = atp.activity_id
    left join file f                 on f.file_id = atf.file_id
    left join file_patient fp        on fp.file_id = atf.file_id
    left join file_study fst         on fst.file_id = atf.file_id
    left join file_series fse        on fse.file_id = atf.file_id
    left join file_sop_common fsc    on fsc.file_id = atf.file_id
    where atf.activity_timepoint_id = %s
    order by fp.patient_id nulls last, fst.study_instance_uid,
             fse.series_instance_uid, fsc.sop_instance_uid, f.file_id
"""

SUMMARY_HEADER = ["patient_id", "file_count", "study_count", "series_count",
                  "file_report_part"]


def optional_int(name: str, value: str) -> int | None:
    """Parse an optional integer input; blank means None."""
    value = value.strip()
    if value == "":
        return None
    try:
        return int(value)
    except ValueError:
        raise InputError(f"{name} must be a whole number, got {value!r}") from None


def query_one(sql: str, param: int):
    with Database("posda_files").cursor() as cur:
        cur.execute(sql, (param,))
        row = cur.fetchone()
    return None if row is None else row[0]


def resolve_timepoint(activity_id: int | None, timepoint_id: int | None
                      ) -> tuple[int, int]:
    """Fill in whichever of activity and timepoint is missing.

    Returns (activity_id, activity_timepoint_id) or raises InputError.
    """
    if activity_id is None and timepoint_id is None:
        raise InputError("give an activity_id, an activity_timepoint_id, or both")

    if timepoint_id is None:
        timepoint_id = query_one(LATEST_TIMEPOINT_SQL, activity_id)
        if timepoint_id is None:
            raise InputError(f"activity {activity_id} has no timepoint")
        return activity_id, timepoint_id

    timepoint_activity = query_one(TIMEPOINT_ACTIVITY_SQL, timepoint_id)
    if timepoint_activity is None:
        raise InputError(f"timepoint {timepoint_id} does not exist")
    if activity_id is not None and activity_id != timepoint_activity:
        raise InputError(
            f"timepoint {timepoint_id} belongs to activity {timepoint_activity}, "
            f"not activity {activity_id}")
    return timepoint_activity, timepoint_id


def files_by_patient(timepoint_id: int) -> tuple[list[str], list[tuple[str, list]]]:
    """Return the column names and [(patient_id, [file rows])] in patient_id order."""
    with Database("posda_files").cursor() as cur:
        cur.execute(FILES_SQL, (timepoint_id,))
        header = [col.name for col in cur.description]
        rows = cur.fetchall()
    patients = [(patient_id or "", list(group))
                for patient_id, group in groupby(rows, key=lambda r: r.patient_id)]
    return header, patients


def pack_patients(patients: list[tuple[str, list]], max_rows: int
                  ) -> list[list[tuple[str, list]]]:
    """Group whole patients into parts of at most max_rows rows each.

    A patient with more than max_rows files goes in a part by themselves.
    """
    parts = []
    current = []
    current_rows = 0
    for patient in patients:
        n = len(patient[1])
        if current and current_rows + n > max_rows:
            parts.append(current)
            current = []
            current_rows = 0
        current.append(patient)
        current_rows += n
    if current:
        parts.append(current)
    return parts


def part_name(base: str, index: int, num_parts: int) -> str:
    """tp_file_report_act<A>_tp<T>, with _0001, _0002, ... when split."""
    if num_parts == 1:
        return base
    return f"{base}_{index:04d}"


def write_file_reports(background, header, parts, base: str) -> dict[str, int]:
    """Write one report per part; return patient_id -> part number."""
    part_of_patient = {}
    for index, part in enumerate(parts, start=1):
        name = part_name(base, index, len(parts))
        writer = csv.writer(background.create_report(name, named_download=True))
        writer.writerow(header)
        num_rows = 0
        for patient_id, rows in part:
            part_of_patient[patient_id] = index
            writer.writerows(rows)
            num_rows += len(rows)
        print(f"{name}: {len(part)} patients, {num_rows} files")
    return part_of_patient


def write_summary(background, patients, part_of_patient, name: str) -> None:
    writer = csv.writer(background.create_report(name, named_download=True))
    writer.writerow(SUMMARY_HEADER)
    for patient_id, rows in patients:
        writer.writerow([
            patient_id,
            len(rows),
            len({r.study_instance_uid for r in rows if r.study_instance_uid}),
            len({r.series_instance_uid for r in rows if r.series_instance_uid}),
            part_of_patient[patient_id],
        ])


def resolve_inputs(args: argparse.Namespace) -> tuple[int, int, int]:
    """Return (activity_id, activity_timepoint_id, max_rows) or raise InputError."""
    max_rows = optional_int("max_rows", args.max_rows)
    if max_rows is None:
        max_rows = DEFAULT_MAX_ROWS
    if max_rows < 1:
        raise InputError(f"max_rows must be at least 1, got {max_rows}")
    activity_id, timepoint_id = resolve_timepoint(
        optional_int("activity_id", args.activity_id),
        optional_int("activity_timepoint_id", args.activity_timepoint_id))
    return activity_id, timepoint_id, max_rows


def fail(background, message: str) -> None:
    print(message)
    background.finish(f"Failed - {message}")


def main(args: argparse.Namespace) -> None:
    notify = args.notify.strip() or DEFAULT_NOTIFY
    try:
        activity_id, timepoint_id, max_rows = resolve_inputs(args)
        error = None
    except InputError as exc:
        error = str(exc)
        # Attach the failure to the activity when one was given and is usable.
        try:
            activity_id = optional_int("activity_id", args.activity_id)
        except InputError:
            activity_id = None

    background = BackgroundProcess(args.background_id, notify, activity_id)
    if error is not None:
        background.daemonize()
        fail(background, error)
        return

    background.print_to_email(
        f"Timepoint file report for activity {activity_id}, "
        f"timepoint {timepoint_id}, max {max_rows} rows per report")
    background.daemonize()

    background.set_activity_status("Querying timepoint files")
    header, patients = files_by_patient(timepoint_id)
    num_files = sum(len(rows) for _, rows in patients)
    print(f"Found {num_files} files for {len(patients)} patients")
    if not patients:
        background.finish(f"Complete - timepoint {timepoint_id} has no files")
        return

    background.set_activity_status("Writing reports")
    parts = pack_patients(patients, max_rows)
    if len(parts) > 1:
        print(f"Splitting into {len(parts)} reports of at most "
              f"{max_rows} rows, without splitting patients")
    for patient_id, rows in patients:
        if len(rows) > max_rows:
            print(f"Patient {patient_id or '(no patient)'} has {len(rows)} "
                  f"files, more than max_rows; their report is larger")

    suffix = f"act{activity_id}_tp{timepoint_id}"
    part_of_patient = write_file_reports(
        background, header, parts, f"tp_file_report_{suffix}")
    write_summary(background, patients, part_of_patient,
                  f"tp_patient_summary_{suffix}")

    if len(parts) == 1:
        split = "in one report"
    else:
        split = f"split into {len(parts)} reports"
    background.finish(
        f"Complete - timepoint {timepoint_id}: {num_files} files for "
        f"{len(patients)} patients, {split}")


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
    # Values are parsed in main(), so a bad or blank value is reported as the
    # job's status rather than killing the script before it is attached.
    parser.add_argument("--activity_id", default="",
                        help="the activity (default: the timepoint's activity)")
    parser.add_argument("--activity_timepoint_id", default="",
                        help="the timepoint (default: the activity's newest)")
    parser.add_argument("--notify", default="",
                        help=f"user to notify (default: {DEFAULT_NOTIFY})")
    parser.add_argument("--max_rows", default="",
                        help="maximum file rows per report; patients are never "
                        f"split (default: {DEFAULT_MAX_ROWS})")
    return parser.parse_args()


if __name__ == "__main__":
    main(parse_args())
