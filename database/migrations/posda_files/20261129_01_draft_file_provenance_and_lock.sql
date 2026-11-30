-- Record where each draft/release file came from, and let a background job
-- lock a draft while it adds files.
--
-- import_event_id: the import (e.g. an in-place import of an Aspera package)
--   that brought the file in -- the incoming "package" record.
-- activity_timepoint_id: the Posda activity timepoint the file was added from.
-- Both are null for files added before this change or from other sources.
-- The release table carries them too, so a draft cloned from a release keeps
-- each file's origin, and a release keeps it if its draft is deleted.
-- No FKs: import_event and activity_timepoint have no primary keys.
--
-- locked_by_invocation_id: the subprocess_invocation of the job editing the
--   draft. Edits are refused while set; cleared when that job's
--   background_subprocess has ended or crashed.
--
-- No BEGIN/COMMIT -- ./migrate wraps each migration in --single-transaction.

ALTER TABLE "public".recordset_draft_file
    ADD COLUMN import_event_id integer,
    ADD COLUMN activity_timepoint_id integer;

ALTER TABLE "public".recordset_release_file
    ADD COLUMN import_event_id integer,
    ADD COLUMN activity_timepoint_id integer;

ALTER TABLE "public".recordset_draft
    ADD COLUMN locked_by_invocation_id integer,
    ADD CONSTRAINT fk_recordset_draft_locked_by_invocation
        FOREIGN KEY (locked_by_invocation_id)
        REFERENCES "public".subprocess_invocation (subprocess_invocation_id);
