#!/usr/bin/env python3

import os
import sys
import time
import shutil
import argparse
from posda.database import Database
from posda.queries import Query
from posda.background.process import BackgroundProcess
from posda.nifti.parser import NiftiParser, InvalidNiftiHeaderError
from posda.nifti.file_nifti import file_nifti_column_values

about="""\
This script detects nifti files in an activity and parses them into the File Nifti Table.
"""

# Lowercase prefixes of file types worth trying to parse as nifti. Ingest
# records libmagic output (e.g. "NIfTI-1 neuroimaging data, ...") while this
# script records "Nifti Image", so the comparison must ignore case.
NIFTI_CANDIDATE_TYPE_PREFIXES = ("nifti", "gzip", "data")

def might_be_nifti(file_type: str | None) -> bool:
    if file_type is None:  # ingest hasn't typed the file yet
        return False
    return file_type.lower().startswith(NIFTI_CANDIDATE_TYPE_PREFIXES)

def set_insert_parms(nifti, file_id):
    return [file_id, *file_nifti_column_values(nifti)]

def set_update_parms(nifti, file_id):
    return [*file_nifti_column_values(nifti), file_id]

def main(args):

    invoc_id = args.background_id
    activity_id = args.activity_id
    update_existing = bool(int(str(args.update_existing).strip().lower() in ['true', '1']))
    notify = args.notify

    back = BackgroundProcess(invoc_id, notify, activity_id)
    back.daemonize()
    start = time.time()

    files = {}
    file_query = Query('FileIdTypePathFromActivity')
    file_query_results = file_query.run(activity_id)
    for file_result in file_query_results:
        files[file_result[0]] = {'path': file_result[2], 'type': file_result[1]}
    #print(files)

    get_file_nifti = Query('GetFileNifti')
    create_file_nifti = Query('CreateFileNifti')
    update_file_nifti = Query('UpdateFileNifti')
    change_file_type = Query('ChangeFileType')

    num_files = len(files)
    current = 0
    num_skipped = 0
    num_not_parsed = 0
    num_inserted = 0
    num_updated = 0

    for file_id, file_info in files.items():
        file_type = file_info['type']
        file_path = file_info['path']
        
        row_count = get_file_nifti.execute(file_id)
        existing_row = True if row_count > 0 else False
        
        current += 1
        back.set_activity_status(f"Processing {current} of {num_files}; skipped: {num_skipped}; inserted: {num_inserted}; not_parsed: {num_not_parsed}; updated: {num_updated}")
    
        if existing_row:
            if not update_existing:
                num_skipped += 1
                continue

        nifti = None

        try:
            if might_be_nifti(file_type):
                nifti = NiftiParser(file_path)
        except InvalidNiftiHeaderError as e:
            print(f"Type matched, but was not a nifti: {file_id=} {file_path=}")
            print(e)
        except Exception as e:
            print(f"Unknown error while attempting to parse: {file_id=} {file_path=}")
            print(e)

        if nifti is None:
            num_not_parsed += 1
            continue

        nifti_file_type = "Nifti Image (gzipped)" if nifti.is_zipped else "Nifti Image"
        
        if nifti_file_type != file_type:
            change_file_type.execute(nifti_file_type, file_id)
            
        if existing_row:
            parms = set_update_parms(nifti, file_id)
            update_file_nifti.execute(*parms)
            num_updated += 1
        else:
            parms = set_insert_parms(nifti, file_id)
            create_file_nifti.execute(*parms)
            num_inserted += 1
            
        nifti.close()

    elapsed = time.time() - start
    back.print_to_email(f"Processed {num_files} files in {elapsed} seconds.")
    back.print_to_email(f"Processed {current} of {num_files}; skipped: {num_skipped}; inserted: {num_inserted}; not_parsed: {num_not_parsed}; updated: {num_updated} \n")
    back.finish(f"Processed {current} of {num_files}; skipped: {num_skipped}; inserted: {num_inserted}; not_parsed: {num_not_parsed}; updated: {num_updated}")

def parse_args():
    parser = argparse.ArgumentParser(description=about)
    parser.add_argument('background_id', nargs='?', default='', help='the background_subprocess_id (blank for CL Mode)')
    parser.add_argument('activity_id', help='the activity nifti files are in')
    parser.add_argument('update_existing', help='update found records or skip')
    parser.add_argument('notify', help='user to notify when complete')
    return parser.parse_args()

if __name__ == '__main__':
    main(parse_args())
