from fastapi import Depends, APIRouter, HTTPException, Query
from typing import Optional
from pydantic import BaseModel
from datetime import datetime
import asyncio
import asyncpg
import csv
import hashlib
import httpx
import io
import json
import mimetypes
from html.parser import HTMLParser
import os
import re
import secrets
import tempfile
from pathlib import Path
import psycopg2
import requests
from posda import faspex
from posda.background import launch as background_launch
from posda.background.launch_cli import import_file as launch_import_file
from posda.background.launch_cli import push_work as launch_push_work
from .auth import logged_in_user, User
from . import importer

from ..util import Database, asynczip, idc_bucket
from ..util.models import File, consistent
from ..util.croissant import build_croissant
from ..util.wp import (
    wp_get, wp_get_paged, wp_patch, wp_url, wp_client, wp_upload_media, wp_edit_url,
    format_citation, format_collection, format_download, format_license, WP_TYPE_MAP,
    format_requirement, format_version,
)

IDC_TRANSFER_BUCKET = os.getenv("IDC_TRANSFER_BUCKET", "posda_submit")

# What IDC can house, written as the file properties themselves rather than as a
# proxy for them. IDC ingests DICOM whatever it depicts -- radiology, pathology
# slides, SEG/RT annotations -- so keying imaging off recordset_type was only
# ever standing in for "is it DICOM", which pathology DICOM breaks. "Clinical"
# means the tabular data IDC parses, which is what the Clinical Data recordset
# type denotes; deriving it from "not DICOM" swept in anything non-DICOM that is
# not clinical at all (a histopathology bundle bound for Aspera, say).
#
# Both are null-safe (`is true` / `is not true`), so together they partition
# every file in a transfer into exactly three groups: imaging, clinical, and
# neither. A file in the third group is a routing mistake, not a category.
#
# Shared so the manifests, the queue gate and the transfer_file fan-out cannot
# drift apart. A file listed in a manifest but never uploaded -- or uploaded
# with no manifest row -- is the failure this whole scheme exists to prevent.
# Every query using them needs `file f` and `recordset_type rt` in scope.
IDC_IMAGING_PREDICATE  = "f.is_dicom_file is true"
IDC_CLINICAL_PREDICATE = (
    "f.is_dicom_file is not true and rt.recordset_type_name = 'Clinical Data'"
)

router = APIRouter(
    tags=["Distribution"],
    dependencies=[logged_in_user]
)

# --- Models ---

class DatasetInsert(BaseModel):
    dataset_type_id: int
    dataset_name: str
    dataset_doi: Optional[str] = None               # optional; blank is stored as null
    active: bool = True

class DatasetUpdate(BaseModel):
    dataset_type_id: Optional[int] = None
    dataset_name: Optional[str] = None
    dataset_doi: Optional[str] = None
    active: Optional[bool] = None

class DatasetReleaseInsert(BaseModel):
    # Omit to auto-assign the next unused number for this dataset -- lets
    # "start next cycle" create a draft release without asking for one.
    release_number: Optional[int] = None
    # Null while draft -- set when release_status transitions to 'released'
    # (either explicitly here, or auto-stamped by update_dataset_release).
    release_date: Optional[datetime] = None
    release_notes: Optional[str] = None
    release_doi: Optional[str] = None
    release_status: Optional[str] = "draft"

class DatasetReleaseUpdate(BaseModel):
    dataset_id: Optional[int] = None
    release_number: Optional[int] = None
    release_date: Optional[datetime] = None
    release_notes: Optional[str] = None
    release_doi: Optional[str] = None
    release_status: Optional[str] = None

class DatasetReleaseRecordsetRequest(BaseModel):
    recordset_release_ids: list[int]

class DatasetReleaseTransferInsert(BaseModel):
    destination_id: int
    transfer_name: str
    transfer_notes: Optional[str] = None
    transfer_status: Optional[str] = "draft"
    recordset_release_ids: Optional[list[int]] = None

class RecordsetUpdate(BaseModel):
    recordset_doi: Optional[str] = None
    dataset_id: Optional[int] = None
    recordset_name: Optional[str] = None
    recordset_type_id: Optional[int] = None
    active: Optional[bool] = None

class RecordsetCreate(BaseModel):
    recordset_doi: Optional[str] = None
    dataset_id: int
    recordset_type_id: int
    recordset_name: str
    active: bool = True

class DestinationUpdate(BaseModel):
    default_display: Optional[bool] = None

class RecordsetDraftInsert(BaseModel):
    # Name is optional -- auto-generated ("Version N Draft" / "Initial Draft")
    # when omitted. A draft has a single source: an activity timepoint, a
    # release to clone, or neither (empty). The two source fields are mutually
    # exclusive.
    draft_name: Optional[str] = None
    draft_status: Optional[str] = "open"
    draft_notes:  Optional[str] = None
    cloned_from_release_id: Optional[int] = None
    activity_timepoint_id: Optional[int] = None

class RecordsetDraftUpdate(BaseModel):
    recordset_id: Optional[int] = None
    draft_name: Optional[str] = None
    draft_notes:  Optional[str] = None
    draft_status: Optional[str] = "open"
    cloned_from_release_id: Optional[int] = None

class RecordsetDraftFileItem(BaseModel):
    file_id: int
    # Optional -- when omitted, sourced from file_import for non-DICOM files
    # (DICOM stays null). The same file_id may appear multiple times in one
    # request under different names (content-identical files, e.g. blank
    # segmentations for different subjects).
    file_name: Optional[str] = None

class RecordsetDraftFileAdd(BaseModel):
    files: list[RecordsetDraftFileItem]
    # add | replace_all (empty the draft first).
    mode: str = "add"
    # replace | skip -- see _plan_non_dicom_names. Omitted + a conflict = 409.
    on_name_conflict: Optional[str] = None

class RecordsetDraftReleaseMerge(BaseModel):
    compare_release_id: int
    on_name_conflict: Optional[str] = None

class RecordsetDraftNameMatches(BaseModel):
    names: list[str]

class RecordsetDraftFileRemove(BaseModel):
    # Membership ids, not file_ids -- removing one named copy must not remove
    # the other copies of the same content in the draft.
    recordset_draft_file_ids: list[int]

class RecordsetReleaseInsert(BaseModel):
    # All optional: release_number auto-assigns to the next unused number for
    # the recordset and release_date defaults to now(), matching
    # create_dataset_release. Supply either to override.
    release_number: Optional[int] = None
    release_date: Optional[datetime] = None
    release_notes: Optional[str] = None
    release_doi: Optional[str] = None
    # Publish without the QC gate, for recording a release that went out before
    # the Release Module (the release ETL). System user only; the reason is
    # kept in the release notes.
    qc_exempt_reason: Optional[str] = None

class DatasetReleaseTransferUpdate(BaseModel):
    transfer_name: Optional[str] = None
    transfer_status: Optional[str] = None
    transfer_notes: Optional[str] = None
    # Required to queue a transfer on a live release (see _live_correction).
    correction_note: Optional[str] = None

class TransferIdcUpdate(BaseModel):
    base_gcs_url: Optional[str] = None
    published: Optional[bool] = None
    public: Optional[bool] = None

class TransferGcUpdate(BaseModel):
    published: Optional[bool] = None
    public: Optional[bool] = None

class TransferAsperaUpdate(BaseModel):
    published: Optional[bool] = None
    public: Optional[bool] = None
    faspex_url: Optional[str] = None

class TransferNbiaUpdate(BaseModel):
    collection: Optional[str] = None
    site: Optional[str] = None
    published: Optional[bool] = None
    public: Optional[bool] = None

class TransferReleaseRecordsetRequest(BaseModel):
    recordset_release_ids: list[int]

class FavoriteInsert(BaseModel):
    object_type: str
    object_id: int

# --- Response Models ---

class Meta(BaseModel):
    count: int

class DatasetType(BaseModel):
    dataset_type_id: int
    dataset_type_name: str

# --- Responses ---

def item_response(data):
    return {"data": data}


def list_response(rows):
    return {"data": rows, "meta": {"count": len(rows)}}


def api_error(
        code: str,
        message: str,
        details: Optional[dict] = None,
        status_code: int = 400):

    raise HTTPException(
        status_code=status_code,
        detail={
            "error": {
                "code": code,
                "message": message,
                "details": details or {},
            }
        },
    )


def db_error(
    e: Exception,
    *,
    operation: str,
    context: Optional[dict] = None):

    details = {"exception": type(e).__name__, "message": str(e), **(context or {})}

    if isinstance(e, asyncpg.exceptions.UniqueViolationError):
        api_error("CONFLICT", "Unique constraint violation", details, 409)

    if isinstance(e, asyncpg.exceptions.ForeignKeyViolationError):
        api_error("VALIDATION_ERROR", "Invalid foreign key reference", details, 422)

    api_error("INTERNAL_ERROR", f"Error {operation}", details, 500)






# -----------------------------------------LOOKUP TABLES------------------------------------------------




@router.get("/lookups/dataset-types")
# List dataset types
async def get_dataset_types(db: Database = Depends()):

    query = """
        select dataset_type_id, dataset_type_name
        from dataset_type
    """

    try:
        records = await db.fetch(query)
    except Exception as e:
        db_error(e, operation="fetching dataset types")

    return list_response(records)

@router.get("/lookups/dataset-relation-types")
# List dataset relation types
async def get_dataset_relation_types(db: Database = Depends()):

    query = """
        select relation_type_id,
            forward_label || ' --> <-- ' || reverse_label as relation_type_label
        from dataset_relation_type;
    """

    try:
        records = await db.fetch(query)
    except Exception as e:
        db_error(e, operation="fetching dataset relation types")

    return list_response(records)

@router.get("/lookups/recordset-types")
# List recordset types
async def get_recordset_types(db: Database = Depends()):

    query = """
        select recordset_type_id, recordset_type_name
        from recordset_type
    """

    try:
        records = await db.fetch(query)
    except Exception as e:
        db_error(e, operation="fetching recordset types")

    return list_response(records)

@router.get("/lookups/destinations")
# List destinations
async def get_destinations(db: Database = Depends()):
    query = """\
        select destination_id, destination_name, destination_abbr
        from transfer_destination;
        """
    try:
        records = await db.fetch(query)
    except Exception as e:
        db_error(e, operation="fetching destinations")

    return list_response(records)

@router.get("/lookups/users")
# List active users
async def get_users(db: Database = Depends()):
    query = """\
        select user_id, user_name, full_name
        from auth.users
        where not disabled
        order by user_name
        """
    try:
        records = await db.fetch(query)
    except Exception as e:
        db_error(e, operation="fetching users")

    return list_response(records)

# -----------------------------------------FAVORITES-----------------------------------------------

@router.get("/favorites")
# List favorites for the current user
async def get_favorites(current_user: User = logged_in_user, db: Database = Depends()):
    query = """\
        select
            f.favorite_id,
            f.object_type,
            f.object_id,
            f.when_created,
            case
                when f.object_type = 'dataset' then d.dataset_name
                when f.object_type = 'recordset' then r.recordset_name
            end as object_name,
            case
                when f.object_type = 'dataset' then d.when_updated
                when f.object_type = 'recordset' then r.when_updated
            end as when_updated,
            case
                when f.object_type = 'recordset' then pd.dataset_name
            end as parent_dataset_name
        from public.user_favorite f
        left join public.dataset d on f.object_type = 'dataset' and f.object_id = d.dataset_id
        left join public.recordset r on f.object_type = 'recordset' and f.object_id = r.recordset_id
        left join public.dataset pd on r.dataset_id = pd.dataset_id
        where f.user_id = $1
        order by when_updated desc nulls last
        """
    try:
        records = await db.fetch(query, [current_user.user_id])
    except Exception as e:
        db_error(e, operation="fetching favorites")
    return list_response(records)


@router.post("/favorites")
# Add a favorite for the current user
async def add_favorite(
    payload: FavoriteInsert,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    query = """\
        with inserted as (
            insert into public.user_favorite (user_id, object_type, object_id)
            values ($1, $2, $3)
            on conflict (user_id, object_type, object_id) do update
                set object_id = excluded.object_id
            returning favorite_id, object_type, object_id, when_created
        )
        select
            i.favorite_id,
            i.object_type,
            i.object_id,
            i.when_created,
            coalesce(d.dataset_name, r.recordset_name) as object_name
        from inserted i
        left join public.dataset d on i.object_type = 'dataset' and i.object_id = d.dataset_id
        left join public.recordset r on i.object_type = 'recordset' and i.object_id = r.recordset_id
        """
    try:
        record = await db.fetch_one(query, [current_user.user_id, payload.object_type, payload.object_id])
    except Exception as e:
        db_error(e, operation="adding favorite")
    return item_response(record)


@router.delete("/favorites/{object_type}/{object_id}")
# Remove a favorite for the current user
async def remove_favorite(
    object_type: str,
    object_id: int,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    query = """\
        delete from public.user_favorite
        where user_id = $1 and object_type = $2 and object_id = $3
        """
    try:
        await db.execute(query, [current_user.user_id, object_type, object_id])
    except Exception as e:
        db_error(e, operation="removing favorite")
    return {"data": None}


# -----------------------------------------DATASETS------------------------------------------------

@router.get("/datasets")
# List datasets
async def get_datasets(
    search: Optional[str] = Query(default=None),
    active_only: Optional[bool] = Query(default=None),
    dataset_type_id: Optional[int] = Query(default=None),
    page: Optional[int] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    db: Database = Depends()):

    where_clauses = []
    values = []
    idx = 1

    if search:
        where_clauses.append(
            f"""(
                d.dataset_name ilike ${idx}
                or d.dataset_doi ilike ${idx}
                or dt.dataset_type_name ilike ${idx}
            )"""
        )
        values.append(f"%{search}%")
        idx += 1

    if active_only is True:
        where_clauses.append("d.active = true")

    if dataset_type_id is not None:
        where_clauses.append(f"d.dataset_type_id = ${idx}")
        values.append(dataset_type_id)
        idx += 1

    where_sql = f"where {' and '.join(where_clauses)}" if where_clauses else ""

    list_q = f"""\
        select
            d.dataset_id,
            d.dataset_type_id,
            dt.dataset_type_name,
            d.dataset_name,
            d.dataset_doi,
            d.active,
            d.who_created,
            d.when_created,
            d.who_updated,
            d.when_updated
        from
            dataset d
            join dataset_type dt using (dataset_type_id)
        {where_sql}
        order by d.dataset_id desc
        {page_clause(page, limit)}
        """
    count_q = f"select count(*) as total from dataset d join dataset_type dt using (dataset_type_id) {where_sql}"

    try:
        rows = await db.fetch(list_q, values)
        total = (await db.fetch(count_q, values))[0]["total"]
    except Exception as e:
        db_error(e, operation="fetching datasets")

    return paged_response(rows, total, page, limit)


@router.post("/datasets")
# Create dataset
async def create_dataset(
    payload: DatasetInsert,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    if payload.dataset_type_id <= 0 or not payload.dataset_name.strip():
        api_error(
            "VALIDATION_ERROR",
            "Required dataset fields must be non-empty",
            {
                "required": [
                    "dataset_type_id",
                    "dataset_name",
                ]
            },
            422,
        )

    query = """\
        with inserted as (
            insert into dataset (
                dataset_type_id,
                dataset_name,
                dataset_doi,
                active,
                when_created,
                when_updated,
                who_created,
                who_updated
            )
            values ($1, $2, $3, $4, now(), now(), $5, $5)
            returning
                dataset_id,
                dataset_type_id,
                dataset_name,
                dataset_doi,
                active,
                who_created,
                when_created,
                who_updated,
                when_updated
        )
        select
            i.dataset_id,
            i.dataset_type_id,
            dt.dataset_type_name,
            i.dataset_name,
            i.dataset_doi,
            i.active,
            i.who_created,
            i.when_created,
            i.who_updated,
            i.when_updated
        from inserted i
        join dataset_type dt using (dataset_type_id)
        """

    values = [
        payload.dataset_type_id,
        payload.dataset_name,
        (payload.dataset_doi or "").strip() or None,
        payload.active,
        current_user.user_id,
    ]

    try:
        record = await db.fetch(query, values)
    except Exception as e:
        db_error(e, operation="creating dataset")

    return item_response(record[0])


@router.get("/datasets/{dataset_id}")
# Get dataset detail
async def get_dataset(dataset_id: int, db: Database = Depends()):
    query = """\
        select
            d.dataset_id,
            d.dataset_type_id,
            dt.dataset_type_name,
            d.dataset_name,
            d.dataset_doi,
            d.active,
            d.who_created,
            d.when_created,
            d.who_updated,
            d.when_updated
        from
            dataset d
            join dataset_type dt using (dataset_type_id)
        where
            d.dataset_id = $1
        """

    try:
        record = await db.fetch(query, [dataset_id])
    except Exception as e:
        db_error(e, operation="fetching dataset", context={"dataset_id": dataset_id})

    if not record:
        api_error("NOT_FOUND", "Dataset not found", {"dataset_id": dataset_id}, 404)
    return item_response(record[0])


@router.put("/datasets/{dataset_id}")
# Update dataset metadata
async def update_dataset(
    dataset_id: int,
    payload: DatasetUpdate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    updates = []
    values = []
    idx = 1

    def add_text_field(column_name: str, value: Optional[str]):
        nonlocal idx
        if value is None:
            return

        if not value.strip():
            api_error("VALIDATION_ERROR", f"{column_name} must be non-empty", {"field": column_name}, 422)

        updates.append(f"{column_name} = ${idx}")
        values.append(value)
        idx += 1

    if payload.dataset_type_id is not None:
        updates.append(f"dataset_type_id = ${idx}")
        values.append(payload.dataset_type_id)
        idx += 1

    add_text_field("dataset_name", payload.dataset_name)
    # The DOI is optional: a blank value clears it.
    if payload.dataset_doi is not None:
        updates.append(f"dataset_doi = ${idx}")
        values.append(payload.dataset_doi.strip() or None)
        idx += 1

    if payload.active is not None:
        updates.append(f"active = ${idx}")
        values.append(payload.active)
        idx += 1

    if not updates:
        api_error("VALIDATION_ERROR", "No dataset fields were provided", {}, 422)

    updates.append("when_updated = now()")
    updates.append(f"who_updated = ${idx}")
    values.append(current_user.user_id)
    idx += 1

    dataset_id_placeholder = idx

    query = f"""\
        with updated as (
            update dataset
            set {', '.join(updates)}
            where dataset_id = ${dataset_id_placeholder}
            returning
                dataset_id,
                dataset_type_id,
                dataset_name,
                dataset_doi,
                active,
                who_created,
                when_created,
                who_updated,
                when_updated
        )
        select
            u.dataset_id,
            u.dataset_type_id,
            dt.dataset_type_name,
            u.dataset_name,
            u.dataset_doi,
            u.active,
            u.who_created,
            u.when_created,
            u.who_updated,
            u.when_updated
        from updated u
        join dataset_type dt using (dataset_type_id)
        """

    values.append(dataset_id)

    try:
        record = await db.fetch(query, values)
    except Exception as e:
        db_error(e, operation="updating dataset", context={"dataset_id": dataset_id})

    if not record:
        api_error("NOT_FOUND", "Dataset not found", {"dataset_id": dataset_id}, 404)

    return item_response(record[0])


@router.get("/datasets/{dataset_id}/recordsets")
# List recordsets by dataset
async def get_recordsets_for_dataset(
    dataset_id: int,
    active_only: Optional[bool] = Query(default=None),
    db: Database = Depends()):

    query = """\
        select
            rs.recordset_id,
            rs.recordset_doi,
            rs.recordset_type_id,
            rt.recordset_type_name,
            rs.recordset_name,
            rs.active
        from
            dataset
            join recordset rs using (dataset_id)
            join recordset_type rt using (recordset_type_id)
        where
            dataset_id = $1
        """

    if active_only is True:
        query += "\n and rs.active"

    try:
        records = await db.fetch(query, [dataset_id])
    except Exception as e:
        db_error(e, operation="fetching recordsets for dataset", context={"dataset_id": dataset_id})

    return list_response(records)


# A dataset release lifecycle: draft (being assembled) -> released (final on our
# side) -> live (a destination has published it externally, so the next change
# needs a new version number rather than an in-place overwrite). Retracted is
# terminal and withdraws the version.
DATASET_RELEASE_STATUSES = ("draft", "released", "live", "retracted")

# "Latest release" means the highest release_number that has not been retracted.
# A draft still counts -- a release being assembled is the one you want to see.
# Used everywhere latest is resolved so the definition cannot drift; note that
# datasets/Detail.tsx resolves latest client-side and must match.
NOT_RETRACTED = "release_status <> 'retracted'"


def validate_release_status(value: Optional[str]):
    if value is not None and value not in DATASET_RELEASE_STATUSES:
        api_error(
            "VALIDATION_ERROR",
            f"release_status must be one of {', '.join(DATASET_RELEASE_STATUSES)}",
            {"field": "release_status", "value": value},
            422,
        )


# Recordsets with their current cycle position: open draft, QC rollup over that
# draft's reviews, latest frozen release, and whether that release is bundled
# into the dataset's latest release. One row per recordset.
DATASET_CYCLE_RECORDSETS_SQL = """\
    with rs as (
        select rs.recordset_id, rs.recordset_name, rt.recordset_type_name
        from recordset rs
        join recordset_type rt using (recordset_type_id)
        where rs.dataset_id = $1
    ),
    open_draft as (
        select distinct on (d.recordset_id)
            d.recordset_id,
            d.recordset_draft_id,
            d.draft_name,
            d.draft_status,
            -- The draft's own (unpublished) release, so Bundle can put it back
            -- after it has been removed from the dataset release.
            d.recordset_release_id as draft_release_id,
            (select count(*)::int
               from recordset_draft_file f
              where f.recordset_draft_id = d.recordset_draft_id) as file_count,
            -- No DICOM and some non-DICOM: Verify then offers a non-DICOM
            -- review. The case asks "any DICOM?" first, which a DICOM draft
            -- answers at its first file. Asking "any non-DICOM?" of an
            -- all-DICOM draft walked every file (2.8 s on 1M files).
            case
                when exists (select 1 from recordset_draft_file f
                             join file fl on fl.file_id = f.file_id
                             where f.recordset_draft_id = d.recordset_draft_id
                               and fl.is_dicom_file)
                then false
                else exists (select 1 from recordset_draft_file f
                             join file fl on fl.file_id = f.file_id
                             where f.recordset_draft_id = d.recordset_draft_id
                               and coalesce(fl.is_dicom_file, false) = false)
            end as non_dicom_only
        from recordset_draft d
        where d.recordset_id in (select recordset_id from rs)
          and d.draft_status not in ('published', 'deleted')
        order by d.recordset_id, d.recordset_draft_id desc
    ),
    latest_rel as (
        -- Released only. A draft release carries a null release_number, and
        -- `order by release_number desc` puts nulls FIRST, so without this the
        -- unpublished draft would be reported as the recordset's latest
        -- release -- with a null number and date.
        select distinct on (r.recordset_id)
            r.recordset_id,
            r.recordset_release_id,
            r.release_number,
            r.release_date
        from recordset_release r
        where r.recordset_id in (select recordset_id from rs)
          and r.release_status = 'released'
        order by r.recordset_id, r.release_number desc
    ),
    member as (
        -- Which version of this recordset the release actually carries, draft
        -- or released. `bundled` only answers whether a *finished* version is
        -- in; this says which one and what state it is in, so Assemble can
        -- distinguish "carrying forward v1" from "working toward the next
        -- version" -- and show when a recordset is in no version at all.
        --
        -- distinct on: nothing at the storage layer stops two releases of one
        -- recordset being in the same dataset release (the PK is on the pair),
        -- and a second row here would duplicate the recordset in the payload.
        select distinct on (rr.recordset_id)
            rr.recordset_id,
            rr.recordset_release_id as member_release_id,
            rr.release_number       as member_release_number,
            rr.release_status       as member_release_status,
            rr.release_date         as member_release_date,
            rr.who_created          as member_who_created,
            -- A draft release has no files yet (they sit on the draft).
            (select count(*)::int from recordset_release_file f
              where f.recordset_release_id = rr.recordset_release_id)
                                    as member_file_count
        from dataset_release_recordset drr
        join recordset_release rr using (recordset_release_id)
        where drr.dataset_release_id = $2
        order by rr.recordset_id,
                 (rr.release_status = 'draft') desc,
                 rr.release_number desc nulls last
    ),
    -- Did this cycle work on this recordset? Structural, not temporal: a draft
    -- was created for a release that is in *this* dataset release's membership.
    -- Stays true after publish -- same draft, same release, same membership row
    -- -- which is the point, since Verify would otherwise empty out the moment
    -- its work completed.
    --
    -- Relies on publish keeping the draft (it sets draft_status='published'
    -- rather than deleting it). If published drafts are ever purged, this
    -- signal dies with them.
    worked as (
        select distinct rr.recordset_id
        from recordset_draft d
        join recordset_release rr
            on rr.recordset_release_id = d.recordset_release_id
        join dataset_release_recordset drr
            on drr.recordset_release_id = d.recordset_release_id
        where drr.dataset_release_id = $2
          and d.draft_status <> 'deleted'
    ),
    published_draft as (
        -- The draft that produced this release's member, once it has been
        -- published. open_draft deliberately excludes published drafts -- a lot
        -- of logic reads `open_draft is null` as "nothing left to work on" --
        -- but Assemble still wants to show what the cycle actually did, rather
        -- than blanking the row the moment its work completes.
        --
        -- Scoped through the membership, so this is specifically the draft
        -- behind *this* dataset release's version, not merely the recordset's
        -- most recent published draft.
        select distinct on (d.recordset_id)
            d.recordset_id,
            d.recordset_draft_id as published_draft_id,
            d.draft_name         as published_draft_name,
            d.draft_status       as published_draft_status,
            (select count(*)::int
               from recordset_draft_file f
              where f.recordset_draft_id = d.recordset_draft_id)
                                 as published_draft_file_count
        from recordset_draft d
        join dataset_release_recordset drr
            on drr.recordset_release_id = d.recordset_release_id
        where d.recordset_id in (select recordset_id from rs)
          and drr.dataset_release_id = $2
          and d.draft_status = 'published'
        order by d.recordset_id, d.recordset_draft_id desc
    ),
    qc_draft as (
        select distinct on (d.recordset_id)
            d.recordset_id,
            d.recordset_draft_id
        from recordset_draft d
        where d.recordset_id in (select recordset_id from rs)
          and d.draft_status <> 'deleted'
        order by d.recordset_id, d.recordset_draft_id desc
    ),
    qc as (
        select
            od.recordset_id,
            od.recordset_draft_id as qc_draft_id,
            count(*)::int as reviews_total,
            count(*) filter (where v.review_status = 'open')::int as reviews_open,
            count(*) filter (where v.review_status = 'stale')::int as reviews_stale,
            count(*) filter (where v.review_status = 'complete')::int as reviews_complete,
            coalesce(sum(s.total), 0)::int as series_total,
            coalesce(sum(s.pending), 0)::int as series_pending,
            coalesce(sum(s.approved), 0)::int as series_approved,
            coalesce(sum(s.rejected), 0)::int as series_rejected,
            coalesce(sum(s.flagged), 0)::int as series_flagged,
            -- series_* count every qc_unit, series and file alike; these are
            -- the file shares of series_pending / series_rejected, so callers
            -- can name both.
            coalesce(sum(s.files_pending), 0)::int as files_pending,
            coalesce(sum(s.files_rejected), 0)::int as files_rejected
        from qc_draft od
        join qc_review v on v.recordset_draft_id = od.recordset_draft_id
        left join (
            select qc_review_id,
                count(*) as total,
                count(*) filter (where qc_status = 'pending') as pending,
                count(*) filter (where qc_status = 'approved') as approved,
                count(*) filter (where qc_status = 'rejected') as rejected,
                count(*) filter (where qc_status = 'flagged') as flagged,
                count(*) filter (
                    where qc_status = 'pending' and unit_type = 'file'
                ) as files_pending,
                count(*) filter (
                    where qc_status = 'rejected' and unit_type = 'file'
                ) as files_rejected
            from qc_unit group by qc_review_id
        ) s on s.qc_review_id = v.qc_review_id
        where v.review_status not in ('cancelled', 'replaced')
        group by od.recordset_id, od.recordset_draft_id
    ),
    bundled as (
        -- Released only, so in_dataset_release keeps meaning "a finished
        -- version of this recordset is part of that release". A draft release
        -- sitting in the membership means the cycle is still working on it,
        -- which is a different question -- see worked_this_cycle.
        select drr.recordset_release_id
        from dataset_release_recordset drr
        join recordset_release rr using (recordset_release_id)
        where drr.dataset_release_id = $2
          and rr.release_status = 'released'
    ),
    last_bundled as (
        -- Highest dataset release that *any* of this recordset's releases
        -- was ever bundled into -- distinct from in_dataset_release,
        -- which only checks the release this rollup describes. A
        -- recordset can sit at its own v3 while the dataset cuts newer
        -- releases around it (carry-forward), so this can be ahead of or
        -- behind the recordset's own latest_release.
        select rr.recordset_id, max(dr.release_number) as last_bundled_release_number
        from recordset_release rr
        join dataset_release_recordset drr on drr.recordset_release_id = rr.recordset_release_id
        join dataset_release dr on dr.dataset_release_id = drr.dataset_release_id
        where rr.recordset_id in (select recordset_id from rs)
          and rr.release_status = 'released'
        group by rr.recordset_id
    ),
    dest as (
        select
            rd.recordset_id,
            array_agg(rd.destination_id order by td.destination_abbr) as destination_ids,
            array_agg(td.destination_abbr order by td.destination_abbr) as destination_abbrs,
            array_agg(rd.default_display order by td.destination_abbr) as destination_defaults
        from recordset_destination rd
        join transfer_destination td using (destination_id)
        where rd.recordset_id in (select recordset_id from rs)
        group by rd.recordset_id
    ),
    wp_download as (
        -- map_id, not just wp_object_id: publishing a page goes through
        -- PUT /manager/wp-objects/{map_id}/status, which is keyed on the
        -- mapping rather than on the WP post.
        select posda_object_id as recordset_id, map_id, wp_object_id,
               wp_edit_url, wp_view_url
        from wp_object_map
        where posda_object_type = 'recordset' and wp_object_type = 'download'
    )
    select
        rs.recordset_id,
        rs.recordset_name,
        rs.recordset_type_name,
        od.recordset_draft_id,
        od.draft_name,
        od.draft_status,
        od.file_count,
        od.non_dicom_only,
        od.draft_release_id,
        lr.recordset_release_id,
        lr.release_number,
        lr.release_date,
        q.qc_draft_id,
        coalesce(q.reviews_total, 0) as reviews_total,
        coalesce(q.reviews_open, 0) as reviews_open,
        coalesce(q.reviews_stale, 0) as reviews_stale,
        coalesce(q.reviews_complete, 0) as reviews_complete,
        coalesce(q.series_total, 0) as series_total,
        coalesce(q.series_pending, 0) as series_pending,
        coalesce(q.series_approved, 0) as series_approved,
        coalesce(q.series_rejected, 0) as series_rejected,
        coalesce(q.series_flagged, 0) as series_flagged,
        coalesce(q.files_pending, 0) as files_pending,
        coalesce(q.files_rejected, 0) as files_rejected,
        (lr.recordset_release_id is not null
         and lr.recordset_release_id in (select recordset_release_id from bundled))
            as in_dataset_release,
        (worked.recordset_id is not null) as worked_this_cycle,
        published_draft.published_draft_id,
        published_draft.published_draft_name,
        published_draft.published_draft_status,
        published_draft.published_draft_file_count,
        member.member_release_id,
        member.member_release_number,
        member.member_release_status,
        member.member_release_date,
        member.member_who_created,
        member.member_file_count,
        -- Published versions to choose from: Bundle offers "Change version"
        -- only when there is more than one.
        (select count(*)::int from recordset_release r
          where r.recordset_id = rs.recordset_id and r.release_status = 'released')
            as released_version_count,
        lb.last_bundled_release_number,
        dest.destination_ids,
        dest.destination_abbrs,
        dest.destination_defaults,
        (wp_download.recordset_id is not null) as wp_linked,
        wp_download.map_id as wp_map_id,
        wp_download.wp_edit_url,
        wp_download.wp_view_url,
        wp_download.wp_object_id as wp_download_object_id
    from rs
    left join open_draft od using (recordset_id)
    left join latest_rel lr using (recordset_id)
    left join qc q using (recordset_id)
    left join worked using (recordset_id)
    left join member using (recordset_id)
    left join published_draft using (recordset_id)
    left join last_bundled lb using (recordset_id)
    left join dest using (recordset_id)
    left join wp_download using (recordset_id)
    order by rs.recordset_id;
    """


def build_cycle_recordset(row):
    """Nest one flat cycle row into the recordset shape the UI consumes."""
    return {
        "recordset_id": row["recordset_id"],
        "recordset_name": row["recordset_name"],
        "recordset_type_name": row["recordset_type_name"],
        "open_draft": {
            "recordset_draft_id": row["recordset_draft_id"],
            "draft_name": row["draft_name"],
            "draft_status": row["draft_status"],
            "file_count": row["file_count"],
            "non_dicom_only": row["non_dicom_only"],
            "recordset_release_id": row["draft_release_id"],
        } if row["recordset_draft_id"] is not None else None,
        # The draft the QC rollup was computed from -- the open draft while one
        # exists, otherwise the published draft it became. Lets a frozen
        # recordset's reviews stay reachable after open_draft goes null.
        "qc_draft_id": row["qc_draft_id"],
        "qc": {
            "reviews_total": row["reviews_total"],
            "open": row["reviews_open"],
            "stale": row["reviews_stale"],
            "complete": row["reviews_complete"],
            "series_total": row["series_total"],
            "series_pending": row["series_pending"],
            "series_approved": row["series_approved"],
            "series_rejected": row["series_rejected"],
            "series_flagged": row["series_flagged"],
            "files_pending": row["files_pending"],
            "files_rejected": row["files_rejected"],
        },
        "latest_release": {
            "recordset_release_id": row["recordset_release_id"],
            "release_number": row["release_number"],
            "release_date": row["release_date"],
        } if row["recordset_release_id"] is not None else None,
        "in_dataset_release": row["in_dataset_release"],
        "worked_this_cycle": row["worked_this_cycle"],
        # The draft this cycle published into the release's version. Lets
        # Assemble keep showing what was done after open_draft goes null.
        "published_draft": {
            "recordset_draft_id": row["published_draft_id"],
            "draft_name": row["published_draft_name"],
            "draft_status": row["published_draft_status"],
            "file_count": row["published_draft_file_count"],
        } if row["published_draft_id"] is not None else None,
        # The version this dataset release carries for the recordset -- null
        # when the recordset is not part of the release at all.
        "release_in_cycle": {
            "recordset_release_id": row["member_release_id"],
            "release_number": row["member_release_number"],
            "release_status": row["member_release_status"],
            "release_date": row["member_release_date"],
            "who_created": row["member_who_created"],
            "file_count": row["member_file_count"],
        } if row["member_release_id"] is not None else None,
        "released_version_count": row["released_version_count"],
        "last_bundled_dataset_release_number": row["last_bundled_release_number"],
        "destinations": [
            {"destination_id": dest_id, "destination_abbr": abbr, "default_display": is_default}
            for dest_id, abbr, is_default in zip(
                row["destination_ids"] or [],
                row["destination_abbrs"] or [],
                row["destination_defaults"] or [],
            )
        ],
        "wp_linked": row["wp_linked"],
        "wp_map_id": row["wp_map_id"],
        "wp_edit_url": row["wp_edit_url"],
        "wp_view_url": row["wp_view_url"],
        "wp_download_object_id": row["wp_download_object_id"],
    }


async def find_orphaned_wp_downloads(wp_object_type: str, wp_object_id: int, attached_ids: set) -> list[dict]:
    """Downloads listed on the dataset's WP page that aren't the current
    download for any recordset here -- left behind by unlinking/relinking a
    recordset's download, or added directly in WordPress. Mirrors the check
    the Setup stage used to run client-side, moved server-side so it can gate
    setup completion consistently everywhere the cycle payload is read.
    Returned in the shape of a WP search result, so Setup can offer them as
    link suggestions. Best-effort: a WordPress hiccup shouldn't fail the whole
    cycle page, so any error here just reports no orphans rather than raising."""
    endpoint_key = "Collection" if wp_object_type == "collection" else "Analysis Result"
    downloads_field = "collection_downloads" if wp_object_type == "collection" else "result_downloads"
    try:
        item = await wp_get(f"{wp_url(endpoint_key)}/{wp_object_id}")
        if item is None:
            return []
        listed_ids = item.get(downloads_field) or []
        orphaned_ids = [i for i in listed_ids if i not in attached_ids]
        if not orphaned_ids:
            return []
        downloads = await asyncio.gather(
            *(wp_get(f"{wp_url('Download')}/{i}") for i in orphaned_ids),
            return_exceptions=True,
        )
        return [
            {
                "id":       d["id"],
                "title":    d["title"]["rendered"],
                "type":     d["type"],
                "status":   d["status"],
                "view_url": d["link"],
                "edit_url": wp_edit_url(d["id"]),
            }
            for d in downloads
            if isinstance(d, dict) and d.get("status") != "trash"
        ]
    except Exception:
        return []


@router.get("/datasets/{dataset_id}/cycle")
# Release-cycle rollup for a dataset: per-recordset pipeline position (draft ->
# QC -> frozen), one dataset release those releases fan into, and its transfers.
# Read-only; drives the cycle workspace and derived dashboard tasks.
#
# `release_id` pins the rollup to a specific release; without it the latest is
# used. Pinning is what keeps a shipping release reachable after the next cycle
# starts -- otherwise its transfers become invisible the moment a newer draft
# release exists. `latest_dataset_release_id` is always returned so the caller
# can tell whether it is looking at the current cycle.
async def get_dataset_cycle(
    dataset_id: int,
    release_id: Optional[int] = Query(default=None),
    db: Database = Depends()):
    dataset_q = """\
        select d.dataset_id, d.dataset_name, dt.dataset_type_name
        from dataset d
        join dataset_type dt using (dataset_type_id)
        where d.dataset_id = $1;
        """

    release_q = f"""\
        select dr.dataset_release_id, dr.release_number, dr.release_date,
               dr.release_doi, dr.release_status, dr.when_created
        from dataset_release dr
        where dr.dataset_id = $1
          and dr.{NOT_RETRACTED}
        order by dr.release_number desc
        limit 1;
        """

    # No NOT_RETRACTED filter here: asking for a release by id is explicit, and
    # a retracted release still has history worth looking at. The dataset_id
    # condition keeps one dataset's release from being read through another.
    pinned_release_q = """\
        select dr.dataset_release_id, dr.release_number, dr.release_date,
               dr.release_doi, dr.release_status, dr.when_created
        from dataset_release dr
        where dr.dataset_id = $1 and dr.dataset_release_id = $2;
        """

    # `configured` is false once no released member recordset routes to the
    # destination any more -- the Transfer page's "no longer configured". Such a
    # transfer has nothing to ship, so the cycle must not wait on it.
    transfers_q = """\
        select
            drt.dataset_release_transfer_id,
            drt.destination_id,
            td.destination_name,
            td.destination_abbr,
            drt.transfer_name,
            drt.transfer_status,
            exists (
                select 1
                from dataset_release_recordset drr
                join recordset_release rr using (recordset_release_id)
                join recordset_destination rd using (recordset_id)
                where drr.dataset_release_id = drt.dataset_release_id
                  and rd.destination_id = drt.destination_id
                  and rr.release_status = 'released'
            ) as configured
        from dataset_release_transfer drt
        join transfer_destination td using (destination_id)
        where drt.dataset_release_id = $1
        order by td.destination_name;
        """

    # A dataset can only ever have one wp_object_map row (unique constraint on
    # posda_object_type + posda_object_id), so existence alone tells us it's
    # linked. Selecting the full row (not just `1`) lets the orphan check below
    # know which WP object to read the download list from.
    wp_collection_q = """\
        select map_id, wp_object_type, wp_object_id, wp_edit_url, wp_view_url
        from wp_object_map
        where posda_object_type = 'dataset' and posda_object_id = $1
        limit 1;
        """

    try:
        dataset_rows = await db.fetch(dataset_q, [dataset_id])
    except Exception as e:
        db_error(e, operation="fetching dataset cycle", context={"dataset_id": dataset_id})

    if not dataset_rows:
        api_error("NOT_FOUND", "Dataset not found", {"dataset_id": dataset_id}, 404)

    try:
        release_rows = await db.fetch(release_q, [dataset_id])
        latest_release = release_rows[0] if release_rows else None
        latest_release_id = latest_release["dataset_release_id"] if latest_release else None

        if release_id is None:
            release = latest_release
        else:
            pinned_rows = await db.fetch(pinned_release_q, [dataset_id, release_id])
            if not pinned_rows:
                api_error(
                    "NOT_FOUND",
                    "Release not found for this dataset",
                    {"dataset_id": dataset_id, "release_id": release_id},
                    404,
                )
            release = pinned_rows[0]

        current_release_id = release["dataset_release_id"] if release else None

        recordset_rows = await db.fetch(
            DATASET_CYCLE_RECORDSETS_SQL, [dataset_id, current_release_id]
        )

        transfer_rows = (
            await db.fetch(transfers_q, [current_release_id]) if current_release_id else []
        )

        wp_collection_rows = await db.fetch(wp_collection_q, [dataset_id])
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="fetching dataset cycle", context={"dataset_id": dataset_id})

    dataset = dataset_rows[0]

    orphaned_downloads = []
    if wp_collection_rows:
        attached_ids = {
            r["wp_download_object_id"] for r in recordset_rows
            if r["wp_download_object_id"] is not None
        }
        orphaned_downloads = await find_orphaned_wp_downloads(
            wp_collection_rows[0]["wp_object_type"],
            wp_collection_rows[0]["wp_object_id"],
            attached_ids,
        )

    return item_response({
        "dataset_id": dataset["dataset_id"],
        "dataset_name": dataset["dataset_name"],
        "dataset_type_name": dataset["dataset_type_name"],
        "recordsets": [build_cycle_recordset(r) for r in recordset_rows],
        "dataset_wp_linked": bool(wp_collection_rows),
        # The dataset's collection / analysis-result page, for
        # Disseminate: it publishes this alongside each recordset's
        # download page, and needs map_id to drive the status route.
        "dataset_wp_map_id": wp_collection_rows[0]["map_id"] if wp_collection_rows else None,
        "dataset_wp_edit_url": wp_collection_rows[0]["wp_edit_url"] if wp_collection_rows else None,
        "dataset_wp_view_url": wp_collection_rows[0]["wp_view_url"] if wp_collection_rows else None,
        "orphaned_download_count": len(orphaned_downloads),
        "orphaned_downloads": orphaned_downloads,
        # The release this rollup describes -- pinned when release_id was given,
        # otherwise the latest. Compare against latest_dataset_release_id to see
        # whether this is the current cycle or an older one still being viewed.
        "latest_dataset_release_id": latest_release_id,
        "dataset_release": {
            "dataset_release_id": release["dataset_release_id"],
            "release_number": release["release_number"],
            "release_date": release["release_date"],
            "release_doi": release["release_doi"],
            "release_status": release["release_status"],
            # When the cycle started. release_date is null while draft, so this
            # is the only marker of "work done during this cycle".
            "when_created": release["when_created"],
            "transfers": [dict(t) for t in transfer_rows],
        } if release else None,
    })


@router.get("/datasets/{dataset_id}/releases")
# List dataset releases by dataset
async def get_releases_for_dataset(
    dataset_id: int,
    latest_only: Optional[bool] = Query(default=None),
    db: Database = Depends()):

    query = f"""\
        select
            dr.dataset_release_id,
            d.dataset_id,
            dr.release_number,
            dr.release_date,
            dr.release_notes,
            dr.release_doi,
            dr.release_status
        from
            dataset d
            join dataset_release dr using (dataset_id)
        where
            d.dataset_id = $1
        """

    # Latest excludes retracted versions; the unfiltered list keeps them so the
    # history stays auditable.
    if latest_only is True:
        query += f"\n and dr.{NOT_RETRACTED}"

    query += "\norder by dr.release_number desc"

    if latest_only is True:
        query += "\nlimit 1"

    try:
        records = await db.fetch(query, [dataset_id])
    except Exception as e:
        db_error(e, operation="fetching dataset releases", context={"dataset_id": dataset_id})

    return list_response(records)


@router.post("/datasets/{dataset_id}/releases")
# Create a new dataset release
async def create_dataset_release(
    dataset_id: int,
    payload: DatasetReleaseInsert,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    validate_release_status(payload.release_status)
    release_status = payload.release_status or "draft"

    open_draft_q = """
        select dataset_release_id from dataset_release
        where dataset_id = $1 and release_status = 'draft'
        limit 1
    """

    # release_number auto-assigns to the next unused number for this dataset
    # when omitted. release_date stays null while draft; if a release is
    # created directly as 'released' with no explicit date, stamp it now
    # rather than leaving a released release with no date.
    query = """\
        insert into dataset_release (dataset_id, release_number, release_date, release_notes, release_doi, release_status, when_created, who_created, when_updated, who_updated)
        values (
            $1,
            coalesce($2::int, (select coalesce(max(release_number), 0) + 1 from dataset_release where dataset_id = $1)),
            coalesce($3::timestamptz, case when $6 = 'released' then now() end),
            $4, $5, $6, now(), $7, now(), $7
        )
        returning dataset_release_id, dataset_id, release_number, release_date, release_notes, release_doi, release_status
    """
    # A new cycle starts out shipping exactly what the last one shipped, so
    # "carry forward" is the default and costs no action: recordsets nobody
    # touches keep pointing at the release they were already on. Only the link
    # rows are copied -- no recordset_release is created here, and they point at
    # the same published releases the previous dataset release used.
    copy_membership_q = f"""
        insert into dataset_release_recordset (dataset_release_id, recordset_release_id)
        select $1, drr.recordset_release_id
        from dataset_release_recordset drr
        join recordset_release rr using (recordset_release_id)
        where drr.dataset_release_id = (
                select dr.dataset_release_id
                from dataset_release dr
                where dr.dataset_id = $2
                  and dr.dataset_release_id <> $1
                  and dr.{NOT_RETRACTED}
                order by dr.release_number desc
                limit 1
            )
          and rr.release_status = 'released'
        on conflict do nothing
        """

    # Drafts can be started from the recordset page with no cycle open, and
    # their draft release then belongs to no dataset release. Opening a cycle
    # adopts them: this is the work in progress for this dataset, so it is this
    # cycle's work. Evict first -- the carried-forward version of the same
    # recordset was just copied in above.
    evict_for_adopted_q = """
        delete from dataset_release_recordset drr
        using recordset_release existing, recordset_release incoming,
              recordset_draft d
        where drr.dataset_release_id = $1
          and existing.recordset_release_id = drr.recordset_release_id
          and d.draft_status not in ('published', 'deleted')
          and incoming.recordset_release_id = d.recordset_release_id
          and incoming.release_status = 'draft'
          and existing.recordset_id = incoming.recordset_id
          and drr.recordset_release_id <> incoming.recordset_release_id
        """
    adopt_drafts_q = """
        insert into dataset_release_recordset (dataset_release_id, recordset_release_id)
        select $1, rr.recordset_release_id
        from recordset rs
        join recordset_draft d
            on d.recordset_id = rs.recordset_id
           and d.draft_status not in ('published', 'deleted')
        join recordset_release rr
            on rr.recordset_release_id = d.recordset_release_id
           and rr.release_status = 'draft'
        where rs.dataset_id = $2
        on conflict do nothing
        """

    values = [
        dataset_id,
        payload.release_number,
        payload.release_date,
        payload.release_notes,
        payload.release_doi,
        release_status,
        current_user.user_id,
    ]

    try:
        async with db.transaction() as conn:
            # One draft dataset_release per dataset -- the policy the cycle
            # view assumes ("Start Next Cycle" is only offered when none
            # exists, but the guard belongs here so it holds regardless of
            # caller, e.g. the standalone releases/Create.tsx form).
            if release_status == "draft":
                existing = await conn.fetch(open_draft_q, dataset_id)
                if existing:
                    api_error(
                        "CONFLICT",
                        f"Dataset {dataset_id} already has a draft release",
                        {
                            "dataset_id": dataset_id,
                            "dataset_release_id": existing[0]["dataset_release_id"],
                        },
                        409,
                    )

            record = await conn.fetch(query, *values)

            # Only for a cycle. A release created directly as 'released' is not
            # a cycle opening and gets its membership chosen explicitly.
            if release_status == "draft" and record:
                new_release_id = record[0]["dataset_release_id"]
                await conn.execute(copy_membership_q, new_release_id, dataset_id)
                await conn.execute(evict_for_adopted_q, new_release_id)
                await conn.execute(adopt_drafts_q, new_release_id, dataset_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="creating dataset release", context={"dataset_id": dataset_id})

    if not record:
        api_error("NOT_FOUND", "Dataset not found", {"dataset_id": dataset_id}, 404)

    return item_response(record[0])

# -----------------------------------------DATASET RELEASES------------------------------------------------

@router.get("/datasets/releases/{release_id}")
# Get dataset release detail
async def get_dataset_release(release_id: int, db: Database = Depends()):
    query = """\
        select
            dr.dataset_release_id,
            dr.dataset_id,
            dr.release_number,
            dr.release_date,
            dr.release_notes,
            dr.release_doi,
            dr.release_status,
            dr.when_created,
            dr.who_created,
            dr.when_updated,
            dr.who_updated
        from dataset_release dr
        where dr.dataset_release_id = $1
        """
    try:
        record = await db.fetch(query, [release_id])
    except Exception as e:
        db_error(e, operation="fetching dataset release", context={"release_id": release_id})

    if not record:
        api_error("NOT_FOUND", "Dataset release not found", {"release_id": release_id}, 404)

    return item_response(record[0])


@router.put("/datasets/releases/{release_id}")
# Update dataset release
async def update_dataset_release(
    release_id: int,
    payload: DatasetReleaseUpdate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    updates = []
    values = []
    idx = 1

    if payload.dataset_id is not None:
        updates.append(f"dataset_id = ${idx}")
        values.append(payload.dataset_id)
        idx += 1

    if payload.release_number is not None:
        updates.append(f"release_number = ${idx}")
        values.append(payload.release_number)
        idx += 1

    if payload.release_date is not None:
        updates.append(f"release_date = ${idx}")
        values.append(payload.release_date)
        idx += 1

    if payload.release_notes is not None:
        updates.append(f"release_notes = ${idx}")
        values.append(payload.release_notes)
        idx += 1

    if payload.release_doi is not None:
        updates.append(f"release_doi = ${idx}")
        values.append(payload.release_doi)
        idx += 1

    if payload.release_status is not None:
        validate_release_status(payload.release_status)
        updates.append(f"release_status = ${idx}")
        values.append(payload.release_status)
        idx += 1

        # release_date is null while draft; publishing (-> released) stamps it
        # now unless the caller already set an explicit date above.
        if payload.release_status == "released" and payload.release_date is None:
            updates.append("release_date = coalesce(release_date, now())")

    if not updates:
        api_error("VALIDATION_ERROR", "No dataset release fields were provided", {}, 422)

    # A finalized release's contents are fixed. An unpublished (draft) member
    # would ship nothing now, then turn up inside the finalized release once its
    # draft is published -- so it must be published or removed first.
    if payload.release_status == "released":
        unpublished = await db.fetch(
            """
            select rs.recordset_id, rs.recordset_name
            from dataset_release_recordset drr
            join recordset_release rr on rr.recordset_release_id = drr.recordset_release_id
            join recordset rs on rs.recordset_id = rr.recordset_id
            where drr.dataset_release_id = $1 and rr.release_status = 'draft'
            order by rs.recordset_name
            """,
            [release_id],
        )
        if unpublished:
            api_error(
                "UNPUBLISHED_MEMBERS",
                "Publish or remove these recordsets before finalizing the release",
                {"recordsets": [dict(r) for r in unpublished]},
                409,
            )

    updates.append("when_updated = now()")
    updates.append(f"who_updated = ${idx}")
    values.append(current_user.user_id)
    idx += 1

    release_id_placeholder = idx

    query = f"""
        update dataset_release
        set {', '.join(updates)}
        where dataset_release_id = ${release_id_placeholder}
        returning
            dataset_release_id,
            dataset_id,
            release_number,
            release_date,
            release_notes,
            release_doi,
            release_status,
            when_created,
            who_created,
            when_updated,
            who_updated
    """

    values.append(release_id)

    try:
        record = await db.fetch(query, values)
    except Exception as e:
        db_error(e, operation="updating dataset release", context={"release_id": release_id})

    if not record:
        api_error("NOT_FOUND", "Dataset release not found", {"release_id": release_id}, 404)

    return item_response(record[0])


# ------------------------------------GO LIVE (DISSEMINATE)-------------------------------------------

async def publish_wp_page(db: Database, map_id: int, wp_object_type: str, wp_object_id: int) -> Optional[str]:
    """Flips one mapped WordPress post to published. Returns an error message on
    failure, None on success -- the caller publishes several pages and reports
    which ones landed, so a WordPress hiccup on one must not raise past the rest.

    Same PATCH manager.py's PUT /wp-objects/{map_id}/status performs. Not shared
    with it: that one is a route returning the formatted post, this is a helper
    returning a failure reason."""
    entry = WP_TYPE_MAP.get(wp_object_type)
    if not entry:
        return f"Unsupported wp_object_type: {wp_object_type}"
    endpoint_key, _formatter = entry
    try:
        await wp_patch(f"{wp_url(endpoint_key)}/{wp_object_id}", {"status": "publish"})
    except httpx.HTTPStatusError as e:
        return f"WordPress rejected the change: {e.response.text}"
    except Exception as e:
        return f"Could not reach WordPress: {type(e).__name__}: {e}"

    await db.execute(
        "update wp_object_map set when_synced = now() where map_id = $1", [map_id]
    )
    return None


@router.post("/datasets/releases/{release_id}/publish")
# Go live: publish the release's WordPress pages, then mark the release live.
#
# The pages are the ones Setup created and linked -- the dataset's collection /
# analysis-result page and each member recordset's download page. Per-release
# `version` / `version_download` pages are not handled yet; WordPress needs
# versioning changes first.
#
# This is the only thing that sets release_status = 'live', which is what ends a
# cycle: isCycleInProgress() reads draft and released as still in progress.
async def publish_dataset_release(
    release_id: int,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    release_q = """\
        select dataset_release_id, dataset_id, release_number, release_status
        from dataset_release
        where dataset_release_id = $1;
        """

    # Every transfer must have landed. Publishing a download page whose bytes
    # have not reached their destination points the public at nothing -- so the
    # gate is delivery, not merely that the release was finalized.
    #
    # Only transfers to a destination some released member recordset still
    # routes to count: one left behind when a destination was unconfigured has
    # nothing to ship, and waiting on it would block the release forever. Same
    # test as the cycle payload's `configured`.
    transfers_q = """\
        select
            count(*)::int as total,
            count(*) filter (where transfer_status = 'success')::int as delivered
        from dataset_release_transfer drt
        where drt.dataset_release_id = $1
          and exists (
              select 1
              from dataset_release_recordset drr
              join recordset_release rr using (recordset_release_id)
              join recordset_destination rd using (recordset_id)
              where drr.dataset_release_id = drt.dataset_release_id
                and rd.destination_id = drt.destination_id
                and rr.release_status = 'released'
          );
        """

    idc_transfers_q = """\
        select ti.base_gcs_url
        from dataset_release_transfer drt
        join transfer_destination td using (destination_id)
        join transfer_idc ti using (dataset_release_transfer_id)
        where drt.dataset_release_id = $1
          and td.destination_abbr = 'idc'
          and exists (
              select 1
              from dataset_release_recordset drr
              join recordset_release rr using (recordset_release_id)
              join recordset_destination rd using (recordset_id)
              where drr.dataset_release_id = drt.dataset_release_id
                and rd.destination_id = drt.destination_id
                and rr.release_status = 'released'
          );
        """

    # A member recordset with no download page cannot be published, and a
    # half-published release is worse than an unpublished one -- so this is
    # checked up front and refuses the whole call rather than skipping rows.
    unlinked_q = """\
        select distinct r.recordset_id, r.recordset_name
        from dataset_release_recordset drr
        join recordset_release rr using (recordset_release_id)
        join recordset r on r.recordset_id = rr.recordset_id
        left join wp_object_map m
               on m.posda_object_type = 'recordset'
              and m.posda_object_id = r.recordset_id
              and m.wp_object_type = 'download'
        where drr.dataset_release_id = $1
          and m.map_id is null
        order by r.recordset_name;
        """

    collection_q = """\
        select m.map_id, m.wp_object_type, m.wp_object_id, d.dataset_name as label
        from dataset d
        join wp_object_map m
          on m.posda_object_type = 'dataset' and m.posda_object_id = d.dataset_id
        where d.dataset_id = $1;
        """

    # distinct on: nothing at the storage layer stops two releases of one
    # recordset being in the same dataset release (the PK is on the pair), and a
    # second row would publish the same page twice. Same guard the cycle
    # rollup's `member` CTE uses.
    downloads_q = """\
        select distinct on (r.recordset_id)
            m.map_id, m.wp_object_type, m.wp_object_id, r.recordset_name as label
        from dataset_release_recordset drr
        join recordset_release rr using (recordset_release_id)
        join recordset r on r.recordset_id = rr.recordset_id
        join wp_object_map m
          on m.posda_object_type = 'recordset'
         and m.posda_object_id = r.recordset_id
         and m.wp_object_type = 'download'
        where drr.dataset_release_id = $1
        order by r.recordset_id, m.map_id;
        """

    try:
        release_rows = await db.fetch(release_q, [release_id])
    except Exception as e:
        db_error(e, operation="publishing dataset release", context={"release_id": release_id})

    if not release_rows:
        api_error("NOT_FOUND", "Dataset release not found", {"release_id": release_id}, 404)

    release = release_rows[0]
    status = release["release_status"]
    if status != "released":
        api_error(
            "CONFLICT",
            {
                "draft": "This release is still a draft -- finalize it in Bundle before going live.",
                "live": "This release is already live.",
                "retracted": "This release was retracted and cannot be published.",
            }.get(status, f"A release must be 'released' to go live, not '{status}'."),
            {"release_id": release_id, "release_status": status},
            409,
        )

    try:
        counts = (await db.fetch(transfers_q, [release_id]))[0]
        unlinked_rows = await db.fetch(unlinked_q, [release_id])
        collection_rows = await db.fetch(collection_q, [release["dataset_id"]])
        download_rows = await db.fetch(downloads_q, [release_id])
    except Exception as e:
        db_error(e, operation="publishing dataset release", context={"release_id": release_id})

    if counts["total"] == 0:
        api_error(
            "CONFLICT",
            "This release has no transfers -- its data has not been sent anywhere.",
            {"release_id": release_id},
            409,
        )
    if counts["delivered"] < counts["total"]:
        api_error(
            "CONFLICT",
            f"{counts['total'] - counts['delivered']} of {counts['total']} transfers "
            "have not completed -- the data is not in place yet.",
            {
                "release_id": release_id,
                "transfers_total": counts["total"],
                "transfers_delivered": counts["delivered"],
            },
            409,
        )

    if not collection_rows:
        api_error(
            "VALIDATION_ERROR",
            "The dataset has no WordPress page linked -- link it in Setup first.",
            {"release_id": release_id, "dataset_id": release["dataset_id"]},
            422,
        )
    if unlinked_rows:
        names = ", ".join(r["recordset_name"] for r in unlinked_rows)
        api_error(
            "VALIDATION_ERROR",
            f"These recordsets have no WordPress download page: {names}. "
            "Link them in Setup before going live.",
            {
                "release_id": release_id,
                "recordset_ids": [r["recordset_id"] for r in unlinked_rows],
            },
            422,
        )

    # Processed is IDC's published: the release goes live with IDC, not ahead of
    # it. Only transfers still routed to count, as in transfers_q. Refuses when
    # the status can't be read, since it can't confirm IDC has published.
    for idc_row in await db.fetch(idc_transfers_q, [release_id]):
        status, reason = await asyncio.to_thread(
            idc_bucket.status_or_unavailable, idc_row["base_gcs_url"] or ""
        )
        if status != idc_bucket.STATUS_PROCESSED:
            api_error(
                "CONFLICT",
                "IDC hasn't published this version yet "
                + (f"(status: {status or 'not set to Ready'})." if reason is None
                   else "(its status couldn't be read)."),
                {"release_id": release_id, "status": status, "reason": reason},
                409,
            )

    # Transfers only stage files, and manifests are attached by hand; Disseminate
    # points each page at its file. Publishing before that would put the previous
    # file live.
    stale_pages = [p for p in await wp_page_states(release_id, db) if not p["page_current"]]
    if stale_pages:
        names = ", ".join(p["recordset_name"] for p in stale_pages)
        api_error(
            "CONFLICT",
            f"These download pages still point at the previous file: {names}. "
            "Update their pages in Disseminate first.",
            {"release_id": release_id,
             "recordset_ids": [p["recordset_id"] for p in stale_pages]},
            409,
        )

    # The Croissant file describes the download pages just checked, so it is
    # generated after them and must be on the dataset page before going live.
    if not (await croissant_state(release_id, db))["page_current"]:
        api_error(
            "CONFLICT",
            "The dataset page doesn't have this release's Croissant file yet. "
            "Generate it in Disseminate first.",
            {"release_id": release_id},
            409,
        )

    # Collection page first: the download pages are listed on it, so this is the
    # order a reader would encounter them in.
    pages = list(collection_rows) + list(download_rows)

    # Sequential, not asyncio.gather: these are writes to WordPress, and the
    # report below names which page failed. Half a dozen pages at most.
    published, failed = [], []
    for page in pages:
        error = await publish_wp_page(
            db, page["map_id"], page["wp_object_type"], page["wp_object_id"]
        )
        entry = {
            "map_id": page["map_id"],
            "wp_object_type": page["wp_object_type"],
            "wp_object_id": page["wp_object_id"],
            "label": page["label"],
        }
        if error:
            failed.append({**entry, "error": error})
        else:
            published.append(entry)

    # Only a clean sweep goes live. A release marked live with a page still in
    # draft would report the cycle finished while part of it is invisible.
    release_status = status
    if not failed:
        try:
            await db.execute(
                """
                update dataset_release
                set release_status = 'live', when_updated = now(), who_updated = $2
                where dataset_release_id = $1
                """,
                [release_id, current_user.user_id],
            )
            release_status = "live"
        except Exception as e:
            db_error(e, operation="marking dataset release live", context={"release_id": release_id})

    return item_response({
        "dataset_release_id": release_id,
        "release_number": release["release_number"],
        "release_status": release_status,
        "published": published,
        "failed": failed,
    })


@router.get("/datasets/releases/{release_id}/recordsets")
# List recordset releases in a dataset release, optionally filtered to those configured for a destination
async def get_recordsets_for_dataset_release(
    release_id: int,
    destination_id: Optional[int] = Query(default=None),
    db: Database = Depends()):

    if destination_id is not None:
        query = """\
            select
                rr.recordset_id,
                rr.recordset_release_id,
                rs.recordset_name,
                rr.release_number,
                rr.release_date
            from dataset_release dr
            join dataset_release_recordset drr using (dataset_release_id)
            join recordset_release rr using (recordset_release_id)
            join recordset rs using (recordset_id)
            join recordset_destination rd
                on rs.recordset_id = rd.recordset_id and rd.destination_id = $2
            where dr.dataset_release_id = $1
              and rr.release_status = 'released'
            """
        args = [release_id, destination_id]
    else:
        query = """\
            select
                rr.recordset_id,
                rr.recordset_release_id,
                rs.recordset_name,
                rr.release_number,
                rr.release_date
            from dataset_release dr
            join dataset_release_recordset drr using (dataset_release_id)
            join recordset_release rr using (recordset_release_id)
            join recordset rs using (recordset_id)
            where dr.dataset_release_id = $1
              and rr.release_status = 'released'
            """
        args = [release_id]

    try:
        records = await db.fetch(query, args)
    except Exception as e:
        db_error(e, operation="fetching recordset releases for dataset release", context={"release_id": release_id})

    return list_response(records)


@router.post("/datasets/releases/{release_id}/recordsets/add")
# Add recordset releases to a dataset release
async def add_recordset_release_to_dataset_release(
    release_id: int,
    payload: DatasetReleaseRecordsetRequest,
    db: Database = Depends()):

    # One version per recordset per dataset release. The PK is on
    # (dataset_release_id, recordset_release_id), so nothing at the storage
    # layer stops v1 and v2 of the same recordset both being bundled -- and the
    # Bundle stage's version picker is exactly a swap. So adding a release
    # first evicts any other release of the same recordset, making "include
    # this version" a single idempotent call.
    replace_query = """
            delete from dataset_release_recordset drr
            using recordset_release existing, recordset_release incoming
            where drr.dataset_release_id = $1
              and existing.recordset_release_id = drr.recordset_release_id
              and incoming.recordset_release_id = any($2::int[])
              and existing.recordset_id = incoming.recordset_id
              and drr.recordset_release_id <> incoming.recordset_release_id
            returning drr.recordset_release_id
        """

    insert_query = """
            insert into dataset_release_recordset
            (dataset_release_id, recordset_release_id)
            select $1, id from unnest($2::int[]) as id
            on conflict do nothing
            returning recordset_release_id
        """

    count_query = """
            select count(*) as current_count
            from dataset_release_recordset
            where dataset_release_id = $1
        """

    recordset_release_ids = payload.recordset_release_ids

    if not recordset_release_ids:
        api_error(
            "VALIDATION_ERROR",
            "No records to insert",
            {"recordset_release_ids": []},
            422,
        )

    try:
        # One transaction: a partial add used to be possible (the insert ran
        # per id outside any transaction), and a re-add raised a PK violation
        # that surfaced as a 500.
        async with db.transaction() as conn:
            replaced = await conn.fetch(replace_query, release_id, recordset_release_ids)
            added = await conn.fetch(insert_query, release_id, recordset_release_ids)
            count_record = await conn.fetch(count_query, release_id)
    except Exception as e:
        db_error(
            e,
            operation="adding recordset releases to dataset release",
            context={"release_id": release_id},
        )

    return item_response(
        {
            "dataset_release_id": release_id,
            "added_recordset_release_ids": [r["recordset_release_id"] for r in added],
            "replaced_recordset_release_ids": [r["recordset_release_id"] for r in replaced],
            "current_count": count_record[0]["current_count"] if count_record else 0,
        }
    )


@router.post("/datasets/releases/{release_id}/recordsets/remove")
# Remove recordset releases from a dataset release
async def remove_recordset_release_from_dataset_release(
    release_id: int,
    payload: DatasetReleaseRecordsetRequest,
    db: Database = Depends()):

    delete_query = """
            delete from dataset_release_recordset
            where dataset_release_id = $1 and recordset_release_id = $2
            returning recordset_release_id
        """
    count_query = """
            select count(*) as current_count
            from dataset_release_recordset
            where dataset_release_id = $1
        """

    recordset_release_ids = payload.recordset_release_ids

    if not recordset_release_ids:
        api_error(
            "VALIDATION_ERROR",
            "No records to remove",
            {"recordset_release_ids": []},
            422,
        )

    removed_recordset_release_ids = []

    try:
        for recordset_release_id in recordset_release_ids:
            record = await db.fetch(delete_query, [release_id, recordset_release_id])
            if record:
                removed_recordset_release_ids.append(record[0]["recordset_release_id"])

        count_record = await db.fetch(count_query, [release_id])
    except Exception as e:
        db_error(
            e,
            operation="removing recordset releases from dataset release",
            context={"release_id": release_id},
        )

    return item_response(
        {
            "dataset_release_id": release_id,
            "removed_recordset_release_ids": removed_recordset_release_ids,
            "current_count": count_record[0]["current_count"] if count_record else 0,
        }
    )


@router.get("/datasets/releases/{release_id}/transfers")
# List transfers for a dataset release
async def get_transfers_for_dataset_release(release_id: int, db: Database = Depends()):
    # A transfer's membership is snapshotted into transfer_recordset when it
    # is created, but what it *should* carry can move afterwards: a recordset
    # gains or loses this destination in Setup, or -- the case that matters
    # most -- Bundle's version picker swaps which recordset_release the
    # dataset release carries, leaving the transfer pointed at the superseded
    # release. Nothing surfaced that, so a stale transfer would ship the wrong
    # version to an external destination silently. Compared here rather than
    # making the UI fetch both sets per row.
    #
    # Counts alone are not enough -- one added plus one removed leaves the
    # count unchanged -- so the actual and expected id sets are compared.
    query = """\
        with actual as (
            select
                tr.dataset_release_transfer_id as tid,
                array_agg(distinct tr.recordset_release_id
                          order by tr.recordset_release_id) as ids
            from transfer_recordset tr
            join dataset_release_transfer drt using (dataset_release_transfer_id)
            where drt.dataset_release_id = $1
            group by 1
        ),
        expected as (
            select
                drt.dataset_release_transfer_id as tid,
                array_agg(distinct drr.recordset_release_id
                          order by drr.recordset_release_id) as ids
            from dataset_release_transfer drt
            join dataset_release_recordset drr
                on drr.dataset_release_id = drt.dataset_release_id
            join recordset_release rr
                on rr.recordset_release_id = drr.recordset_release_id
            join recordset_destination rd
                on rd.recordset_id = rr.recordset_id
               and rd.destination_id = drt.destination_id
            where drt.dataset_release_id = $1
              and rr.release_status = 'released'
            group by 1
        ),
        files as (
            -- Per-file progress. transfer_file is materialized at the queue
            -- transition, so a draft transfer has no rows and these are 0.
            select
                tf.dataset_release_transfer_id as tid,
                count(*)                                       as total,
                count(*) filter (where tf.status = 'completed') as completed,
                count(*) filter (where tf.status = 'failed')    as failed
            from transfer_file tf
            join dataset_release_transfer drt using (dataset_release_transfer_id)
            where drt.dataset_release_id = $1
            group by 1
        )
        select
            drt.dataset_release_transfer_id,
            drt.destination_id,
            td.destination_name,
            td.destination_abbr,
            drt.transfer_name,
            drt.transfer_status,
            drt.transfer_notes,
            coalesce(cardinality(a.ids), 0) as recordset_count,
            coalesce(cardinality(e.ids), 0) as expected_recordset_count,
            coalesce(a.ids, '{}'::int[])
                is distinct from coalesce(e.ids, '{}'::int[]) as membership_drifted,
            coalesce(f.total, 0)     as file_count,
            coalesce(f.completed, 0) as completed_file_count,
            coalesce(f.failed, 0)    as failed_file_count
        from dataset_release_transfer drt
        join transfer_destination td using (destination_id)
        left join actual a   on a.tid = drt.dataset_release_transfer_id
        left join expected e on e.tid = drt.dataset_release_transfer_id
        left join files f    on f.tid = drt.dataset_release_transfer_id
        where drt.dataset_release_id = $1;
        """
    try:
        records = await db.fetch(query, [release_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching dataset release transfers",
            context={"release_id": release_id},
        )

    return list_response(records)


@router.get("/datasets/releases/{release_id}/destinations")
# List suggested destinations for a dataset release (aggregated from recordset_destination configs)
async def get_destinations_for_dataset_release(release_id: int, db: Database = Depends()):
    query = """\
        select distinct on (td.destination_id)
            td.destination_id,
            td.destination_name,
            td.destination_abbr
        from dataset_release_recordset drr
        join recordset_release rr using (recordset_release_id)
        join recordset r using (recordset_id)
        join recordset_destination rd using (recordset_id)
        join transfer_destination td using (destination_id)
        where drr.dataset_release_id = $1
          and rr.release_status = 'released'
        order by td.destination_id, rd.default_display desc
        """
    try:
        records = await db.fetch(query, [release_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching destinations for dataset release",
            context={"release_id": release_id},
        )

    return list_response(records)


@router.post("/datasets/releases/{release_id}/transfers")
# Create transfer for a dataset release — atomically links all recordset releases in one transaction
async def create_transfer_for_dataset_release(
    release_id: int,
    payload: DatasetReleaseTransferInsert,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    if payload.destination_id <= 0 or not payload.transfer_name.strip():
        api_error(
            "VALIDATION_ERROR",
            "Required transfer fields must be non-empty",
            {"required": ["destination_id", "transfer_name"]},
            422,
        )

    # A draft release is still being composed -- its membership can change under
    # a transfer that has already snapshotted it. The cycle's Transfer stage
    # hides its controls while the release is a draft, but that was UI-only
    # (TECH_DEBT #5); enforce it here so the API cannot be used around it.
    release_row = await db.fetch_one(
        "select release_status from dataset_release where dataset_release_id = $1",
        [release_id],
    )
    if not release_row:
        api_error("NOT_FOUND", "Dataset release not found", {"release_id": release_id}, 404)
    if release_row["release_status"] == "draft":
        api_error(
            "VALIDATION_ERROR",
            "Cannot create a transfer for a draft release -- finalize it first",
            {"release_id": release_id, "release_status": "draft"},
            422,
        )

    insert_transfer_query = """\
        with inserted as (
            insert into dataset_release_transfer (
                dataset_release_id,
                destination_id,
                transfer_name,
                transfer_status,
                transfer_notes,
                when_created,
                when_updated,
                who_created,
                who_updated
            )
            values ($1, $2, $3, $4, $5, now(), now(), $6, $6)
            returning
                dataset_release_transfer_id,
                destination_id,
                transfer_name,
                transfer_status,
                transfer_notes
        )
        select
            i.dataset_release_transfer_id,
            i.destination_id,
            td.destination_name,
            td.destination_abbr,
            i.transfer_name,
            i.transfer_status,
            i.transfer_notes
        from inserted i
        join transfer_destination td using (destination_id)
        """

    # Released only. A dataset release's membership includes draft recordset
    # releases while the cycle is still assembling them, and shipping one would
    # upload files that are not final -- an upload that cannot be recalled.
    get_release_recordsets_query = """\
        select drr.recordset_release_id
        from dataset_release_recordset drr
        join recordset_release rr using (recordset_release_id)
        where drr.dataset_release_id = $1
          and rr.release_status = 'released'
        """

    insert_transfer_recordset_query = """\
        insert into transfer_recordset (dataset_release_transfer_id, recordset_release_id)
        values ($1, $2)
        on conflict do nothing
        """

    transfer_values = [
        release_id,
        payload.destination_id,
        payload.transfer_name,
        payload.transfer_status,
        payload.transfer_notes,
        current_user.user_id,
    ]

    record = []
    try:
        async with db.transaction() as conn:
            rows = await conn.fetch(insert_transfer_query, *transfer_values)
            record = rows
            transfer_id = rows[0]["dataset_release_transfer_id"]

            recordset_ids = payload.recordset_release_ids
            if not recordset_ids:
                rs_rows = await conn.fetch(get_release_recordsets_query, release_id)
                recordset_ids = [r["recordset_release_id"] for r in rs_rows]

            for rs_id in recordset_ids:
                await conn.execute(insert_transfer_recordset_query, transfer_id, rs_id)

    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="creating dataset release transfer",
            context={"release_id": release_id, "destination_id": payload.destination_id},
        )

    # After the commit: it reads WordPress, which shouldn't hold a transaction.
    await ensure_idc_base_gcs_url(record[0]["dataset_release_transfer_id"], db)
    return item_response(record[0])


# -----------------------------------------RECORDSETS------------------------------------------------

@router.get("/recordsets")
# List recordsets
async def get_recordsets(
    dataset_id: Optional[int] = Query(default=None),
    search: Optional[str] = Query(default=None),
    active_only: Optional[bool] = Query(default=None),
    page: Optional[int] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    db: Database = Depends()):

    where_clauses = []
    values = []
    idx = 1

    if dataset_id is not None:
        where_clauses.append(f"r.dataset_id = ${idx}")
        values.append(dataset_id)
        idx += 1

    if search:
        where_clauses.append(
            f"""(
                r.recordset_name ilike ${idx}
                or r.recordset_doi ilike ${idx}
                or rt.recordset_type_name ilike ${idx}
            )"""
        )
        values.append(f"%{search}%")
        idx += 1

    if active_only is True:
        where_clauses.append("r.active = true")

    where_sql = f"where {' and '.join(where_clauses)}" if where_clauses else ""

    list_q = f"""\
        select
            r.recordset_id,
            r.recordset_doi,
            r.dataset_id,
            d.dataset_name,
            d.dataset_type_id,
            dt.dataset_type_name,
            r.recordset_type_id,
            rt.recordset_type_name,
            r.recordset_name,
            r.active,
            r.when_created,
            r.who_created,
            r.when_updated,
            r.who_updated
        from
            recordset r
            join recordset_type rt using (recordset_type_id)
            join dataset d using (dataset_id)
            join dataset_type dt using (dataset_type_id)
        {where_sql}
        order by r.recordset_id desc
        {page_clause(page, limit)}
        """
    count_q = f"""\
        select count(*) as total
        from recordset r
            join recordset_type rt using (recordset_type_id)
            join dataset d using (dataset_id)
        {where_sql}
        """

    try:
        records = await db.fetch(list_q, values)
        total = (await db.fetch(count_q, values))[0]["total"]
    except Exception as e:
        db_error(e, operation="fetching recordsets")

    return paged_response(records, total, page, limit)


@router.post("/recordsets")
# Create recordset
async def create_recordset(
    payload: RecordsetCreate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    if (
        not payload.recordset_name.strip()
        or payload.recordset_type_id <= 0
        or payload.dataset_id <= 0
    ):
        api_error(
            "VALIDATION_ERROR",
            "Required recordset fields must be non-empty",
            {
                "required": [
                    "recordset_type_id",
                    "recordset_name",
                    "dataset_id",
                ]
            },
            422,
        )

    query = """\
        insert into recordset (
            recordset_doi,
            dataset_id,
            recordset_type_id,
            recordset_name,
            active,
            when_created,
            when_updated,
            who_created,
            who_updated
        )
        values ($1, $2, $3, $4, $5, now(), now(), $6, $6)
        returning
            recordset_id,
            recordset_doi,
            dataset_id,
            recordset_type_id,
            recordset_name,
            active,
            when_created,
            when_updated
        """

    values = [
        payload.recordset_doi,
        payload.dataset_id,
        payload.recordset_type_id,
        payload.recordset_name,
        payload.active,
        current_user.user_id,
    ]

    try:
        record = await db.fetch(query, values)
    except Exception as e:
        db_error(
            e,
            operation="creating recordset",
        )

    return item_response(record[0])


@router.get("/recordsets/{recordset_id}")
# Get recordset detail
async def get_recordset(recordset_id: int, db: Database = Depends()):
    query = """\
        select
            r.recordset_id,
            r.recordset_doi,
            r.dataset_id,
            d.dataset_name,
            d.dataset_type_id,
            dt.dataset_type_name,
            r.recordset_type_id,
            rt.recordset_type_name,
            r.recordset_name,
            r.active,
            r.when_created,
            r.who_created,
            r.when_updated,
            r.who_updated
        from
            recordset r
            join recordset_type rt using (recordset_type_id)
            join dataset d using (dataset_id)
            join dataset_type dt using (dataset_type_id)
        where
            r.recordset_id = $1;
        """
    try:
        record = await db.fetch(query, [recordset_id])
    except Exception as e:
        db_error(e, operation="fetching recordset", context={"recordset_id": recordset_id})

    if not record:
        api_error("NOT_FOUND", "Recordset not found", {"recordset_id": recordset_id}, 404)

    return item_response(record[0])


@router.put("/recordsets/{recordset_id}")
# Update recordset
async def update_recordset(
    recordset_id: int,
    payload: RecordsetUpdate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    updates = []
    values = []
    idx = 1

    def add_text_field(column_name: str, value: Optional[str]):
        nonlocal idx
        if value is None:
            return

        if not value.strip():
            api_error("VALIDATION_ERROR", f"{column_name} must be non-empty", {"field": column_name}, 422)

        updates.append(f"{column_name} = ${idx}")
        values.append(value)
        idx += 1

    # recordset_doi is nullable and optional, so clearing it is a real edit --
    # which add_text_field cannot express: None means "not provided" and is
    # skipped, and "" is rejected as empty, so the DOI could never be removed
    # once set. model_fields_set separates the two cases: absent from the body
    # means leave it alone, present-but-blank means clear it.
    if "recordset_doi" in payload.model_fields_set:
        updates.append(f"recordset_doi = ${idx}")
        values.append((payload.recordset_doi or "").strip() or None)
        idx += 1

    add_text_field("recordset_name", payload.recordset_name)

    if payload.recordset_type_id is not None:
        updates.append(f"recordset_type_id = ${idx}")
        values.append(payload.recordset_type_id)
        idx += 1

    if payload.dataset_id is not None:
        updates.append(f"dataset_id = ${idx}")
        values.append(payload.dataset_id)
        idx += 1

    if payload.active is not None:
        updates.append(f"active = ${idx}")
        values.append(payload.active)
        idx += 1

    if not updates:
        api_error("VALIDATION_ERROR", "No recordset fields were provided", {}, 422)

    updates.append("when_updated = now()")
    updates.append(f"who_updated = ${idx}")
    values.append(current_user.user_id)
    idx += 1

    recordset_id_placeholder = idx
    values.append(recordset_id)

    query = f"""\
        with updated as (
            update recordset
            set {', '.join(updates)}
            where recordset_id = ${recordset_id_placeholder}
            returning
                recordset_id,
                recordset_doi,
                dataset_id,
                recordset_type_id,
                recordset_name,
                active,
                when_created,
                who_created,
                when_updated,
                who_updated
        )
        select
            u.recordset_id,
            u.recordset_doi,
            u.dataset_id,
            d.dataset_name,
            d.dataset_type_id,
            dt.dataset_type_name,
            u.recordset_type_id,
            rt.recordset_type_name,
            u.recordset_name,
            u.active,
            u.when_created,
            u.who_created,
            u.when_updated,
            u.who_updated
        from updated u
        join recordset_type rt using (recordset_type_id)
        join dataset d using (dataset_id)
        join dataset_type dt using (dataset_type_id)
        """

    try:
        record = await db.fetch(query, values)
    except Exception as e:
        db_error(
            e,
            operation="updating recordset",
            context={"recordset_id": recordset_id},
        )

    if not record:
        api_error("NOT_FOUND", "Recordset not found", {"recordset_id": recordset_id}, 404)

    return item_response(record[0])


@router.get("/recordsets/{recordset_id}/drafts")
# List draft releases for a recordset
async def get_recordset_drafts(recordset_id: int, db: Database = Depends()):
    query = """\
        select
            r.recordset_draft_id,
            r.recordset_id,
            r.cloned_from_release_id,
            r.draft_name,
            r.draft_status,
            r.draft_notes,
            r.when_created,
            r.who_created,
            r.when_updated,
            r.who_updated,
            count(rdf.file_id)::int as file_count
        from
            recordset_draft r
            left join recordset_draft_file rdf using (recordset_draft_id)
        where
            r.recordset_id = $1
        and
            r.draft_status <> 'deleted'
        group by
            r.recordset_draft_id,
            r.recordset_id,
            r.cloned_from_release_id,
            r.draft_name,
            r.draft_status,
            r.draft_notes,
            r.when_created,
            r.who_created,
            r.when_updated,
            r.who_updated
        order by
            r.recordset_draft_id;
        """
    try:
        records = await db.fetch(query, [recordset_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching recordset drafts",
            context={"recordset_id": recordset_id},
        )

    return list_response(records)


@router.get("/recordsets/{recordset_id}/releases")
# List immutable releases for a recordset
async def get_recordset_releases(recordset_id: int, db: Database = Depends()):
    query = """\
        select
            r.recordset_release_id,
            r.recordset_id,
            r.release_number,
            r.release_status,
            r.release_date,
            r.release_notes,
            r.release_doi,
            r.when_created,
            r.who_created,
            r.when_updated,
            r.who_updated,
            count(rrf.file_id)::int as file_count
        from
            recordset_release r
            left join recordset_release_file rrf using (recordset_release_id)
        where
            r.recordset_id = $1
        group by
            r.recordset_release_id,
            r.recordset_id,
            r.release_number,
            r.release_status,
            r.release_date,
            r.release_notes,
            r.release_doi,
            r.when_created,
            r.who_created,
            r.when_updated,
            r.who_updated
        order by
            r.release_number;
        """
    try:
        records = await db.fetch(query, [recordset_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching recordset releases",
            context={"recordset_id": recordset_id},
        )

    return list_response(records)


@router.get("/recordsets/{recordset_id}/destinations")
# List destinations for a recordset
async def get_recordset_destinations(recordset_id: int, db: Database = Depends()):
    query = """\
        select
            rd.destination_id,
            td.destination_name,
            td.destination_abbr,
            rd.default_display
        from recordset_destination rd
            join transfer_destination td using (destination_id)
        where
            rd.recordset_id = $1;
        """
    try:
        records = await db.fetch(query, [recordset_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching recordset destinations",
            context={"recordset_id": recordset_id},
        )
    return list_response(records)


# -----------------------------------------RECORDSET DESTINATIONS------------------------------------------------

@router.get("/recordsets/{recordset_id}/destinations/{destination_id}")
# Get a destination specific configuration for a recordset
async def get_recordset_destination(recordset_id: int, destination_id: int, db: Database = Depends()):
    query = """\
        select
            rd.destination_id,
            td.destination_name,
            td.destination_abbr,
            rd.default_display
        from recordset_destination rd
            join transfer_destination td using (destination_id)
        where
            rd.recordset_id = $1 and rd.destination_id = $2;
        """
    try:
        records = await db.fetch(query, [recordset_id, destination_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching a recordset destination",
            context={"recordset_id": recordset_id, "destination_id": destination_id},
        )
    return list_response(records)


@router.put("/recordsets/{recordset_id}/destinations/{destination_id}")
# Create or update a destination configuration for a recordset
async def update_recordset_destination(
    recordset_id: int,
    destination_id: int,
    payload: DestinationUpdate,
    db: Database = Depends()
):
    updates = []
    update_values = []
    idx = 3

    if payload.default_display is not None:
        updates.append(f"default_display = ${idx}")
        update_values.append(payload.default_display)
        idx += 1

    if not updates:
        api_error("VALIDATION_ERROR", "No destination fields were provided", {}, 422)

    exists_query = """\
        select 1
        from recordset_destination
        where recordset_id = $1 and destination_id = $2
        limit 1
    """

    has_any_query = """\
        select 1
        from recordset_destination
        where recordset_id = $1
        limit 1
    """

    clear_default_query = """\
        update recordset_destination
        set default_display = false
        where recordset_id = $1
          and destination_id <> $2
          and default_display = true
    """

    has_default_query = """\
        select 1
        from recordset_destination
        where recordset_id = $1 and default_display = true
        limit 1
    """

    # Lowest destination_id, matching what the delete path promotes.
    promote_query = """\
        update recordset_destination
        set default_display = true
        where recordset_id = $1
          and destination_id = (
              select destination_id
              from recordset_destination
              where recordset_id = $1 and destination_id <> $2
              order by destination_id
              limit 1
          )
        returning destination_id
    """

    insert_query = """\
        insert into recordset_destination (
            recordset_id,
            destination_id,
            default_display
        )
        values ($1, $2, $3)
        returning *
    """

    record = []

    try:
        async with db.transaction() as conn:
            existing = await conn.fetch(exists_query, recordset_id, destination_id)

            if existing:
                if payload.default_display is True:
                    await conn.execute(clear_default_query, recordset_id, destination_id)

                update_query = f"""\
                    update recordset_destination
                    set {', '.join(updates)}
                    where recordset_id = $1 and destination_id = $2
                    returning *
                """

                record = await conn.fetch(
                    update_query,
                    recordset_id,
                    destination_id,
                    *update_values,
                )

                # Insert already guarantees the first destination is the
                # default, and delete promotes another when it removes one.
                # Clearing the flag here was the remaining way to leave a
                # recordset with destinations but no default -- which the
                # WordPress precedence check and the manifests both read.
                #
                # Only when nothing is left marked default: clearing the flag on
                # a row that was not the default changes nothing to repair.
                if payload.default_display is False and not await conn.fetch(
                    has_default_query, recordset_id
                ):
                    promoted = await conn.fetch(
                        promote_query, recordset_id, destination_id
                    )
                    if not promoted:
                        # Nothing to promote: this is the only destination.
                        # Silently re-setting the flag would report success for
                        # a request that changed nothing, so say so instead.
                        api_error(
                            "VALIDATION_ERROR",
                            "A recordset's only destination has to be its default -- "
                            "add another destination and make that one the default, "
                            "or remove this destination entirely",
                            {
                                "recordset_id": recordset_id,
                                "destination_id": destination_id,
                            },
                            422,
                        )
            else:
                if payload.default_display is None:
                    api_error(
                        "VALIDATION_ERROR",
                        "default_display is required for insert",
                        {
                            "required": ["default_display"],
                            "recordset_id": recordset_id,
                            "destination_id": destination_id,
                        },
                        422,
                    )

                # A recordset's first destination is always its default --
                # never leave one with destinations but none marked default.
                has_any = await conn.fetch(has_any_query, recordset_id)
                effective_default = True if not has_any else payload.default_display

                if effective_default is True:
                    await conn.execute(clear_default_query, recordset_id, destination_id)

                record = await conn.fetch(
                    insert_query,
                    recordset_id,
                    destination_id,
                    effective_default,
                )
    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="upserting recordset destination",
            context={"recordset_id": recordset_id, "destination_id": destination_id},
        )

    if not record:
        api_error(
            "INTERNAL_ERROR",
            "Upsert failed",
            {"recordset_id": recordset_id, "destination_id": destination_id},
            500,
        )

    return item_response(record[0])


@router.delete("/recordsets/{recordset_id}/destinations/{destination_id}")
# Remove a destination configuration from a recordset. If the deleted row was
# the default and others remain, promote the lowest destination_id to default
# -- a recordset with any destinations should never be left with none marked
# default. The user can re-pick the right one afterward via the edit modal.
async def delete_recordset_destination(recordset_id: int, destination_id: int, db: Database = Depends()):
    try:
        async with db.transaction() as conn:
            rows = await conn.fetch(
                """
                delete from recordset_destination
                where recordset_id = $1 and destination_id = $2
                returning recordset_id, destination_id, default_display
                """,
                recordset_id, destination_id,
            )

            if rows and rows[0]["default_display"]:
                await conn.execute(
                    """
                    update recordset_destination
                    set default_display = true
                    where recordset_id = $1
                      and destination_id = (
                          select destination_id
                          from recordset_destination
                          where recordset_id = $1
                          order by destination_id
                          limit 1
                      )
                    """,
                    recordset_id,
                )
    except Exception as e:
        db_error(
            e,
            operation="deleting recordset destination",
            context={"recordset_id": recordset_id, "destination_id": destination_id},
        )

    if not rows:
        api_error(
            "NOT_FOUND",
            "Destination configuration not found",
            {"recordset_id": recordset_id, "destination_id": destination_id},
            404,
        )

    return item_response({"deleted": True, "recordset_id": recordset_id, "destination_id": destination_id})

# -----------------------------------------RECORDSET DRAFTS-----------------------------------------------

@router.post("/recordsets/{recordset_id}/drafts")
# Create one recordset draft from any single source -- an activity timepoint, a
# previous release (clone), or empty. Auto-names when no name is given and
# enforces one open draft per recordset (the policy the cycle view assumes).
async def create_recordset_draft(
    recordset_id: int,
    payload: RecordsetDraftInsert,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    if payload.activity_timepoint_id is not None and payload.cloned_from_release_id is not None:
        api_error(
            "VALIDATION_ERROR",
            "A draft has a single source: provide activity_timepoint_id OR cloned_from_release_id, not both",
            {
                "activity_timepoint_id": payload.activity_timepoint_id,
                "cloned_from_release_id": payload.cloned_from_release_id,
            },
            422,
        )

    open_draft_q = """
        select recordset_draft_id from recordset_draft
        where recordset_id = $1 and draft_status not in ('published', 'deleted')
        limit 1
        """
    # Released only: a draft release has a null release_number, and `desc`
    # sorts nulls first -- so this would otherwise return the in-progress draft
    # release and next_number would be null + 1.
    latest_release_q = """
        select recordset_release_id, release_number
        from recordset_release
        where recordset_id = $1 and release_status = 'released'
        order by release_number desc
        limit 1
        """
    timepoint_q = "select activity_timepoint_id from activity_timepoint where activity_timepoint_id = $1"
    validate_release_q = "select 1 from recordset_release where recordset_release_id = $1 limit 1"
    insert_draft_q = """\
        insert into recordset_draft (
            recordset_id, cloned_from_release_id, draft_name, draft_notes, draft_status,
            when_created, when_updated, who_created, who_updated
        )
        values ($1, $2, $3, $4, $5, now(), now(), $6, $6)
        returning *;
    """
    # Non-DICOM files carry their file_import name; DICOM stays null (see the
    # add_dataset_module_tables DDL / file-name notes).
    populate_from_timepoint_q = """
        insert into recordset_draft_file
            (recordset_draft_id, file_id, file_name, activity_timepoint_id)
        select $1, atf.file_id,
               case when f.is_dicom_file then null
                    else (select fi.file_name
                          from file_import fi
                          where fi.file_id = atf.file_id
                          order by fi.file_import_time desc nulls last, fi.import_event_id desc
                          limit 1)
               end,
               $2
        from activity_timepoint_file atf
        join file f on f.file_id = atf.file_id
        where atf.activity_timepoint_id = $2
        """
    clone_from_release_q = """\
        insert into recordset_draft_file
            (recordset_draft_id, file_id, file_name, import_event_id, activity_timepoint_id)
        select $1, rrf.file_id, rrf.file_name, rrf.import_event_id, rrf.activity_timepoint_id
        from recordset_release_file rrf
        where rrf.recordset_release_id = $2
        on conflict (recordset_draft_id, file_id, file_name) do nothing;
    """
    count_q = "select count(*)::int as file_count from recordset_draft_file where recordset_draft_id = $1"

    # The release a draft is filling exists from the start, so the cycle can
    # answer "what is this dataset release made of" during Assemble rather than
    # only after Bundle. release_number and release_date stay null until
    # publish, so abandoning a draft leaves no gap in the numbering.
    insert_draft_release_q = """\
        insert into recordset_release (
            recordset_id, release_status, when_created, who_created, when_updated, who_updated
        )
        values ($1, 'draft', now(), $2, now(), $2)
        returning recordset_release_id
        """
    link_draft_release_q = """\
        update recordset_draft set recordset_release_id = $2 where recordset_draft_id = $1
        """
    # Membership is written now, not at Bundle, so the row never has to be
    # rewritten: publishing mutates the release it points at. Only while a cycle
    # is open -- a draft can also be started from the recordset page with no
    # cycle running, and cycle start adopts those.
    open_cycle_q = """\
        select dr.dataset_release_id
        from recordset rs
        join dataset_release dr on dr.dataset_id = rs.dataset_id
        where rs.recordset_id = $1 and dr.release_status = 'draft'
        order by dr.release_number desc
        limit 1
        """
    # One version per recordset per dataset release: swap out whatever this
    # recordset was contributing (usually the carried-forward release).
    evict_member_q = """\
        delete from dataset_release_recordset drr
        using recordset_release existing
        where drr.dataset_release_id = $1
          and existing.recordset_release_id = drr.recordset_release_id
          and existing.recordset_id = $2
          and drr.recordset_release_id <> $3
        """
    add_member_q = """\
        insert into dataset_release_recordset (dataset_release_id, recordset_release_id)
        values ($1, $2)
        on conflict do nothing
        """

    try:
        async with db.transaction() as conn:
            # One open draft per recordset.
            existing = await conn.fetch(open_draft_q, recordset_id)
            if existing:
                api_error(
                    "CONFLICT",
                    "Recordset already has an open draft",
                    {"recordset_id": recordset_id, "recordset_draft_id": existing[0]["recordset_draft_id"]},
                    409,
                )

            # Validate the chosen source before writing anything.
            if payload.activity_timepoint_id is not None:
                if not await conn.fetch(timepoint_q, payload.activity_timepoint_id):
                    api_error("NOT_FOUND", "Timepoint not found",
                              {"activity_timepoint_id": payload.activity_timepoint_id}, 404)
            if payload.cloned_from_release_id is not None:
                if not await conn.fetch(validate_release_q, payload.cloned_from_release_id):
                    api_error("VALIDATION_ERROR", "Invalid cloned_from_release_id",
                              {"cloned_from_release_id": payload.cloned_from_release_id}, 422)

            latest = await conn.fetch(latest_release_q, recordset_id)
            next_number = (latest[0]["release_number"] + 1) if latest else None

            draft_name = (payload.draft_name or "").strip() or (
                f"Version {next_number} Draft" if next_number else "Initial Draft"
            )

            # Provenance: an explicit release for a clone; otherwise the latest
            # release as the staleness baseline (mirrors the cycle endpoint).
            cloned_from = payload.cloned_from_release_id
            if cloned_from is None and payload.activity_timepoint_id is not None:
                cloned_from = latest[0]["recordset_release_id"] if latest else None

            record = await conn.fetch(
                insert_draft_q,
                recordset_id,
                cloned_from,
                draft_name,
                payload.draft_notes,
                payload.draft_status,
                current_user.user_id,
            )
            draft_id = record[0]["recordset_draft_id"]

            if payload.activity_timepoint_id is not None:
                await conn.execute(populate_from_timepoint_q, draft_id, payload.activity_timepoint_id)
            elif payload.cloned_from_release_id is not None:
                await conn.execute(clone_from_release_q, draft_id, payload.cloned_from_release_id)

            draft_release_rows = await conn.fetch(
                insert_draft_release_q, recordset_id, current_user.user_id
            )
            draft_release_id = draft_release_rows[0]["recordset_release_id"]
            await conn.execute(link_draft_release_q, draft_id, draft_release_id)

            open_cycle = await conn.fetch(open_cycle_q, recordset_id)
            if open_cycle:
                cycle_release_id = open_cycle[0]["dataset_release_id"]
                await conn.execute(
                    evict_member_q, cycle_release_id, recordset_id, draft_release_id
                )
                await conn.execute(add_member_q, cycle_release_id, draft_release_id)

            counted = await conn.fetch(count_q, draft_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="creating recordset draft",
            context={"recordset_id": recordset_id},
        )

    result = dict(record[0])
    result["file_count"] = counted[0]["file_count"] if counted else 0
    # The insert returned the row as it was before the release was linked.
    result["recordset_release_id"] = draft_release_id
    return item_response(result)


@router.get("/recordsets/drafts/{draft_id}")
# Get draft detail
async def get_recordset_draft(
    draft_id: int,
    db: Database = Depends()):

    query = """\
        select
            rd.recordset_draft_id,
            rd.recordset_id,
            rd.cloned_from_release_id,
            rd.draft_name,
            rd.draft_status,
            rd.draft_notes,
            rd.when_created,
            rd.who_created,
            rd.when_updated,
            rd.who_updated
        from
            recordset_draft rd
        where
            rd.recordset_draft_id = $1;
        """
    try:
        record = await db.fetch_one(query, [draft_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching recordset draft",
            context={"draft_id": draft_id},
        )

    if not record:
        api_error("NOT_FOUND", "Recordset draft not found", {"draft_id": draft_id}, 404)

    return item_response(record)


@router.put("/recordsets/drafts/{draft_id}")
# Update draft metadata
async def update_recordset_draft(
    draft_id: int,
    payload: RecordsetDraftUpdate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    updates = []
    values = []
    idx = 1

    if payload.recordset_id is not None:
        updates.append(f"recordset_id = ${idx}")
        values.append(payload.recordset_id)
        idx += 1

    if payload.draft_name is not None:
        updates.append(f"draft_name = ${idx}")
        values.append(payload.draft_name)
        idx += 1

    if payload.draft_notes is not None:
        updates.append(f"draft_notes = ${idx}")
        values.append(payload.draft_notes)
        idx += 1

    if payload.draft_status is not None:
        updates.append(f"draft_status = ${idx}")
        values.append(payload.draft_status)
        idx += 1

    if payload.cloned_from_release_id is not None:
        updates.append(f"cloned_from_release_id = ${idx}")
        values.append(payload.cloned_from_release_id)
        idx += 1

    if not updates:
        api_error("VALIDATION_ERROR", "No recordset draft fields were provided", {}, 422)

    updates.append("when_updated = now()")
    updates.append(f"who_updated = ${idx}")
    values.append(current_user.user_id)
    idx += 1

    draft_id_placeholder = idx

    query = f"""\
        update
            recordset_draft
            set {', '.join(updates)}
            where recordset_draft_id = ${draft_id_placeholder}
        returning *;
    """
    values.append(draft_id)

    try:
        record = await db.fetch_one(query, values)
    except Exception as e:
        db_error(e, operation="updating recordset draft", context={"draft_id": draft_id})

    if not record:
        api_error("NOT_FOUND", "Draft recordset not found", {"draft_id": draft_id}, 404)

    return item_response(record)


@router.delete("/recordsets/drafts/{draft_id}")
# Delete draft
async def delete_recordset_draft(
    draft_id: int,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    # A soft delete on the draft, but its draft release is a real row that has
    # already displaced whatever this recordset was contributing to the open
    # cycle. Left alone, the dataset release would keep shipping a version that
    # is never going to be published.
    q_draft_release = """\
        select rd.recordset_id, rd.recordset_release_id, rr.release_status
        from recordset_draft rd
        left join recordset_release rr
            on rr.recordset_release_id = rd.recordset_release_id
        where rd.recordset_draft_id = $1
        """
    q_member_of = """\
        select dataset_release_id from dataset_release_recordset
        where recordset_release_id = $1
        """
    q_latest_released = """\
        select recordset_release_id from recordset_release
        where recordset_id = $1 and release_status = 'released'
        order by release_number desc
        limit 1
        """
    delete_query = """\
        update recordset_draft
        set
            draft_status = 'deleted',
            recordset_release_id = null,
            when_updated = now(),
            who_updated = $2
        where recordset_draft_id = $1
        returning *;
    """

    try:
        async with db.transaction() as conn:
            await _refuse_if_draft_locked(conn, draft_id)
            before = await conn.fetchrow(q_draft_release, draft_id)
            if not before:
                api_error("NOT_FOUND", "Draft not found", {"draft_id": draft_id}, 404)

            record = await conn.fetchrow(delete_query, draft_id, current_user.user_id)

            # The draft's unfinished reviews have nothing left to review; retire
            # them as cancelled so the queue, claims and rollups drop them.
            # Complete reviews stay as the record of finished work.
            await conn.execute(
                "update qc_review set review_status = 'cancelled', when_updated = now(), "
                "who_updated = $2 "
                "where recordset_draft_id = $1 and review_status in ('open', 'stale')",
                draft_id, current_user.user_id,
            )

            # Only an unpublished release is ours to remove. Once published it
            # is an immutable version that other things may already reference.
            if (
                before["recordset_release_id"] is not None
                and before["release_status"] == "draft"
            ):
                draft_release_id = before["recordset_release_id"]
                member_rows = await conn.fetch(q_member_of, draft_release_id)

                await conn.execute(
                    "delete from dataset_release_recordset where recordset_release_id = $1",
                    draft_release_id,
                )

                # Put back the version the draft displaced. Nothing records what
                # was evicted, so this is the recordset's latest published
                # release -- a reconstruction of the carry-forward state, not an
                # undo. Dropping the recordset from the release outright would
                # be the more surprising outcome.
                carry_forward = await conn.fetchrow(q_latest_released, before["recordset_id"])
                if carry_forward:
                    for m in member_rows:
                        await conn.execute(
                            """insert into dataset_release_recordset
                                   (dataset_release_id, recordset_release_id)
                               values ($1, $2) on conflict do nothing""",
                            m["dataset_release_id"],
                            carry_forward["recordset_release_id"],
                        )

                await conn.execute(
                    "delete from recordset_release where recordset_release_id = $1",
                    draft_release_id,
                )
    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="deleting recordset draft",
            context={"draft_id": draft_id},
        )

    return item_response(record)


@router.get("/recordsets/drafts/{draft_id}/files")
# List files in a draft. `dicom` filters to DICOM (true) or non-DICOM (false,
# treating unprocessed/null as non-DICOM); omit for all.
async def get_recordset_draft_files(
    draft_id: int,
    dicom: Optional[bool] = Query(default=None),
    page: Optional[int] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    db: Database = Depends()):

    if dicom is True:
        dicom_clause = "and f.is_dicom_file = true"
    elif dicom is False:
        dicom_clause = "and coalesce(f.is_dicom_file, false) = false"
    else:
        dicom_clause = ""

    list_q = f"""\
        select rf.recordset_draft_file_id, rf.file_id, rf.file_name,
               f.size, f.file_type, f.is_dicom_file
        from recordset_draft_file rf
        join file f using (file_id)
        where rf.recordset_draft_id = $1
        {dicom_clause}
        order by rf.file_name nulls first, rf.file_id
        {page_clause(page, limit)}
        """
    count_q = f"""\
        select count(*) as total
        from recordset_draft_file rf
        join file f using (file_id)
        where rf.recordset_draft_id = $1
        {dicom_clause}
        """

    try:
        records = await db.fetch(list_q, [draft_id])
        total = (await db.fetch(count_q, [draft_id]))[0]["total"]
    except Exception as e:
        db_error(
            e,
            operation="fetching recordset draft files",
            context={"draft_id": draft_id},
        )

    return paged_response(records, total, page, limit)


# One pass over a draft's or release's files. The files (a draft can hold a
# million) are first collapsed to one row per file type + series, and every
# count comes from those few thousand rows. Three separate queries each walked
# all the files, and count(distinct) over a million UIDs sorted each time.
# {file_table} / {id_column} are fixed by the callers, never user input.
_FILE_SET_SUMMARY_SQL = """
    with s as (
        select
            -- file.file_type is libmagic's full description (one per JPEG
            -- timestamp/size), so group by the file name's extension instead.
            case when fl.is_dicom_file then 'DICOM'
                 else coalesce(upper(substring(x.file_name from '[.]([^./]+)$')),
                               'no extension')
            end                               as file_type,
            fl.is_dicom_file,
            fse.file_id is not null           as has_series,
            fse.modality,
            fse.series_instance_uid,
            fs.study_instance_uid,
            fp.patient_id,
            count(*)::int                     as file_count,
            coalesce(sum(fl.size), 0)::bigint as size_bytes
        from {file_table} x
        join file fl using (file_id)
        left join file_patient fp  on fp.file_id  = x.file_id and fl.is_dicom_file
        left join file_study   fs  on fs.file_id  = x.file_id and fl.is_dicom_file
        left join file_series  fse on fse.file_id = x.file_id and fl.is_dicom_file
        where x.{id_column} = $1
        group by 1, 2, 3, 4, 5, 6, 7
    )
    select
        (select coalesce(json_agg(t order by t.file_count desc), '[]')
         from (select coalesce(file_type, 'unknown') as file_type,
                      sum(file_count)::int           as file_count,
                      sum(size_bytes)::bigint        as total_size_bytes
               from s group by file_type) t)                   as by_type,
        (select count(distinct patient_id)::int
         from s where is_dicom_file)                           as patient_count,
        (select count(distinct study_instance_uid)::int
         from s where is_dicom_file)                           as study_count,
        (select count(distinct series_instance_uid)::int
         from s where is_dicom_file)                           as series_count,
        (select coalesce(json_agg(t order by t.series_count desc), '[]')
         from (select coalesce(modality, 'unknown')            as modality,
                      count(distinct series_instance_uid)::int as series_count,
                      sum(file_count)::int                     as file_count
               from s where is_dicom_file and has_series
               group by modality) t)                           as by_modality
"""


async def _file_set_summary(
    db: Database, file_table: str, id_column: str, owner_id: int
) -> dict:
    """Counts by file type and DICOM patient/study/series/modality, in the
    shape both summary endpoints return (minus their own id field)."""
    async with db.transaction() as conn:
        # The planner overestimates the groups ~70x and picks a sort over
        # 1M rows by seven text keys (8 s); a hash takes ~0.5 s and ~10 MB.
        # Both settings end with this transaction.
        await conn.execute("set local work_mem = '64MB'")
        await conn.execute("set local enable_sort = off")
        row = await conn.fetchrow(
            _FILE_SET_SUMMARY_SQL.format(file_table=file_table, id_column=id_column),
            owner_id,
        )
    by_type = json.loads(row["by_type"])
    return {
        "total_files":      sum(r["file_count"] for r in by_type),
        "total_size_bytes": sum(r["total_size_bytes"] for r in by_type),
        "by_file_type":     by_type,
        "dicom": {
            "patient_count": row["patient_count"],
            "study_count":   row["study_count"],
            "series_count":  row["series_count"],
            "by_modality":   json.loads(row["by_modality"]),
        },
    }


@router.get("/recordsets/drafts/{draft_id}/summary")
async def get_recordset_draft_summary(
    draft_id: int,
    db: Database = Depends()):

    q_check = """
        select recordset_draft_id
        from recordset_draft
        where recordset_draft_id = $1
    """

    try:
        draft = await db.fetch_one(q_check, [draft_id])
        if not draft:
            api_error("NOT_FOUND", "Recordset draft not found", {"draft_id": draft_id}, 404)

        summary = await _file_set_summary(
            db, "recordset_draft_file", "recordset_draft_id", draft_id
        )
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="fetching draft summary", context={"draft_id": draft_id})

    return item_response({"draft_id": draft_id, **summary})



DRAFT_ADD_MODES = ("add", "replace_all")
NAME_CONFLICT_CHOICES = ("replace", "skip")

# The most recent import name of a file -- how a nameless non-DICOM file is
# named when it enters a draft.
_LATEST_IMPORT_NAME = """
    (select fi.file_name from file_import fi
     where fi.file_id = {col}
     order by fi.file_import_time desc nulls last, fi.import_event_id desc
     limit 1)
"""


def _check_draft_add_args(mode: str, on_name_conflict: Optional[str]):
    if mode not in DRAFT_ADD_MODES:
        api_error("VALIDATION_ERROR", f"mode must be one of {', '.join(DRAFT_ADD_MODES)}",
                  {"mode": mode}, 422)
    if on_name_conflict is not None and on_name_conflict not in NAME_CONFLICT_CHOICES:
        api_error("VALIDATION_ERROR",
                  f"on_name_conflict must be one of {', '.join(NAME_CONFLICT_CHOICES)}",
                  {"on_name_conflict": on_name_conflict}, 422)


async def _empty_draft(conn, draft_id: int) -> int:
    rows = await conn.fetch(
        "delete from recordset_draft_file where recordset_draft_id = $1 "
        "returning recordset_draft_file_id",
        draft_id,
    )
    return len(rows)


async def _plan_non_dicom_names(conn, draft_id: int, incoming: list[tuple[int, Optional[str]]],
                                on_name_conflict: Optional[str]
                                ) -> tuple[list[tuple[int, Optional[str]]], int, list[str]]:
    # A draft never holds two different non-DICOM files under one name (the
    # trg_recordset_draft_file_unique_non_dicom_name backstop). For an incoming
    # batch of (file_id, file_name), resolve each name collision with the draft:
    # 'replace' removes the draft's file, 'skip' drops the incoming one, and no
    # choice is a 409 naming the conflicts. An identical file is not a conflict.
    # Returns (pairs to insert, draft rows removed, names skipped).
    if not incoming:
        return incoming, 0, []
    dicom = {
        r["file_id"]: r["is_dicom"]
        for r in await conn.fetch(
            "select file_id, coalesce(is_dicom_file, false) as is_dicom "
            "from file where file_id = any($1::int[])",
            list({fid for fid, _ in incoming}),
        )
    }
    by_name: dict[str, set[int]] = {}
    for fid, name in incoming:
        if name and not dicom.get(fid, False):
            by_name.setdefault(name, set()).add(fid)
    dupes = sorted(n for n, fids in by_name.items() if len(fids) > 1)
    if dupes:
        api_error("VALIDATION_ERROR", "Two different files share a name in this batch",
                  {"names": dupes}, 422)
    if not by_name:
        return incoming, 0, []

    rows = await conn.fetch(
        """
        select rdf.recordset_draft_file_id, rdf.file_name, rdf.file_id
        from recordset_draft_file rdf
        join file f on f.file_id = rdf.file_id
        where rdf.recordset_draft_id = $1 and rdf.file_name = any($2::text[])
          and coalesce(f.is_dicom_file, false) = false
        """,
        draft_id, list(by_name),
    )
    clashing = [r for r in rows if r["file_id"] not in by_name[r["file_name"]]]
    if not clashing:
        return incoming, 0, []
    clash_names = sorted({r["file_name"] for r in clashing})
    if on_name_conflict is None:
        api_error("NAME_CONFLICT",
                  "The draft already has different files with these names",
                  {"names": clash_names}, 409)
    if on_name_conflict == "replace":
        await conn.execute(
            "delete from recordset_draft_file where recordset_draft_file_id = any($1::int[])",
            [r["recordset_draft_file_id"] for r in clashing],
        )
        return incoming, len(clashing), []
    skip = set(clash_names)
    return [(fid, n) for fid, n in incoming if n not in skip], 0, clash_names


async def _insert_draft_pairs(conn, draft_id: int,
                              pairs: list[tuple[int, Optional[str]]],
                              activity_timepoint_id: Optional[int] = None) -> list:
    if not pairs:
        return []
    return await conn.fetch(
        """
        insert into recordset_draft_file
            (recordset_draft_id, file_id, file_name, activity_timepoint_id)
        select $1, x.file_id, x.file_name, $4::int
        from unnest($2::int[], $3::text[]) as x(file_id, file_name)
        on conflict (recordset_draft_id, file_id, file_name) do nothing
        returning recordset_draft_file_id, file_id, file_name
        """,
        draft_id, [f for f, _ in pairs], [n for _, n in pairs], activity_timepoint_id,
    )


@router.post("/recordsets/drafts/{draft_id}/files/name-matches")
# Which of these file names the draft already holds -- sizes the "replace N
# same-name files" option before an upload.
async def recordset_draft_name_matches(
    draft_id: int,
    payload: RecordsetDraftNameMatches,
    db: Database = Depends()):

    rows = await db.fetch(
        "select distinct rdf.file_name from recordset_draft_file rdf "
        "join file f on f.file_id = rdf.file_id "
        "where rdf.recordset_draft_id = $1 and rdf.file_name = any($2::text[]) "
        "and coalesce(f.is_dicom_file, false) = false",
        [draft_id, payload.names],
    )
    return item_response({"matches": [r["file_name"] for r in rows]})


@router.post("/recordsets/drafts/{draft_id}/files/add")
# Add files to a draft. `mode=replace_all` empties it first; a non-DICOM name
# that collides with a different draft file needs `on_name_conflict`.
async def add_recordset_draft_files(
    draft_id: int,
    payload: RecordsetDraftFileAdd,
    db: Database = Depends()):

    # A nameless item takes its file's most recent import name if non-DICOM
    # (DICOM stays null). The same file_id may be added under different names --
    # the unique index is on (recordset_draft_id, file_id, file_name), so only an
    # exact repeat of a (file, name) pair is skipped.
    names_query = f"""
        select f.file_id,
            case when f.is_dicom_file then null
                 else {_LATEST_IMPORT_NAME.format(col="f.file_id")} end as import_name
        from file f where f.file_id = any($1::int[])
    """
    count_query = """
            select count(*) as current_count
            from recordset_draft_file
            where recordset_draft_id = $1
        """

    if not payload.files:
        api_error(
            "VALIDATION_ERROR",
            "No files to add",
            {"files": []},
            422,
        )

    _check_draft_add_args(payload.mode, payload.on_name_conflict)
    added = []
    skipped = []

    try:
        async with db.transaction() as conn:
            await _refuse_if_draft_locked(conn, draft_id)
            import_names = {
                r["file_id"]: r["import_name"]
                for r in await conn.fetch(
                    names_query, list({item.file_id for item in payload.files}))
            }
            incoming = [
                (item.file_id, item.file_name or import_names.get(item.file_id))
                for item in payload.files
            ]
            removed = await _empty_draft(conn, draft_id) if payload.mode == "replace_all" else 0
            to_insert, replaced, skipped_names = await _plan_non_dicom_names(
                conn, draft_id, incoming, payload.on_name_conflict)
            removed += replaced
            inserted = {(r["file_id"], r["file_name"]): r
                        for r in await _insert_draft_pairs(conn, draft_id, to_insert)}
            for fid, name in incoming:
                record = inserted.get((fid, name))
                if record:
                    added.append({
                        "recordset_draft_file_id": record["recordset_draft_file_id"],
                        "file_id": fid,
                        "file_name": name,
                    })
                else:
                    # Already present under this exact (file_id, file_name), or
                    # skipped for a name conflict.
                    skipped.append({"file_id": fid, "file_name": name})

            count_record = await conn.fetch(count_query, draft_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="adding files to recordset draft",
            context={"draft_id": draft_id},
        )

    return item_response(
        {
            "draft_id": draft_id,
            "added": added,
            "skipped": skipped,
            "skipped_names": skipped_names,
            "removed": removed,
            "current_count": count_record[0]["current_count"] if count_record else 0,
        }
    )


@router.post("/recordsets/drafts/{draft_id}/files/remove")
# Remove files from a draft
async def remove_recordset_draft_files(
    draft_id: int,
    payload: RecordsetDraftFileRemove,
    db: Database = Depends()):

    # Remove by membership id, scoped to this draft -- deleting one named copy
    # must leave the draft's other copies of the same content intact.
    remove_query = """
            delete from recordset_draft_file
            where recordset_draft_id = $1 and recordset_draft_file_id = $2
            returning recordset_draft_file_id;
        """
    count_query = """
            select count(*) as current_count
            from recordset_draft_file
            where recordset_draft_id = $1
        """

    if not payload.recordset_draft_file_ids:
        api_error(
            "VALIDATION_ERROR",
            "No files to remove",
            {"recordset_draft_file_ids": []},
            422,
        )

    removed = []
    not_found = []

    try:
        async with db.transaction() as conn:
            await _refuse_if_draft_locked(conn, draft_id)
            for rdf_id in payload.recordset_draft_file_ids:
                record = await conn.fetch(remove_query, draft_id, rdf_id)
                if record:
                    removed.append(record[0]["recordset_draft_file_id"])
                elif rdf_id not in not_found:
                    not_found.append(rdf_id)

            count_record = await conn.fetch(count_query, draft_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="removing files from recordset draft",
            context={"draft_id": draft_id},
        )

    return item_response(
        {
            "draft_id": draft_id,
            "removed_recordset_draft_file_ids": removed,
            "not_found_recordset_draft_file_ids": not_found,
            "current_count": count_record[0]["current_count"] if count_record else 0,
        }
    )


async def _get_recordset_wp_download(draft_id: int, db: Database) -> tuple[int, dict]:
    """Walk draft -> recordset -> linked WP download object. Returns
    (download_object_id, download). Raises api_error with a specific 4xx at
    whichever link is missing."""
    draft = await db.fetch_one(
        "select recordset_id from recordset_draft where recordset_draft_id = $1",
        [draft_id],
    )
    if not draft:
        api_error("NOT_FOUND", "Recordset draft not found", {"draft_id": draft_id}, 404)

    link = await db.fetch_one(
        """
        select wp_object_id from wp_object_map
        where posda_object_type = 'recordset'
          and wp_object_type = 'download'
          and posda_object_id = $1
        """,
        [draft["recordset_id"]],
    )
    if not link:
        api_error(
            "NOT_LINKED",
            "This recordset is not linked to a WordPress download object.",
            {"recordset_id": draft["recordset_id"]},
            422,
        )
    download_object_id = link["wp_object_id"]

    try:
        download = await wp_get(f"{wp_url('Download')}/{download_object_id}")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
    if download is None:
        api_error(
            "NOT_FOUND",
            "The linked WordPress download object was not found.",
            {"wp_download_object_id": download_object_id},
            404,
        )
    return download_object_id, download


async def _resolve_recordset_wp_download_file(draft_id: int, db: Database):
    """Walk draft -> recordset -> linked WP download object -> download_file
    media -> source_url. Returns (source_url, file_name, media) -- the media
    item itself, so a pull can record which attachment the file came from.
    Raises api_error with a specific 4xx at whichever link is missing."""
    download_object_id, download = await _get_recordset_wp_download(draft_id, db)

    media_id = (download.get("download_file") or {}).get("ID")
    if not media_id:
        api_error(
            "NO_FILE",
            "The linked download object has no download_file attached.",
            {"wp_download_object_id": download_object_id},
            422,
        )

    try:
        media = await wp_get(f"{wp_url('Media')}/{media_id}")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
    if media is None:
        api_error(
            "NOT_FOUND",
            "The download_file media object was not found.",
            {"media_id": media_id},
            404,
        )

    source_url = media.get("source_url")
    if not source_url:
        api_error(
            "NO_FILE",
            "The media object has no source_url to fetch.",
            {"media_id": media_id},
            422,
        )

    # The media's stored filename is the tail of its source_url.
    return source_url, os.path.basename(source_url), media


async def _download_wp_media(source_url: str) -> tuple[str, str, int]:
    """Fetch a WordPress media file to a temp file, hashing as it goes --
    mirrors importer's /import/file so a WP-sourced file imports and processes
    identically. Returns (temp_path, md5, size); the caller hands the temp file
    to importer.import_temp_file, which consumes it."""
    fp = tempfile.NamedTemporaryFile(dir=importer.TEMP_STORAGE_PATH, delete=False)
    m = hashlib.md5(usedforsecurity=False)
    size = 0
    try:
        async with wp_client() as client:
            async with client.stream("GET", source_url) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes():
                    m.update(chunk)
                    fp.write(chunk)
                    size += len(chunk)
        fp.close()
    except httpx.HTTPStatusError as e:
        fp.close()
        os.unlink(fp.name)
        raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
    except Exception:
        fp.close()
        os.unlink(fp.name)
        raise
    return fp.name, m.hexdigest(), size


async def _record_file_is_media(conn, file_id: int, media: dict) -> None:
    """Record that a Posda file *is* a WordPress attachment, so ensure_wp_media
    reuses it instead of uploading a copy, and Disseminate's page check sees the
    page as current. Posda is content-addressed, so file_id <-> media is
    one-to-one; either side's stale mapping is cleared before writing it. In
    the caller's transaction."""
    await conn.execute(
        """
        delete from wp_object_map
        where (posda_object_type = 'file' and posda_object_id = $1)
           or (wp_object_type = 'media' and wp_object_id = $2)
        """,
        file_id, media["id"],
    )
    await conn.execute(
        """
        insert into wp_object_map
            (posda_object_type, posda_object_id, wp_object_type, wp_object_id,
             wp_edit_url, wp_view_url, when_synced)
        values ('file', $1, 'media', $2, $3, $4, now())
        """,
        file_id, media["id"], wp_edit_url(media["id"]), media.get("link"),
    )


@router.get("/recordsets/drafts/{draft_id}/files/from-wp/preview")
# The WP download's filename and whether the draft already holds that name --
# sizes the "replace the same-name file" option before a pull.
async def preview_recordset_draft_file_from_wp(draft_id: int, db: Database = Depends()):
    _source_url, file_name, _media = await _resolve_recordset_wp_download_file(draft_id, db)
    match = await db.fetch_one(
        "select 1 from recordset_draft_file rdf join file f on f.file_id = rdf.file_id "
        "where rdf.recordset_draft_id = $1 and rdf.file_name = $2 "
        "and coalesce(f.is_dicom_file, false) = false limit 1",
        [draft_id, file_name],
    )
    return item_response({"file_name": file_name, "same_name_in_draft": bool(match)})


@router.post("/recordsets/drafts/{draft_id}/files/from-wp")
# Pull the file attached to the recordset's WP download object into the draft;
# `mode=replace_all` empties it first, and a same-named different file needs
# `on_name_conflict` (replace | skip).
async def add_recordset_draft_file_from_wp(
    draft_id: int,
    mode: str = Query(default="add"),
    on_name_conflict: Optional[str] = Query(default=None),
    db: Database = Depends()):

    _check_draft_add_args(mode, on_name_conflict)
    # Before the download, so a refusal leaves no temp file behind.
    async with db.transaction() as conn:
        await _refuse_if_draft_locked(conn, draft_id)
    source_url, file_name, media = await _resolve_recordset_wp_download_file(draft_id, db)
    temp_path, digest, size = await _download_wp_media(source_url)

    try:
        pool = db.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                created, file_id = await importer.import_temp_file(
                    temp_path,
                    digest,
                    size,
                    conn,
                    file_name,
                    import_comment="recordset draft WP import",
                    origin=source_url,
                )
                await _record_file_is_media(conn, file_id, media)

                removed = await _empty_draft(conn, draft_id) if mode == "replace_all" else 0
                to_insert, replaced, skipped_names = await _plan_non_dicom_names(
                    conn, draft_id, [(file_id, file_name)], on_name_conflict)
                removed += replaced
                record = await _insert_draft_pairs(conn, draft_id, to_insert)
                count_record = await conn.fetch(
                    "select count(*) as current_count from recordset_draft_file where recordset_draft_id = $1",
                    draft_id,
                )
    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="importing WordPress file into recordset draft",
            context={"draft_id": draft_id, "source_url": source_url},
        )

    return item_response(
        {
            "draft_id": draft_id,
            "file_id": file_id,
            "file_name": file_name,
            "created": created,
            "added": bool(record),
            "removed": removed,
            "skipped_names": skipped_names,
            "current_count": count_record[0]["current_count"] if count_record else 0,
        }
    )


# --- Aspera (Faspex) package import ---
#
# A package is imported in place into a draft by the ImportAsperaPackageToDraft
# background operation (posdatools). Starting it locks the draft
# (recordset_draft.locked_by_invocation_id); the job clears the lock when it
# ends, and a lock whose job has finished, failed or crashed counts as stale
# and is cleared by the next check.

ASPERA_IMPORT_OPERATION = "ImportAsperaPackageToDraft"
# The folder name is passed on the job's shell command line inside "...".
_UNSAFE_COMMAND_CHARS = set('"$`\\')


class AsperaPackageSource(BaseModel):
    # Exactly one: a Faspex public link, a folder under /nas/faspex, or the
    # link on the recordset's WordPress download.
    link: Optional[str] = None
    folder: Optional[str] = None
    from_wp: bool = False


# A work queue name: it becomes the work row's background_queue_name and the
# Redis list the job is pushed on.
_QUEUE_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


class AsperaImportRequest(AsperaPackageSource):
    # Queue the job here instead of the operation's work_queue_<priority>.
    # Nothing checks that a worker reads it: a wrong name leaves the job
    # waiting and the draft locked.
    queue: Optional[str] = None


_DRAFT_LOCK_Q = """
    select d.locked_by_invocation_id,
           exists (select 1 from work w
                   where w.subprocess_invocation_id = d.locked_by_invocation_id
                     and (w.finished or w.failed))
           or exists (select 1 from background_subprocess bs
                      where bs.subprocess_invocation_id = d.locked_by_invocation_id
                        and (bs.when_script_ended is not null or bs.crash is not null))
           as stale
    from recordset_draft d
    where d.recordset_draft_id = $1
"""


async def _active_draft_lock(conn, draft_id: int) -> Optional[int]:
    """The invocation holding the draft's lock, or None. A stale lock (its job
    finished, failed or crashed) is cleared here."""
    row = await conn.fetchrow(_DRAFT_LOCK_Q, draft_id)
    if row is None or row["locked_by_invocation_id"] is None:
        return None
    if row["stale"]:
        await conn.execute(
            "update recordset_draft set locked_by_invocation_id = null "
            "where recordset_draft_id = $1 and locked_by_invocation_id = $2",
            draft_id, row["locked_by_invocation_id"],
        )
        return None
    return row["locked_by_invocation_id"]


async def _refuse_if_draft_locked(conn, draft_id: int) -> None:
    holder = await _active_draft_lock(conn, draft_id)
    if holder is not None:
        api_error(
            "DRAFT_LOCKED",
            "A background import is changing this draft; try again when it finishes.",
            {"draft_id": draft_id, "subprocess_invocation_id": holder},
            409,
        )


async def _recordset_wp_aspera_link(draft_id: int, db: Database) -> str:
    download_object_id, download = await _get_recordset_wp_download(draft_id, db)
    link = download.get("download_url")
    if not link:
        api_error(
            "NO_LINK",
            "The linked download object has no download_url.",
            {"wp_download_object_id": download_object_id},
            422,
        )
    return link


def _package_folder_path(folder: str) -> Path:
    path = faspex.PACKAGES_ROOT / folder
    if (Path(folder).name != folder
            or not folder.endswith(faspex.PACKAGE_FOLDER_SUFFIX)
            or not path.is_dir()):
        api_error("NOT_FOUND", "No such Aspera package folder", {"folder": folder}, 404)
    return path


async def _resolve_aspera_package(
        draft_id: int, source: AsperaPackageSource, db: Database) -> Path:
    if sum([bool(source.link), bool(source.folder), source.from_wp]) != 1:
        api_error(
            "VALIDATION_ERROR",
            "Give exactly one of link, folder or from_wp",
            source.model_dump(),
            422,
        )
    if source.folder:
        path = await asyncio.to_thread(_package_folder_path, source.folder)
    else:
        link = source.link or await _recordset_wp_aspera_link(draft_id, db)
        try:
            path = await asyncio.to_thread(faspex.resolve_public_link, link)
        except (faspex.FaspexError, requests.RequestException, OSError) as e:
            api_error("ASPERA_LINK", str(e), {"link": link}, 422)
    if _UNSAFE_COMMAND_CHARS & set(path.name):
        api_error(
            "VALIDATION_ERROR",
            "The package folder name has characters the import job can't take",
            {"folder": path.name},
            422,
        )
    return path


def _launch_aspera_import(draft_id: int, folder: str, username: str,
                          queue: Optional[str] = None) -> tuple[int, str]:
    """Queue the import job, on `queue` if given; return its
    subprocess_invocation_id and the queue it went on. Uses its own
    connection: posda.database shares one per process across threads, and
    launch toggles autocommit and commits on it."""
    conn = psycopg2.connect(dbname="posda_files")
    conn.autocommit = True  # launch() expects posda.database's autocommit mode
    try:
        operation = background_launch.load_operation(conn, ASPERA_IMPORT_OPERATION)
        background_launch.check_launchable(operation)
        params = background_launch.resolve_parameters(
            operation,
            {"draft_id": str(draft_id), "package_folder": folder, "notify": username},
        )
        plan = background_launch.LaunchPlan(
            operation=operation, params=params, input_lines=[], user=username,
            queue_name_override=queue)
        result = background_launch.launch(
            conn, plan, import_file=launch_import_file, push_work=launch_push_work)
        return result.subprocess_invocation_id, result.queue_name
    finally:
        conn.close()


@router.get("/recordsets/drafts/aspera/packages")
# The Aspera package folders under /nas/faspex, for the "pick a folder" source.
async def list_aspera_packages():
    names = await asyncio.to_thread(os.listdir, faspex.PACKAGES_ROOT)
    packages = []
    for name in sorted(names):
        if not name.endswith(faspex.PACKAGE_FOLDER_SUFFIX):
            continue
        title, _, package_uuid = name.removesuffix(
            faspex.PACKAGE_FOLDER_SUFFIX).rpartition(" - ")
        packages.append({"folder": name, "title": title, "package_uuid": package_uuid})
    return list_response(packages)


@router.get("/recordsets/drafts/{draft_id}/files/from-aspera/preview")
# What an import would add: the package folder and each file's in-package name
# and path (a stub's target under /nas). Imports nothing.
async def preview_recordset_draft_files_from_aspera(
        draft_id: int,
        link: Optional[str] = Query(default=None),
        folder: Optional[str] = Query(default=None),
        from_wp: bool = Query(default=False),
        db: Database = Depends()):

    source = AsperaPackageSource(link=link, folder=folder, from_wp=from_wp)
    path = await _resolve_aspera_package(draft_id, source, db)
    try:
        files = await asyncio.to_thread(lambda: list(faspex.package_files(path)))
    except (faspex.FaspexError, OSError) as e:
        api_error("ASPERA_PACKAGE", str(e), {"folder": path.name}, 422)
    return item_response({
        "folder": path.name,
        "file_count": len(files),
        "files": [
            {"file_name": name, "path": str(p), "is_stub": not p.is_relative_to(path)}
            for name, p in files
        ],
    })


@router.post("/recordsets/drafts/{draft_id}/files/from-aspera")
# Start importing an Aspera package into the draft: lock it and queue the job.
async def start_recordset_draft_import_from_aspera(
        draft_id: int,
        payload: AsperaImportRequest,
        current_user: User = logged_in_user,
        db: Database = Depends()):

    if payload.queue is not None and not _QUEUE_NAME.fullmatch(payload.queue):
        api_error(
            "VALIDATION_ERROR",
            "A queue name is 1-64 letters, digits, _ or -",
            {"queue": payload.queue},
            422,
        )
    path = await _resolve_aspera_package(draft_id, payload, db)
    async with db.transaction() as conn:
        # Holding the row serializes concurrent starts; a job that ends before
        # this commits waits here to clear its lock.
        draft = await conn.fetchrow(
            "select recordset_draft_id from recordset_draft "
            "where recordset_draft_id = $1 for update",
            draft_id,
        )
        if not draft:
            api_error("NOT_FOUND", "Recordset draft not found", {"draft_id": draft_id}, 404)
        await _refuse_if_draft_locked(conn, draft_id)
        try:
            invocation_id, queue_name = await asyncio.to_thread(
                _launch_aspera_import, draft_id, path.name, current_user.username,
                payload.queue)
        except background_launch.LaunchError as e:
            api_error("LAUNCH_FAILED", str(e), {"operation": ASPERA_IMPORT_OPERATION}, 500)
        await conn.execute(
            "update recordset_draft set locked_by_invocation_id = $1 "
            "where recordset_draft_id = $2",
            invocation_id, draft_id,
        )
    return item_response({
        "draft_id": draft_id,
        "folder": path.name,
        "subprocess_invocation_id": invocation_id,
        "queue": queue_name,
    })


@router.get("/recordsets/drafts/{draft_id}/import-status")
# Whether a background import holds the draft, and how its job is doing.
async def get_recordset_draft_import_status(draft_id: int, db: Database = Depends()):
    async with db.transaction() as conn:
        if not await conn.fetchval(
                "select 1 from recordset_draft where recordset_draft_id = $1", draft_id):
            api_error("NOT_FOUND", "Recordset draft not found", {"draft_id": draft_id}, 404)
        holder = await _active_draft_lock(conn, draft_id)
        job = None
        if holder is not None:
            job = await conn.fetchrow(
                """
                select si.subprocess_invocation_id, si.when_invoked,
                       w.status, w.running, w.finished, w.failed,
                       bs.when_script_started, bs.when_script_ended, bs.crash
                from subprocess_invocation si
                left join work w using (subprocess_invocation_id)
                left join background_subprocess bs using (subprocess_invocation_id)
                where si.subprocess_invocation_id = $1
                """,
                holder,
            )
        # The job's comment is the only link from its import event to the draft
        # (ImportAsperaPackageToDraft.py). It makes the event once it has
        # listed the whole package, and closes it after the last file.
        last_import = await conn.fetchrow(
            """
            select import_event_id, import_origin, import_expected_count,
                   import_time, import_close_time
            from import_event
            where import_comment = $1
            order by import_event_id desc
            limit 1
            """,
            f"Aspera package into recordset draft {draft_id}",
        )
    return item_response({
        "draft_id": draft_id,
        "locked": holder is not None,
        "job": dict(job) if job else None,
        "last_import": dict(last_import) if last_import else None,
    })


class DraftDiffResponse(BaseModel):
    draft_id: int
    compare_type: str  # "release" | "draft" | "activity"
    compare_id: int
    compare_timepoint_id: Optional[int] = None
    added_file_ids: list[int]
    removed_file_ids: list[int]
    added_count: int
    removed_count: int
    unchanged_count: int


class SeriesApplyEntry(BaseModel):
    activity_series_uid: str
    action: str  # "replace" | "add"
    target_series_uid: Optional[str] = None  # required when action == "replace"


class SeriesApplyRequest(BaseModel):
    compare_timepoint_id: int
    compare_activity_id: Optional[int] = None
    entries: list[SeriesApplyEntry] = []
    # Also pull the activity's non-DICOM files not already in the draft.
    include_non_dicom: bool = False
    # replace | skip for a non-DICOM name already used by a different file.
    on_name_conflict: Optional[str] = None


# Insert one activity series' files into the draft (DICOM -> null name). Shared
# by replace and add; on conflict skips an exact (file, name) repeat.
_INSERT_SERIES_FILES_Q = """
    insert into recordset_draft_file
        (recordset_draft_id, file_id, file_name, activity_timepoint_id)
    select $1, atf.file_id,
           case when f.is_dicom_file then null
                else (select fi.file_name
                      from file_import fi
                      where fi.file_id = atf.file_id
                      order by fi.file_import_time desc nulls last, fi.import_event_id desc
                      limit 1)
           end,
           $2
    from activity_timepoint_file atf
    join file f          on f.file_id = atf.file_id
    join file_series fse on fse.file_id = atf.file_id
    where atf.activity_timepoint_id = $2 and fse.series_instance_uid = $3
    on conflict (recordset_draft_id, file_id, file_name) do nothing
    returning recordset_draft_file_id
"""

_DELETE_SERIES_FILES_Q = """
    delete from recordset_draft_file
    where recordset_draft_id = $1
      and file_id in (select file_id from file_series where series_instance_uid = $2)
    returning recordset_draft_file_id
"""

# A timepoint's non-DICOM files, named by their latest import, that the draft
# doesn't already hold under that (file, name).
_TIMEPOINT_NON_DICOM_Q = f"""
    select x.file_id, x.file_name from (
        select atf.file_id, {_LATEST_IMPORT_NAME.format(col="atf.file_id")} as file_name
        from activity_timepoint_file atf
        join file f on f.file_id = atf.file_id
        where atf.activity_timepoint_id = $2 and coalesce(f.is_dicom_file, false) = false
    ) x
    where not exists (
        select 1 from recordset_draft_file rdf
        where rdf.recordset_draft_id = $1 and rdf.file_id = x.file_id
          and rdf.file_name is not distinct from x.file_name)
"""


async def _add_timepoint_non_dicom(conn, draft_id: int, timepoint_id: int,
                                   on_name_conflict: Optional[str]
                                   ) -> tuple[int, int, list[str]]:
    # Bring a timepoint's non-DICOM files into the draft, resolving name
    # collisions like every other source. Returns (added, removed, skipped).
    rows = await conn.fetch(_TIMEPOINT_NON_DICOM_Q, draft_id, timepoint_id)
    to_insert, removed, skipped = await _plan_non_dicom_names(
        conn, draft_id, [(r["file_id"], r["file_name"]) for r in rows], on_name_conflict)
    added = await _insert_draft_pairs(conn, draft_id, to_insert, timepoint_id)
    return len(added), removed, skipped


@router.post("/recordsets/drafts/{draft_id}/series/apply")
# Apply an activity's DICOM series to the draft: per entry, replace (remove the
# target series' files, add the activity series') or add. All-or-nothing so a
# partial correction can't land. Other series in the draft are untouched.
async def apply_recordset_draft_series(
    draft_id: int,
    payload: SeriesApplyRequest,
    db: Database = Depends()):

    if not payload.entries and not payload.include_non_dicom:
        api_error("VALIDATION_ERROR", "Nothing to apply", {"entries": []}, 422)

    for entry in payload.entries:
        if entry.action not in ("replace", "add"):
            api_error(
                "VALIDATION_ERROR",
                f"Unknown action '{entry.action}'",
                {"activity_series_uid": entry.activity_series_uid},
                422,
            )
        if entry.action == "replace" and not entry.target_series_uid:
            api_error(
                "VALIDATION_ERROR",
                "target_series_uid is required to replace a series",
                {"activity_series_uid": entry.activity_series_uid},
                422,
            )

    draft = await db.fetch_one(
        "select recordset_draft_id from recordset_draft where recordset_draft_id = $1",
        [draft_id],
    )
    if not draft:
        api_error("NOT_FOUND", "Recordset draft not found", {"draft_id": draft_id}, 404)

    if payload.compare_activity_id is not None:
        tp = await db.fetch_one(
            """
            select activity_timepoint_id from activity_timepoint
            where activity_timepoint_id = $1 and activity_id = $2
            """,
            [payload.compare_timepoint_id, payload.compare_activity_id],
        )
        if tp is None:
            api_error(
                "NOT_FOUND",
                f"Timepoint {payload.compare_timepoint_id} not found for activity {payload.compare_activity_id}",
                {"compare_timepoint_id": payload.compare_timepoint_id},
                404,
            )

    _check_draft_add_args("add", payload.on_name_conflict)
    series_replaced = 0
    series_added = 0
    files_removed = 0
    files_added = 0
    non_dicom_added = 0
    non_dicom_skipped: list[str] = []

    try:
        async with db.transaction() as conn:
            await _refuse_if_draft_locked(conn, draft_id)
            for entry in payload.entries:
                if entry.action == "replace":
                    removed = await conn.fetch(
                        _DELETE_SERIES_FILES_Q, draft_id, entry.target_series_uid
                    )
                    files_removed += len(removed)
                    series_replaced += 1
                else:
                    series_added += 1

                added = await conn.fetch(
                    _INSERT_SERIES_FILES_Q,
                    draft_id,
                    payload.compare_timepoint_id,
                    entry.activity_series_uid,
                )
                files_added += len(added)

            if payload.include_non_dicom:
                non_dicom_added, nd_removed, non_dicom_skipped = await _add_timepoint_non_dicom(
                    conn, draft_id, payload.compare_timepoint_id, payload.on_name_conflict)
                files_removed += nd_removed

            count_record = await conn.fetch(
                "select count(*) as current_count from recordset_draft_file where recordset_draft_id = $1",
                draft_id,
            )
    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="applying series to recordset draft",
            context={"draft_id": draft_id},
        )

    return item_response({
        "draft_id": draft_id,
        "series_replaced": series_replaced,
        "series_added": series_added,
        "files_removed": files_removed,
        "files_added": files_added,
        "non_dicom_added": non_dicom_added,
        "non_dicom_skipped_names": non_dicom_skipped,
        "current_count": count_record[0]["current_count"] if count_record else 0,
    })


# --- Series-level reconcile: counts + search + bulk operations ---------------
# Lists don't scale (a dataset can have thousands of series), so the UI works
# from counts (series-summary) and a filtered, paged search (series-search); the
# write ops below are all server-computed set operations by SeriesInstanceUID.

# DICOM series UIDs present in an activity timepoint / a draft.
_SOURCE_UIDS = """
    select distinct fse.series_instance_uid
    from activity_timepoint_file atf
    join file f          on f.file_id = atf.file_id and f.is_dicom_file = true
    join file_series fse on fse.file_id = atf.file_id
    where atf.activity_timepoint_id = $2
"""
_DRAFT_UIDS = """
    select distinct fse.series_instance_uid
    from recordset_draft_file rdf
    join file f          on f.file_id = rdf.file_id and f.is_dicom_file = true
    join file_series fse on fse.file_id = rdf.file_id
    where rdf.recordset_draft_id = $1
"""

# Series present in BOTH the draft and the timepoint whose file sets actually
# differ (files are content-addressed, so a differing file_id == changed content).
# Matched-but-identical series are excluded -- re-adding them would be no-op churn.
# $1 draft, $2 timepoint.
_CHANGED_SERIES_UIDS = """
    with draft_sf as (
        select fse.series_instance_uid as uid, rdf.file_id
        from recordset_draft_file rdf
        join file f          on f.file_id = rdf.file_id and f.is_dicom_file = true
        join file_series fse on fse.file_id = rdf.file_id
        where rdf.recordset_draft_id = $1
    ),
    source_sf as (
        select fse.series_instance_uid as uid, atf.file_id
        from activity_timepoint_file atf
        join file f          on f.file_id = atf.file_id and f.is_dicom_file = true
        join file_series fse on fse.file_id = atf.file_id
        where atf.activity_timepoint_id = $2
    ),
    matched as (
        select uid from draft_sf intersect select uid from source_sf
    )
    select distinct uid from (
        select uid, file_id from draft_sf  except select uid, file_id from source_sf
        union all
        select uid, file_id from source_sf except select uid, file_id from draft_sf
    ) diff
    where uid in (select uid from matched)
"""

# Insert an activity timepoint's DICOM files for the given series UIDs (DICOM ->
# null name). $1 draft, $2 timepoint, $3 uid array.
_INSERT_SOURCE_SERIES_BY_UIDS = """
    insert into recordset_draft_file
        (recordset_draft_id, file_id, file_name, activity_timepoint_id)
    select $1, atf.file_id,
           case when f.is_dicom_file then null
                else (select fi.file_name from file_import fi
                      where fi.file_id = atf.file_id
                      order by fi.file_import_time desc nulls last, fi.import_event_id desc
                      limit 1)
           end,
           $2
    from activity_timepoint_file atf
    join file f          on f.file_id = atf.file_id
    join file_series fse on fse.file_id = atf.file_id
    where atf.activity_timepoint_id = $2 and fse.series_instance_uid = any($3::text[])
    on conflict (recordset_draft_id, file_id, file_name) do nothing
    returning recordset_draft_file_id
"""

# Delete a draft's files for the given series UIDs. $1 draft, $2 uid array.
_DELETE_DRAFT_SERIES_BY_UIDS = """
    delete from recordset_draft_file rdf
    using file_series fse
    where rdf.recordset_draft_id = $1
      and fse.file_id = rdf.file_id
      and fse.series_instance_uid = any($2::text[])
    returning rdf.recordset_draft_file_id
"""


async def _require_timepoint(db, timepoint_id: int, activity_id: Optional[int]):
    if activity_id is None:
        tp = await db.fetch_one(
            "select activity_timepoint_id from activity_timepoint where activity_timepoint_id = $1",
            [timepoint_id],
        )
    else:
        tp = await db.fetch_one(
            "select activity_timepoint_id from activity_timepoint where activity_timepoint_id = $1 and activity_id = $2",
            [timepoint_id, activity_id],
        )
    if tp is None:
        api_error("NOT_FOUND", f"Timepoint {timepoint_id} not found", {"compare_timepoint_id": timepoint_id}, 404)


async def _require_draft(db, draft_id: int):
    draft = await db.fetch_one(
        "select recordset_draft_id from recordset_draft where recordset_draft_id = $1",
        [draft_id],
    )
    if not draft:
        api_error("NOT_FOUND", "Recordset draft not found", {"draft_id": draft_id}, 404)


@router.get("/recordsets/drafts/{draft_id}/series-summary")
async def get_recordset_draft_series_summary(
    draft_id: int,
    compare_timepoint_id: int,
    compare_activity_id: Optional[int] = None,
    db: Database = Depends()):
    """Counts for a source-vs-draft series reconcile -- no lists, so it scales.
    Drives the Merge / Replace-all previews."""
    await _require_draft(db, draft_id)
    await _require_timepoint(db, compare_timepoint_id, compare_activity_id)

    q = f"""
        with s as ({_SOURCE_UIDS}), d as ({_DRAFT_UIDS})
        select
            (select count(*) from s) as source_series_count,
            (select count(*) from d) as draft_series_count,
            (select count(*) from (select * from s intersect select * from d) x) as matching_series_count,
            (select count(*) from (select * from s except    select * from d) x) as new_series_count,
            (select count(*) from (select * from d except    select * from s) x) as draft_only_series_count,
            (select count(*) from activity_timepoint_file atf
               join file f on f.file_id = atf.file_id and f.is_dicom_file = true
               where atf.activity_timepoint_id = $2) as source_dicom_file_count,
            (select count(*) from recordset_draft_file rdf
               join file f on f.file_id = rdf.file_id and f.is_dicom_file = true
               where rdf.recordset_draft_id = $1) as draft_dicom_file_count,
            (select count(*) from activity_timepoint_file atf
               join file f on f.file_id = atf.file_id
               where atf.activity_timepoint_id = $2 and coalesce(f.is_dicom_file, false) = false)
               as source_non_dicom_file_count,
            (select count(*) from recordset_draft_file rdf
               join file f on f.file_id = rdf.file_id
               where rdf.recordset_draft_id = $1 and coalesce(f.is_dicom_file, false) = false)
               as draft_non_dicom_file_count,
            (select count(*) from (
                select atf.file_id from activity_timepoint_file atf
                join file f on f.file_id = atf.file_id
                where atf.activity_timepoint_id = $2 and coalesce(f.is_dicom_file, false) = false
                except
                select rdf.file_id from recordset_draft_file rdf where rdf.recordset_draft_id = $1
            ) x) as non_dicom_to_add,
            (select count(distinct x.file_name) from (
                select atf.file_id, {_LATEST_IMPORT_NAME.format(col="atf.file_id")} as file_name
                from activity_timepoint_file atf
                join file f on f.file_id = atf.file_id
                where atf.activity_timepoint_id = $2 and coalesce(f.is_dicom_file, false) = false
            ) x
            join recordset_draft_file rdf
              on rdf.recordset_draft_id = $1 and rdf.file_name = x.file_name
             and rdf.file_id <> x.file_id
            join file df on df.file_id = rdf.file_id and coalesce(df.is_dicom_file, false) = false
            ) as non_dicom_name_conflicts
    """
    try:
        row = await db.fetch_one(q, [draft_id, compare_timepoint_id])
        changed = await db.fetch(_CHANGED_SERIES_UIDS, [draft_id, compare_timepoint_id])
    except Exception as e:
        db_error(e, operation="summarizing draft series", context={"draft_id": draft_id})

    changed_count = len(changed)
    return item_response({
        "draft_id": draft_id,
        **dict(row),
        # Of the matching series, only these have differing files (worth updating).
        "changed_series_count": changed_count,
        "unchanged_series_count": row["matching_series_count"] - changed_count,
    })


@router.get("/recordsets/drafts/{draft_id}/series-search")
async def search_recordset_draft_series(
    draft_id: int,
    scope: str = Query(..., pattern="^(source|draft)$"),
    granularity: str = Query("series", pattern="^(series|files)$"),
    compare_timepoint_id: Optional[int] = None,
    compare_activity_id: Optional[int] = None,
    patient_id: Optional[str] = None,
    study_instance_uid: Optional[str] = None,
    series_instance_uid: Optional[str] = None,
    sop_instance_uid: Optional[str] = None,
    file_id: Optional[int] = None,
    page: Optional[int] = Query(default=1),
    limit: Optional[int] = Query(default=50),
    db: Database = Depends()):
    """Find the DICOM series (or, with granularity=files, individual draft files)
    whose files match any combination of identifiers -- patient / study / series /
    SOP instance UID (ILIKE partials) or an exact Posda file_id. `granularity=files`
    lists each instance (for per-file removal via the series drill-in) and matches
    series_instance_uid exactly; it is draft-only. At least one identifier required."""
    await _require_draft(db, draft_id)
    if scope == "source":
        if compare_timepoint_id is None:
            api_error("VALIDATION_ERROR", "compare_timepoint_id is required for scope=source", {}, 422)
        await _require_timepoint(db, compare_timepoint_id, compare_activity_id)
    if granularity == "files" and scope != "draft":
        api_error("VALIDATION_ERROR", "granularity=files is only valid for scope=draft", {}, 422)

    if not any([patient_id, study_instance_uid, series_instance_uid, sop_instance_uid, file_id]):
        api_error("VALIDATION_ERROR", "Provide at least one search identifier", {}, 422)

    # Inline the validated ints; bind the raw filter values ($1-$5) and wrap for
    # ILIKE in SQL, so every query references the same dense parameter set.
    draft = int(draft_id)
    if scope == "source":
        src_from = "activity_timepoint_file sf"
        scope_where = f"sf.activity_timepoint_id = {int(compare_timepoint_id)}"
    else:
        src_from = "recordset_draft_file sf"
        scope_where = f"sf.recordset_draft_id = {draft}"

    # Files granularity drills into one exact series; series granularity is a
    # forgiving partial match.
    series_match = (
        "fse.series_instance_uid = $3" if granularity == "files"
        else "fse.series_instance_uid ilike '%'||$3||'%'"
    )
    filt = f"""
        and ($1::text is null or fp.patient_id ilike '%'||$1||'%')
        and ($2::text is null or fs.study_instance_uid ilike '%'||$2||'%')
        and ($3::text is null or {series_match})
        and ($4::text is null or fsc.sop_instance_uid ilike '%'||$4||'%')
        and ($5::int  is null or sf.file_id = $5)
    """
    args = [patient_id, study_instance_uid, series_instance_uid, sop_instance_uid, file_id]

    if granularity == "files":
        # Draft-only: one row per membership, so removal can target the instance.
        common_from = f"""
            from recordset_draft_file sf
            join file f            on f.file_id = sf.file_id and f.is_dicom_file = true
            join file_series fse   on fse.file_id = sf.file_id
            left join file_patient fp  on fp.file_id = sf.file_id
            left join file_study   fs  on fs.file_id = sf.file_id
            left join file_sop_common fsc on fsc.file_id = sf.file_id
            where sf.recordset_draft_id = {draft} {filt}
        """
        list_q = f"""
            select sf.recordset_draft_file_id, sf.file_id,
                   fsc.sop_instance_uid, fse.series_instance_uid,
                   fse.modality, fse.series_number, fse.series_description, fp.patient_id
            {common_from}
            order by fse.series_instance_uid, fsc.sop_instance_uid nulls last, sf.file_id
            {page_clause(page, limit)}
        """
        count_q = f"select count(*) as total {common_from}"
    else:
        # A file (in scope) matching all provided identifiers pins its series.
        matching = f"""
            select distinct fse.series_instance_uid
            from {src_from}
            join file f            on f.file_id = sf.file_id and f.is_dicom_file = true
            join file_series fse   on fse.file_id = sf.file_id
            left join file_patient fp  on fp.file_id = sf.file_id
            left join file_study   fs  on fs.file_id = sf.file_id
            left join file_sop_common fsc on fsc.file_id = sf.file_id
            where {scope_where} {filt}
        """
        list_q = f"""
            with matching as ({matching})
            select fse.series_instance_uid,
                   max(fse.modality) as modality, max(fse.series_number) as series_number,
                   max(fse.series_description) as series_description,
                   max(fp.patient_id) as patient_id, max(fs.study_instance_uid) as study_instance_uid,
                   count(distinct sf.file_id) as file_count
            from {src_from}
            join file f          on f.file_id = sf.file_id and f.is_dicom_file = true
            join file_series fse on fse.file_id = sf.file_id
            left join file_patient fp on fp.file_id = sf.file_id
            left join file_study   fs on fs.file_id = sf.file_id
            where {scope_where}
              and fse.series_instance_uid in (select series_instance_uid from matching)
            group by fse.series_instance_uid
            order by max(fp.patient_id) nulls last, max(fse.series_number) nulls last, fse.series_instance_uid
            {page_clause(page, limit)}
        """
        count_q = f"select count(*) as total from ({matching}) m"

    try:
        rows = await db.fetch(list_q, args)
        total = (await db.fetch(count_q, args))[0]["total"]
    except Exception as e:
        db_error(e, operation="searching draft series", context={"draft_id": draft_id})

    return paged_response(rows, total, page, limit)


class SeriesMergeRequest(BaseModel):
    compare_timepoint_id: int
    compare_activity_id: Optional[int] = None
    add_new: bool = True
    update_matching: bool = True
    include_non_dicom: bool = False
    # replace | skip for a non-DICOM name already used by a different file.
    on_name_conflict: Optional[str] = None


@router.post("/recordsets/drafts/{draft_id}/series/merge")
# Merge an activity into the draft: optionally add series not yet in the draft
# and/or replace the files of series already in it (matched by UID). One
# transaction; series only in the draft are left alone.
async def merge_recordset_draft_series(
    draft_id: int,
    payload: SeriesMergeRequest,
    db: Database = Depends()):

    if not payload.add_new and not payload.update_matching and not payload.include_non_dicom:
        api_error("VALIDATION_ERROR", "Nothing selected to merge", {}, 422)

    await _require_draft(db, draft_id)
    await _require_timepoint(db, payload.compare_timepoint_id, payload.compare_activity_id)

    _check_draft_add_args("add", payload.on_name_conflict)
    tp = payload.compare_timepoint_id
    series_updated = series_added = files_removed = files_added = non_dicom_added = 0
    non_dicom_skipped: list[str] = []

    try:
        async with db.transaction() as conn:
            await _refuse_if_draft_locked(conn, draft_id)
            # Capture the changed/new UID sets before any delete changes
            # membership. "Update matching" only touches series whose files
            # actually differ -- identical series are skipped, not re-added.
            changed = [r["uid"] for r in await conn.fetch(
                _CHANGED_SERIES_UIDS, draft_id, tp)]
            new = [r["series_instance_uid"] for r in await conn.fetch(
                f"{_SOURCE_UIDS} except {_DRAFT_UIDS}", draft_id, tp)]

            if payload.update_matching and changed:
                removed = await conn.fetch(_DELETE_DRAFT_SERIES_BY_UIDS, draft_id, changed)
                files_removed += len(removed)
                added = await conn.fetch(_INSERT_SOURCE_SERIES_BY_UIDS, draft_id, tp, changed)
                files_added += len(added)
                series_updated = len(changed)

            if payload.add_new and new:
                added = await conn.fetch(_INSERT_SOURCE_SERIES_BY_UIDS, draft_id, tp, new)
                files_added += len(added)
                series_added = len(new)

            if payload.include_non_dicom:
                non_dicom_added, nd_removed, non_dicom_skipped = await _add_timepoint_non_dicom(
                    conn, draft_id, tp, payload.on_name_conflict)
                files_removed += nd_removed

            current = (await conn.fetch(
                "select count(*) as c from recordset_draft_file where recordset_draft_id = $1", draft_id))[0]["c"]
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="merging series into recordset draft", context={"draft_id": draft_id})

    return item_response({
        "draft_id": draft_id,
        "series_updated": series_updated,
        "series_added": series_added,
        "files_removed": files_removed,
        "files_added": files_added,
        "non_dicom_added": non_dicom_added,
        "non_dicom_skipped_names": non_dicom_skipped,
        "current_count": current,
    })


@router.get("/recordsets/drafts/{draft_id}/content/merge-release/preview")
# Counts for bringing a release into the draft: what a merge would add, what is
# already in, how many non-DICOM names collide, and both totals for replace-all.
async def preview_release_merge(draft_id: int, compare_release_id: int,
                                db: Database = Depends()):
    row = await db.fetch_one(
        """
        with rel as (
            select rrf.file_id, rrf.file_name, coalesce(f.is_dicom_file, false) as is_dicom
            from recordset_release_file rrf join file f on f.file_id = rrf.file_id
            where rrf.recordset_release_id = $2
        ),
        dr as (
            select rdf.file_id, rdf.file_name, coalesce(f.is_dicom_file, false) as is_dicom
            from recordset_draft_file rdf join file f on f.file_id = rdf.file_id
            where rdf.recordset_draft_id = $1
        ),
        missing as (
            select * from rel r
            where not exists (select 1 from dr d where d.file_id = r.file_id
                              and d.file_name is not distinct from r.file_name)
        )
        select
            (select count(*) from missing) as to_add,
            (select count(*) from rel) - (select count(*) from missing) as already_in,
            (select count(distinct m.file_name) from missing m
               where not m.is_dicom and m.file_name is not null
                 and exists (select 1 from dr d where not d.is_dicom
                             and d.file_name = m.file_name and d.file_id <> m.file_id))
                as name_conflicts,
            (select count(*) from rel) as release_total,
            (select count(*) from dr) as draft_total
        """,
        [draft_id, compare_release_id],
    )
    return item_response(dict(row))


@router.post("/recordsets/drafts/{draft_id}/content/merge-release")
# Merge a release into the draft: add its memberships (with the release's
# names) that the draft lacks. Non-DICOM name collisions need on_name_conflict.
async def merge_release_into_draft(draft_id: int, payload: RecordsetDraftReleaseMerge,
                                   db: Database = Depends()):
    await _require_draft(db, draft_id)
    _check_draft_add_args("add", payload.on_name_conflict)
    try:
        async with db.transaction() as conn:
            await _refuse_if_draft_locked(conn, draft_id)
            missing = await conn.fetch(
                """
                select rrf.file_id, rrf.file_name from recordset_release_file rrf
                where rrf.recordset_release_id = $2
                  and not exists (
                      select 1 from recordset_draft_file rdf
                      where rdf.recordset_draft_id = $1 and rdf.file_id = rrf.file_id
                        and rdf.file_name is not distinct from rrf.file_name)
                """,
                draft_id, payload.compare_release_id,
            )
            to_insert, removed, skipped_names = await _plan_non_dicom_names(
                conn, draft_id, [(r["file_id"], r["file_name"]) for r in missing],
                payload.on_name_conflict)
            # Copy the kept release rows, provenance included.
            added = await conn.fetch(
                """
                insert into recordset_draft_file
                    (recordset_draft_id, file_id, file_name,
                     import_event_id, activity_timepoint_id)
                select $1, rrf.file_id, rrf.file_name,
                       rrf.import_event_id, rrf.activity_timepoint_id
                from recordset_release_file rrf
                join unnest($3::int[], $4::text[]) as x(file_id, file_name)
                  on x.file_id = rrf.file_id
                 and x.file_name is not distinct from rrf.file_name
                where rrf.recordset_release_id = $2
                on conflict (recordset_draft_id, file_id, file_name) do nothing
                returning recordset_draft_file_id
                """,
                draft_id, payload.compare_release_id,
                [f for f, _ in to_insert], [n for _, n in to_insert],
            )
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="merging release into recordset draft",
                 context={"draft_id": draft_id})
    return item_response({
        "draft_id": draft_id,
        "files_added": len(added),
        "files_removed": removed,
        "skipped_names": skipped_names,
    })


class SeriesReplaceAllRequest(BaseModel):
    # Exactly one source: an activity timepoint or a recordset release.
    compare_timepoint_id: Optional[int] = None
    compare_activity_id: Optional[int] = None
    compare_release_id: Optional[int] = None


@router.post("/recordsets/drafts/{draft_id}/content/replace-all")
# Destructive: replace the entire draft's contents with an activity timepoint's
# or a recordset release's.
async def replace_all_recordset_draft(
    draft_id: int,
    payload: SeriesReplaceAllRequest,
    db: Database = Depends()):

    await _require_draft(db, draft_id)
    from_release = payload.compare_release_id is not None
    if from_release == (payload.compare_timepoint_id is not None):
        api_error("VALIDATION_ERROR",
                  "Give exactly one of compare_timepoint_id or compare_release_id", {}, 422)
    if from_release:
        rel = await db.fetch_one(
            "select 1 from recordset_release where recordset_release_id = $1",
            [payload.compare_release_id],
        )
        if not rel:
            api_error("NOT_FOUND", f"Release {payload.compare_release_id} not found",
                      {"compare_release_id": payload.compare_release_id}, 404)
    else:
        await _require_timepoint(db, payload.compare_timepoint_id, payload.compare_activity_id)

    try:
        async with db.transaction() as conn:
            await _refuse_if_draft_locked(conn, draft_id)
            removed = await conn.fetch(
                "delete from recordset_draft_file where recordset_draft_id = $1 returning recordset_draft_file_id",
                draft_id,
            )
            if from_release:
                # A release's memberships carry their names already.
                added = await conn.fetch(
                    """
                    insert into recordset_draft_file
                        (recordset_draft_id, file_id, file_name,
                         import_event_id, activity_timepoint_id)
                    select $1, file_id, file_name, import_event_id, activity_timepoint_id
                    from recordset_release_file
                    where recordset_release_id = $2
                    on conflict (recordset_draft_id, file_id, file_name) do nothing
                    returning recordset_draft_file_id
                    """,
                    draft_id, payload.compare_release_id,
                )
            else:
                added = await conn.fetch(
                    """
                    insert into recordset_draft_file
                        (recordset_draft_id, file_id, file_name, activity_timepoint_id)
                    select $1, atf.file_id,
                           case when f.is_dicom_file then null
                                else (select fi.file_name from file_import fi
                                      where fi.file_id = atf.file_id
                                      order by fi.file_import_time desc nulls last, fi.import_event_id desc
                                      limit 1)
                           end,
                           $2
                    from activity_timepoint_file atf
                    join file f on f.file_id = atf.file_id
                    where atf.activity_timepoint_id = $2
                    on conflict (recordset_draft_id, file_id, file_name) do nothing
                    returning recordset_draft_file_id
                    """,
                    draft_id, payload.compare_timepoint_id,
                )
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="replacing recordset draft contents", context={"draft_id": draft_id})

    return item_response({
        "draft_id": draft_id,
        "files_removed": len(removed),
        "files_added": len(added),
        "current_count": len(added),
    })


class SeriesRemoveRequest(BaseModel):
    series_uids: list[str]


@router.post("/recordsets/drafts/{draft_id}/series/remove")
# Remove entire DICOM series (by UID) from the draft -- source-independent.
async def remove_recordset_draft_series(
    draft_id: int,
    payload: SeriesRemoveRequest,
    db: Database = Depends()):

    if not payload.series_uids:
        api_error("VALIDATION_ERROR", "No series to remove", {"series_uids": []}, 422)

    await _require_draft(db, draft_id)

    try:
        async with db.transaction() as conn:
            await _refuse_if_draft_locked(conn, draft_id)
            removed = await conn.fetch(_DELETE_DRAFT_SERIES_BY_UIDS, draft_id, payload.series_uids)
            current = (await conn.fetch(
                "select count(*) as c from recordset_draft_file where recordset_draft_id = $1", draft_id))[0]["c"]
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="removing series from recordset draft", context={"draft_id": draft_id})

    return item_response({
        "draft_id": draft_id,
        "series_removed": len(payload.series_uids),
        "files_removed": len(removed),
        "current_count": current,
    })


@router.get("/recordsets/drafts/{draft_id}/diff")
async def get_recordset_draft_diff(
    draft_id: int,
    compare_release_id: Optional[int] = None,
    compare_draft_id: Optional[int] = None,
    compare_activity_id: Optional[int] = None,
    compare_timepoint_id: Optional[int] = None,
    db: Database = Depends(),
    user: User = logged_in_user,
) -> DraftDiffResponse:
    """
    Compare a draft against a release, another draft, or an activity timepoint.

    - compare_release_id: compare against a specific release
    - compare_draft_id: compare against another draft
    - compare_activity_id: compare against an activity (uses latest timepoint if compare_timepoint_id omitted)
    - compare_timepoint_id: compare against a specific timepoint (activity_id looked up automatically if compare_activity_id omitted)

    If none are provided, defaults to the latest release for the same recordset.
    """
    draft = await db.fetch_one(
        """
        select recordset_draft_id, recordset_id
        from recordset_draft
        where recordset_draft_id = $1
        """,
        [draft_id],
    )
    if draft is None:
        raise HTTPException(status_code=404, detail=f"Draft {draft_id} not found")

    using_activity = compare_activity_id is not None or compare_timepoint_id is not None
    provided = sum([
        compare_release_id is not None,
        compare_draft_id is not None,
        using_activity,
    ])
    if provided > 1:
        raise HTTPException(
            status_code=422,
            detail="Only one of compare_release_id, compare_draft_id, or compare_activity_id/compare_timepoint_id may be provided",
        )

    added_file_ids: list[int] = []
    removed_file_ids: list[int] = []
    compare_type: str
    compare_id: int
    resolved_timepoint_id: Optional[int] = None

    if using_activity:
        compare_type = "activity"

        if compare_activity_id is not None and compare_timepoint_id is not None:
            # Both provided — validate the timepoint belongs to the activity
            tp = await db.fetch_one(
                """
                select activity_timepoint_id
                from activity_timepoint
                where activity_timepoint_id = $1 and activity_id = $2
                """,
                [compare_timepoint_id, compare_activity_id],
            )
            if tp is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Timepoint {compare_timepoint_id} not found for activity {compare_activity_id}",
                )
            resolved_timepoint_id = compare_timepoint_id
            compare_id = compare_activity_id

        elif compare_activity_id is not None:
            # Activity only — use latest timepoint
            latest_tp = await db.fetch_one(
                """
                select activity_timepoint_id
                from activity_timepoint
                where activity_id = $1
                order by when_created desc
                limit 1
                """,
                [compare_activity_id],
            )
            if latest_tp is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"No timepoints found for activity {compare_activity_id}",
                )
            resolved_timepoint_id = latest_tp["activity_timepoint_id"]
            compare_id = compare_activity_id

        else:
            # Timepoint only — look up the activity
            tp = await db.fetch_one(
                """
                select activity_timepoint_id, activity_id
                from activity_timepoint
                where activity_timepoint_id = $1
                """,
                [compare_timepoint_id],
            )
            if tp is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Timepoint {compare_timepoint_id} not found",
                )
            resolved_timepoint_id = compare_timepoint_id
            compare_id = tp["activity_id"]

        added = await db.fetch(
            """
            select file_id from recordset_draft_file where recordset_draft_id = $1
            except
            select file_id from activity_timepoint_file where activity_timepoint_id = $2
            """,
            [draft_id, resolved_timepoint_id],
        )
        removed = await db.fetch(
            """
            select file_id from activity_timepoint_file where activity_timepoint_id = $1
            except
            select file_id from recordset_draft_file where recordset_draft_id = $2
            """,
            [resolved_timepoint_id, draft_id],
        )

    elif compare_draft_id is not None:
        compare_type = "draft"
        compare_id = compare_draft_id

        other = await db.fetch_one(
            "select recordset_draft_id from recordset_draft where recordset_draft_id = $1",
            [compare_draft_id],
        )
        if other is None:
            raise HTTPException(status_code=404, detail=f"Draft {compare_draft_id} not found")

        added = await db.fetch(
            """
            select file_id from recordset_draft_file where recordset_draft_id = $1
            except
            select file_id from recordset_draft_file where recordset_draft_id = $2
            """,
            [draft_id, compare_draft_id],
        )
        removed = await db.fetch(
            """
            select file_id from recordset_draft_file where recordset_draft_id = $1
            except
            select file_id from recordset_draft_file where recordset_draft_id = $2
            """,
            [compare_draft_id, draft_id],
        )

    else:
        compare_type = "release"

        if compare_release_id is None:
            latest_release = await db.fetch_one(
                """
                select recordset_release_id
                from recordset_release
                where recordset_id = $1 and release_status = 'released'
                order by release_number desc
                limit 1
                """,
                [draft["recordset_id"]],
            )
            if latest_release is None:
                # No prior release — everything in the draft is new
                all_files = await db.fetch(
                    "select file_id from recordset_draft_file where recordset_draft_id = $1",
                    [draft_id],
                )
                added_file_ids = [r["file_id"] for r in all_files]
                return DraftDiffResponse(
                    draft_id=draft_id,
                    compare_type="release",
                    compare_id=0,
                    added_file_ids=added_file_ids,
                    removed_file_ids=[],
                    added_count=len(added_file_ids),
                    removed_count=0,
                    unchanged_count=0,
                )
            compare_release_id = latest_release["recordset_release_id"]

        release = await db.fetch_one(
            "select recordset_release_id from recordset_release where recordset_release_id = $1",
            [compare_release_id],
        )
        if release is None:
            raise HTTPException(status_code=404, detail=f"Release {compare_release_id} not found")

        compare_id = compare_release_id

        added = await db.fetch(
            """
            select file_id from recordset_draft_file where recordset_draft_id = $1
            except
            select file_id from recordset_release_file where recordset_release_id = $2
            """,
            [draft_id, compare_release_id],
        )
        removed = await db.fetch(
            """
            select file_id from recordset_release_file where recordset_release_id = $1
            except
            select file_id from recordset_draft_file where recordset_draft_id = $2
            """,
            [compare_release_id, draft_id],
        )

    added_file_ids = [r["file_id"] for r in added]
    removed_file_ids = [r["file_id"] for r in removed]

    # unchanged_count_row = await db.fetch_one(
    #     """
    #     select count(*)::int as unchanged_count
    #     from recordset_draft_file
    #     where recordset_draft_id = $1
    #       and file_id = any($2::int[])
    #     """,
    #     [draft_id, [r["file_id"] for r in (await db.fetch(
    #         "select file_id from recordset_draft_file where recordset_draft_id = $1",
    #         [draft_id],
    #     ))]],
    # )

    total_draft = await db.fetch_one(
        "select count(*)::int as n from recordset_draft_file where recordset_draft_id = $1",
        [draft_id],
    )
    unchanged_count = (total_draft["n"] if total_draft else 0) - len(added_file_ids)

    return DraftDiffResponse(
        draft_id=draft_id,
        compare_type=compare_type,
        compare_id=compare_id,
        compare_timepoint_id=resolved_timepoint_id,
        added_file_ids=added_file_ids,
        removed_file_ids=removed_file_ids,
        added_count=len(added_file_ids),
        removed_count=len(removed_file_ids),
        unchanged_count=max(unchanged_count, 0),
    )


# TODO: This needs more thought.
# What validations do we want to perform before allowing a draft to be published?
# Do we want to block publish if there are warnings (e.g. files that are in the draft but not in the base release)?
# Do we want to allow users to override warnings and publish anyway?

# @router.post("/recordsets/drafts/{draft_id}/validate")
# # Validate draft before publish
# #   1.  Files exist in this draft
# async def validate_draft(draft_id: int, db: Database = Depends()):
#     query = """
#         select 1
#         from recordset_draft_file
#         where recordset_draft_id = $1
#         limit 1;
#     """

#     try:
#         row = await db.fetchrow(query, [draft_id])
#     except Exception as e:
#         db_error(
#             e,
#             operation="validating draft",
#             context={"draft_id": draft_id},
#         )
#         raise

#     if not row:
#         return {
#             "data": {
#                 "recordset_draft_id": draft_id,
#                 "valid": False,
#                 "errors": ["Draft has no files"],
#             }
#         }

#     return {
#         "data": {
#             "recordset_draft_id": draft_id,
#             "valid": True,
#             "errors": [],
#         }
#     }


@router.post("/recordsets/drafts/{draft_id}/publish")
# Publish a draft to an immutable recordset release
async def create_recordset_release(
    draft_id: int,
    payload: RecordsetReleaseInsert,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    q_get_recordset = """
        select recordset_id, draft_status, recordset_release_id
        from recordset_draft
        where recordset_draft_id = $1;
    """

    # Publishing finalizes the release created alongside the draft rather than
    # cutting a new one -- so the dataset release's membership row, written back
    # at Assemble, already points at this release and never has to be rewritten.
    #
    # release_number is claimed here, not at creation: max() ignores the null on
    # the row being updated, and an abandoned draft therefore leaves no gap.
    q_finalize_release = """
        update recordset_release
        set release_number = coalesce($2::int, (
                select coalesce(max(release_number), 0) + 1
                from recordset_release
                where recordset_id = $3 and release_status = 'released'
            )),
            release_date   = coalesce($4::timestamptz, now()),
            release_notes  = coalesce($5, release_notes),
            release_doi    = coalesce($6, release_doi),
            release_status = 'released',
            when_updated   = now(),
            who_updated    = $7
        where recordset_release_id = $1
        returning recordset_release_id;
    """

    q_insert_release = """
        insert into recordset_release (
            recordset_id,
            release_number,
            release_date,
            release_notes,
            release_doi,
            release_status,
            when_created,
            who_created,
            when_updated,
            who_updated
        )
        values (
            $1,
            coalesce($2::int, (
                select coalesce(max(release_number), 0) + 1
                from recordset_release
                where recordset_id = $1 and release_status = 'released'
            )),
            coalesce($3::timestamptz, now()),
            $4, $5,
            -- Explicit: the column defaults to 'draft' now, and this path
            -- publishes straight to a finished release.
            'released',
            now(), $6, now(), $6
        )
        returning recordset_release_id;
    """

    q_copy_files = """
        insert into recordset_release_file
            (recordset_release_id, file_id, file_name, import_event_id, activity_timepoint_id)
        select $1, file_id, file_name, import_event_id, activity_timepoint_id
        from recordset_draft_file
        where recordset_draft_id = $2;
    """

    q_mark_draft_published = """
        update recordset_draft
        set
            draft_status = 'published',
            when_updated = now(),
            who_updated = $2
        where recordset_draft_id = $1;
    """

    # A QC exemption records a release made before the Release Module, so only
    # the system user (the ETL's token) may skip the gate, and it must say why.
    # The reason lands in the release notes, the release's own record of it.
    release_notes = payload.release_notes
    qc_exempt = payload.qc_exempt_reason is not None
    if qc_exempt:
        if current_user.username != "system":
            api_error(
                "FORBIDDEN",
                "Only the system user can publish without QC",
                {"draft_id": draft_id, "username": current_user.username},
                403,
            )
        reason = payload.qc_exempt_reason.strip()
        if not reason:
            api_error(
                "VALIDATION_ERROR",
                "qc_exempt_reason must not be blank",
                {"draft_id": draft_id},
                422,
            )
        exempt_note = f"QC exempt: {reason}"
        release_notes = f"{release_notes}\n\n{exempt_note}" if release_notes else exempt_note

    try:
        async with db.transaction() as conn:
            await _refuse_if_draft_locked(conn, draft_id)
            # 1. Get recordset_id from draft
            draft_rows = await conn.fetch(q_get_recordset, draft_id)
            if not draft_rows:
                raise HTTPException(status_code=404, detail="Draft not found")
            draft_row = draft_rows[0]

            recordset_id = draft_row["recordset_id"]

            # Publishing consumes the draft. Without this, a second call would
            # cut another release from an already-published draft -- reachable
            # by a double submit or a second caller (the Bundle stage).
            if draft_row["draft_status"] in ("published", "deleted"):
                api_error(
                    "VALIDATION_ERROR",
                    f"Draft is already {draft_row['draft_status']} and cannot be published",
                    {"draft_id": draft_id, "draft_status": draft_row["draft_status"]},
                    422,
                )

            # QC gate -- the same rule as the cycle UI's isPublishable: at least
            # one complete review, none open or stale (cancelled ones don't
            # count). Enforced here so nothing publishes around the UI. A QC
            # exemption (checked above) skips it.
            qc = await conn.fetchrow(
                """
                select
                    count(*) filter (where review_status = 'complete') as complete,
                    count(*) filter (where review_status = 'open') as open,
                    count(*) filter (where review_status = 'stale') as stale
                from qc_review
                where recordset_draft_id = $1
                """,
                draft_id,
            )
            if not qc_exempt and (qc["complete"] == 0 or qc["open"] > 0 or qc["stale"] > 0):
                api_error(
                    "QC_INCOMPLETE",
                    "Draft cannot be published until QC is complete: it needs at "
                    "least one complete review and no open or stale ones",
                    {
                        "draft_id": draft_id,
                        "reviews_complete": qc["complete"],
                        "reviews_open": qc["open"],
                        "reviews_stale": qc["stale"],
                    },
                    422,
                )

            # 2. Finalize the draft's release, or cut a new one for a draft
            #    that predates the draft-release model (recordset_release_id
            #    null). Keeping the old path means no backfill is needed.
            if draft_row["recordset_release_id"] is not None:
                release_rows = await conn.fetch(
                    q_finalize_release,
                    draft_row["recordset_release_id"],
                    payload.release_number,
                    recordset_id,
                    payload.release_date,
                    release_notes,
                    payload.release_doi,
                    current_user.user_id,
                )
            else:
                release_rows = await conn.fetch(
                    q_insert_release,
                    recordset_id,
                    payload.release_number,
                    payload.release_date,
                    release_notes,
                    payload.release_doi,
                    current_user.user_id,
                )

            if not release_rows:
                raise HTTPException(status_code=500, detail="Failed to create release")
            release_row = release_rows[0]

            release_id = release_row["recordset_release_id"]

            # 3. Copy files from draft → release
            await conn.execute(q_copy_files, release_id, draft_id)

            # 4. Mark draft as published
            await conn.execute(q_mark_draft_published, draft_id, current_user.user_id)

    except HTTPException:
        # Let the 404 / 422 above through; without this they are swallowed by
        # the generic handler below and re-raised as a 500.
        raise
    except Exception as e:
        db_error(
            e,
            operation="publishing recordset draft",
            context={"draft_id": draft_id},
        )
        raise

    return item_response(
        {
            "recordset_release_id": release_id,
            "recordset_id": recordset_id,
        }
    )


# -----------------------------------------RECORDSET RELEASES-----------------------------------------------

@router.get("/recordsets/releases/{release_id}")
#Get release details
async def get_recordset_release(release_id: int, db: Database = Depends()):
    query = """
        select
            r.recordset_release_id,
            r.recordset_id,
            r.release_number,
            r.release_date,
            r.release_notes,
            r.release_doi,
            r.when_created,
            r.who_created,
            r.when_updated,
            r.who_updated,
            count(rrf.file_id)::int as file_count
        from recordset_release r
        left join recordset_release_file rrf using (recordset_release_id)
        where r.recordset_release_id = $1
        group by
            r.recordset_release_id,
            r.recordset_id,
            r.release_number,
            r.release_date,
            r.release_notes,
            r.release_doi,
            r.when_created,
            r.who_created,
            r.when_updated,
            r.who_updated;
    """

    try:
        record = await db.fetch(query, [release_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching recordset release",
            context={"release_id": release_id},
        )

    if not record:
        api_error("NOT_FOUND", "Recordset release not found", {"release_id": release_id}, 404)

    return item_response(record[0])


@router.get("/recordsets/releases/{release_id}/files")
# List files in a release
async def get_recordset_release_files(
    release_id: int,
    page: Optional[int] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    db: Database = Depends()):

    list_q = f"""\
        select rf.recordset_release_file_id, rf.file_id, rf.file_name
        from recordset_release_file rf
        where rf.recordset_release_id = $1
        order by rf.file_name nulls first, rf.file_id
        {page_clause(page, limit)}
        """
    count_q = "select count(*) as total from recordset_release_file where recordset_release_id = $1"

    try:
        records = await db.fetch(list_q, [release_id])
        total = (await db.fetch(count_q, [release_id]))[0]["total"]
    except Exception as e:
        db_error(
            e,
            operation="fetching recordset release files",
            context={"release_id": release_id},
        )

    return paged_response(records, total, page, limit)


@router.get("/recordsets/releases/{release_id}/summary")
async def get_recordset_release_summary(release_id: int, db: Database = Depends()):
    q_check = """
        select recordset_release_id
        from recordset_release
        where recordset_release_id = $1
    """

    try:
        release = await db.fetch_one(q_check, [release_id])
        if not release:
            api_error("NOT_FOUND", "Recordset release not found", {"release_id": release_id}, 404)

        summary = await _file_set_summary(
            db, "recordset_release_file", "recordset_release_id", release_id
        )
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="fetching release summary", context={"release_id": release_id})

    return item_response({"release_id": release_id, **summary})


#/papi/v1/distribution/recordsets/releases/{release_id}/diff/{other_release_id}
@router.get("/recordsets/releases/{release_id}/diff/{other_release_id}")
# Compare two immutable releases
async def get_release_diff(release_id: int, other_release_id: int, db: Database = Depends()):
    q_rel1_files = """
        select rf.file_id
        from recordset_release_file rf
        where rf.recordset_release_id = $1;
    """

    q_rel2_files = """
        select rf.file_id
        from recordset_release_file rf
        where rf.recordset_release_id = $1;
    """

    rel1_rows = await db.fetch(q_rel1_files, [release_id])
    rel2_rows = await db.fetch(q_rel2_files, [other_release_id])

    if not rel1_rows or not rel2_rows:
        raise HTTPException(status_code=404, detail="Base release not found")

    # Convert to sets
    rel1_file_ids = {r["file_id"] for r in rel1_rows}
    rel2_file_ids = {r["file_id"] for r in rel2_rows}

    # Diff
    added_file_ids = list(rel1_file_ids - rel2_file_ids)
    removed_file_ids = list(rel2_file_ids - rel1_file_ids)
    unchanged_count = len(rel1_file_ids & rel2_file_ids)

    records = {
        "left_release_id": release_id,
        "right_release_id": other_release_id,
        "added_file_ids": added_file_ids,
        "removed_file_ids": removed_file_ids,
        "summary": {
            "added_count": len(added_file_ids),
            "removed_count": len(removed_file_ids),
            "unchanged_count": unchanged_count,
        },
    }

    return {"data": records}


# ----------------------------------------Dataset release transfers-----------------------------------------------

class CorrectionNote(BaseModel):
    correction_note: Optional[str] = None


async def _live_correction(transfer_id: int, note: Optional[str], db: Database) -> Optional[str]:
    """A live release is finished. An action that changes what it shipped or
    what its public pages show is a correction, and needs a note saying why.
    Returns the note, or None when the release isn't live; refuses a live
    release without one."""
    row = await db.fetch_one(
        """select dr.release_status, dr.release_number
           from dataset_release_transfer drt
           join dataset_release dr using (dataset_release_id)
           where drt.dataset_release_transfer_id = $1""",
        [transfer_id],
    )
    if not row or row["release_status"] != "live":
        return None
    note = (note or "").strip()
    if not note:
        api_error(
            "RELEASE_LIVE",
            f"v{row['release_number']} is live. Make a correction from the dataset's "
            "release cycle page, or start a new cycle.",
            {"transfer_id": transfer_id},
            409,
        )
    return note


async def _record_correction(
    transfer_id: int, note: Optional[str], action: str, user: User, db: Database
) -> None:
    """Add a correction to the transfer's notes, so every change to a live
    release is on record. No-op when there was no correction."""
    if note is None:
        return
    entry = f"Correction after go-live ({datetime.now().date().isoformat()}, {user.username}, {action}): {note}"
    await db.execute(
        """update dataset_release_transfer
           set transfer_notes = case when coalesce(transfer_notes, '') = '' then $1
                                     else transfer_notes || E'\\n' || $1 end,
               when_updated = now(), who_updated = $2
           where dataset_release_transfer_id = $3""",
        [entry, user.user_id, transfer_id],
    )


async def _idc_recorded_only(transfer_id: int, db: Database) -> bool:
    """An IDC transfer recorded as done rather than delivered from Posda (the
    release ETL records releases from before the Release Module this way). IDC
    already has that data and Posda has nothing in the bucket for the version,
    so pushing or setting it to Ready would act on a path IDC isn't using.
    Recognized as success with no transfer_file rows: those are only made when
    a transfer is queued."""
    row = await db.fetch_one(
        """select td.destination_abbr = 'idc'
                  and drt.transfer_status = 'success'
                  and not exists (
                      select 1 from transfer_file tf
                      where tf.dataset_release_transfer_id = drt.dataset_release_transfer_id
                  ) as recorded_only
           from dataset_release_transfer drt
           join transfer_destination td using (destination_id)
           where drt.dataset_release_transfer_id = $1""",
        [transfer_id],
    )
    return bool(row and row["recorded_only"])


def _refuse_idc_recorded_only(transfer_id: int) -> None:
    api_error(
        "RECORDED_ONLY",
        "This IDC transfer was recorded, not delivered from Posda: IDC already has "
        "this data, and Posda has nothing in the bucket for this version.",
        {"transfer_id": transfer_id},
        409,
    )


@router.get("/transfers/{transfer_id}")
# Get details for a dataset release transfer
async def get_dataset_release_transfer_by_id(transfer_id: int,  db: Database = Depends()):
    query = """\
        select
            dataset_release_transfer_id,
            dataset_release_id,
            destination_id,
            transfer_name,
            drt.destination_id,
            td.destination_name,
            td.destination_abbr,
            transfer_status,
            transfer_notes,
            when_created,
            when_updated
            from
                dataset_release_transfer drt
                left join transfer_destination td using (destination_id)
            where
                drt.dataset_release_transfer_id = $1;
        """
    try:
        record = await db.fetch_one(query, [transfer_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching dataset release transfer",
            context={"transfer_id": transfer_id},
        )
        api_error("DB_ERROR", "Failed to fetch transfer", {}, 500)

    if not record:
        api_error("NOT_FOUND", "Dataset release transfer not found", {"transfer_id": transfer_id}, 404)

    return item_response(record)

@router.put("/transfers/{transfer_id}")
# Update details for a dataset release transfer
async def update_dataset_release_transfer(
    transfer_id: int, payload: DatasetReleaseTransferUpdate, current_user: User = logged_in_user, db: Database = Depends()):

    # Queueing is the one-way door: it fires notify_transfer_queued() and starts
    # real uploads, with no route back through transfer_status. Refuse it while
    # the parent release is still a draft (TECH_DEBT #5) -- the contents are not
    # settled yet, and the upload cannot be recalled once it begins.
    if payload.transfer_status == "queued":
        parent = await db.fetch_one(
            """select dr.release_status, td.destination_abbr
               from dataset_release_transfer drt
               join dataset_release dr using (dataset_release_id)
               join transfer_destination td using (destination_id)
               where drt.dataset_release_transfer_id = $1""",
            [transfer_id],
        )
        if not parent:
            api_error(
                "NOT_FOUND",
                "Dataset release transfer not found",
                {"transfer_id": transfer_id},
                404,
            )
        if parent["release_status"] == "draft":
            api_error(
                "VALIDATION_ERROR",
                "Cannot queue a transfer for a draft release -- finalize it first",
                {"transfer_id": transfer_id, "release_status": "draft"},
                422,
            )
        if await _idc_recorded_only(transfer_id, db):
            _refuse_idc_recorded_only(transfer_id)
        correction = await _live_correction(transfer_id, payload.correction_note, db)

        # IDC reads a submission from its manifests, so queueing without them
        # ships a package it cannot interpret -- and the upload cannot be
        # recalled. This also enforces the WordPress ordering transitively: the
        # clinical manifest cannot be generated until the WordPress transfer has
        # refreshed Collection Manager (see _wp_precedence_block), so an IDC
        # transfer carrying clinical files cannot be queued before that happens.
        manifests = await _idc_manifest_state(transfer_id, db)
        if manifests and manifests["missing_manifests"]:
            api_error(
                "MANIFESTS_REQUIRED",
                "Generate this transfer's manifests before queueing it: "
                + ", ".join(manifests["missing_manifests"]),
                {"transfer_id": transfer_id, **manifests},
                422,
            )

        # base_gcs_url is filled automatically when the dataset manifest is
        # generated, but it stays editable so a package can be relocated -- and
        # an edit can blank it. Every file path the daemon uploads is relative
        # to it, so without it there is nowhere to write.
        if manifests:
            idc = await db.fetch_one(
                "select base_gcs_url from transfer_idc where dataset_release_transfer_id = $1",
                [transfer_id],
            )
            if not idc or not idc["base_gcs_url"]:
                api_error(
                    "BASE_URL_REQUIRED",
                    "This transfer has no destination bucket path -- set it before queueing",
                    {"transfer_id": transfer_id},
                    422,
                )

            # Once IDC has started on a version, a change needs a new version.
            # Refused here so the transfer keeps its status. An unreadable bucket
            # doesn't block: the daemon checks again before it writes anything.
            status, _ = await asyncio.to_thread(
                idc_bucket.status_or_unavailable, idc["base_gcs_url"]
            )
            if status is not None and status not in idc_bucket.OVERWRITABLE_STATUSES:
                api_error(
                    "IDC_VERSION_CLOSED",
                    f"IDC has this version at \"{status}\", so it can't be pushed "
                    "again. A change needs a new version.",
                    {"transfer_id": transfer_id, "status": status},
                    409,
                )

    updates = []
    values = []
    idx = 1

    if payload.transfer_name is not None:
        updates.append(f"transfer_name = ${idx}")
        values.append(payload.transfer_name)
        idx += 1

    if payload.transfer_status is not None:
        updates.append(f"transfer_status = ${idx}")
        values.append(payload.transfer_status)
        idx += 1

    if payload.transfer_notes is not None:
        updates.append(f"transfer_notes = ${idx}")
        values.append(payload.transfer_notes)
        idx += 1

    if not updates:
        api_error("VALIDATION_ERROR", "No dataset release transfer fields were provided", {}, 422)

    updates.append("when_updated = now()")
    updates.append(f"who_updated = ${idx}")
    values.append(current_user.user_id)
    idx += 1

    transfer_id_placeholder = idx
    values.append(transfer_id)

    query = f"""\
        update
            dataset_release_transfer
            set {', '.join(updates)}
            where dataset_release_transfer_id = ${transfer_id_placeholder}
        returning *;
    """

    try:
        async with db.transaction() as conn:
            # Re-pushing a finished transfer: the daemon streams only 'pending'
            # rows, so completed ones would be skipped and a file missing from
            # the bucket stay missing. Reset them (before the status flips) and
            # it re-verifies everything -- HEAD-then-MD5 skips identical objects,
            # so only missing or changed files upload. A failed transfer keeps
            # its completed rows: the daemon retries just the failures.
            if payload.transfer_status == "queued":
                await conn.execute(
                    """
                    update transfer_file tf
                    set status = 'pending', attempts = 0, error = null, when_updated = now()
                    from dataset_release_transfer drt
                    where drt.dataset_release_transfer_id = tf.dataset_release_transfer_id
                      and tf.dataset_release_transfer_id = $1
                      and drt.transfer_status = 'success'
                    """,
                    transfer_id,
                )
            record = await conn.fetchrow(query, *values)
            if record and payload.transfer_status == "queued":
                await _fan_out_transfer_files(transfer_id, conn)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="updating dataset release transfer", context={"transfer_id": transfer_id})
        api_error("DB_ERROR", "Failed to update transfer", {}, 500)

    if not record:
        api_error("NOT_FOUND", "Dataset release transfer not found", {"transfer_id": transfer_id}, 404)

    if payload.transfer_status == "queued":
        await _record_correction(transfer_id, correction, "queued", current_user, db)

    # WordPress has no daemon: queueing it does the work here, after the commit
    # above, and settles the status to success or failed before returning.
    if payload.transfer_status == "queued" and parent["destination_abbr"] == "wp":
        return item_response(await run_wp_transfer(transfer_id, db))

    return item_response(record)

@router.delete("/transfers/{transfer_id}")
# Delete a dataset release transfer and all its child records
async def delete_dataset_release_transfer(transfer_id: int, db: Database = Depends()):
    async with db.transaction() as conn:
        existing = await conn.fetchrow(
            "select dataset_release_transfer_id from dataset_release_transfer where dataset_release_transfer_id = $1",
            transfer_id,
        )
        if not existing:
            api_error("NOT_FOUND", "Dataset release transfer not found", {"transfer_id": transfer_id}, 404)

        await conn.execute("delete from dataset_release_transfer where dataset_release_transfer_id = $1", transfer_id)

    return {"data": {"deleted": True, "dataset_release_transfer_id": transfer_id}}

# ---------------------------------------- Transfer type-specific fields -----------------------------------------------

async def ensure_idc_base_gcs_url(transfer_id: int, db: Database):
    """Fill an IDC transfer's bucket path if it has none:
    gs://<IDC_TRANSFER_BUCKET>/<dataset WordPress slug>/v<release number> -- the
    same rule the dataset manifest uses. Curators never type it, so it's set
    when the transfer is created (and on read for older transfers) rather than
    waiting for the dataset manifest. Best effort: no WordPress link or no slug
    leaves it empty, and the dataset manifest fills it later. Never overwrites
    a path that is already set."""
    rows = await db.fetch(
        """
        select dr.dataset_id, dr.release_number, td.destination_abbr, ti.base_gcs_url,
               m.wp_object_type, m.wp_object_id
        from dataset_release_transfer drt
        join dataset_release dr using (dataset_release_id)
        join transfer_destination td using (destination_id)
        left join transfer_idc ti using (dataset_release_transfer_id)
        left join wp_object_map m
               on m.posda_object_type = 'dataset' and m.posda_object_id = dr.dataset_id
        where drt.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )
    if not rows:
        return
    row = rows[0]
    if row["destination_abbr"] != "idc" or row["base_gcs_url"] or row["wp_object_id"] is None:
        return
    endpoint = {"collection": "Collection", "analysis_result": "Analysis Result"}.get(
        row["wp_object_type"])
    if endpoint is None:
        return
    try:
        item = await wp_get(f"{wp_url(endpoint)}/{row['wp_object_id']}")
    except Exception:
        item = None
    slug = (item or {}).get("slug")
    if not slug:
        return
    await db.execute(
        """
        insert into transfer_idc (dataset_release_transfer_id, base_gcs_url)
        values ($1, $2)
        on conflict (dataset_release_transfer_id) do update set
            base_gcs_url = coalesce(transfer_idc.base_gcs_url, excluded.base_gcs_url)
        """,
        [transfer_id, f"gs://{IDC_TRANSFER_BUCKET}/{slug}/v{row['release_number']}"],
    )


@router.get("/transfers/{transfer_id}/idc")
# Get IDC-specific fields for a transfer
async def get_transfer_idc(transfer_id: int, db: Database = Depends()):
    # A transfer made before the path was set at creation gets it on first read.
    await ensure_idc_base_gcs_url(transfer_id, db)
    query = """\
        select
            ti.dataset_release_transfer_id,
            ti.base_gcs_url,
            ti.dataset_manifest_file_id,
            df_d.downloadable_file_id  as dataset_manifest_downloadable_file_id,
            df_d.security_hash         as dataset_manifest_security_hash,
            ti.imaging_manifest_file_id,
            df_r.downloadable_file_id  as imaging_manifest_downloadable_file_id,
            df_r.security_hash         as imaging_manifest_security_hash,
            ti.clinical_manifest_file_id,
            df_c.downloadable_file_id  as clinical_manifest_downloadable_file_id,
            df_c.security_hash         as clinical_manifest_security_hash,
            ti.published,
            ti.public
        from transfer_idc ti
        left join downloadable_file df_d on df_d.file_id = ti.dataset_manifest_file_id
        left join downloadable_file df_r on df_r.file_id = ti.imaging_manifest_file_id
        left join downloadable_file df_c on df_c.file_id = ti.clinical_manifest_file_id
        where ti.dataset_release_transfer_id = $1
        """
    try:
        record = await db.fetch(query, [transfer_id])
    except Exception as e:
        db_error(
            e,
            operation="fetching IDC transfer fields",
            context={"transfer_id": transfer_id},
        )

    # Carry which manifests this transfer needs and which are still missing, so
    # the UI can disable Queue rather than let the user discover the 422. Note a
    # transfer with no transfer_idc row yet still reports its requirements.
    manifests = await _idc_manifest_state(transfer_id, db) or {}
    data = {**dict(record[0]), **manifests} if record else {
        "dataset_release_transfer_id": transfer_id, **manifests
    }
    # What the manifests are of, for naming their downloads.
    owner = await db.fetch(
        """
        select d.dataset_name, dr.release_number
        from dataset_release_transfer drt
        join dataset_release dr using (dataset_release_id)
        join dataset d using (dataset_id)
        where drt.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )
    if owner:
        data = {**data, **dict(owner[0])}
    return item_response(data)


@router.put("/transfers/{transfer_id}/idc")
# Upsert IDC-specific fields for a transfer
async def upsert_transfer_idc(
    transfer_id: int,
    payload: TransferIdcUpdate,
    db: Database = Depends()):

    if payload.base_gcs_url is None and payload.published is None and payload.public is None:
        api_error("VALIDATION_ERROR", "No IDC fields were provided", {}, 422)

    query = """\
        insert into transfer_idc (dataset_release_transfer_id, base_gcs_url, published, public)
        values ($1, $2, $3, $4)
        on conflict (dataset_release_transfer_id) do update set
            base_gcs_url = coalesce(excluded.base_gcs_url, transfer_idc.base_gcs_url),
            published    = coalesce(excluded.published,    transfer_idc.published),
            public       = coalesce(excluded.public,       transfer_idc.public)
        returning *
        """
    try:
        record = await db.fetch(query, [transfer_id, payload.base_gcs_url, payload.published, payload.public])
    except Exception as e:
        db_error(
            e,
            operation="upserting IDC transfer fields",
            context={"transfer_id": transfer_id},
        )

    if not record:
        api_error("NOT_FOUND", "Transfer not found", {"transfer_id": transfer_id}, 404)

    return item_response(record[0])


def _is_set(value) -> bool:
    """WordPress serializes an unset ACF field as the literal string "False".

    24 of the 925 downloads in CM carry it for data_license, and 908 for
    supporting_data. Without this it ships to IDC as a license or a supporting
    data type literally named "False".
    """
    return bool(value) and str(value) not in ("False", "0")


class _TextExtractor(HTMLParser):
    """Collect the text of an HTML fragment, dropping the markup.

    stdlib rather than a regex: this handles character references and
    attributes containing '>' correctly. convert_charrefs (the default) turns
    &amp; into & for us.
    """

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs) -> None:
        # Block-level boundaries are word boundaries -- without this, text on
        # either side of a paragraph break runs together.
        if tag in ("p", "br", "div", "li", "tr"):
            self.parts.append(" ")

    handle_startendtag = handle_starttag


def _strip_html(value) -> str:
    """WordPress stores rich text as HTML; the manifests are plain CSV."""
    if not value:
        return ""
    parser = _TextExtractor()
    parser.feed(str(value))
    parser.close()
    # \xa0 is a non-breaking space, not whitespace to re.sub's \s in bytes
    # terms -- normalize it before collapsing runs.
    return re.sub(r"\s+", " ", "".join(parser.parts).replace("\xa0", " ")).strip()


async def _transfer_recordset_downloads(transfer_id: int, db: Database) -> list[dict]:
    """The CM download objects for the recordsets a transfer carries.

    Best effort, same as the clinical manifest: CM may not be live when a
    transfer is prepared, and a recordset may not be WP-mapped yet. A missing
    download contributes nothing rather than failing the manifest.
    """
    link_rows = await db.fetch(
        """
        select wom.wp_object_id
        from transfer_recordset tr
        join recordset_release rr using (recordset_release_id)
        join wp_object_map wom
          on wom.posda_object_type = 'recordset'
         and wom.wp_object_type = 'download'
         and wom.posda_object_id = rr.recordset_id
        where tr.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )

    downloads = []
    for link in link_rows:
        try:
            item = await wp_get(f"{wp_url('Download')}/{link['wp_object_id']}")
        except Exception:
            item = None
        if item:
            downloads.append(item)
    return downloads


async def _transfer_supporting_data(transfer_id: int, db: Database) -> str:
    """The distinct supporting data types across a transfer's CM downloads.

    supporting_data is a per-download field, not a collection-level one -- the
    collection's own value is the unset-ACF literal "False" on every collection
    checked, which is what was shipping to IDC. On a download it is either that
    same "False" or a list of labels like ["Clinical"].

    Sorted, because the CSV is content-addressed by MD5 and an unstable order
    would fork the file on every regeneration.
    """
    labels = set()
    for item in await _transfer_recordset_downloads(transfer_id, db):
        value = item.get("supporting_data")
        if not _is_set(value):
            continue
        for entry in (value if isinstance(value, list) else [value]):
            if isinstance(entry, dict):
                entry = entry.get("name") or entry.get("slug") or entry.get("title")
            if _is_set(entry):
                labels.add(str(entry))
    return "|".join(sorted(labels))


async def _transfer_licenses(transfer_id: int, db: Database) -> dict[str, str]:
    """Resolve the dataset manifest's license triple for a transfer.

    Licensing is WordPress's to own -- recordset_license was dropped 2026-09-01,
    so there is no license column in Posda any more. WordPress carries it per
    *download*, as `data_license`: a plain string naming a License post, not a
    relation. So the chain is recordset -> wp_object_map -> download ->
    data_license -> License post.

    Scoped to the recordsets this transfer carries, not the whole collection, so
    the manifest describes what this package actually ships.

    Multiple distinct licenses are pipe-joined and stay index-aligned across the
    three fields, matching how cancer_types/species/program already handle
    multi-value. Sorted, because the CSV is content-addressed by MD5 and an
    unstable order would fork the file on every regeneration.
    """
    recordset_rows = await db.fetch(
        """
        select distinct rs.recordset_id
        from transfer_recordset tr
        join recordset_release rr using (recordset_release_id)
        join recordset rs         using (recordset_id)
        where tr.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )
    if not recordset_rows:
        return {"license_url": "", "license_long_name": "", "license_short_name": ""}

    link_rows = await db.fetch(
        """
        select wp_object_id
        from wp_object_map
        where posda_object_type = 'recordset'
          and wp_object_type = 'download'
          and posda_object_id = any($1::int[])
        """,
        [[r["recordset_id"] for r in recordset_rows]],
    )

    # Best effort, same as the clinical manifest: CM may not be live when a
    # transfer is prepared, and a recordset may not be WP-mapped yet. A missing
    # download contributes no license rather than failing the manifest.
    names = set()
    for link in link_rows:
        try:
            item = await wp_get(f"{wp_url('Download')}/{link['wp_object_id']}")
        except Exception:
            item = None
        name = (item or {}).get("data_license")
        # An unset ACF field serializes as the literal string "False", not null
        # -- 24 of the 925 downloads in CM carry it. Without this it would ship
        # to IDC as a license named "False".
        if name and str(name) not in ("False", "0"):
            names.add(str(name))

    if not names:
        return {"license_url": "", "license_long_name": "", "license_short_name": ""}

    # format_license flattens the raw WP post: title arrives as
    # {"rendered": "CC BY 4.0"}, so matching against the raw item silently never
    # matches and leaves every url/long name blank.
    try:
        licenses = [format_license(lic) for lic in await wp_get_paged(wp_url("License"))]
    except Exception:
        licenses = []

    # data_license holds the License post's title. license_label is a coarser
    # policy grouping -- five of the nine licenses share "NIH Controlled Data
    # Access Policy" -- so it is the long name, never the match key.
    by_title = {str(lic.get("title")): lic for lic in licenses if lic.get("title")}

    urls, long_names, short_names = [], [], []
    for name in sorted(names):
        lic = by_title.get(name) or {}
        # An unmatched string still names the license honestly; only the fields
        # that genuinely require the WP post are left blank.
        short_names.append(name)
        long_names.append(str(lic.get("license_label") or ""))
        urls.append(str(lic.get("license_url") or ""))

    return {
        "license_url":        "|".join(urls),
        "license_long_name":  "|".join(long_names),
        "license_short_name": "|".join(short_names),
    }


async def _idc_transfer_for_bucket(transfer_id: int, db: Database):
    rows = await db.fetch(
        """
        select drt.transfer_status, ti.base_gcs_url
        from dataset_release_transfer drt
        join transfer_idc ti using (dataset_release_transfer_id)
        where drt.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )
    if not rows:
        api_error("NOT_FOUND", "IDC transfer not found", {"transfer_id": transfer_id}, 404)
    return rows[0]


@router.get("/transfers/{transfer_id}/idc/bucket-status")
# What status.json says right now. Read live, because IDC changes it.
# status is "" with no status file, and null when it can't be read.
async def get_transfer_idc_bucket_status(transfer_id: int, db: Database = Depends()):
    row = await _idc_transfer_for_bucket(transfer_id, db)
    if not row["base_gcs_url"]:
        return item_response({"status": "", "unavailable_reason": None})
    status, reason = await asyncio.to_thread(
        idc_bucket.status_or_unavailable, row["base_gcs_url"]
    )
    return item_response({"status": status, "unavailable_reason": reason})


@router.post("/transfers/{transfer_id}/idc/set-ready")
# The curator's hand-off: IDC may pick the version up from here on. An upload
# leaves the version at Draft, so this can't happen before the data is there.
async def set_transfer_idc_ready(
    transfer_id: int,
    payload: Optional[CorrectionNote] = None,
    current_user: User = logged_in_user,
    db: Database = Depends(),
):
    row = await _idc_transfer_for_bucket(transfer_id, db)
    if await _idc_recorded_only(transfer_id, db):
        _refuse_idc_recorded_only(transfer_id)
    correction = await _live_correction(transfer_id, payload and payload.correction_note, db)
    if row["transfer_status"] != "success" or not row["base_gcs_url"]:
        api_error(
            "CONFLICT",
            "Only a transfer that has finished uploading can be set to Ready.",
            {"transfer_id": transfer_id, "transfer_status": row["transfer_status"]},
            409,
        )
    try:
        await asyncio.to_thread(
            idc_bucket.set_ready, row["base_gcs_url"], f"posda-api-transfer-{transfer_id}"
        )
    except idc_bucket.LockBusy:
        api_error(
            "CONFLICT",
            "The version's folder is locked, probably by IDC. Try again shortly.",
            {"transfer_id": transfer_id},
            409,
        )
    except idc_bucket.StatusConflict as e:
        api_error(
            "CONFLICT",
            f"IDC has this version at \"{e}\", so it can't be set to Ready. "
            + ("Push it again to fix the errors first." if str(e) == idc_bucket.STATUS_ERRORED else ""),
            {"transfer_id": transfer_id, "status": str(e)},
            409,
        )
    except Exception as e:
        api_error(
            "BUCKET_UNAVAILABLE",
            f"Could not reach the IDC bucket: {type(e).__name__}: {e}",
            {"transfer_id": transfer_id},
            503,
        )
    await _record_correction(transfer_id, correction, "set IDC to Ready", current_user, db)
    return item_response({"status": idc_bucket.STATUS_READY})


async def store_manifest(
    data: bytes, conn, file_name: str, import_comment: str, mime_type: str
):
    """Import a generated manifest and make it downloadable, in the caller's
    transaction. Identical bytes reuse the file and its download link.

    Returns (file_id, downloadable_file row)."""
    _created, file_id = await importer.import_bytes(data, conn, file_name, import_comment)
    return file_id, await _ensure_downloadable(conn, file_id, mime_type)


async def _ensure_downloadable(conn, file_id: int, mime_type: str):
    """The file's downloadable_file row (its download link), made if missing.
    In the caller's transaction. Returns the row."""
    rows = await conn.fetch(
        "select downloadable_file_id, security_hash from downloadable_file where file_id = $1 limit 1",
        file_id,
    )
    if not rows:
        rows = await conn.fetch(
            """
            insert into downloadable_file (file_id, security_hash, mime_type)
            values ($1, $2, $3)
            returning downloadable_file_id, security_hash
            """,
            file_id, secrets.token_hex(16), mime_type,
        )
    return rows[0]


@router.post("/transfers/{transfer_id}/idc/dataset-manifest/generate")
async def generate_idc_dataset_manifest(transfer_id: int, db: Database = Depends()):
    # Resolve transfer → dataset_release → dataset
    rows = await db.fetch(
        """
        select drt.dataset_release_id, dr.dataset_id,
               dr.release_number, dr.release_date, dr.release_doi
        from dataset_release_transfer drt
        join dataset_release dr using (dataset_release_id)
        where drt.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )
    if not rows:
        api_error("NOT_FOUND", "Transfer not found", {"transfer_id": transfer_id}, 404)

    dataset_release_id = rows[0]["dataset_release_id"]
    dataset_id         = rows[0]["dataset_id"]
    release_number     = rows[0]["release_number"]
    release_date       = rows[0]["release_date"]
    release_doi        = rows[0]["release_doi"]

    # Find the WP object mapped to this dataset
    wp_rows = await db.fetch(
        """
        select wp_object_type, wp_object_id
        from wp_object_map
        where posda_object_type = 'dataset' and posda_object_id = $1
        limit 1
        """,
        [dataset_id],
    )
    if not wp_rows:
        api_error("NOT_FOUND", "No WordPress object is mapped to this dataset", {}, 422)

    wp_object_type = wp_rows[0]["wp_object_type"]
    wp_object_id   = wp_rows[0]["wp_object_id"]

    if wp_object_type == "collection":
        wp_endpoint_key = "Collection"
    elif wp_object_type == "analysis_result":
        wp_endpoint_key = "Analysis Result"
    else:
        api_error("VALIDATION_ERROR", f"Unsupported wp_object_type: {wp_object_type}", {}, 400)

    wp_item = await wp_get(f"{wp_url(wp_endpoint_key)}/{wp_object_id}")
    if wp_item is None:
        api_error("NOT_FOUND", f"WordPress {wp_object_type} {wp_object_id} not found", {}, 404)

    def _str(val) -> str:
        if val is None:
            return ""
        if isinstance(val, dict):
            return val.get("rendered") or str(val)
        return str(val)

    def _pipe(val) -> str:
        if val is None:
            return ""
        if isinstance(val, list):
            parts = []
            for v in val:
                if isinstance(v, dict):
                    parts.append(v.get("name") or v.get("slug") or v.get("title") or str(v))
                else:
                    parts.append(str(v))
            return "|".join(parts)
        if isinstance(val, dict):
            return val.get("name") or val.get("slug") or val.get("title") or str(val)
        return str(val)

    if wp_object_type == "collection":
        short_name = _str(wp_item.get("collection_short_title"))
        title      = _str(wp_item.get("collection_title"))
        status     = _str(wp_item.get("collection_status"))
        doi        = _str(wp_item.get("collection_doi"))
        abstract   = _str(wp_item.get("collection_abstract"))
    else:
        short_name = _str(wp_item.get("result_short_title"))
        title      = _str(wp_item.get("result_title"))
        status     = ""
        doi        = _str(wp_item.get("result_doi"))
        abstract   = _str(wp_item.get("result_abstract"))

    # The collection's `citations` is a list of Citation post *ids*, not embedded
    # objects -- so each has to be fetched. The previous code tested
    # `c.get("citation_type")` on those ints, which no int satisfies, so citation
    # silently came out empty for every dataset. The field is also
    # `tcia_citation_type`, not `citation_type`.
    citation_parts = []
    for cid in (wp_item.get("citations") or []):
        if isinstance(cid, dict):        # already embedded -- use as-is
            cit = cid
        else:
            try:
                raw = await wp_get(f"{wp_url('Citation')}/{cid}")
            except Exception:
                raw = None
            cit = format_citation(raw) if raw else None
        if not cit or cit.get("tcia_citation_type") != "Data Citation":
            continue
        # statement is the curated one-liner; it is empty on every citation
        # checked, so text is the practical source.
        text = _strip_html(
            cit.get("tcia_citation_statement") or cit.get("tcia_citation_text")
        )
        if text:
            citation_parts.append(text)
    citation = "|".join(citation_parts)

    licenses = await _transfer_licenses(transfer_id, db)
    supporting_data = await _transfer_supporting_data(transfer_id, db)

    manifest_row = {
        "post_id":              wp_item.get("id", ""),
        "dataset_slug":         _str(wp_item.get("slug")),
        "dataset_type":         _str(wp_item.get("type")),
        "dataset_doi":          doi,
        # The DOI for this specific version, distinct from the collection DOI
        # above. TCIA-sourced datasets carry TCIA's versioned DOI here; it is
        # optional, so a release without one emits an empty cell.
        "dataset_version_doi":  _str(release_doi),
        "dataset_short_name":   short_name,
        "dataset_title":        title,
        "dataset_status":       status,
        # Version and version date describe the release being shipped, so they
        # come from Posda. WordPress isn't updated until dissemination (step 7),
        # which runs after this manifest is generated -- the WP values are stale
        # or absent by construction.
        "dataset_version":      str(release_number),
        "dataset_version_date": release_date.date().isoformat() if release_date else "",
        "dataset_url":          _str(wp_item.get("view_url")),
        # Deliberately blank: the tooltip's only source was the NBIA API
        # (getCollectionDescriptions), and we are eliminating our use of NBIA.
        # It has not been rehomed yet, so the column ships empty rather than
        # absent -- IDC parses a fixed header, and a missing column is a
        # breaking change where an empty cell is not.
        "dataset_tooltip":      "",
        "cancer_types":         _pipe(wp_item.get("cancer_types")),
        # Per-download, not per-collection -- see _transfer_supporting_data.
        "supporting_data":      supporting_data,
        "species":              _pipe(wp_item.get("species")),
        "cancer_locations":     _pipe(wp_item.get("cancer_locations")),
        "program":              _pipe(wp_item.get("program")),
        "abstract":             abstract,
        "citation":             citation,
        **licenses,
    }

    # The bucket path anchors every relative path in the imaging and clinical
    # manifests, so derive it here rather than asking someone to type it: this
    # is the one place holding both halves -- the WordPress slug and the release
    # number.
    slug = manifest_row["dataset_slug"]
    base_gcs_url = f"gs://{IDC_TRANSFER_BUCKET}/{slug}/v{release_number}" if slug else None

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(manifest_row.keys()))
    writer.writeheader()
    writer.writerow(manifest_row)
    csv_bytes = buf.getvalue().encode("utf-8")

    try:
        async with db.transaction() as conn:
            file_id, downloadable = await store_manifest(
                csv_bytes, conn, "dataset_manifest.csv", "IDC dataset manifest", "text/csv"
            )

            await conn.execute(
                """
                insert into transfer_idc (
                    dataset_release_transfer_id, dataset_manifest_file_id, base_gcs_url
                )
                values ($1, $2, $3)
                on conflict (dataset_release_transfer_id) do update
                    set dataset_manifest_file_id = excluded.dataset_manifest_file_id,
                        -- Existing value wins: a relocation edited in the Manage
                        -- modal must survive a manifest regeneration. This only
                        -- ever fills a null.
                        base_gcs_url = coalesce(transfer_idc.base_gcs_url, excluded.base_gcs_url)
                """,
                transfer_id, file_id, base_gcs_url,
            )
    except Exception as e:
        db_error(e, operation="generating IDC dataset manifest", context={"transfer_id": transfer_id})
        api_error("DB_ERROR", "Failed to store manifest", {}, 500)

    return item_response({
        "file_id":               file_id,
        "downloadable_file_id":  downloadable["downloadable_file_id"],
        "security_hash":         downloadable["security_hash"],
    })


async def _imaging_collection_short_name(transfer_id: int, db: Database) -> Optional[str]:
    """A collection's WordPress short title, for every row of its imaging
    manifest; None for an analysis result, whose rows take each file's group 13
    Project Name. The same value the dataset manifest emits as
    dataset_short_name, so the two cannot disagree."""
    dataset = await db.fetch_one(
        """
        select d.dataset_id, dt.dataset_type_name
        from dataset_release_transfer drt
        join dataset_release dr using (dataset_release_id)
        join dataset d          on d.dataset_id = dr.dataset_id
        join dataset_type dt    on dt.dataset_type_id = d.dataset_type_id
        where drt.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )
    if not dataset:
        api_error("NOT_FOUND", "Transfer not found", {"transfer_id": transfer_id}, 404)
    if dataset["dataset_type_name"] != "Collection":
        return None

    dataset_id = dataset["dataset_id"]
    wp_map = await db.fetch_one(
        """
        select wp_object_id
        from wp_object_map
        where posda_object_type = 'dataset' and posda_object_id = $1
          and wp_object_type = 'collection'
        limit 1
        """,
        [dataset_id],
    )
    if not wp_map:
        api_error(
            "VALIDATION_ERROR",
            "No WordPress collection page is mapped to this dataset; the imaging "
            "manifest takes collection_name from its short title",
            {"dataset_id": dataset_id},
            422,
        )

    wp_item = await wp_get(f"{wp_url('Collection')}/{wp_map['wp_object_id']}")
    if wp_item is None:
        api_error(
            "NOT_FOUND",
            f"WordPress collection {wp_map['wp_object_id']} not found",
            {"dataset_id": dataset_id},
            404,
        )
    short_title = wp_item.get("collection_short_title")
    if isinstance(short_title, dict):
        short_title = short_title.get("rendered")
    short_title = str(short_title or "").strip()
    if not short_title:
        api_error(
            "VALIDATION_ERROR",
            f"WordPress collection {wp_map['wp_object_id']} has no short title",
            {"dataset_id": dataset_id},
            422,
        )
    return short_title


@router.post("/transfers/{transfer_id}/idc/imaging-manifest/generate")
async def generate_idc_imaging_manifest(transfer_id: int, db: Database = Depends()):
    # The hash chain (series -> study -> patient -> dataset) is computed over the
    # same rows the CSV is built from, so a DICOM file silently dropped by a
    # missing index row does not merely go missing from the manifest -- it
    # changes the dataset-level hash for the whole submission, and the result
    # still looks internally consistent to IDC. Validate completeness up front
    # and refuse, rather than ship hashes that describe a partial set.
    incomplete_predicate = """
                   fp.file_id is null
                or fst.file_id is null
                or fse.file_id is null
                or fsc.file_id is null
                or coalesce(btrim(fp.patient_id), '') = ''
    """

    preflight_query = f"""
        select
            count(*)                                        as dicom_total,
            count(*) filter (where fp.file_id is null)      as missing_patient_row,
            count(*) filter (where fst.file_id is null)     as missing_study_row,
            count(*) filter (where fse.file_id is null)     as missing_series_row,
            count(*) filter (where fsc.file_id is null)     as missing_sop_row,
            count(*) filter (
                where fp.file_id is not null
                  and coalesce(btrim(fp.patient_id), '') = ''
            )                                               as blank_patient_id,
            count(*) filter (where {incomplete_predicate})  as incomplete_total,
            (array_agg(distinct rrf.file_id)
                filter (where {incomplete_predicate}))[1:20] as sample_file_ids
        from transfer_recordset tr
        join recordset_release rr       using (recordset_release_id)
        join recordset r                using (recordset_id)
        join recordset_type rt          using (recordset_type_id)
        join recordset_release_file rrf using (recordset_release_id)
        join file f                     using (file_id)
        left join file_patient    fp  on fp.file_id  = f.file_id
        left join file_study      fst on fst.file_id = f.file_id
        left join file_series     fse on fse.file_id = f.file_id
        left join file_sop_common fsc on fsc.file_id = f.file_id
        where tr.dataset_release_transfer_id = $1
          and {IDC_IMAGING_PREDICATE}
    """

    try:
        preflight = await db.fetch_one(preflight_query, [transfer_id])
    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="validating files for IDC imaging manifest",
            context={"transfer_id": transfer_id},
        )

    if preflight and preflight["incomplete_total"]:
        api_error(
            "MANIFEST_INCOMPLETE",
            f"{preflight['incomplete_total']} of {preflight['dicom_total']} DICOM files are "
            "missing index data required for the imaging manifest",
            {
                "dicom_file_count":      preflight["dicom_total"],
                "incomplete_file_count": preflight["incomplete_total"],
                "missing_patient_row":   preflight["missing_patient_row"],
                "missing_study_row":     preflight["missing_study_row"],
                "missing_series_row":    preflight["missing_series_row"],
                "missing_sop_row":       preflight["missing_sop_row"],
                "blank_patient_id":      preflight["blank_patient_id"],
                "sample_file_ids":       list(preflight["sample_file_ids"] or []),
            },
            422,
        )

    # DISTINCT: the same file_id can appear in two DICOM recordset releases in
    # one transfer (overlapping recordsets are legal), which would emit duplicate
    # SOP instance rows and feed the digest into string_agg twice, corrupting
    # series_hash and everything above it.
    query = f"""
        WITH files AS (
            SELECT DISTINCT
                rrf.file_id,
                f.digest,
                fp.patient_id,
                fst.study_instance_uid,
                fse.series_instance_uid,
                fsc.sop_instance_uid,
                -- $2 is a collection's own WordPress short title, on every row
                -- whatever the files' group 13 tags say. For an analysis result
                -- it is null, and each file's CTP Project Name,
                -- (0013,"CTP",10), names the collection it points at. Files
                -- without one are curated upstream, so emit null and report a
                -- count rather than refuse.
                coalesce($2::text, nullif(btrim(c.project_name), '')) AS collection_name
            FROM transfer_recordset tr
            JOIN recordset_release rr   USING (recordset_release_id)
            JOIN recordset r            USING (recordset_id)
            JOIN recordset_type rt      USING (recordset_type_id)
            JOIN recordset_release_file rrf USING (recordset_release_id)
            JOIN file f                 USING (file_id)
            JOIN file_patient fp        USING (file_id)
            JOIN file_study fst         USING (file_id)
            JOIN file_series fse        USING (file_id)
            JOIN file_sop_common fsc    USING (file_id)
            -- LEFT, not inner: a dropped file would change dataset_hash.
            LEFT JOIN ctp_file c        USING (file_id)
            WHERE tr.dataset_release_transfer_id = $1
              AND {IDC_IMAGING_PREDICATE}
        ),
        series_hashes AS (
            SELECT series_instance_uid,
                   md5(string_agg(digest, '' ORDER BY digest)) AS series_hash
            FROM files
            GROUP BY series_instance_uid
        ),
        study_hashes AS (
            SELECT sp.study_instance_uid,
                   md5(string_agg(sh.series_hash, '' ORDER BY sh.series_hash)) AS study_hash
            FROM (SELECT DISTINCT study_instance_uid, series_instance_uid FROM files) sp
            JOIN series_hashes sh USING (series_instance_uid)
            GROUP BY sp.study_instance_uid
        ),
        patient_hashes AS (
            SELECT sp.patient_id,
                   md5(string_agg(sh.study_hash, '' ORDER BY sh.study_hash)) AS patient_hash
            FROM (SELECT DISTINCT patient_id, study_instance_uid FROM files) sp
            JOIN study_hashes sh USING (study_instance_uid)
            GROUP BY sp.patient_id
        ),
        dataset_hash AS (
            SELECT md5(string_agg(ph.patient_hash, '' ORDER BY ph.patient_hash)) AS dataset_hash
            FROM (SELECT DISTINCT patient_id FROM files) p
            JOIN patient_hashes ph USING (patient_id)
        )
        SELECT
            dh.dataset_hash,
            f.collection_name,
            f.patient_id,
            ph.patient_hash,
            f.study_instance_uid,
            sth.study_hash,
            f.series_instance_uid,
            sh.series_hash,
            f.sop_instance_uid,
            f.digest AS instance_hash,
            -- Relative to the manifest, computed here rather than read from
            -- transfer_file; matches the fan-out's 'imaging/' || digest path.
            './imaging/' || f.digest AS relative_file_url,
            f.file_id
        FROM files f
        JOIN series_hashes sh   USING (series_instance_uid)
        JOIN study_hashes sth   USING (study_instance_uid)
        JOIN patient_hashes ph  USING (patient_id)
        CROSS JOIN dataset_hash dh
        ORDER BY f.patient_id, f.study_instance_uid, f.series_instance_uid, f.sop_instance_uid
    """

    collection_short_name = await _imaging_collection_short_name(transfer_id, db)

    try:
        rows = await db.fetch(query, [transfer_id, collection_short_name])
    except Exception as e:
        db_error(e, operation="querying files for IDC imaging manifest", context={"transfer_id": transfer_id})

    if not rows:
        api_error("NOT_FOUND", "No DICOM files found for this transfer", {}, 404)

    fieldnames = [
        "dataset_hash",
        "collection_name",
        "patient_id", "patient_hash",
        "study_instance_uid", "study_hash",
        "series_instance_uid", "series_hash",
        "sop_instance_uid", "instance_hash", "relative_file_url", "file_id",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if v is None else v) for k, v in dict(row).items()})
    csv_bytes = buf.getvalue().encode("utf-8")

    try:
        async with db.transaction() as conn:
            file_id, downloadable = await store_manifest(
                csv_bytes, conn, "imaging_manifest.csv", "IDC imaging manifest", "text/csv"
            )

            await conn.execute(
                """
                insert into transfer_idc (dataset_release_transfer_id, imaging_manifest_file_id)
                values ($1, $2)
                on conflict (dataset_release_transfer_id) do update
                    set imaging_manifest_file_id = excluded.imaging_manifest_file_id
                """,
                transfer_id, file_id,
            )
    except Exception as e:
        db_error(e, operation="storing IDC imaging manifest", context={"transfer_id": transfer_id})

    return item_response({
        "file_id":              file_id,
        "downloadable_file_id": downloadable["downloadable_file_id"],
        "security_hash":        downloadable["security_hash"],
        "row_count":            len(rows),
        "dataset_hash":         rows[0]["dataset_hash"],
        "missing_collection_name": sum(1 for r in rows if r["collection_name"] is None),
    })


async def _fan_out_transfer_files(transfer_id: int, conn) -> None:
    """Materialize one transfer_file row per file the transfer will upload.

    Called at the queue transition, in the same transaction as the status flip:
    the daemon treats a queued transfer with no completed files as failed, so a
    crash between the two would look like a real failure rather than a retry.

    Paths are stored **relative** to transfer_idc.base_gcs_url, which the daemon
    joins them to. That keeps relocating a package a single-field edit instead of
    a rewrite of every row, and makes file_dest_url the same string the manifests
    carry in relative_file_url, so the two cannot drift.

    IDC only -- no other destination has a path scheme or a daemon yet. Files
    matching neither predicate are skipped rather than uploaded: IDC cannot
    interpret an object with no manifest row, and the upload cannot be recalled.
    _idc_manifest_state reports them so they are skipped visibly, not silently.
    """
    await conn.execute(
        f"""
        insert into transfer_file (
            dataset_release_transfer_id, file_id, file_dest_url, status
        )
        select distinct
            -- $1::int, not bare $1: DISTINCT resolves a sort operator for this
            -- column before the INSERT target type is applied, so an untyped
            -- parameter defaults to text while the WHERE clause below deduces
            -- integer -- "inconsistent types deduced for parameter $1".
            $1::int,
            rrf.file_id,
            case when {IDC_IMAGING_PREDICATE}
                 -- Content-addressed, which is what makes the daemon's
                 -- HEAD-then-verify-MD5 re-runs idempotent.
                 then 'imaging/'  || f.digest
                 -- Same expression the clinical manifest uses for its file name,
                 -- fallback included -- file_name is null for most rows.
                 else 'clinical/' || coalesce(rrf.file_name, rrf.file_id::text)
            end,
            'pending'
        from dataset_release_transfer drt
        join transfer_destination td    using (destination_id)
        join transfer_recordset tr      using (dataset_release_transfer_id)
        join recordset_release rr       using (recordset_release_id)
        join recordset rs               using (recordset_id)
        join recordset_type rt          using (recordset_type_id)
        join recordset_release_file rrf on rrf.recordset_release_id = tr.recordset_release_id
        join file f                     on f.file_id = rrf.file_id
        where drt.dataset_release_transfer_id = $1
          and td.destination_abbr = 'idc'
          and ({IDC_IMAGING_PREDICATE} or {IDC_CLINICAL_PREDICATE})
        -- Re-runnable: a re-queue keeps the rows already there, so the daemon's
        -- own failed -> pending reset decides what gets retried.
        on conflict (dataset_release_transfer_id, file_id) do nothing
        """,
        transfer_id,
    )


async def _idc_manifest_state(transfer_id: int, db: Database):
    """Which IDC manifests this transfer needs, and which are missing.

    Required is derived from what the transfer actually carries, not a fixed
    list: the dataset manifest always (it identifies the submission), the
    imaging manifest when it carries DICOM, the clinical manifest when it
    carries files from a Clinical Data recordset. A transfer with no clinical
    content does not need a clinical manifest -- absence is the signal that
    nothing clinical changed.

    Also reports files matching neither predicate. Those are skipped by the
    fan-out rather than uploaded, since IDC cannot interpret an object with no
    manifest row and the upload cannot be recalled -- so they are surfaced here
    for whoever is queueing to see.

    Returns None for a non-IDC transfer, which has no transfer-level manifests.
    """
    destination = await db.fetch_one(
        """
        select td.destination_abbr
        from dataset_release_transfer drt
        join transfer_destination td using (destination_id)
        where drt.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )
    if not destination or destination["destination_abbr"] != "idc":
        return None

    content = await db.fetch_one(
        f"""
        select
            count(*) filter (where {IDC_IMAGING_PREDICATE})  as imaging_files,
            count(*) filter (where {IDC_CLINICAL_PREDICATE}) as clinical_files,
            count(*) filter (
                where not ({IDC_IMAGING_PREDICATE})
                  and not ({IDC_CLINICAL_PREDICATE})
            ) as unlistable_files,
            array_agg(distinct rs.recordset_name) filter (
                where not ({IDC_IMAGING_PREDICATE})
                  and not ({IDC_CLINICAL_PREDICATE})
            ) as unlistable_recordsets
        from transfer_recordset tr
        join recordset_release rr       using (recordset_release_id)
        join recordset rs               using (recordset_id)
        join recordset_type rt          using (recordset_type_id)
        join recordset_release_file rrf using (recordset_release_id)
        join file f                     using (file_id)
        where tr.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )

    required = ["dataset"]
    if content and content["imaging_files"]:
        required.append("imaging")
    if content and content["clinical_files"]:
        required.append("clinical")

    existing = await db.fetch_one(
        """
        select dataset_manifest_file_id, imaging_manifest_file_id,
               clinical_manifest_file_id
        from transfer_idc
        where dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )

    missing = [
        name
        for name in required
        if not existing or existing[f"{name}_manifest_file_id"] is None
    ]
    return {
        "required_manifests": required,
        "missing_manifests": missing,
        "unlistable_files": (content["unlistable_files"] if content else 0) or 0,
        "unlistable_recordsets": list(
            (content["unlistable_recordsets"] if content else None) or []
        ),
    }


async def _wp_precedence_block(transfer_id: int, db: Database):
    """Why an IDC transfer must wait for the WordPress transfer, or None.

    Clinical files reach IDC as *links into Collection Manager*, not as copies:
    the manifest's `download_url` points at CM. So if Posda's clinical file is an
    update of what CM currently holds and IDC pulls first, the manifest resolves
    to the **previous** file while looking entirely valid -- nothing downstream
    can tell. Checking that CM merely has a file attached is not enough for the
    same reason: the stale one is attached too.

    So the gate is the WordPress transfer for this same dataset release having
    delivered. WordPress is the `default_display` destination for these
    recordsets -- it takes precedence, and IDC follows it.

    Only applies to clinical content whose primary destination is WordPress; an
    IDC transfer carrying no such files has no dependency and is not gated.

    Scoped to IDC transfers. Other destinations carry their own copy of the file
    rather than linking to CM, so they have no such ordering -- and without this
    guard the WordPress transfer would block on itself, making the gate
    impossible to ever satisfy.
    """
    destination = await db.fetch_one(
        """
        select td.destination_abbr
        from dataset_release_transfer drt
        join transfer_destination td using (destination_id)
        where drt.dataset_release_transfer_id = $1
        """,
        [transfer_id],
    )
    if not destination or destination["destination_abbr"] != "idc":
        return None

    blocking_recordsets = await db.fetch(
        f"""
        select distinct rs.recordset_id, rs.recordset_name
        from transfer_recordset tr
        join recordset_release rr       using (recordset_release_id)
        join recordset rs               using (recordset_id)
        join recordset_type rt          using (recordset_type_id)
        join recordset_release_file rrf using (recordset_release_id)
        join file f                     using (file_id)
        join recordset_destination rd   on rd.recordset_id = rs.recordset_id
        join transfer_destination td    on td.destination_id = rd.destination_id
        where tr.dataset_release_transfer_id = $1
          and {IDC_CLINICAL_PREDICATE}
          and rd.default_display
          and td.destination_abbr = 'wp'
        order by rs.recordset_name
        """,
        [transfer_id],
    )
    if not blocking_recordsets:
        return None

    wp_transfer = await db.fetch_one(
        """
        select wp.transfer_status
        from dataset_release_transfer drt
        join dataset_release_transfer wp
             on wp.dataset_release_id = drt.dataset_release_id
        join transfer_destination td
             on td.destination_id = wp.destination_id
        where drt.dataset_release_transfer_id = $1
          and td.destination_abbr = 'wp'
        """,
        [transfer_id],
    )

    status = wp_transfer["transfer_status"] if wp_transfer else None
    if status == "success":
        return None

    return {
        "wp_transfer_status": status,
        "recordsets": [r["recordset_name"] for r in blocking_recordsets],
    }


def _cm_value(item: dict, key: str) -> str:
    """One Collection Manager field as a CSV cell. Some (download_type) come back
    as lists; flatten rather than emitting a Python repr."""
    value = item.get(key)
    if value is None:
        return ""
    if isinstance(value, list):
        return "; ".join(str(v) for v in value)
    return str(value)


@router.post("/transfers/{transfer_id}/idc/clinical-manifest/generate")
async def generate_idc_clinical_manifest(transfer_id: int, db: Database = Depends()):
    # "Clinical" here means the non-DICOM tabular supporting data this transfer
    # carries. Sourced from Posda, not a live Collection Manager read: by the
    # time a transfer runs the files have already been pulled into Posda and
    # QC'd, so the recordsets are the record of both what ships and where.
    #
    # `is_dicom_file is not true` rather than `= false` -- the column is
    # nullable, and `= false` would silently skip an unprocessed file. Nothing
    # filters on file.file_type: Posda stores a libmagic description there
    # ("ASCII text, with CRLF line terminators"), which cannot tell CSV from
    # anything else. Per-recordset destination assignment is the selection
    # mechanism, so everything non-DICOM in the transfer is listed.
    files_query = f"""
        select
            rs.recordset_id,
            rs.recordset_name,
            rrf.file_name,
            f.file_id,
            f.digest,
            f.size
        from transfer_recordset tr
        join recordset_release rr       using (recordset_release_id)
        join recordset rs               using (recordset_id)
        join recordset_type rt          using (recordset_type_id)
        join recordset_release_file rrf using (recordset_release_id)
        join file f                     using (file_id)
        where tr.dataset_release_transfer_id = $1
          and {IDC_CLINICAL_PREDICATE}
        order by rs.recordset_name, rrf.file_name
        """

    try:
        rows = await db.fetch(files_query, [transfer_id])
    except Exception as e:
        db_error(
            e,
            operation="querying files for IDC clinical manifest",
            context={"transfer_id": transfer_id},
        )

    # An absent manifest means "nothing clinical in this release" -- a real
    # state, not something to paper over with an empty CSV.
    if not rows:
        api_error(
            "NOT_FOUND",
            "No clinical (non-DICOM) files found for this transfer",
            {"transfer_id": transfer_id},
            404,
        )

    blocked = await _wp_precedence_block(transfer_id, db)
    if blocked:
        api_error(
            "WP_TRANSFER_REQUIRED",
            "The WordPress transfer for this release has not delivered yet, so "
            "Collection Manager may still hold the previous version of these "
            "clinical files. Ship to WordPress first.",
            {"transfer_id": transfer_id, **blocked},
            422,
        )

    # wp_object_map is unique both ways, so a recordset maps to at most one CM
    # download -- fetch each once rather than per file. Best effort: CM may not
    # be live when a transfer is prepared, and every CM column is optional, so a
    # failed lookup leaves those cells blank. Failures are reported in the
    # response rather than swallowed.
    recordset_ids = sorted({r["recordset_id"] for r in rows})
    link_rows = await db.fetch(
        """
        select posda_object_id as recordset_id, wp_object_id
        from wp_object_map
        where posda_object_type = 'recordset'
          and wp_object_type = 'download'
          and posda_object_id = any($1::int[])
        """,
        [recordset_ids],
    )

    wp_by_recordset = {}
    wp_lookup_failures = []
    for link in link_rows:
        try:
            item = await wp_get(f"{wp_url('Download')}/{link['wp_object_id']}")
        except Exception:
            item = None
        if item:
            wp_by_recordset[link["recordset_id"]] = item
        else:
            wp_lookup_failures.append(link["wp_object_id"])

    fieldnames = [
        "download_slug", "download_id", "date_updated", "download_title",
        "file_type", "file_name", "download_size", "download_size_unit",
        "download_url", "download_type", "file_hash", "relative_file_url",
        "posda_file_id",
    ]

    # download_url is the file the WordPress transfer uploaded, not CM's own
    # download_url: the transfer only stages files (pages update at
    # Disseminate), so CM's page still describes the previous version here --
    # and CM's download_url is empty for an attached (not linked) file anyway.
    # Falls back to CM's value for a file that was never staged.
    staged_url_by_file = {}
    for file_id in sorted({r["file_id"] for r in rows}):
        media_id = await _staged_media_id(db, file_id)
        if media_id is None:
            continue
        try:
            media = await wp_get(f"{wp_url('Media')}/{media_id}")
        except Exception:
            media = None
        if media and media.get("source_url"):
            staged_url_by_file[file_id] = media["source_url"]
        else:
            wp_lookup_failures.append(media_id)

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        wp = wp_by_recordset.get(r["recordset_id"]) or {}
        name = r["file_name"] or str(r["file_id"])
        extension = name.rsplit(".", 1)[-1].upper() if "." in name else ""
        writer.writerow({
            "download_slug":      _cm_value(wp, "slug"),
            "download_id":        _cm_value(wp, "id"),
            "date_updated":       _cm_value(wp, "date_updated"),
            "download_title":     _cm_value(wp, "download_title"),
            # CM keeps its own file_type list; Posda's file.file_type is a
            # libmagic string, so the extension is the closest honest answer.
            "file_type":          extension,
            "file_name":          name,
            "download_size":      "" if r["size"] is None else r["size"],
            "download_size_unit": "" if r["size"] is None else "B",
            "download_url":       staged_url_by_file.get(r["file_id"])
                                  or _cm_value(wp, "download_url"),
            "download_type":      _cm_value(wp, "download_type"),
            "file_hash":          r["digest"] or "",
            # Same relative scheme as the imaging manifest: clinical files land
            # in the version folder's clinical/ subfolder.
            "relative_file_url":  f"./clinical/{name}",
            "posda_file_id":      r["file_id"],
        })
    csv_bytes = buf.getvalue().encode("utf-8")

    try:
        async with db.transaction() as conn:
            file_id, downloadable = await store_manifest(
                csv_bytes, conn, "clinical_manifest.csv", "IDC clinical manifest", "text/csv"
            )

            await conn.execute(
                """
                insert into transfer_idc (dataset_release_transfer_id, clinical_manifest_file_id)
                values ($1, $2)
                on conflict (dataset_release_transfer_id) do update
                    set clinical_manifest_file_id = excluded.clinical_manifest_file_id
                """,
                transfer_id, file_id,
            )
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="storing IDC clinical manifest", context={"transfer_id": transfer_id})

    return item_response({
        "file_id":              file_id,
        "downloadable_file_id": downloadable["downloadable_file_id"],
        "security_hash":        downloadable["security_hash"],
        "row_count":            len(rows),
        "wp_lookup_failures":   wp_lookup_failures,
    })


@router.get("/transfers/{transfer_id}/gc")
async def get_transfer_gc(transfer_id: int, db: Database = Depends()):
    query = """\
        select dataset_release_transfer_id, published, public
        from transfer_gc
        where dataset_release_transfer_id = $1
        """
    try:
        record = await db.fetch(query, [transfer_id])
    except Exception as e:
        db_error(e, operation="fetching GC transfer fields", context={"transfer_id": transfer_id})
    return item_response(record[0] if record else None)


@router.put("/transfers/{transfer_id}/gc")
async def upsert_transfer_gc(transfer_id: int, payload: TransferGcUpdate, db: Database = Depends()):
    if payload.published is None and payload.public is None:
        api_error("VALIDATION_ERROR", "No GC fields were provided", {}, 422)
    query = """\
        insert into transfer_gc (dataset_release_transfer_id, published, public)
        values ($1, $2, $3)
        on conflict (dataset_release_transfer_id) do update set
            published = coalesce(excluded.published, transfer_gc.published),
            public    = coalesce(excluded.public,    transfer_gc.public)
        returning *
        """
    try:
        record = await db.fetch(query, [transfer_id, payload.published, payload.public])
    except Exception as e:
        db_error(e, operation="upserting GC transfer fields", context={"transfer_id": transfer_id})
    if not record:
        api_error("NOT_FOUND", "Transfer not found", {"transfer_id": transfer_id}, 404)
    return item_response(record[0])


@router.get("/transfers/{transfer_id}/aspera")
async def get_transfer_aspera(transfer_id: int, db: Database = Depends()):
    query = """\
        select dataset_release_transfer_id, published, public, faspex_url
        from transfer_aspera
        where dataset_release_transfer_id = $1
        """
    try:
        record = await db.fetch(query, [transfer_id])
    except Exception as e:
        db_error(e, operation="fetching Aspera transfer fields", context={"transfer_id": transfer_id})
    return item_response(record[0] if record else None)


@router.put("/transfers/{transfer_id}/aspera")
async def upsert_transfer_aspera(transfer_id: int, payload: TransferAsperaUpdate, db: Database = Depends()):
    if payload.published is None and payload.public is None and payload.faspex_url is None:
        api_error("VALIDATION_ERROR", "No Aspera fields were provided", {}, 422)
    query = """\
        insert into transfer_aspera (dataset_release_transfer_id, published, public, faspex_url)
        values ($1, $2, $3, $4)
        on conflict (dataset_release_transfer_id) do update set
            published  = coalesce(excluded.published,  transfer_aspera.published),
            public     = coalesce(excluded.public,     transfer_aspera.public),
            faspex_url = coalesce(excluded.faspex_url, transfer_aspera.faspex_url)
        returning *
        """
    try:
        record = await db.fetch(query, [transfer_id, payload.published, payload.public, payload.faspex_url])
    except Exception as e:
        db_error(e, operation="upserting Aspera transfer fields", context={"transfer_id": transfer_id})
    if not record:
        api_error("NOT_FOUND", "Transfer not found", {"transfer_id": transfer_id}, 404)
    return item_response(record[0])


@router.get("/transfers/{transfer_id}/nbia")
async def get_transfer_nbia(transfer_id: int, db: Database = Depends()):
    query = """\
        select dataset_release_transfer_id, collection, site, published, public
        from transfer_nbia
        where dataset_release_transfer_id = $1
        """
    try:
        record = await db.fetch(query, [transfer_id])
    except Exception as e:
        db_error(e, operation="fetching NBIA transfer fields", context={"transfer_id": transfer_id})
    return item_response(record[0] if record else None)


@router.put("/transfers/{transfer_id}/nbia")
async def upsert_transfer_nbia(transfer_id: int, payload: TransferNbiaUpdate, db: Database = Depends()):
    if payload.collection is None and payload.site is None and payload.published is None and payload.public is None:
        api_error("VALIDATION_ERROR", "No NBIA fields were provided", {}, 422)
    query = """\
        insert into transfer_nbia (dataset_release_transfer_id, collection, site, published, public)
        values ($1, $2, $3, $4, $5)
        on conflict (dataset_release_transfer_id) do update set
            collection = coalesce(excluded.collection, transfer_nbia.collection),
            site       = coalesce(excluded.site,       transfer_nbia.site),
            published  = coalesce(excluded.published,  transfer_nbia.published),
            public     = coalesce(excluded.public,     transfer_nbia.public)
        returning *
        """
    try:
        record = await db.fetch(query, [transfer_id, payload.collection, payload.site, payload.published, payload.public])
    except Exception as e:
        db_error(e, operation="upserting NBIA transfer fields", context={"transfer_id": transfer_id})
    if not record:
        api_error("NOT_FOUND", "Transfer not found", {"transfer_id": transfer_id}, 404)
    return item_response(record[0])


# ---------------------------------------- Transfer recordset membership-----------------------------------------------

@router.get("/transfers/{transfer_id}/recordsets")
# List recordset releases included in a transfer
async def get_recordset_releases_by_transfer(transfer_id: int, db: Database = Depends()):
    # The file counts come from the same predicates the manifests use, so the
    # UI groups a recordset under the manifest it actually feeds rather than
    # guessing from recordset_type -- which stopped being a usable proxy once
    # DICOM could be a pathology slide. A recordset holding both DICOM and
    # clinical files legitimately feeds two manifests, so these are counts, not
    # a category.
    query = f"""\
        select
          rr.recordset_release_id,
          r.recordset_id,
          r.recordset_name,
          d.dataset_name,
          td.destination_abbr,
          rr.release_number,
          tr.download_file_id,
          df.downloadable_file_id,
          df.security_hash,
          rt.recordset_type_name,
          coalesce(fc.imaging_files, 0)    as imaging_files,
          coalesce(fc.clinical_files, 0)   as clinical_files,
          coalesce(fc.unlistable_files, 0) as unlistable_files
        from
            transfer_recordset tr
            join recordset_release rr on tr.recordset_release_id = rr.recordset_release_id
            join recordset r on rr.recordset_id = r.recordset_id
            join dataset d on d.dataset_id = r.dataset_id
            join dataset_release_transfer drt
                on drt.dataset_release_transfer_id = tr.dataset_release_transfer_id
            join transfer_destination td on td.destination_id = drt.destination_id
            join recordset_type rt on r.recordset_type_id = rt.recordset_type_id
            left join downloadable_file df on df.file_id = tr.download_file_id
            left join lateral (
                select
                    count(*) filter (where {IDC_IMAGING_PREDICATE})  as imaging_files,
                    count(*) filter (where {IDC_CLINICAL_PREDICATE}) as clinical_files,
                    count(*) filter (
                        where not ({IDC_IMAGING_PREDICATE})
                          and not ({IDC_CLINICAL_PREDICATE})
                    ) as unlistable_files
                from recordset_release_file rrf
                join file f on f.file_id = rrf.file_id
                where rrf.recordset_release_id = rr.recordset_release_id
            ) fc on true
        where
            tr.dataset_release_transfer_id = $1
        order by r.recordset_name, rr.release_number;
        """
    try:
        records = await db.fetch(query, [transfer_id])
        return list_response([
            {
                **dict(record),
                "manifest_file_name": retriever_manifest_filename(
                    record["dataset_name"],
                    record["recordset_name"],
                    record["destination_abbr"],
                ),
            }
            for record in records
        ])
    except Exception as e:
        db_error(
            e,
            operation="fetching recordset releases",
            context={"transfer_id": transfer_id},
        )
        return list_response([])


# Each destination publishes its own manifest format, so the format is a
# property of the transfer's destination -- which is what makes
# transfer_recordset's (transfer, recordset_release) key load-bearing rather
# than incidental: one recordset release shipped to two destinations really does
# need two different files.
#
# Only NBIA's is specified. IDC and General Commons fall back to the general
# format (a plain series-UID list) until theirs are pinned down -- and they may
# not be ours to generate at all: a destination may hand us a manifest to host
# instead, which would arrive as an upload rather than through here.
#
# WordPress is not in this table: a WordPress download links the media file the
# transfer uploaded, and has no manifest.
MANIFEST_FORMATS = {
    "nbia": {"extension": "tcia", "mime_type": "text/plain"},
    "idc":  {"extension": "csv",  "mime_type": "text/csv"},   # TODO: IDC's real format
    "gc":   {"extension": "csv",  "mime_type": "text/csv"},   # TODO: GC's real format
}
GENERAL_MANIFEST_FORMAT = {"extension": "csv", "mime_type": "text/csv"}

NBIA_DOWNLOAD_SERVER_URL = os.getenv(
    "NBIA_DOWNLOAD_SERVER_URL",
    "https://public.cancerimagingarchive.net/nbia-download/servlet/DownloadServlet",
)


def manifest_format(destination_abbr: str) -> dict:
    return MANIFEST_FORMATS.get(destination_abbr, GENERAL_MANIFEST_FORMAT)


def retriever_manifest_filename(
    dataset_name: str, recordset_name: str, destination_abbr: str
) -> str:
    """One name wherever the file is saved from, Posda or the public page, so it
    says which collection it came from. No version: the same bytes reuse one
    attachment across releases, so a version here could go out of date. WP renames
    colliding uploads (foo.csv -> foo-1.csv); dedup is by file_id, not this name."""
    extension = manifest_format(destination_abbr)["extension"]
    slug = re.sub(r"[^a-z0-9]+", "-", f"{dataset_name} {recordset_name}".lower())
    return f"{slug.strip('-')}-retriever-manifest.{extension}"


def build_manifest(destination_abbr: str, series_uids: list, recordset_release_id: int) -> bytes:
    """Builds the manifest bytes for one recordset release, in the destination's
    format. Deterministic by design: identical series produce identical bytes,
    so the content-addressed store gives back the same file_id and nothing is
    re-uploaded to WordPress on a regeneration.

    That is why databasketId below is derived from the recordset release rather
    than being the epoch-millisecond timestamp real NBIA baskets carry -- a
    timestamp would change the digest every time and defeat the dedup. The Data
    Retriever does not read the field."""
    if destination_abbr == "nbia":
        header = [
            f"downloadServerUrl={NBIA_DOWNLOAD_SERVER_URL}",
            "includeAnnotation=true",
            "noOfrRetry=4",
            f"databasketId=manifest-{recordset_release_id}.tcia",
            "manifestVersion=3.0",
            "ListOfSeriesToDownload=",
        ]
        return ("\n".join(header + series_uids) + "\n").encode("utf-8")

    # The general format, pending a real spec for this destination. The header
    # must be exactly "SeriesInstanceUID": the TCIA Data Retriever matches that
    # (or "Series UID") case-sensitively and rejects anything else.
    return ("\n".join(["SeriesInstanceUID"] + series_uids) + "\n").encode("utf-8")


@router.post("/transfers/{transfer_id}/recordsets/{recordset_release_id}/manifest/generate")
# Generate (or replace) the retriever manifest for a transfer recordset,
# in whatever format that transfer's destination expects.
async def generate_transfer_recordset_manifest(
    transfer_id: int,
    recordset_release_id: int,
    db: Database = Depends(),
):
    # The destination decides the format, so it is read here rather than
    # assumed -- and its absence means the transfer_recordset row is missing.
    tr_row = await db.fetch(
        """
        select td.destination_abbr, d.dataset_name, r.recordset_name
        from transfer_recordset tr
        join dataset_release_transfer drt using (dataset_release_transfer_id)
        join transfer_destination td using (destination_id)
        join recordset_release rr on rr.recordset_release_id = tr.recordset_release_id
        join recordset r on r.recordset_id = rr.recordset_id
        join dataset d on d.dataset_id = r.dataset_id
        where tr.dataset_release_transfer_id = $1 and tr.recordset_release_id = $2
        """,
        [transfer_id, recordset_release_id],
    )
    if not tr_row:
        api_error("NOT_FOUND", "Transfer recordset not found", {"transfer_id": transfer_id, "recordset_release_id": recordset_release_id}, 404)

    destination_abbr = tr_row[0]["destination_abbr"]
    if destination_abbr == "wp":
        api_error(
            "VALIDATION_ERROR",
            "WordPress downloads have no manifest -- the download page links the "
            "media file the transfer uploaded.",
            {"transfer_id": transfer_id, "destination_abbr": destination_abbr},
            422,
        )
    fmt = manifest_format(destination_abbr)

    # Get series_instance_uids for this recordset release
    series_rows = await db.fetch(
        """
        select distinct fse.series_instance_uid
        from recordset_release_file rrf
        join file_series fse using (file_id)
        where rrf.recordset_release_id = $1
        order by fse.series_instance_uid
        """,
        [recordset_release_id],
    )

    csv_bytes = build_manifest(
        destination_abbr,
        [r["series_instance_uid"] for r in series_rows],
        recordset_release_id,
    )

    try:
        async with db.transaction() as conn:
            file_id, downloadable = await store_manifest(
                csv_bytes,
                conn,
                retriever_manifest_filename(
                    tr_row[0]["dataset_name"],
                    tr_row[0]["recordset_name"],
                    destination_abbr,
                ),
                "Retriever manifest",
                fmt["mime_type"],
            )

            # Link manifest back to transfer_recordset
            await conn.execute(
                """
                update transfer_recordset
                set download_file_id = $1
                where dataset_release_transfer_id = $2 and recordset_release_id = $3
                """,
                file_id, transfer_id, recordset_release_id,
            )
    except Exception as e:
        db_error(e, operation="generating transfer recordset manifest", context={"transfer_id": transfer_id, "recordset_release_id": recordset_release_id})
        api_error("DB_ERROR", "Failed to store manifest", {}, 500)

    return item_response({
        "file_id": file_id,
        "downloadable_file_id": downloadable["downloadable_file_id"],
        "security_hash": downloadable["security_hash"],
        "series_count": len(series_rows),
        "destination_abbr": destination_abbr,
        "manifest_format": fmt["extension"],
    })

# --------------------------------ATTACH A MANIFEST TO WORDPRESS--------------------------------------

async def read_stored_file(db: Database, file_id: int) -> Optional[bytes]:
    """Reads a stored file's bytes off disk. None when it has no location row.

    Resolves the path through file_storage_root: the file may predate this module
    or live under a different root, and download.py already resolves it this way."""
    rows = await db.fetch(
        """
        select root_path || '/' || rel_path as path
        from file_location
        join file_storage_root using (file_storage_root_id)
        where file_id = $1
        limit 1
        """,
        [file_id],
    )
    if not rows:
        return None
    try:
        with open(rows[0]["path"], "rb") as fh:
            return fh.read()
    except OSError:
        return None


async def ensure_wp_media(db: Database, file_id: int, filename: str, content_type: str):
    """Returns (media_id, uploaded) for a stored file, uploading it to the
    WordPress media library only if those exact bytes are not there already.

    Dedup is by file_id, and that is exact rather than approximate: file.digest
    carries a UNIQUE index, so Posda's storage is content-addressed and one
    file_id *is* one distinct sequence of bytes. Two releases whose manifests
    list the same series produce the same file_id, so nothing is re-uploaded and
    the download page keeps pointing at the attachment it already had.

    The mapping is kept in wp_object_map as ('file', file_id) -> ('media', id).
    Its two unique constraints make that one-to-one in both directions, which is
    exactly true here.

    Note the bytes are held in memory. Fine for a manifest CSV; a WordPress
    transfer of real data files will need a streaming upload instead."""
    map_rows = await db.fetch(
        """
        select map_id, wp_object_id from wp_object_map
        where posda_object_type = 'file' and posda_object_id = $1
          and wp_object_type = 'media'
        limit 1
        """,
        [file_id],
    )

    if map_rows:
        # Trust but verify: an attachment deleted in WordPress leaves the row
        # pointing at nothing. Re-upload rather than attaching a dead id -- the
        # same reasoning as WpLinkPill's "Broken Link" badge.
        try:
            existing = await wp_get(f"{wp_url('Media')}/{map_rows[0]['wp_object_id']}")
        except Exception:
            existing = None
        if existing is not None:
            return existing["id"], False
        await db.execute(
            "delete from wp_object_map where map_id = $1", [map_rows[0]["map_id"]]
        )

    data = await read_stored_file(db, file_id)
    if data is None:
        api_error(
            "NOT_FOUND",
            "The stored file for this manifest could not be read -- regenerate it.",
            {"file_id": file_id},
            404,
        )

    try:
        item = await wp_upload_media(filename, content_type, data)
    except httpx.HTTPStatusError as e:
        api_error("WP_ERROR", f"WordPress rejected the upload: {e.response.text}", {}, e.response.status_code)
    except Exception as e:
        api_error("WP_ERROR", f"Could not upload to WordPress: {type(e).__name__}: {e}", {}, 500)

    try:
        await db.execute(
            """
            insert into wp_object_map
                (posda_object_type, posda_object_id, wp_object_type, wp_object_id,
                 wp_edit_url, wp_view_url, when_synced)
            values ('file', $1, 'media', $2, $3, $4, now())
            on conflict on constraint unq_wp_object_map_posda_object do update set
                wp_object_id = excluded.wp_object_id,
                wp_edit_url  = excluded.wp_edit_url,
                wp_view_url  = excluded.wp_view_url,
                when_synced  = excluded.when_synced
            """,
            [file_id, item["id"], wp_edit_url(item["id"]), item.get("link")],
        )
    except Exception as e:
        # The upload succeeded; only the bookkeeping failed. Say so plainly --
        # silently returning would orphan the attachment on the next call.
        db_error(
            e,
            operation="recording the uploaded WordPress media",
            context={"file_id": file_id, "wp_media_id": item["id"]},
        )
    return item["id"], True


@router.post("/transfers/{transfer_id}/recordsets/{recordset_release_id}/manifest/attach")
# Put a generated retriever manifest onto the recordset's WordPress download
# page, uploading it to the media library first if those bytes are not there.
#
# Dissemination work, not transfer work: the manifest is what the TCIA Data
# Retriever hands a user from the public page.
async def attach_transfer_recordset_manifest(
    transfer_id: int,
    recordset_release_id: int,
    payload: Optional[CorrectionNote] = None,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    correction = await _live_correction(transfer_id, payload and payload.correction_note, db)

    manifest_q = """\
        select
            tr.download_file_id,
            d.dataset_name,
            r.recordset_id,
            r.recordset_name,
            td.destination_abbr,
            m.map_id,
            m.wp_object_id as download_post_id
        from transfer_recordset tr
        join dataset_release_transfer drt using (dataset_release_transfer_id)
        join transfer_destination td using (destination_id)
        join recordset_release rr on rr.recordset_release_id = tr.recordset_release_id
        join recordset r on r.recordset_id = rr.recordset_id
        join dataset d on d.dataset_id = r.dataset_id
        left join wp_object_map m
               on m.posda_object_type = 'recordset'
              and m.posda_object_id = r.recordset_id
              and m.wp_object_type = 'download'
        where tr.dataset_release_transfer_id = $1
          and tr.recordset_release_id = $2;
        """

    try:
        rows = await db.fetch(manifest_q, [transfer_id, recordset_release_id])
    except Exception as e:
        db_error(e, operation="attaching retriever manifest", context={
            "transfer_id": transfer_id, "recordset_release_id": recordset_release_id})

    if not rows:
        api_error("NOT_FOUND", "Transfer recordset not found",
                  {"transfer_id": transfer_id, "recordset_release_id": recordset_release_id}, 404)

    row = rows[0]
    if row["destination_abbr"] == "wp":
        api_error(
            "VALIDATION_ERROR",
            "WordPress downloads have no manifest to attach -- the download page "
            "links the media file the transfer uploaded.",
            {"transfer_id": transfer_id, "destination_abbr": row["destination_abbr"]},
            422,
        )
    if row["download_file_id"] is None:
        api_error(
            "VALIDATION_ERROR",
            "This recordset has no retriever manifest yet -- generate it first.",
            {"transfer_id": transfer_id, "recordset_release_id": recordset_release_id},
            422,
        )
    if row["download_post_id"] is None:
        api_error(
            "VALIDATION_ERROR",
            f"'{row['recordset_name']}' has no WordPress download page -- link it in Setup first.",
            {"recordset_id": row["recordset_id"]},
            422,
        )

    fmt = manifest_format(row["destination_abbr"])
    filename = retriever_manifest_filename(
        row["dataset_name"], row["recordset_name"], row["destination_abbr"]
    )

    media_id, uploaded = await ensure_wp_media(
        db, row["download_file_id"], filename, fmt["mime_type"]
    )

    # Skip the PATCH when the page already points at this attachment -- the
    # normal case for a release whose manifest did not change.
    try:
        post = await wp_get(f"{wp_url('Download')}/{row['download_post_id']}")
    except Exception as e:
        api_error("WP_ERROR", f"Could not read the WordPress download page: {type(e).__name__}: {e}", {}, 500)
    if post is None:
        api_error(
            "NOT_FOUND",
            f"The WordPress download page (id={row['download_post_id']}) no longer exists.",
            {"recordset_id": row["recordset_id"]},
            404,
        )

    # download_file reads back as the whole attachment post, with its ID as a
    # *string* ("6589") -- so this is compared as text, not as an int. Comparing
    # int to str would never match and would re-PATCH on every call.
    current = post.get("download_file")
    current_id = current.get("ID") if isinstance(current, dict) else current
    attached = False
    if str(current_id) != str(media_id):
        try:
            # Read gives {"ID": "6589"}, write takes a bare int -- confirmed
            # against the wiki-migration tooling, which sets these fields the
            # same way (wp_tools run_cleanup.py: download_metadata = int(id)).
            await wp_patch(
                f"{wp_url('Download')}/{row['download_post_id']}",
                {"download_file": media_id},
            )
        except httpx.HTTPStatusError as e:
            api_error("WP_ERROR", f"WordPress rejected the change: {e.response.text}", {}, e.response.status_code)
        except Exception as e:
            api_error("WP_ERROR", f"Could not reach WordPress: {type(e).__name__}: {e}", {}, 500)
        attached = True
        await db.execute(
            "update wp_object_map set when_synced = now() where map_id = $1",
            [row["map_id"]],
        )

    await _record_correction(
        transfer_id, correction, f"attached the manifest to '{row['recordset_name']}'", current_user, db
    )
    return item_response({
        "recordset_id": row["recordset_id"],
        "recordset_name": row["recordset_name"],
        "file_id": row["download_file_id"],
        "wp_media_id": media_id,
        "download_post_id": row["download_post_id"],
        # False/False is a success, not a no-op failure: the identical manifest
        # was already uploaded and already attached.
        "uploaded": uploaded,
        "attached": attached,
    })


# --------------------------------WORDPRESS TRANSFER--------------------------------------

def wp_download_size(size_bytes: int) -> tuple[str, str]:
    """download_size / download_size_unit as WordPress stores them.

    Mirrors convert_bytes in the wiki-migration tooling (wp_tools): the field
    holds a pre-converted string, 1000-based, floored at 1 kb. There is no
    separate display conversion, so what is stored is what is shown -- and a
    page last written with 1024-based sizes will visibly change when refreshed."""
    units = ["kb", "mb", "gb", "tb"]
    size = max(1.0, size_bytes / 1000.0)
    unit_index = 0
    while size >= 1000 and unit_index < len(units) - 1:
        size /= 1000.0
        unit_index += 1
    return f"{size:.2f}", units[unit_index]


async def _wp_recordset_target(transfer_id: int, recordset_release_id: int, db: Database):
    """A WordPress transfer recordset and its single data file, validated: the
    destination is WordPress, the release holds exactly one file (a download
    page holds one download_file), and the recordset has a download page.
    Returns (row, file); raises api_error otherwise."""
    rows = await db.fetch(
        """
        select
            r.recordset_id,
            r.recordset_name,
            td.destination_abbr,
            m.map_id,
            m.wp_object_id as download_post_id,
            (select count(*) from recordset_release_file rrf
             where rrf.recordset_release_id = tr.recordset_release_id) as file_count
        from transfer_recordset tr
        join dataset_release_transfer drt using (dataset_release_transfer_id)
        join transfer_destination td using (destination_id)
        join recordset_release rr on rr.recordset_release_id = tr.recordset_release_id
        join recordset r on r.recordset_id = rr.recordset_id
        left join wp_object_map m
               on m.posda_object_type = 'recordset'
              and m.posda_object_id = r.recordset_id
              and m.wp_object_type = 'download'
        where tr.dataset_release_transfer_id = $1
          and tr.recordset_release_id = $2
        """,
        [transfer_id, recordset_release_id],
    )
    if not rows:
        api_error("NOT_FOUND", "Transfer recordset not found",
                  {"transfer_id": transfer_id, "recordset_release_id": recordset_release_id}, 404)

    row = rows[0]
    if row["destination_abbr"] != "wp":
        api_error(
            "VALIDATION_ERROR",
            "Only a WordPress transfer delivers files to a download page.",
            {"transfer_id": transfer_id, "destination_abbr": row["destination_abbr"]},
            422,
        )
    if row["file_count"] != 1:
        api_error(
            "VALIDATION_ERROR",
            f"'{row['recordset_name']}' has {row['file_count']} files -- a WordPress "
            "download page holds exactly one.",
            {"recordset_id": row["recordset_id"], "file_count": row["file_count"]},
            422,
        )
    if row["download_post_id"] is None:
        api_error(
            "VALIDATION_ERROR",
            f"'{row['recordset_name']}' has no WordPress download page -- link it in Setup first.",
            {"recordset_id": row["recordset_id"]},
            422,
        )

    file_rows = await db.fetch(
        """
        select f.file_id, f.size,
               -- Same fallback the IDC paths use; non-DICOM files normally
               -- carry their import name here.
               coalesce(rrf.file_name, f.file_id::text) as file_name
        from recordset_release_file rrf
        join file f using (file_id)
        where rrf.recordset_release_id = $1
        """,
        [recordset_release_id],
    )
    file = file_rows[0]
    return row, file


async def stage_wp_recordset(transfer_id: int, recordset_release_id: int, db: Database) -> dict:
    """The WordPress transfer's half of delivery: upload the release's data file
    to the media library unless those bytes are already there (ensure_wp_media
    dedups by file_id and records the file -> media mapping), and note it in
    transfer_recordset.download_file_id.

    Deliberately leaves the download page alone. Today's WordPress can't stage
    a page change, so every page write waits for Disseminate
    (update_wp_download_page) and the public site changes there, together.
    The IDC clinical manifest links the uploaded file directly, so IDC needn't
    wait for the page. Idempotent: a re-run uploads nothing that is in place."""
    row, file = await _wp_recordset_target(transfer_id, recordset_release_id, db)

    # The original name, since that is what a user downloads. Not a dedup key --
    # ensure_wp_media dedups by file_id.
    content_type = mimetypes.guess_type(file["file_name"])[0] or "application/octet-stream"
    media_id, uploaded = await ensure_wp_media(db, file["file_id"], file["file_name"], content_type)

    await db.execute(
        """
        update transfer_recordset set download_file_id = $1
        where dataset_release_transfer_id = $2 and recordset_release_id = $3
        """,
        [file["file_id"], transfer_id, recordset_release_id],
    )
    return {
        "recordset_id": row["recordset_id"],
        "recordset_name": row["recordset_name"],
        "file_id": file["file_id"],
        "wp_media_id": media_id,
        "download_post_id": row["download_post_id"],
        "uploaded": uploaded,
    }


async def _staged_media_id(db: Database, file_id: int):
    """The media item a staged file was uploaded as, or None if it isn't."""
    rows = await db.fetch(
        """
        select wp_object_id from wp_object_map
        where posda_object_type = 'file' and posda_object_id = $1
          and wp_object_type = 'media'
        """,
        [file_id],
    )
    return rows[0]["wp_object_id"] if rows else None


async def update_wp_download_page(transfer_id: int, recordset_release_id: int, db: Database) -> dict:
    """Disseminate's half of delivery: point the recordset's WordPress download
    page at the data file the transfer staged, and refresh the page's size
    fields (they describe the file). Refuses if the transfer hasn't staged the
    file yet. Idempotent: a page already current changes nothing."""
    row, file = await _wp_recordset_target(transfer_id, recordset_release_id, db)
    media_id = await _staged_media_id(db, file["file_id"])
    if media_id is None:
        api_error(
            "CONFLICT",
            f"'{row['recordset_name']}' hasn't been uploaded yet -- run the WordPress transfer first.",
            {"recordset_id": row["recordset_id"]},
            409,
        )

    try:
        post = await wp_get(f"{wp_url('Download')}/{row['download_post_id']}")
    except Exception as e:
        api_error("WP_ERROR", f"Could not read the WordPress download page: {type(e).__name__}: {e}", {}, 500)
    if post is None:
        api_error(
            "NOT_FOUND",
            f"The WordPress download page (id={row['download_post_id']}) no longer exists.",
            {"recordset_id": row["recordset_id"]},
            404,
        )

    # download_file reads back as the attachment post with a *string* ID and
    # writes as a bare int -- compared as text, as in manifest/attach.
    current = post.get("download_file")
    current_id = current.get("ID") if isinstance(current, dict) else current
    changes = {}
    if str(current_id) != str(media_id):
        changes["download_file"] = media_id
    if file["size"] is not None:
        size, unit = wp_download_size(file["size"])
        if post.get("download_size") != size or post.get("download_size_unit") != unit:
            changes["download_size"] = size
            changes["download_size_unit"] = unit

    if changes:
        try:
            await wp_patch(f"{wp_url('Download')}/{row['download_post_id']}", changes)
        except httpx.HTTPStatusError as e:
            api_error("WP_ERROR", f"WordPress rejected the change: {e.response.text}", {}, e.response.status_code)
        except Exception as e:
            api_error("WP_ERROR", f"Could not reach WordPress: {type(e).__name__}: {e}", {}, 500)
        await db.execute(
            "update wp_object_map set when_synced = now() where map_id = $1",
            [row["map_id"]],
        )

    return {
        "recordset_id": row["recordset_id"],
        "recordset_name": row["recordset_name"],
        "wp_media_id": media_id,
        "download_post_id": row["download_post_id"],
        # False is a success: the page already carried this file.
        "attached": "download_file" in changes,
    }


# A Faspex public link always names the same package, so a resolved link is
# kept for the life of the process; a failed one is tried again next time.
_ASPERA_LINK_FOLDERS: dict[str, str] = {}


async def _aspera_link_folder(link: str) -> Optional[str]:
    """The name of the package folder a Faspex public link points to, or None."""
    if link not in _ASPERA_LINK_FOLDERS:
        try:
            path = await asyncio.to_thread(faspex.resolve_public_link, link)
        except (faspex.FaspexError, requests.RequestException, OSError):
            return None
        _ASPERA_LINK_FOLDERS[link] = path.name
    return _ASPERA_LINK_FOLDERS[link]


async def wp_page_states(release_id: int, db: Database) -> list[dict]:
    """For each recordset in a dataset release, whether its download page already
    points at the file its default destination puts there: the data file a
    WordPress transfer staged, or a generated retriever manifest. A manifest
    regenerated with new content has no media yet, so it reads as not current.
    An Aspera download has no file: it is current when its link resolves to the
    package folder the release's files were imported from (import_origin).
    Read live from WordPress (one read per page) -- Posda can't know whether a
    page was changed by hand. Shared by Disseminate's rows and the go-live gate."""
    rows = await db.fetch(
        """
        select tr.dataset_release_transfer_id as transfer_id,
               tr.recordset_release_id, tr.download_file_id,
               r.recordset_id, r.recordset_name, td.destination_abbr,
               rrf.file_name,
               dm.wp_object_id as download_post_id,
               fm.wp_object_id as staged_media_id,
               case when td.destination_abbr = 'asp' then
                   (select array_agg(distinct ie.import_origin)
                    from recordset_release_file x
                    join import_event ie on ie.import_event_id = x.import_event_id
                    where x.recordset_release_id = tr.recordset_release_id)
               end as import_origins
        from dataset_release_transfer drt
        join transfer_destination td using (destination_id)
        join transfer_recordset tr using (dataset_release_transfer_id)
        join recordset_release rr on rr.recordset_release_id = tr.recordset_release_id
        join recordset r on r.recordset_id = rr.recordset_id
        join recordset_destination rd
          on rd.recordset_id = r.recordset_id
         and rd.destination_id = drt.destination_id
         and rd.default_display
        left join recordset_release_file rrf
               on rrf.recordset_release_id = tr.recordset_release_id
              and rrf.file_id = tr.download_file_id
        left join wp_object_map dm
               on dm.posda_object_type = 'recordset' and dm.posda_object_id = r.recordset_id
              and dm.wp_object_type = 'download'
        left join wp_object_map fm
               on fm.posda_object_type = 'file' and fm.posda_object_id = tr.download_file_id
              and fm.wp_object_type = 'media'
        where drt.dataset_release_id = $1
        order by r.recordset_name
        """,
        [release_id],
    )
    states = []
    for row in rows:
        current_id = None
        if row["destination_abbr"] == "asp":
            # Every imported file must come from the one folder the link names.
            origins = {Path(o).name for o in row["import_origins"] or [] if o}
            page_current = False
            if row["download_post_id"] is not None and len(origins) == 1:
                try:
                    post = await wp_get(f"{wp_url('Download')}/{row['download_post_id']}")
                except Exception:
                    post = None
                link = (post or {}).get("download_url")
                page_current = bool(link) and await _aspera_link_folder(link) in origins
        else:
            if row["download_post_id"] is not None and row["staged_media_id"] is not None:
                try:
                    post = await wp_get(f"{wp_url('Download')}/{row['download_post_id']}")
                except Exception:
                    post = None
                current = (post or {}).get("download_file")
                current_id = current.get("ID") if isinstance(current, dict) else current
            page_current = (row["staged_media_id"] is not None
                            and str(current_id) == str(row["staged_media_id"]))
        states.append({
            "transfer_id": row["transfer_id"],
            "recordset_release_id": row["recordset_release_id"],
            "recordset_id": row["recordset_id"],
            "recordset_name": row["recordset_name"],
            "destination_abbr": row["destination_abbr"],
            # The data file's name on a WordPress row; a manifest has none here.
            "file_name": row["file_name"],
            "staged_media_id": row["staged_media_id"],
            "current_media_id": int(current_id) if current_id not in (None, "", False) else None,
            "page_current": page_current,
        })
    return states


@router.post("/transfers/{transfer_id}/recordsets/{recordset_release_id}/wp/deliver")
# Stage one recordset of a WordPress transfer -- a retry for a single upload
# without re-running the whole transfer. Does not change transfer_status, and
# does not touch the download page (that's Disseminate's update-page).
async def deliver_transfer_recordset_wp(
    transfer_id: int,
    recordset_release_id: int,
    payload: Optional[CorrectionNote] = None,
    current_user: User = logged_in_user,
    db: Database = Depends()):
    correction = await _live_correction(transfer_id, payload and payload.correction_note, db)
    result = await stage_wp_recordset(transfer_id, recordset_release_id, db)
    await _record_correction(
        transfer_id, correction, f"staged '{result['recordset_name']}'", current_user, db
    )
    return item_response(result)


@router.post("/transfers/{transfer_id}/recordsets/{recordset_release_id}/wp/update-page")
# Disseminate: point the recordset's WordPress download page at the data file
# the WordPress transfer staged. This is the public change.
async def update_transfer_recordset_wp_page(
    transfer_id: int,
    recordset_release_id: int,
    payload: Optional[CorrectionNote] = None,
    current_user: User = logged_in_user,
    db: Database = Depends()):
    correction = await _live_correction(transfer_id, payload and payload.correction_note, db)
    result = await update_wp_download_page(transfer_id, recordset_release_id, db)
    await _record_correction(
        transfer_id, correction, f"updated the page for '{result['recordset_name']}'", current_user, db
    )
    return item_response(result)


@router.post("/transfers/{transfer_id}/recordsets/{recordset_release_id}/download-file/from-wp")
# The reverse of Disseminate: take the file the recordset's WordPress download
# page already carries (a retriever manifest, or a WordPress data file) and
# make it this transfer's download_file_id, so the page reads as current and
# the next cycle reuses the attachment. For releases recorded after the fact,
# whose pages were set up before the Release Module.
#
# Only reads WordPress. Not a correction on a live release: what shipped and
# what the page shows are unchanged; Posda just records what the page holds.
async def pull_transfer_recordset_download_file_from_wp(
    transfer_id: int,
    recordset_release_id: int,
    db: Database = Depends()):

    rows = await db.fetch(
        """
        select td.destination_abbr, r.recordset_id, r.recordset_name,
               tr.download_file_id,
               m.wp_object_id as download_post_id,
               (select array_agg(rrf.file_id) from recordset_release_file rrf
                where rrf.recordset_release_id = tr.recordset_release_id) as release_file_ids
        from transfer_recordset tr
        join dataset_release_transfer drt using (dataset_release_transfer_id)
        join transfer_destination td using (destination_id)
        join recordset_release rr on rr.recordset_release_id = tr.recordset_release_id
        join recordset r on r.recordset_id = rr.recordset_id
        left join wp_object_map m
               on m.posda_object_type = 'recordset'
              and m.posda_object_id = r.recordset_id
              and m.wp_object_type = 'download'
        where tr.dataset_release_transfer_id = $1
          and tr.recordset_release_id = $2
        """,
        [transfer_id, recordset_release_id],
    )
    if not rows:
        api_error("NOT_FOUND", "Transfer recordset not found",
                  {"transfer_id": transfer_id, "recordset_release_id": recordset_release_id}, 404)
    row = rows[0]
    if row["destination_abbr"] == "asp":
        api_error(
            "VALIDATION_ERROR",
            "Aspera downloads link a Faspex package, not a file -- there is no file to pull.",
            {"transfer_id": transfer_id, "destination_abbr": "asp"},
            422,
        )
    if row["download_post_id"] is None:
        api_error(
            "VALIDATION_ERROR",
            f"'{row['recordset_name']}' has no WordPress download page -- link it in Setup first.",
            {"recordset_id": row["recordset_id"]},
            422,
        )

    try:
        post = await wp_get(f"{wp_url('Download')}/{row['download_post_id']}")
    except Exception as e:
        api_error("WP_ERROR", f"Could not read the WordPress download page: {type(e).__name__}: {e}", {}, 500)
    if post is None:
        api_error(
            "NOT_FOUND",
            f"The WordPress download page (id={row['download_post_id']}) no longer exists.",
            {"recordset_id": row["recordset_id"]},
            404,
        )
    current = post.get("download_file")
    media_id = current.get("ID") if isinstance(current, dict) else current
    if media_id in (None, "", False):
        api_error(
            "NO_FILE",
            f"'{row['recordset_name']}''s download page has no download_file attached.",
            {"download_post_id": row["download_post_id"]},
            422,
        )
    try:
        media = await wp_get(f"{wp_url('Media')}/{media_id}")
    except Exception as e:
        api_error("WP_ERROR", f"Could not read the WordPress media item: {type(e).__name__}: {e}", {}, 500)
    if media is None or not media.get("source_url"):
        api_error(
            "NOT_FOUND",
            f"The download's media item (id={media_id}) is missing or has no source_url.",
            {"media_id": media_id},
            404,
        )

    source_url = media["source_url"]
    file_name = os.path.basename(source_url)
    temp_path, digest, size = await _download_wp_media(source_url)

    try:
        pool = db.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                created, file_id = await importer.import_temp_file(
                    temp_path, digest, size, conn, file_name,
                    import_comment="transfer download file from WP",
                    origin=source_url,
                )
                # A WordPress data file is the release's file itself: refuse a
                # page that carries something else rather than record it.
                if row["destination_abbr"] == "wp" and file_id not in (row["release_file_ids"] or []):
                    api_error(
                        "CONFLICT",
                        f"'{row['recordset_name']}''s download page carries a file that isn't "
                        "in this recordset release.",
                        {"recordset_id": row["recordset_id"], "file_id": file_id},
                        409,
                    )
                await _record_file_is_media(conn, file_id, media)
                if row["destination_abbr"] != "wp":
                    # A manifest gets the download link a generated one has.
                    await _ensure_downloadable(
                        conn, file_id, media.get("mime_type") or "application/octet-stream")
                await conn.execute(
                    """
                    update transfer_recordset set download_file_id = $1
                    where dataset_release_transfer_id = $2 and recordset_release_id = $3
                    """,
                    file_id, transfer_id, recordset_release_id,
                )
    except HTTPException:
        raise
    except Exception as e:
        db_error(
            e,
            operation="pulling the WordPress download file into the transfer",
            context={"transfer_id": transfer_id, "recordset_release_id": recordset_release_id},
        )

    return item_response({
        "recordset_id": row["recordset_id"],
        "recordset_name": row["recordset_name"],
        "destination_abbr": row["destination_abbr"],
        "file_id": file_id,
        "file_name": file_name,
        "wp_media_id": media["id"],
        "created": created,
        # False when the transfer already pointed at this file.
        "changed": row["download_file_id"] != file_id,
    })


@router.get("/datasets/releases/{release_id}/wp/pages")
# Disseminate: whether each WordPress-delivered recordset's download page points
# at its staged file yet.
async def get_release_wp_page_states(release_id: int, db: Database = Depends()):
    return list_response(await wp_page_states(release_id, db))


# --------------------------------CROISSANT (DISSEMINATE)--------------------------------------------

CROISSANT_MIME_TYPE = "application/ld+json"


def croissant_filename(dataset_name: str) -> str:
    """No version, for the reason retriever_manifest_filename gives: identical
    bytes reuse one attachment across releases."""
    slug = re.sub(r"[^a-z0-9]+", "-", dataset_name.lower()).strip("-")
    return f"{slug}-croissant.jsonld"


async def wp_media_url(media_id) -> str:
    """The public URL of a media attachment; "" when there is none."""
    if media_id in (None, "", False):
        return ""
    item = await wp_get(f"{wp_url('Media')}/{media_id}")
    return (item or {}).get("source_url") or ""


async def croissant_collection_page(post_id: int) -> dict:
    """An analysis result's source collection page, formatted."""
    post = await wp_get(f"{wp_url('Collection')}/{post_id}")
    if post is None:
        api_error(
            "NOT_FOUND",
            f"The source collection page (id={post_id}) listed on the analysis "
            "result no longer exists.",
            {"collection_post_id": post_id},
            404,
        )
    return format_collection(post)


async def croissant_linked_post(endpoint_key: str, post_id: int) -> dict:
    """A citation or version post the dataset page links to."""
    post = await wp_get(f"{wp_url(endpoint_key)}/{post_id}")
    if post is None:
        api_error(
            "NOT_FOUND",
            f"The {endpoint_key.lower()} post (id={post_id}) listed on the dataset "
            "page no longer exists.",
            {"post_id": post_id},
            404,
        )
    return post


async def croissant_download_page(post_id: int) -> dict:
    """A download page as the Croissant builder takes it: formatted, with the
    attached files' URLs resolved."""
    post = await wp_get(f"{wp_url('Download')}/{post_id}")
    if post is None:
        api_error(
            "NOT_FOUND",
            f"The WordPress download page (id={post_id}) listed on the dataset page "
            "no longer exists.",
            {"download_post_id": post_id},
            404,
        )
    page = format_download(post)
    page["download_file_url"] = await wp_media_url(page["download_file"])
    page["download_metadata_url"] = await wp_media_url(page["download_metadata"])
    return page


async def croissant_state(release_id: int, db: Database) -> dict:
    """Whether the dataset page's croissant_manifest holds this release's
    generated Croissant file. Read live from WordPress, like wp_page_states --
    the field can be changed by hand. Shared by Disseminate and the go-live
    gate."""
    row = await db.fetch_one(
        """
        select dr.croissant_file_id,
               fm.wp_object_id as media_id,
               pm.wp_object_type as page_type, pm.wp_object_id as page_id
        from dataset_release dr
        left join wp_object_map fm
               on fm.posda_object_type = 'file' and fm.posda_object_id = dr.croissant_file_id
              and fm.wp_object_type = 'media'
        left join wp_object_map pm
               on pm.posda_object_type = 'dataset' and pm.posda_object_id = dr.dataset_id
              and pm.wp_object_type in ('collection', 'analysis_result')
        where dr.dataset_release_id = $1
        """,
        [release_id],
    )
    if not row:
        api_error("NOT_FOUND", "Dataset release not found", {"release_id": release_id}, 404)

    current_id = None
    media_url = ""
    if row["media_id"] is not None and row["page_id"] is not None:
        endpoint_key, _formatter = WP_TYPE_MAP[row["page_type"]]
        try:
            post = await wp_get(f"{wp_url(endpoint_key)}/{row['page_id']}")
            media_url = await wp_media_url(row["media_id"])
        except Exception:
            post = None
        current = (post or {}).get("croissant_manifest")
        current_id = current.get("ID") if isinstance(current, dict) else current

    return {
        "release_id": release_id,
        "file_id": row["croissant_file_id"],
        "media_id": row["media_id"],
        "media_url": media_url,
        "current_media_id": int(current_id) if current_id not in (None, "", False) else None,
        "page_current": row["media_id"] is not None
                        and str(current_id) == str(row["media_id"]),
    }


@router.get("/datasets/releases/{release_id}/croissant")
# Disseminate: whether the dataset page carries this release's Croissant file.
async def get_release_croissant(release_id: int, db: Database = Depends()):
    return item_response(await croissant_state(release_id, db))


@router.post("/datasets/releases/{release_id}/croissant")
# Disseminate: build the release's Croissant JSON-LD from its WordPress pages,
# store it, and put it on the dataset page's croissant_manifest.
#
# Built from WordPress, not from Posda's recordsets: the file describes the
# public page, which can list downloads Posda does not manage. So it waits until
# every download page points at this release's file -- the same check go-live
# makes -- or it would describe the previous release's files.
async def generate_release_croissant(
    release_id: int,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    release_rows = await db.fetch(
        """
        select dr.dataset_id, dr.release_status, d.dataset_name,
               m.wp_object_type, m.wp_object_id
        from dataset_release dr
        join dataset d using (dataset_id)
        left join wp_object_map m
               on m.posda_object_type = 'dataset' and m.posda_object_id = d.dataset_id
              and m.wp_object_type in ('collection', 'analysis_result')
        where dr.dataset_release_id = $1
        """,
        [release_id],
    )
    if not release_rows:
        api_error("NOT_FOUND", "Dataset release not found", {"release_id": release_id}, 404)
    release = release_rows[0]

    # Live too, with no correction note: the file only describes the public
    # page, so regenerating it after a page correction adds nothing to record --
    # that correction is already on its transfer.
    if release["release_status"] not in ("released", "live"):
        api_error(
            "CONFLICT",
            "The Croissant file is built for a finalized release "
            f"-- this one is '{release['release_status']}'.",
            {"release_id": release_id, "release_status": release["release_status"]},
            409,
        )
    if release["wp_object_id"] is None:
        api_error(
            "VALIDATION_ERROR",
            "The dataset has no WordPress page linked -- link it in Setup first.",
            {"release_id": release_id, "dataset_id": release["dataset_id"]},
            422,
        )

    stale_pages = [p for p in await wp_page_states(release_id, db) if not p["page_current"]]
    if stale_pages:
        names = ", ".join(p["recordset_name"] for p in stale_pages)
        api_error(
            "CONFLICT",
            f"These download pages still point at the previous file: {names}. "
            "Update their pages first.",
            {"release_id": release_id,
             "recordset_ids": [p["recordset_id"] for p in stale_pages]},
            409,
        )

    page_type = release["wp_object_type"]
    endpoint_key, formatter = WP_TYPE_MAP[page_type]
    page_path = f"{wp_url(endpoint_key)}/{release['wp_object_id']}"
    downloads_field = (
        "collection_downloads" if page_type == "collection" else "result_downloads"
    )

    try:
        post = await wp_get(page_path)
        if post is None:
            api_error(
                "NOT_FOUND",
                f"The dataset's WordPress page (id={release['wp_object_id']}) no "
                "longer exists.",
                {"release_id": release_id},
                404,
            )
        page = formatter(post)
        downloads = [
            await croissant_download_page(post_id)
            for post_id in page.get(downloads_field) or []
        ]
        # An analysis result's collection_downloads are its source images.
        source_downloads = [
            await croissant_download_page(post_id)
            for post_id in (page.get("collection_downloads") or [])
            if page_type == "analysis_result"
        ]
        # Its source collections, by post ID -- `collections` is a prose table.
        source_collections = [
            await croissant_collection_page(post_id)
            for post_id in (page.get("related_collections") or [])
            if page_type == "analysis_result"
        ]
        citations = [
            format_citation(await croissant_linked_post("Citation", post_id))
            for post_id in page.get("citations") or []
        ]
        versions = [
            format_version(await croissant_linked_post("Version", post_id))
            for post_id in page.get("versions") or []
        ]
        requirements = [
            format_requirement(r) for r in await wp_get_paged(wp_url("Requirement"))
        ]
    except httpx.HTTPStatusError as e:
        api_error("WP_ERROR", f"WordPress rejected the read: {e.response.text}", {}, e.response.status_code)
    except httpx.HTTPError as e:
        api_error("WP_ERROR", f"Could not reach WordPress: {type(e).__name__}: {e}", {}, 500)

    document = build_croissant(
        page,
        page_type,
        downloads,
        citations=citations,
        versions=versions,
        requirements=requirements,
        source_downloads=source_downloads,
        source_collections=source_collections,
    )
    # Deterministic bytes, so an unchanged document dedups to the same file and
    # the same attachment.
    data = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    filename = croissant_filename(release["dataset_name"])

    try:
        async with db.transaction() as conn:
            file_id, _downloadable = await store_manifest(
                data, conn, filename, "Croissant metadata", CROISSANT_MIME_TYPE
            )
            await conn.execute(
                """
                update dataset_release
                set croissant_file_id = $1, when_updated = now(), who_updated = $2
                where dataset_release_id = $3
                """,
                file_id, current_user.user_id, release_id,
            )
    except Exception as e:
        db_error(e, operation="storing the Croissant file", context={"release_id": release_id})

    media_id, uploaded = await ensure_wp_media(db, file_id, filename, CROISSANT_MIME_TYPE)

    # Read gives the attachment post ({"ID": "6589"}), write takes a bare int --
    # the same as download_file in attach_transfer_recordset_manifest.
    current = post.get("croissant_manifest")
    current_id = current.get("ID") if isinstance(current, dict) else current
    attached = False
    if str(current_id) != str(media_id):
        try:
            await wp_patch(page_path, {"croissant_manifest": media_id})
        except httpx.HTTPStatusError as e:
            api_error("WP_ERROR", f"WordPress rejected the change: {e.response.text}", {}, e.response.status_code)
        except httpx.HTTPError as e:
            api_error("WP_ERROR", f"Could not reach WordPress: {type(e).__name__}: {e}", {}, 500)
        attached = True

    return item_response({
        "release_id": release_id,
        "file_id": file_id,
        "wp_media_id": media_id,
        "wp_object_type": page_type,
        "wp_object_id": release["wp_object_id"],
        "download_count": len(downloads),
        "source_download_count": len(source_downloads),
        "source_collection_count": len(source_collections),
        # False/False is a success: the identical file was already uploaded and
        # already on the page.
        "uploaded": uploaded,
        "attached": attached,
    })


async def run_wp_transfer(transfer_id: int, db: Database) -> dict:
    """Stage every recordset in a WordPress transfer (upload to the media
    library; pages wait for Disseminate) and settle its status.

    In-process rather than through the transfer daemon: the API already holds
    the WordPress credentials and every helper, and one small file per
    recordset needs no queue. Called after the queue transition commits, so no
    database transaction is held open across WordPress calls.

    Every recordset is attempted even when an earlier one fails, so one broken
    page does not strand the rest. The transfer is `success` only if all of
    them delivered, which is what releases the IDC clinical-manifest gate
    (_wp_precedence_block). Safe to re-queue: delivery is a no-op for anything
    already in place."""
    rows = await db.fetch(
        """
        select recordset_release_id from transfer_recordset
        where dataset_release_transfer_id = $1
        order by recordset_release_id
        """,
        [transfer_id],
    )

    results = []
    for row in rows:
        recordset_release_id = row["recordset_release_id"]
        try:
            delivered = await stage_wp_recordset(transfer_id, recordset_release_id, db)
            results.append({"recordset_release_id": recordset_release_id, "ok": True, **delivered})
        except HTTPException as e:
            results.append({
                "recordset_release_id": recordset_release_id,
                "ok": False,
                "error": e.detail["error"]["message"],
            })

    status = "success" if all(r["ok"] for r in results) else "failed"
    record = await db.fetch(
        """
        update dataset_release_transfer
        set transfer_status = $1, when_updated = now()
        where dataset_release_transfer_id = $2
        returning *
        """,
        [status, transfer_id],
    )
    return {**dict(record[0]), "wp_delivery": results}


# NOTE:
# AI tools suggest that this is not optimal
# it mentions something about using a batched option
# which would look something like "insert into ... select unnest($2::int[])"
# I have left this out for consistentcy and readability, our other endpoints aren't using it
# If we expect a very large number of adds and removes it may be worth considering such optimizations
@router.post("/transfers/{transfer_id}/recordsets/add")
# Add recordset releases to a transfer
async def add_recordset_release_to_transfer(
    transfer_id: int,
    payload: TransferReleaseRecordsetRequest,
    db: Database = Depends()):

    insert_query = """
            insert into transfer_recordset
            (dataset_release_transfer_id, recordset_release_id)
            values ($1, $2)
            returning recordset_release_id
        """
    count_query = """
            select count(*) as current_count
            from transfer_recordset
            where dataset_release_transfer_id = $1
        """

    recordset_release_ids = payload.recordset_release_ids

    if not recordset_release_ids:
        return api_error(
            "VALIDATION_ERROR",
            "No records to insert",
            {"recordset_release_ids": []},
            422,
        )

    added_recordset_release_ids = []
    count_record = []

    try:
        for recordset_release_id in recordset_release_ids:
            record = await db.fetch(insert_query, [transfer_id, recordset_release_id])
            if record:
                added_recordset_release_ids.append(record[0]["recordset_release_id"])

        count_record = await db.fetch(count_query, [transfer_id])
    except Exception as e:
        db_error(
            e,
            operation="adding recordset releases to transfer",
            context={"transfer_id": transfer_id},
        )

    return item_response(
        {
            "dataset_transfer_id": transfer_id,
            "added_recordset_release_ids": added_recordset_release_ids,
            "current_count": count_record[0]["current_count"] if count_record else 0,
        }
    )


@router.post("/transfers/{transfer_id}/recordsets/remove")
# Remove recordset releases from a transfer
async def remove_recordset_release_from_transfer(
    transfer_id: int,
    payload: TransferReleaseRecordsetRequest,
    db: Database = Depends()):

    delete_query = """
            delete from transfer_recordset
            where dataset_release_transfer_id = $1 and recordset_release_id = $2
            returning recordset_release_id
        """
    count_query = """
            select count(*) as current_count
            from transfer_recordset
            where dataset_release_transfer_id = $1
        """

    recordset_release_ids = payload.recordset_release_ids

    if not recordset_release_ids:
        return api_error(
            "VALIDATION_ERROR",
            "No records to remove",
            {"recordset_release_ids": []},
            422,
        )

    removed_recordset_release_ids = []
    count_record = []

    try:
        for recordset_release_id in recordset_release_ids:
            record = await db.fetch(delete_query, [transfer_id, recordset_release_id])
            if record:
                removed_recordset_release_ids.append(record[0]["recordset_release_id"])

        count_record = await db.fetch(count_query, [transfer_id])
    except Exception as e:
        db_error(
            e,
            operation="removing recordset releases from dataset release",
            context={"transfer_id": transfer_id},
        )

    return item_response(
        {
            "dataset_transfer_id": transfer_id,
            "removed_recordset_release_ids": removed_recordset_release_ids,
            "current_count": count_record[0]["current_count"] if count_record else 0,
        }
    )


# =====================================================================================
# QC REVIEWS / ASSIGNMENTS / FLAGS
# =====================================================================================

# --- QC Models ---

class QCReviewCreate(BaseModel):
    review_type: str                                # 'full' | 'partial' | 'non_dicom'
    sample_percentage: Optional[float] = None       # required when partial
    sample_seed: Optional[int] = None               # server-generated when omitted
    review_notes: Optional[str] = None
    assign_to_caller: bool = False                  # claim the initial slice for the caller

class QCReviewUpdate(BaseModel):
    review_status: Optional[str] = None             # open | complete | cancelled
    review_notes: Optional[str] = None

class QCReviewClone(BaseModel):
    mode: Optional[str] = "carry_forward"           # carry_forward | resample
    review_notes: Optional[str] = None

class QCReviewSync(BaseModel):
    target_assignment_id: Optional[int] = None      # null = a new slice

class QCSplitRequest(BaseModel):
    user_ids: Optional[list[int]] = None            # one assigned slice per user
    count: Optional[int] = None                     # N unclaimed pickup slices
    force: bool = False

class QCSliceSplit(BaseModel):
    count: int                                      # slices after the split, original included
    assignees: Optional[list[Optional[int]]] = None # one per new slice (count - 1); null = unclaimed

class QCSliceCombine(BaseModel):
    target_assignment_id: int
    include_decided: bool = False                   # also move approved / rejected / flagged series

class QCAssignmentUpdate(BaseModel):
    assigned_to: Optional[int] = None
    assignment_status: Optional[str] = None

class QCSeriesStatusUpdate(BaseModel):
    qc_status: str
    notes: Optional[str] = None

class QCUnitsReject(BaseModel):
    notes: str

class QCSeriesBatchStatus(BaseModel):
    series_instance_uids: list[str]
    qc_status: str
    notes: Optional[str] = None

class UserFlagCreate(BaseModel):
    object_type: str
    object_id: int
    series_instance_uid: Optional[str] = None
    flagged_for: int
    note: Optional[str] = None

class UserFlagUpdate(BaseModel):
    flag_status: Optional[str] = None
    note: Optional[str] = None
    flagged_for: Optional[int] = None


VALID_QC_STATUS = ("pending", "approved", "rejected", "flagged")
VALID_REVIEW_STATUS = ("open", "complete", "cancelled")

# Shared draw: a draft's series population + deterministic per-modality sample rank.
#   $1 = recordset_draft_id, $2 = seed (text)
# Selection predicate (full or ceil sample): ($3 = true or rn <= ceil($4::numeric/100*mcount))
QC_DRAW_CTE = """
        pop as (
            select fs.series_instance_uid as suid,
                   max(fs.modality) as modality,
                   md5(string_agg(f.digest, '' order by f.digest)) as series_file_hash
            from recordset_draft_file rdf
            join file_series fs on fs.file_id = rdf.file_id
            join file f on f.file_id = rdf.file_id
            where rdf.recordset_draft_id = $1
            group by fs.series_instance_uid
        ),
        drawn as (
            select suid, modality, series_file_hash,
                   row_number() over (partition by modality order by md5($2 || suid)) as rn,
                   count(*) over (partition by modality) as mcount
            from pop
        )
"""


def paged_response(rows, total, page=None, limit=None):
    meta = {"count": len(rows), "total": total}
    if page is not None and limit is not None:
        meta["page"] = page
        meta["limit"] = limit
    return {"data": rows, "meta": meta}


def page_clause(page: Optional[int], limit: Optional[int]):
    if page is None or limit is None:
        return ""
    p = page if page and page > 0 else 1
    l = limit if limit and limit > 0 else 1
    return f"limit {int(l)} offset {int((p - 1) * l)}"


# Each slice's share of the review, from unit counts ($1 = review).
QC_SHARE_UPDATE = """
    update qc_review_assignment a
    set share_percentage = round(100.0 * c.n / t.total, 4)
    from (select assignment_id, count(*) as n from qc_unit
          where qc_review_id = $1 group by assignment_id) c,
         (select count(*) as total from qc_unit where qc_review_id = $1) t
    where a.assignment_id = c.assignment_id
"""


def qc_allocate_even(unit_ids_by_modality: dict, n: int) -> list[list[int]]:
    # Even per-modality allocation into n contiguous chunks; round-robin each
    # modality's leftover with a running pointer (not the modality index) so
    # totals stay balanced to within 1 across all modalities.
    alloc = [[] for _ in range(n)]
    leftover = 0
    for unit_ids in unit_ids_by_modality.values():
        c = len(unit_ids)
        counts = [c // n] * n
        rem = c % n
        for k in range(rem):
            counts[(leftover + k) % n] += 1
        leftover = (leftover + rem) % n
        idx = 0
        for si in range(n):
            alloc[si].extend(unit_ids[idx:idx + counts[si]])
            idx += counts[si]
    return alloc


async def qc_sync_assignment_status(conn, assignment_id: int):
    # Auto: a slice completes when it has 0 pending series; reverts if pending reappears.
    counts = await conn.fetch(
        "select count(*) as total, count(*) filter (where qc_status = 'pending') as pending "
        "from qc_unit where assignment_id = $1",
        assignment_id,
    )
    total = counts[0]["total"]
    pending = counts[0]["pending"]
    if total > 0 and pending == 0:
        await conn.execute(
            "update qc_review_assignment set assignment_status = 'complete', when_updated = now() "
            "where assignment_id = $1 and assignment_status <> 'complete'",
            assignment_id,
        )
    else:
        await conn.execute(
            "update qc_review_assignment set assignment_status = 'in_progress', when_updated = now() "
            "where assignment_id = $1 and assignment_status = 'complete'",
            assignment_id,
        )
    review = await conn.fetch(
        "select qc_review_id from qc_review_assignment where assignment_id = $1",
        assignment_id,
    )
    if review:
        await qc_sync_review_status(conn, review[0]["qc_review_id"])


async def qc_sync_review_status(conn, review_id: int):
    # Auto: a review completes when every unit is approved, and reopens when one
    # no longer is. Only open <-> complete; stale and cancelled are left alone.
    await conn.execute(
        """
        update qc_review r set review_status = 'complete', when_updated = now()
        where r.qc_review_id = $1 and r.review_status = 'open'
          and exists (select 1 from qc_unit u where u.qc_review_id = r.qc_review_id)
          and not exists (
              select 1 from qc_unit u
              where u.qc_review_id = r.qc_review_id and u.qc_status <> 'approved')
        """,
        review_id,
    )
    await conn.execute(
        """
        update qc_review r set review_status = 'open', when_updated = now()
        where r.qc_review_id = $1 and r.review_status = 'complete'
          and exists (
              select 1 from qc_unit u
              where u.qc_review_id = r.qc_review_id and u.qc_status <> 'approved')
        """,
        review_id,
    )


async def qc_decide_all_units(conn, assignment_id: int, qc_status: str, user_id: int, note: str) -> int:
    # Set every unit in a slice not already at `qc_status` (history per unit) and
    # let qc_sync settle the slice. Shared by the non-DICOM Approve / Reject
    # actions and the Bundle-testing shortcut. Returns the count changed.
    rows = await conn.fetch(
        "select qc_unit_id, qc_status from qc_unit "
        "where assignment_id = $1 and qc_status <> $2",
        assignment_id, qc_status,
    )
    for r in rows:
        await conn.execute(
            "update qc_unit set qc_status = $2 where qc_unit_id = $1", r["qc_unit_id"], qc_status)
        await conn.execute(
            "insert into qc_unit_history (qc_unit_id, previous_status, new_status, who_updated, notes) "
            "values ($1, $2, $3, $4, $5)",
            r["qc_unit_id"], r["qc_status"], qc_status, user_id, note)
    await qc_sync_assignment_status(conn, assignment_id)
    return len(rows)


def qc_modality_summary(pop_rows, samp_rows):
    pop = {r["modality"]: r["population_count"] for r in pop_rows}
    samp = {r["modality"]: r["sampled_count"] for r in samp_rows}
    return [
        {
            "modality": m,
            "population_count": pop[m],
            "sampled_count": samp.get(m, 0),
        }
        for m in pop
    ]


# A file's identity is its name (content-identical files may differ only by
# name); a nameless one falls back to its file_id. Same identity with a new
# hash = changed, the series rule with the name in place of the UID.
QC_FILE_KEY = "coalesce({t}.file_name, 'file:' || {t}.file_id)"

# Compare two file sets, `a` (the old: a review's units) against `b` (the new:
# the draft's files, or a clone's units), each a CTE of (k, h) = key, hash.
QC_FILE_COMPARE = """
    select
        count(*) filter (where a.k is not null and b.k is not null and a.h = b.h) as unchanged,
        count(*) filter (where a.k is not null and b.k is not null and a.h <> b.h) as changed,
        count(*) filter (where a.k is null) as added,
        count(*) filter (where b.k is null) as dropped
    from a full outer join b on a.k = b.k
"""


QC_POP_PER_MOD = """
    select coalesce(modality, '(none)') as modality, count(*) as population_count
    from (
        select fs.series_instance_uid as suid, max(fs.modality) as modality
        from recordset_draft_file rdf
        join file_series fs on fs.file_id = rdf.file_id
        where rdf.recordset_draft_id = $1
        group by fs.series_instance_uid
    ) p
    group by coalesce(modality, '(none)')
"""

QC_SAMPLED_PER_MOD = """
    select coalesce(modality, '(none)') as modality, count(*) as sampled_count
    from qc_unit where qc_review_id = $1
    group by coalesce(modality, '(none)')
"""


# Sync plan, DICOM: one row per unit to add / re-review / delete.
#   $1 draft, $2 seed, $3 is_full, $4 percentage, $5 review
# Added = what the review's own draw selects today that has no unit. Nothing
# records the draft as it was when the review was drawn, so for a partial
# review this re-draw is how "draw only the added series" is approximated
# (notes/LUSCIDA.md §5). Changed / removed compare every unit with the whole
# draft, so a unit is never dropped for falling out of the re-draw.
QC_SYNC_SERIES = f"""
    with {QC_DRAW_CTE},
    u as (
        select qc_unit_id, assignment_id, series_instance_uid, unit_hash
        from qc_unit where qc_review_id = $5
    )
    select 'added' as change, null::int as qc_unit_id, null::int as assignment_id,
           d.suid as series_instance_uid, d.modality, d.series_file_hash as unit_hash,
           null::int as file_id, null::text as file_name
    from drawn d
    where ($3 = true or d.rn <= ceil($4::numeric / 100 * d.mcount))
      and not exists (select 1 from u where u.series_instance_uid = d.suid)
    union all
    select 'changed', u.qc_unit_id, u.assignment_id, u.series_instance_uid,
           p.modality, p.series_file_hash, null, null
    from u join pop p on p.suid = u.series_instance_uid
    where p.series_file_hash <> u.unit_hash
    union all
    select 'removed', u.qc_unit_id, u.assignment_id, u.series_instance_uid,
           null, null, null, null
    from u
    where not exists (select 1 from pop p where p.suid = u.series_instance_uid)
"""

# Sync plan, non-DICOM: the same rows, matched by file name (QC_FILE_KEY).
#   $1 draft, $2 review
QC_SYNC_FILES = f"""
    with u as (
        select qc_unit_id, assignment_id, {QC_FILE_KEY.format(t="qu")} as k, unit_hash as h
        from qc_unit qu where qu.qc_review_id = $2
    ),
    d as (
        select rdf.file_id, rdf.file_name, {QC_FILE_KEY.format(t="rdf")} as k, f.digest as h
        from recordset_draft_file rdf
        join file f on f.file_id = rdf.file_id
        where rdf.recordset_draft_id = $1 and coalesce(f.is_dicom_file, false) = false
    )
    select case when u.k is null then 'added'
                when d.k is null then 'removed'
                else 'changed' end as change,
           u.qc_unit_id, u.assignment_id, null::text as series_instance_uid,
           null::text as modality, d.h as unit_hash, d.file_id, d.file_name
    from u full outer join d on u.k = d.k
    where u.k is null or d.k is null or u.h <> d.h
"""


async def qc_sync_plan(conn: asyncpg.Connection, review: asyncpg.Record) -> dict:
    """What a sync would do to `review` against its draft's current files.

    `emptied` lists the slices left with no units if the added / changed units
    go to a new slice; a combine target receives them and is kept instead.
    """
    review_id = review["qc_review_id"]
    draft_id = review["recordset_draft_id"]
    if review["review_type"] == "non_dicom":
        rows = await conn.fetch(QC_SYNC_FILES, draft_id, review_id)
    else:
        seed_text = str(review["sample_seed"]) if review["sample_seed"] is not None else "0"
        rows = await conn.fetch(
            QC_SYNC_SERIES, draft_id, seed_text, review["review_type"] == "full",
            review["sample_percentage"], review_id)

    plan = {"added": [], "changed": [], "removed": []}
    for r in rows:
        plan[r["change"]].append(r)

    slices = await conn.fetch(
        """
        select a.assignment_id, a.assigned_to, a.assignment_status,
               count(u.qc_unit_id) as unit_count
        from qc_review_assignment a
        left join qc_unit u on u.assignment_id = a.assignment_id
        where a.qc_review_id = $1
        group by a.assignment_id
        order by a.assignment_id
        """,
        review_id)
    leaving: dict[int, int] = {}
    for r in plan["changed"] + plan["removed"]:
        leaving[r["assignment_id"]] = leaving.get(r["assignment_id"], 0) + 1
    plan["slices"] = slices
    plan["emptied"] = [
        s["assignment_id"] for s in slices
        if s["unit_count"] == leaving.get(s["assignment_id"], 0)
    ]
    return plan


def qc_sync_counts(plan: dict) -> dict:
    # The stale breakdown's shape (QcStaleBreakdown in the release module).
    return {
        "changed": len(plan["changed"]),
        "would_add": len(plan["added"]),
        "would_drop": len(plan["removed"]),
    }


# ------------------------------------- QC REVIEWS -------------------------------------

@router.post("/recordsets/drafts/{draft_id}/qc-reviews")
# Create a QC review (full or partial sample) + its initial assignment + sampled series
async def create_qc_review(
    draft_id: int,
    payload: QCReviewCreate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    review_type = payload.review_type
    if review_type not in ("full", "partial", "non_dicom"):
        api_error("VALIDATION_ERROR", "review_type must be 'full', 'partial', or 'non_dicom'",
                  {"review_type": review_type}, 422)

    is_non_dicom = review_type == "non_dicom"
    is_full = review_type == "full"
    pct = None
    if review_type == "partial":
        pct = payload.sample_percentage
        if pct is None or pct <= 0 or pct > 100:
            api_error("VALIDATION_ERROR", "sample_percentage must be in (0, 100] for a partial review",
                      {"sample_percentage": pct}, 422)

    # DICOM reviews carry a seed (reproduces the draw / stale re-draw); a non-DICOM
    # review takes every non-DICOM file, so there is nothing to sample or seed.
    seed = None if is_non_dicom else (
        payload.sample_seed if payload.sample_seed is not None else secrets.randbelow(2_000_000_000))
    seed_text = str(seed) if seed is not None else "0"

    if is_non_dicom:
        pop_count_q = """
            select count(*) as c
            from recordset_draft_file rdf
            join file f on f.file_id = rdf.file_id
            where rdf.recordset_draft_id = $1 and coalesce(f.is_dicom_file, false) = false
        """
        empty_msg = "Draft has no non-DICOM files to review"
    else:
        pop_count_q = """
            select count(*) as c from (
                select fs.series_instance_uid
                from recordset_draft_file rdf
                join file_series fs on fs.file_id = rdf.file_id
                where rdf.recordset_draft_id = $1
                group by fs.series_instance_uid
            ) p
        """
        empty_msg = "Draft has no series to review"
    review_insert = """
        insert into qc_review (recordset_draft_id, review_status, review_type, sample_percentage,
                               sample_seed, review_notes, when_created, who_created, when_updated, who_updated)
        values ($1, 'open', $2, $3, $4, $5, now(), $6, now(), $6)
        returning *
    """
    # First review on a draft is usually claimed by its creator; extra reviews go
    # to the pickup pool unclaimed. The caller decides via assign_to_caller.
    assign_insert = """
        insert into qc_review_assignment (qc_review_id, assigned_to, assignment_status, share_percentage,
                                          when_created, who_created, when_updated, who_updated)
        values ($1, $3, $4, 100, now(), $2, now(), $2)
        returning *
    """
    # One qc_unit per sampled DICOM series ...
    series_insert = f"""
        insert into qc_unit (qc_review_id, unit_type, series_instance_uid, qc_status, unit_hash, modality, assignment_id)
        with {QC_DRAW_CTE}
        select $5, 'series', suid, 'pending', series_file_hash, modality, $6
        from drawn
        where ($3 = true or rn <= ceil($4::numeric / 100 * mcount))
    """
    # ... or one qc_unit per non-DICOM file (all of them; hashed for staleness).
    file_insert = """
        insert into qc_unit (qc_review_id, unit_type, file_id, file_name, qc_status, unit_hash, assignment_id)
        select $1, 'file', rdf.file_id, rdf.file_name, 'pending', f.digest, $2
        from recordset_draft_file rdf
        join file f on f.file_id = rdf.file_id
        where rdf.recordset_draft_id = $3 and coalesce(f.is_dicom_file, false) = false
    """

    try:
        async with db.transaction() as conn:
            # A review samples the draft's file list, so it can only be drawn
            # once that list is settled -- which is what 'ready' means. Sampling
            # an open draft guarantees the churn the stale-review machinery
            # exists to clean up after. The cycle's Verify stage disables the
            # button, but the draft detail page reaches the same endpoint, so
            # the rule belongs here (TECH_DEBT #5's reasoning).
            #
            # This also rules out 'invalid', and 'published'/'deleted' drafts,
            # which are consumed and should not take new reviews.
            draft_rows = await conn.fetch(
                "select draft_status from recordset_draft where recordset_draft_id = $1",
                draft_id,
            )
            if not draft_rows:
                api_error("NOT_FOUND", "Draft not found", {"recordset_draft_id": draft_id}, 404)
            if draft_rows[0]["draft_status"] != "ready":
                api_error(
                    "VALIDATION_ERROR",
                    "Mark the draft ready before starting QC -- a review samples "
                    "its files, and changes made after sampling make the review stale",
                    {
                        "recordset_draft_id": draft_id,
                        "draft_status": draft_rows[0]["draft_status"],
                    },
                    422,
                )

            cnt = await conn.fetch(pop_count_q, draft_id)
            if not cnt or cnt[0]["c"] == 0:
                api_error("VALIDATION_ERROR", empty_msg, {"recordset_draft_id": draft_id}, 422)

            rev = await conn.fetch(review_insert, draft_id, review_type, pct, seed,
                                   payload.review_notes, current_user.user_id)
            review = rev[0]
            review_id = review["qc_review_id"]

            assigned_to = current_user.user_id if payload.assign_to_caller else None
            assignment_status = "in_progress" if payload.assign_to_caller else "needs_qc"
            asg = await conn.fetch(assign_insert, review_id, current_user.user_id,
                                   assigned_to, assignment_status)
            assignment = asg[0]

            if is_non_dicom:
                await conn.execute(file_insert, review_id, assignment["assignment_id"], draft_id)
                summary = []
            else:
                await conn.execute(series_insert, draft_id, seed_text, is_full, pct,
                                   review_id, assignment["assignment_id"])
                pop_rows = await conn.fetch(QC_POP_PER_MOD, draft_id)
                samp_rows = await conn.fetch(QC_SAMPLED_PER_MOD, review_id)
                summary = qc_modality_summary(pop_rows, samp_rows)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="creating qc review", context={"recordset_draft_id": draft_id})

    return item_response({
        "review": dict(review),
        "assignment": dict(assignment),
        "summary": summary,
    })


@router.get("/recordsets/drafts/{draft_id}/qc-reviews")
# List QC reviews for a draft (with per-review series counts)
async def list_qc_reviews(
    draft_id: int,
    review_status: Optional[str] = Query(default=None),
    review_type: Optional[str] = Query(default=None),
    page: Optional[int] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    db: Database = Depends()):

    where = ["r.recordset_draft_id = $1"]
    values = [draft_id]
    if review_status:
        values.append(review_status)
        where.append(f"r.review_status = ${len(values)}")
    if review_type:
        values.append(review_type)
        where.append(f"r.review_type = ${len(values)}")
    where_sql = "where " + " and ".join(where)

    list_q = f"""
        select r.*,
            coalesce(c.total, 0) as series_total,
            coalesce(c.pending, 0) as series_pending,
            coalesce(c.approved, 0) as series_approved,
            coalesce(c.rejected, 0) as series_rejected,
            coalesce(c.flagged, 0) as series_flagged,
            coalesce(a.assignment_count, 0) as assignment_count,
            coalesce(a.unclaimed_count, 0) as unclaimed_count,
            coalesce(a.assignee_ids, '{{}}') as assignee_ids
        from qc_review r
        left join (
            select qc_review_id,
                count(*) as total,
                count(*) filter (where qc_status = 'pending') as pending,
                count(*) filter (where qc_status = 'approved') as approved,
                count(*) filter (where qc_status = 'rejected') as rejected,
                count(*) filter (where qc_status = 'flagged') as flagged
            from qc_unit group by qc_review_id
        ) c on c.qc_review_id = r.qc_review_id
        left join (
            select qc_review_id,
                count(*) as assignment_count,
                count(*) filter (where assigned_to is null) as unclaimed_count,
                array_remove(array_agg(distinct assigned_to), null) as assignee_ids
            from qc_review_assignment group by qc_review_id
        ) a on a.qc_review_id = r.qc_review_id
        {where_sql}
        order by r.qc_review_id desc
        {page_clause(page, limit)}
    """
    count_q = f"select count(*) as total from qc_review r {where_sql}"

    try:
        rows = await db.fetch(list_q, values)
        total = (await db.fetch(count_q, values))[0]["total"]
    except Exception as e:
        db_error(e, operation="listing qc reviews", context={"recordset_draft_id": draft_id})

    return paged_response(rows, total, page, limit)


@router.get("/qc/reviews/{review_id}")
# QC review detail: review + assignments (counts) + status/modality breakdown (+ stale breakdown)
async def get_qc_review(review_id: int, db: Database = Depends()):
    # Carries the ownership chain (draft -> recordset -> dataset) so the review
    # page can render a full breadcrumb trail without extra round trips. Mirrors
    # the join the assignments list already does.
    review = await db.fetch_one(
        """
        select r.*,
            d.draft_name,
            rs.recordset_id, rs.recordset_name,
            ds.dataset_id, ds.dataset_name
        from qc_review r
        join recordset_draft d on d.recordset_draft_id = r.recordset_draft_id
        join recordset rs on rs.recordset_id = d.recordset_id
        join dataset ds on ds.dataset_id = rs.dataset_id
        where r.qc_review_id = $1
        """,
        [review_id])
    if not review:
        api_error("NOT_FOUND", "QC review not found", {"qc_review_id": review_id}, 404)

    assignments = await db.fetch(
        """
        select a.*,
            coalesce(c.total, 0) as series_total,
            coalesce(c.pending, 0) as series_pending,
            coalesce(c.approved, 0) as series_approved,
            coalesce(c.rejected, 0) as series_rejected,
            coalesce(c.flagged, 0) as series_flagged
        from qc_review_assignment a
        left join (
            select assignment_id,
                count(*) as total,
                count(*) filter (where qc_status = 'pending') as pending,
                count(*) filter (where qc_status = 'approved') as approved,
                count(*) filter (where qc_status = 'rejected') as rejected,
                count(*) filter (where qc_status = 'flagged') as flagged
            from qc_unit group by assignment_id
        ) c on c.assignment_id = a.assignment_id
        where a.qc_review_id = $1
        order by a.assignment_id
        """,
        [review_id],
    )
    by_status = await db.fetch(
        "select qc_status, count(*) as count from qc_unit where qc_review_id = $1 group by qc_status",
        [review_id],
    )
    by_modality = await db.fetch(
        "select coalesce(modality, '(none)') as modality, qc_status, count(*) as count "
        "from qc_unit where qc_review_id = $1 group by coalesce(modality, '(none)'), qc_status",
        [review_id],
    )

    # What a sync would do: the same plan the sync endpoints use.
    stale_breakdown = None
    if review["review_status"] == "stale":
        async with db.transaction() as conn:
            stale_breakdown = qc_sync_counts(await qc_sync_plan(conn, review))

    return item_response({
        "review": dict(review),
        "assignments": [dict(a) for a in assignments],
        "series_by_status": [dict(r) for r in by_status],
        "series_by_modality": [dict(r) for r in by_modality],
        "stale_breakdown": stale_breakdown,
    })


@router.put("/qc/reviews/{review_id}")
# Update a QC review (status / notes). Type/percentage/seed are immutable (re-draw = clone).
async def update_qc_review(
    review_id: int,
    payload: QCReviewUpdate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    review = await db.fetch_one("select * from qc_review where qc_review_id = $1", [review_id])
    if not review:
        api_error("NOT_FOUND", "QC review not found", {"qc_review_id": review_id}, 404)

    new_status = payload.review_status
    if new_status is not None:
        if new_status not in VALID_REVIEW_STATUS:
            api_error("VALIDATION_ERROR", "Invalid review_status",
                      {"allowed": list(VALID_REVIEW_STATUS)}, 422)
        if new_status == "complete":
            remaining = await db.fetch_one(
                "select count(*) as n from qc_unit where qc_review_id = $1 and qc_status <> 'approved'",
                [review_id],
            )
            if remaining and remaining["n"] > 0:
                api_error("VALIDATION_ERROR",
                          "Review cannot be completed until every series is approved",
                          {"not_approved": remaining["n"]}, 422)

    try:
        updated = await db.fetch_one(
            """
            update qc_review set
                review_status = coalesce($2, review_status),
                review_notes = coalesce($3, review_notes),
                when_updated = now(),
                who_updated = $4
            where qc_review_id = $1
            returning *
            """,
            [review_id, new_status, payload.review_notes, current_user.user_id],
        )
    except Exception as e:
        db_error(e, operation="updating qc review", context={"qc_review_id": review_id})

    return item_response(updated)


@router.put("/qc/reviews/{review_id}/cancel")
# Soft-cancel a QC review (no hard delete; row + series kept for audit)
async def cancel_qc_review(
    review_id: int,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    # Finished QC is locked, like a completed slice: a review leaves 'complete'
    # only by going stale when its draft changes. A replaced review is already
    # retired by the clone that superseded it.
    updated = await db.fetch_one(
        "update qc_review set review_status = 'cancelled', when_updated = now(), who_updated = $2 "
        "where qc_review_id = $1 and review_status not in ('complete', 'replaced') returning *",
        [review_id, current_user.user_id],
    )
    if not updated:
        existing = await db.fetch_one(
            "select review_status from qc_review where qc_review_id = $1", [review_id])
        if not existing:
            api_error("NOT_FOUND", "QC review not found", {"qc_review_id": review_id}, 404)
        api_error("CONFLICT", f"Cannot cancel a {existing['review_status']} review",
                  {"qc_review_id": review_id}, 409)
    return item_response(updated)


@router.post("/qc/reviews/{review_id}/clone")
# Clone a review: re-draw against its own draft (same seed) and overlay carried statuses
async def clone_qc_review(
    review_id: int,
    payload: QCReviewClone,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    source = await db.fetch_one("select * from qc_review where qc_review_id = $1", [review_id])
    if not source:
        api_error("NOT_FOUND", "QC review not found", {"qc_review_id": review_id}, 404)

    mode = payload.mode or "carry_forward"
    if mode not in ("carry_forward", "resample"):
        api_error("VALIDATION_ERROR", "mode must be 'carry_forward' or 'resample'", {"mode": mode}, 422)

    is_resample = mode == "resample"
    is_full = source["review_type"] == "full"
    is_non_dicom = source["review_type"] == "non_dicom"
    draft_id = source["recordset_draft_id"]
    pct = source["sample_percentage"]
    seed = secrets.randbelow(2_000_000_000) if is_resample else (source["sample_seed"] or 0)
    seed_text = str(seed)

    review_insert = """
        insert into qc_review (recordset_draft_id, review_status, review_type, sample_percentage,
                               sample_seed, review_notes, cloned_from_review_id,
                               when_created, who_created, when_updated, who_updated)
        values ($1, 'open', $2, $3, $4, $5, $6, now(), $7, now(), $7)
        returning *
    """
    assign_insert = """
        insert into qc_review_assignment (qc_review_id, assigned_to, assignment_status, share_percentage,
                                          when_created, who_created, when_updated, who_updated)
        values ($1, null, 'needs_qc', 100, now(), $2, now(), $2)
        returning *
    """
    series_insert = f"""
        insert into qc_unit (qc_review_id, unit_type, series_instance_uid, qc_status, unit_hash, modality, assignment_id)
        with {QC_DRAW_CTE},
        sel as (
            select suid, modality, series_file_hash from drawn
            where ($3 = true or rn <= ceil($4::numeric / 100 * mcount))
        )
        select $5, 'series', sel.suid,
            case when $7 = true then 'pending'
                 when s.series_instance_uid is not null and s.unit_hash = sel.series_file_hash
                     then s.qc_status
                 else 'pending' end,
            sel.series_file_hash, sel.modality, $6
        from sel
        left join qc_unit s on s.qc_review_id = $8 and s.series_instance_uid = sel.suid
    """
    # Non-DICOM: every current non-DICOM file, carrying a source decision when
    # the content hash is unchanged (a fixed file has a new digest -> pending).
    file_insert = """
        insert into qc_unit (qc_review_id, unit_type, file_id, file_name, qc_status, unit_hash, assignment_id)
        select $1, 'file', rdf.file_id, rdf.file_name,
            case when $5 = true then 'pending'
                 else coalesce((
                     select s.qc_status from qc_unit s
                     where s.qc_review_id = $4 and s.unit_hash = f.digest
                     order by s.qc_unit_id desc limit 1
                 ), 'pending') end,
            f.digest, $2
        from recordset_draft_file rdf
        join file f on f.file_id = rdf.file_id
        where rdf.recordset_draft_id = $3 and coalesce(f.is_dicom_file, false) = false
    """
    # Re-record a carried decision's note on the new unit, so a carried
    # rejection still shows its reason.
    file_history_carry = """
        insert into qc_unit_history (qc_unit_id, previous_status, new_status, who_updated, notes)
        select distinct on (n.qc_unit_id) n.qc_unit_id, null, n.qc_status, $3,
            'carried from review #' || $2 || coalesce(': ' || h.notes, '')
        from qc_unit n
        join qc_unit s on s.qc_review_id = $2 and s.unit_hash = n.unit_hash
        left join lateral (
            select notes from qc_unit_history
            where qc_unit_id = s.qc_unit_id and new_status = s.qc_status
            order by history_id desc limit 1
        ) h on true
        where n.qc_review_id = $1 and n.qc_status <> 'pending'
        order by n.qc_unit_id, s.qc_unit_id desc
    """
    file_reconcile_q = f"""
        with a as (
            select {QC_FILE_KEY.format(t="s")} as k, s.unit_hash as h
            from qc_unit s where s.qc_review_id = $2
        ),
        b as (
            select {QC_FILE_KEY.format(t="n")} as k, n.unit_hash as h
            from qc_unit n where n.qc_review_id = $1
        ),
        cmp as ({QC_FILE_COMPARE})
        select unchanged as carried_unchanged, changed, added, dropped from cmp
    """
    reconcile_q = """
        with newr as (
            select series_instance_uid as suid, unit_hash as series_file_hash from qc_unit where qc_review_id = $1
        ),
        src as (
            select series_instance_uid as suid, unit_hash as series_file_hash from qc_unit where qc_review_id = $2
        )
        select
            count(*) filter (where src.suid is not null and newr.series_file_hash = src.series_file_hash)
                as carried_unchanged,
            count(*) filter (where src.suid is not null and newr.series_file_hash <> src.series_file_hash)
                as changed,
            count(*) filter (where src.suid is null) as added,
            (select count(*) from src where suid not in (select suid from newr)) as dropped
        from newr left join src on newr.suid = src.suid
    """

    try:
        async with db.transaction() as conn:
            rev = await conn.fetch(review_insert, draft_id, source["review_type"], pct, seed,
                                   payload.review_notes, review_id, current_user.user_id)
            review = rev[0]
            new_id = review["qc_review_id"]

            asg = await conn.fetch(assign_insert, new_id, current_user.user_id)
            assignment = asg[0]

            if is_non_dicom:
                await conn.execute(file_insert, new_id, assignment["assignment_id"],
                                   draft_id, review_id, is_resample)
                if not is_resample:
                    await conn.execute(file_history_carry, new_id, review_id,
                                       current_user.user_id)
            else:
                await conn.execute(series_insert, draft_id, seed_text, is_full, pct,
                                   new_id, assignment["assignment_id"], is_resample, review_id)

            # The clone supersedes a stale source; left stale it would block
            # the publish gate forever and keep offering itself for re-clone.
            if source["review_status"] == "stale":
                await conn.execute(
                    "update qc_review set review_status = 'replaced', when_updated = now(), "
                    "who_updated = $2 where qc_review_id = $1",
                    review_id, current_user.user_id,
                )
            # Carry-forward can bring every unit over approved; sync so such a
            # clone completes now rather than sitting open with nothing to do.
            await qc_sync_assignment_status(conn, assignment["assignment_id"])

            pop_rows = await conn.fetch(QC_POP_PER_MOD, draft_id)
            samp_rows = await conn.fetch(QC_SAMPLED_PER_MOD, new_id)
            recon = await conn.fetch(
                file_reconcile_q if is_non_dicom else reconcile_q, new_id, review_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="cloning qc review", context={"qc_review_id": review_id})

    return item_response({
        "review": dict(review),
        "assignment": dict(assignment),
        "summary": qc_modality_summary(pop_rows, samp_rows),
        "reconcile": dict(recon[0]) if recon else None,
    })


@router.get("/qc/reviews/{review_id}/sync-preview")
# What a sync would do: counts, the slices it can combine into, the slices it would delete
async def preview_qc_review_sync(review_id: int, db: Database = Depends()) -> dict:
    review = await db.fetch_one("select * from qc_review where qc_review_id = $1", [review_id])
    if not review:
        api_error("NOT_FOUND", "QC review not found", {"qc_review_id": review_id}, 404)

    try:
        async with db.transaction() as conn:
            plan = await qc_sync_plan(conn, review)
    except Exception as e:
        db_error(e, operation="previewing qc review sync", context={"qc_review_id": review_id})

    return item_response({
        **qc_sync_counts(plan),
        "targets": [dict(s) for s in plan["slices"] if s["assignment_status"] != "complete"],
        "emptied_assignment_ids": plan["emptied"],
    })


@router.post("/qc/reviews/{review_id}/sync")
# Bring a stale review in line with its draft in place (notes/LUSCIDA.md §4): added
# units and changed ones (back to pending) go to the target slice, removed units
# and slices left empty are deleted, finished slices are otherwise untouched.
async def sync_qc_review(
    review_id: int,
    payload: QCReviewSync,
    current_user: User = logged_in_user,
    db: Database = Depends()) -> dict:

    user_id = current_user.user_id
    target_id = payload.target_assignment_id
    unit_type = "series"

    new_slice_insert = """
        insert into qc_review_assignment (qc_review_id, assigned_to, assignment_status, share_percentage,
                                          when_created, who_created, when_updated, who_updated)
        values ($1, null, 'needs_qc', 0, now(), $2, now(), $2)
        returning assignment_id
    """
    unit_insert = """
        insert into qc_unit (qc_review_id, unit_type, series_instance_uid, file_id, file_name,
                             qc_status, unit_hash, modality, assignment_id)
        values ($1, $2, $3, $4, $5, 'pending', $6, $7, $8)
    """
    # History first, while qc_status still holds the decision being reset.
    changed_history = """
        insert into qc_unit_history (qc_unit_id, previous_status, new_status, who_updated, notes)
        select qc_unit_id, qc_status, 'pending', $2, 'content changed, re-review (sync)'
        from qc_unit where qc_unit_id = any($1::int[])
    """
    # Series units carry modality, file units file_id / file_name; the other
    # side of each is null in the plan, as the unit-type check requires.
    changed_update = """
        update qc_unit u set
            qc_status = 'pending', unit_hash = c.h, modality = c.m,
            file_id = c.fid, file_name = c.fname, assignment_id = $6
        from unnest($1::int[], $2::text[], $3::text[], $4::int[], $5::text[])
            as c(id, h, m, fid, fname)
        where u.qc_unit_id = c.id
    """

    try:
        async with db.transaction() as conn:
            rows = await conn.fetch(
                "select * from qc_review where qc_review_id = $1 for update", review_id)
            if not rows:
                api_error("NOT_FOUND", "QC review not found", {"qc_review_id": review_id}, 404)
            review = rows[0]
            if review["review_status"] != "stale":
                api_error("CONFLICT", f"Only a stale review can be synced; this one is "
                          f"{review['review_status']}", {"qc_review_id": review_id}, 409)
            if review["review_type"] == "non_dicom":
                unit_type = "file"

            plan = await qc_sync_plan(conn, review)

            if target_id is not None:
                target = next(
                    (s for s in plan["slices"] if s["assignment_id"] == target_id), None)
                if target is None:
                    api_error("CONFLICT", "Target slice is not part of this review",
                              {"qc_review_id": review_id, "target_assignment_id": target_id}, 409)
                if target["assignment_status"] == "complete":
                    api_error("CONFLICT", "A finished slice can't take new series",
                              {"qc_review_id": review_id, "target_assignment_id": target_id}, 409)

            unit_total = (await conn.fetch(
                "select count(*) as n from qc_unit where qc_review_id = $1", review_id))[0]["n"]
            if unit_total - len(plan["removed"]) + len(plan["added"]) == 0:
                api_error("VALIDATION_ERROR",
                          "Nothing this review covers is left in the draft; cancel it instead",
                          {"qc_review_id": review_id}, 422)

            moving = plan["added"] + plan["changed"]
            if not moving:
                target_id = None
            elif target_id is None:
                target_id = (await conn.fetch(new_slice_insert, review_id, user_id))[0]["assignment_id"]

            if plan["added"]:
                await conn.executemany(unit_insert, [
                    (review_id, unit_type, r["series_instance_uid"], r["file_id"], r["file_name"],
                     r["unit_hash"], r["modality"], target_id)
                    for r in plan["added"]
                ])
            if plan["changed"]:
                changed = plan["changed"]
                await conn.execute(changed_history, [r["qc_unit_id"] for r in changed], user_id)
                await conn.execute(
                    changed_update,
                    [r["qc_unit_id"] for r in changed], [r["unit_hash"] for r in changed],
                    [r["modality"] for r in changed], [r["file_id"] for r in changed],
                    [r["file_name"] for r in changed], target_id)
            if plan["removed"]:
                await conn.execute(
                    "delete from qc_unit where qc_unit_id = any($1::int[])",
                    [r["qc_unit_id"] for r in plan["removed"]])

            deleted = await conn.fetch(
                """
                delete from qc_review_assignment a
                where a.qc_review_id = $1
                  and not exists (select 1 from qc_unit u where u.assignment_id = a.assignment_id)
                returning assignment_id
                """,
                review_id)
            await conn.execute(QC_SHARE_UPDATE, review_id)

            # Out of stale; the status syncs then settle each slice and the
            # review (they only move open <-> complete).
            await conn.execute(
                "update qc_review set review_status = 'open', when_updated = now(), "
                "who_updated = $2 where qc_review_id = $1",
                review_id, user_id)
            remaining = await conn.fetch(
                "select assignment_id from qc_review_assignment where qc_review_id = $1", review_id)
            for s in remaining:
                await qc_sync_assignment_status(conn, s["assignment_id"])
            await qc_sync_review_status(conn, review_id)

            updated = (await conn.fetch(
                "select * from qc_review where qc_review_id = $1", review_id))[0]
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="syncing qc review", context={"qc_review_id": review_id})

    return item_response({
        "review": dict(updated),
        **qc_sync_counts(plan),
        "target_assignment_id": target_id,
        "deleted_assignment_ids": [r["assignment_id"] for r in deleted],
    })


@router.post("/qc/reviews/{review_id}/split")
# Rebalance a review across N slices, stratified evenly per modality (contiguous chunks)
async def split_qc_review(
    review_id: int,
    payload: QCSplitRequest,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    if (payload.user_ids is None) == (payload.count is None):
        api_error("VALIDATION_ERROR", "Provide exactly one of user_ids or count", {}, 422)

    if payload.user_ids is not None:
        assignees = list(payload.user_ids)
        if len(assignees) < 1:
            api_error("VALIDATION_ERROR", "user_ids must be non-empty", {}, 422)
    else:
        if payload.count < 1:
            api_error("VALIDATION_ERROR", "count must be >= 1", {}, 422)
        assignees = [None] * payload.count

    n = len(assignees)
    share = round(100.0 / n, 4)

    review = await db.fetch_one("select qc_review_id from qc_review where qc_review_id = $1", [review_id])
    if not review:
        api_error("NOT_FOUND", "QC review not found", {"qc_review_id": review_id}, 404)

    assign_insert = """
        insert into qc_review_assignment (qc_review_id, assigned_to, assignment_status, share_percentage,
                                          when_created, who_created, when_updated, who_updated)
        values ($1, $2, 'needs_qc', $3, now(), $4, now(), $4)
        returning assignment_id
    """

    try:
        async with db.transaction() as conn:
            existing = await conn.fetch(
                "select assignment_status from qc_review_assignment where qc_review_id = $1", review_id)
            if not payload.force and any(
                    a["assignment_status"] in ("in_progress", "complete") for a in existing):
                api_error("CONFLICT",
                          "Review has in-progress/complete assignments; pass force=true to rebalance",
                          {"qc_review_id": review_id}, 409)

            units = await conn.fetch(
                "select qc_unit_id, modality from qc_unit "
                "where qc_review_id = $1 order by modality nulls first, qc_unit_id",
                review_id)

            # A slice with no units is meaningless (it can never be worked or
            # completed), so the allocator must never be asked for more slices
            # than there are units.
            if len(units) == 0:
                api_error("VALIDATION_ERROR",
                          "Review has no units to split",
                          {"qc_review_id": review_id}, 422)
            if n > len(units):
                api_error("VALIDATION_ERROR",
                          f"Cannot split {len(units)} unit(s) across {n} slices; "
                          f"at most {len(units)} slices are possible",
                          {"qc_review_id": review_id,
                           "unit_count": len(units),
                           "requested_slices": n}, 422)

            # Group units per modality (file units share the null-modality group),
            # preserving order so each slice gets a contiguous chunk.
            groups = {}
            for r in units:
                groups.setdefault(r["modality"], []).append(r["qc_unit_id"])

            alloc = qc_allocate_even(groups, n)

            new_ids = []
            for si in range(n):
                row = await conn.fetch(assign_insert, review_id, assignees[si], share, current_user.user_id)
                aid = row[0]["assignment_id"]
                new_ids.append(aid)
                if alloc[si]:
                    await conn.execute(
                        "update qc_unit set assignment_id = $1 "
                        "where qc_review_id = $2 and qc_unit_id = any($3::int[])",
                        aid, review_id, alloc[si])

            # Drop the old slices (now unreferenced).
            await conn.execute(
                "delete from qc_review_assignment where qc_review_id = $1 and assignment_id <> all($2::int[])",
                review_id, new_ids)

            # Slices are inserted as 'needs_qc', but a split only moves units --
            # it never changes a decision. A slice that inherits already-decided
            # units is complete on arrival, so re-derive each one's status rather
            # than leaving it claiming work that is already done.
            for aid in new_ids:
                await qc_sync_assignment_status(conn, aid)

            result = await conn.fetch(
                """
                select a.*,
                    coalesce(c.total, 0) as series_total
                from qc_review_assignment a
                left join (select assignment_id, count(*) as total from qc_unit group by assignment_id) c
                    on c.assignment_id = a.assignment_id
                where a.qc_review_id = $1
                order by a.assignment_id
                """,
                review_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="splitting qc review", context={"qc_review_id": review_id})

    return list_response([dict(r) for r in result])


# ----------------------------------- QC ASSIGNMENTS ----------------------------------

QC_SLICES_WITH_TOTALS = """
    select a.*, coalesce(c.total, 0) as series_total
    from qc_review_assignment a
    left join (select assignment_id, count(*) as total from qc_unit group by assignment_id) c
        on c.assignment_id = a.assignment_id
    where a.qc_review_id = $1
    order by a.assignment_id
"""


async def qc_lock_slice_review(conn, assignment_id: int) -> dict:
    # The slice joined to its review, with the review row locked so a split,
    # combine or sync on the same review runs one at a time. 404 / 409 for a
    # missing slice, a finished slice, or a review that can't change.
    rows = await conn.fetch(
        """
        select a.assignment_id, a.qc_review_id, a.assignment_status, r.review_status
        from qc_review_assignment a
        join qc_review r on r.qc_review_id = a.qc_review_id
        where a.assignment_id = $1
        for update of r
        """,
        assignment_id)
    if not rows:
        api_error("NOT_FOUND", "Assignment not found", {"assignment_id": assignment_id}, 404)
    slice_ = dict(rows[0])
    if slice_["review_status"] in ("cancelled", "complete", "replaced"):
        api_error("CONFLICT", f"Slices on a {slice_['review_status']} review can't change",
                  {"assignment_id": assignment_id, "review_status": slice_["review_status"]}, 409)
    if slice_["assignment_status"] == "complete":
        api_error("CONFLICT", "A finished slice can't be split or combined",
                  {"assignment_id": assignment_id}, 409)
    return slice_


async def qc_settle_review_slices(conn, review_id: int):
    # After units move: recompute shares, then settle every slice and the review.
    await conn.execute(QC_SHARE_UPDATE, review_id)
    slices = await conn.fetch(
        "select assignment_id from qc_review_assignment where qc_review_id = $1", review_id)
    for s in slices:
        await qc_sync_assignment_status(conn, s["assignment_id"])
    await qc_sync_review_status(conn, review_id)


@router.post("/qc/assignments/{assignment_id}/split")
# Split one unfinished slice: it keeps its decided series, reviewer and link plus an
# even share of its pending series; count - 1 new slices take the rest.
async def split_qc_assignment(
    assignment_id: int,
    payload: QCSliceSplit,
    current_user: User = logged_in_user,
    db: Database = Depends()) -> dict:

    n = payload.count
    if n < 2:
        api_error("VALIDATION_ERROR", "count must be >= 2", {}, 422)
    assignees = payload.assignees if payload.assignees is not None else [None] * (n - 1)
    if len(assignees) != n - 1:
        api_error("VALIDATION_ERROR", f"assignees must list {n - 1} entries (one per new slice)",
                  {"count": n, "assignees": len(assignees)}, 422)

    new_slice_insert = """
        insert into qc_review_assignment (qc_review_id, assigned_to, assignment_status, share_percentage,
                                          when_created, who_created, when_updated, who_updated)
        values ($1, $2, 'needs_qc', 0, now(), $3, now(), $3)
        returning assignment_id
    """

    try:
        async with db.transaction() as conn:
            slice_ = await qc_lock_slice_review(conn, assignment_id)
            review_id = slice_["qc_review_id"]

            pending = await conn.fetch(
                "select qc_unit_id, modality from qc_unit "
                "where assignment_id = $1 and qc_status = 'pending' "
                "order by modality nulls first, qc_unit_id",
                assignment_id)
            if n > len(pending):
                api_error("VALIDATION_ERROR",
                          f"Cannot split {len(pending)} pending series into {n} slices",
                          {"assignment_id": assignment_id, "pending": len(pending),
                           "requested_slices": n}, 422)

            groups = {}
            for r in pending:
                groups.setdefault(r["modality"], []).append(r["qc_unit_id"])
            # Chunk 0 stays in the original slice.
            alloc = qc_allocate_even(groups, n)

            new_ids = []
            for si in range(1, n):
                aid = (await conn.fetch(
                    new_slice_insert, review_id, assignees[si - 1], current_user.user_id)
                )[0]["assignment_id"]
                new_ids.append(aid)
                await conn.execute(
                    "update qc_unit set assignment_id = $1 where qc_unit_id = any($2::int[])",
                    aid, alloc[si])

            await qc_settle_review_slices(conn, review_id)
            result = await conn.fetch(QC_SLICES_WITH_TOTALS, review_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="splitting qc slice", context={"assignment_id": assignment_id})

    return item_response({
        "assignments": [dict(r) for r in result],
        "new_assignment_ids": new_ids,
    })


@router.post("/qc/assignments/{assignment_id}/combine")
# Move one unfinished slice's pending series (and, if asked, its decided ones) into
# another unfinished slice of the same review; the source is deleted if left empty.
async def combine_qc_assignment(
    assignment_id: int,
    payload: QCSliceCombine,
    current_user: User = logged_in_user,
    db: Database = Depends()) -> dict:

    target_id = payload.target_assignment_id
    if target_id == assignment_id:
        api_error("VALIDATION_ERROR", "A slice can't be combined into itself",
                  {"assignment_id": assignment_id}, 422)

    try:
        async with db.transaction() as conn:
            source = await qc_lock_slice_review(conn, assignment_id)
            review_id = source["qc_review_id"]
            target = await conn.fetch(
                "select qc_review_id, assignment_status from qc_review_assignment "
                "where assignment_id = $1",
                target_id)
            if not target or target[0]["qc_review_id"] != review_id:
                api_error("CONFLICT", "Target slice is not part of this review",
                          {"assignment_id": assignment_id, "target_assignment_id": target_id}, 409)
            if target[0]["assignment_status"] == "complete":
                api_error("CONFLICT", "A finished slice can't take more series",
                          {"target_assignment_id": target_id}, 409)

            moved = await conn.fetch(
                """
                update qc_unit set assignment_id = $2
                where assignment_id = $1 and ($3 or qc_status = 'pending')
                returning qc_unit_id
                """,
                assignment_id, target_id, payload.include_decided)
            deleted = await conn.fetch(
                """
                delete from qc_review_assignment a
                where a.assignment_id = $1
                  and not exists (select 1 from qc_unit u where u.assignment_id = a.assignment_id)
                returning assignment_id
                """,
                assignment_id)

            await qc_settle_review_slices(conn, review_id)
            result = await conn.fetch(QC_SLICES_WITH_TOTALS, review_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="combining qc slices",
                 context={"assignment_id": assignment_id, "target_assignment_id": target_id})

    return item_response({
        "assignments": [dict(r) for r in result],
        "moved": len(moved),
        "deleted_assignment_ids": [r["assignment_id"] for r in deleted],
    })


@router.get("/qc/reviews/{review_id}/assignments")
# List a review's assignment slices (with series counts)
async def list_review_assignments(review_id: int, db: Database = Depends()):
    rows = await db.fetch(
        """
        select a.*,
            coalesce(c.total, 0) as series_total,
            coalesce(c.pending, 0) as series_pending,
            coalesce(c.approved, 0) as series_approved,
            coalesce(c.rejected, 0) as series_rejected,
            coalesce(c.flagged, 0) as series_flagged
        from qc_review_assignment a
        left join (
            select assignment_id, count(*) as total,
                count(*) filter (where qc_status = 'pending') as pending,
                count(*) filter (where qc_status = 'approved') as approved,
                count(*) filter (where qc_status = 'rejected') as rejected,
                count(*) filter (where qc_status = 'flagged') as flagged
            from qc_unit group by assignment_id
        ) c on c.assignment_id = a.assignment_id
        where a.qc_review_id = $1
        order by a.assignment_id
        """,
        [review_id])
    return list_response([dict(r) for r in rows])


@router.get("/qc/assignments")
# Queue queries: pickup pool (unassigned + needs_qc) or a user's queue
async def list_qc_assignments(
    status: Optional[str] = Query(default=None),
    assigned_to: Optional[int] = Query(default=None),
    review_id: Optional[int] = Query(default=None),
    recordset_draft_id: Optional[int] = Query(default=None),
    unassigned: Optional[bool] = Query(default=None),
    page: Optional[int] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    db: Database = Depends()):

    where = []
    values = []
    if status:
        values.append(status)
        where.append(f"a.assignment_status = ${len(values)}")
    if assigned_to is not None:
        values.append(assigned_to)
        where.append(f"a.assigned_to = ${len(values)}")
    if review_id is not None:
        values.append(review_id)
        where.append(f"a.qc_review_id = ${len(values)}")
    if recordset_draft_id is not None:
        values.append(recordset_draft_id)
        where.append(f"r.recordset_draft_id = ${len(values)}")
    if unassigned is True:
        where.append("a.assigned_to is null")
    # This is a work-queue endpoint (pickup pool / a user's queue); a cancelled
    # or replaced review has no work, so its lingering slices never belong here.
    # The rows stay in the DB for audit -- they're just filtered out of the queue.
    where.append("r.review_status not in ('cancelled', 'replaced')")
    where_sql = "where " + " and ".join(where)

    list_q = f"""
        select a.*,
            coalesce(c.total, 0) as series_total,
            coalesce(c.pending, 0) as series_pending,
            coalesce(c.approved, 0) as series_approved,
            r.review_type, r.review_status, r.recordset_draft_id,
            rs.recordset_id, rs.recordset_name,
            ds.dataset_id, ds.dataset_name
        from qc_review_assignment a
        join qc_review r on r.qc_review_id = a.qc_review_id
        join recordset_draft d on d.recordset_draft_id = r.recordset_draft_id
        join recordset rs on rs.recordset_id = d.recordset_id
        left join dataset ds on ds.dataset_id = rs.dataset_id
        left join (
            select assignment_id, count(*) as total,
                count(*) filter (where qc_status = 'pending') as pending,
                count(*) filter (where qc_status = 'approved') as approved
            from qc_unit group by assignment_id
        ) c on c.assignment_id = a.assignment_id
        {where_sql}
        order by a.qc_review_id, a.assignment_id
        {page_clause(page, limit)}
    """
    count_q = f"""
        select count(*) as total
        from qc_review_assignment a
        join qc_review r on r.qc_review_id = a.qc_review_id
        {where_sql}
    """

    try:
        rows = await db.fetch(list_q, values)
        total = (await db.fetch(count_q, values))[0]["total"]
    except Exception as e:
        db_error(e, operation="listing qc assignments")
    return paged_response(rows, total, page, limit)


@router.get("/qc/assignments/{assignment_id}")
# Assignment detail + parent review summary + series counts
async def get_qc_assignment(assignment_id: int, db: Database = Depends()):
    assignment = await db.fetch_one(
        "select * from qc_review_assignment where assignment_id = $1", [assignment_id])
    if not assignment:
        api_error("NOT_FOUND", "Assignment not found", {"assignment_id": assignment_id}, 404)

    review = await db.fetch_one(
        "select qc_review_id, recordset_draft_id, review_type, review_status, sample_percentage "
        "from qc_review where qc_review_id = $1", [assignment["qc_review_id"]])
    by_status = await db.fetch(
        "select qc_status, count(*) as count from qc_unit where assignment_id = $1 group by qc_status",
        [assignment_id])
    by_modality = await db.fetch(
        "select coalesce(modality, '(none)') as modality, qc_status, count(*) as count "
        "from qc_unit where assignment_id = $1 group by coalesce(modality, '(none)'), qc_status",
        [assignment_id])

    return item_response({
        "assignment": dict(assignment),
        "review": dict(review) if review else None,
        "series_by_status": [dict(r) for r in by_status],
        "series_by_modality": [dict(r) for r in by_modality],
    })


@router.put("/qc/assignments/{assignment_id}")
# Update an assignment (reassign / set status)
async def update_qc_assignment(
    assignment_id: int,
    payload: QCAssignmentUpdate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    current = await db.fetch_one(
        "select assignment_status from qc_review_assignment where assignment_id = $1",
        [assignment_id])
    if not current:
        api_error("NOT_FOUND", "Assignment not found", {"assignment_id": assignment_id}, 404)
    if current["assignment_status"] == "complete" and payload.assigned_to is not None:
        api_error("CONFLICT", "Cannot reassign a completed slice",
                  {"assignment_id": assignment_id}, 409)

    updated = await db.fetch_one(
        """
        update qc_review_assignment set
            assigned_to = coalesce($2, assigned_to),
            assignment_status = coalesce(
                $3,
                case when $2 is not null then 'in_progress'
                     else assignment_status end),
            when_updated = now(),
            who_updated = $4
        where assignment_id = $1
        returning *
        """,
        [assignment_id, payload.assigned_to, payload.assignment_status, current_user.user_id])
    if not updated:
        api_error("NOT_FOUND", "Assignment not found", {"assignment_id": assignment_id}, 404)
    return item_response(updated)


@router.post("/qc/assignments/{assignment_id}/claim")
# Claim an unclaimed slice from the pickup pool
async def claim_qc_assignment(
    assignment_id: int,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    updated = await db.fetch_one(
        """
        update qc_review_assignment set
            assigned_to = $2,
            assignment_status = 'in_progress',
            when_updated = now(),
            who_updated = $2
        where assignment_id = $1 and assigned_to is null
          and (select review_status from qc_review r
               where r.qc_review_id = qc_review_assignment.qc_review_id)
              not in ('cancelled', 'complete', 'replaced')
        returning *
        """,
        [assignment_id, current_user.user_id])
    if not updated:
        # Distinguish a terminal review from a missing / already-claimed slice
        # so the message is actionable.
        info = await db.fetch_one(
            """
            select r.review_status from qc_review_assignment a
            join qc_review r on r.qc_review_id = a.qc_review_id
            where a.assignment_id = $1
            """,
            [assignment_id])
        if not info:
            api_error("NOT_FOUND", "Assignment not found", {"assignment_id": assignment_id}, 404)
        if info["review_status"] in ("cancelled", "complete", "replaced"):
            api_error("CONFLICT", f"Cannot claim a slice on a {info['review_status']} review",
                      {"assignment_id": assignment_id, "review_status": info["review_status"]}, 409)
        api_error("CONFLICT", "Assignment is not available to claim (already claimed)",
                  {"assignment_id": assignment_id}, 409)
    return item_response(updated)


@router.post("/qc/assignments/{assignment_id}/release")
# Release a slice back to the pickup pool
async def release_qc_assignment(
    assignment_id: int,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    updated = await db.fetch_one(
        """
        update qc_review_assignment set
            assigned_to = null,
            assignment_status = 'needs_qc',
            when_updated = now(),
            who_updated = $2
        where assignment_id = $1 and assignment_status <> 'complete'
        returning *
        """,
        [assignment_id, current_user.user_id])
    if not updated:
        exists = await db.fetch_one(
            "select 1 from qc_review_assignment where assignment_id = $1", [assignment_id])
        if not exists:
            api_error("NOT_FOUND", "Assignment not found", {"assignment_id": assignment_id}, 404)
        api_error("CONFLICT", "Cannot release a completed slice",
                  {"assignment_id": assignment_id}, 409)
    return item_response(updated)


@router.post("/qc/assignments/{assignment_id}/complete-for-testing")
# TEST HELPER: approve every series in the slice and complete the slice -- a
# shortcut to stand up QC state for Bundle-stage testing. Not a real reviewer
# action; does NOT touch the parent review's status.
async def complete_assignment_for_testing(
    assignment_id: int,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    try:
        async with db.transaction() as conn:
            exists = await conn.fetch(
                "select 1 from qc_unit where assignment_id = $1 limit 1", assignment_id)
            if not exists:
                api_error("NOT_FOUND", "Assignment has no units", {"assignment_id": assignment_id}, 404)
            # Approve every unit -> 0 pending -> qc_sync flips the slice to 'complete'.
            await qc_decide_all_units(conn, assignment_id, "approved", current_user.user_id, "complete for testing")
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="completing assignment for testing",
                 context={"assignment_id": assignment_id})

    return item_response({"assignment_id": assignment_id})


@router.post("/qc/assignments/{assignment_id}/approve-units")
# Approve every unit in a slice -- the non-DICOM reviewer action (the modal's
# "Mark Approved"): the reviewer confirms the slice's files after downloading
# them. Writes history per unit and lets qc_sync complete the slice.
async def approve_assignment_units(
    assignment_id: int,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    try:
        async with db.transaction() as conn:
            exists = await conn.fetch(
                "select 1 from qc_unit where assignment_id = $1 limit 1", assignment_id)
            if not exists:
                api_error("NOT_FOUND", "Assignment has no units", {"assignment_id": assignment_id}, 404)
            approved = await qc_decide_all_units(conn, assignment_id, "approved", current_user.user_id, "approved")
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="approving assignment units",
                 context={"assignment_id": assignment_id})

    return item_response({"assignment_id": assignment_id, "approved": approved})


@router.post("/qc/assignments/{assignment_id}/reject-units")
# Reject every unit in a slice -- the non-DICOM reviewer's other answer. A reason
# is required. The slice completes (nothing pending) but the review stays open,
# so the publish gate holds until the files are fixed.
async def reject_assignment_units(
    assignment_id: int,
    payload: QCUnitsReject,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    notes = payload.notes.strip()
    if not notes:
        api_error("VALIDATION_ERROR", "A reason is required to reject", {"assignment_id": assignment_id}, 422)
    try:
        async with db.transaction() as conn:
            exists = await conn.fetch(
                "select 1 from qc_unit where assignment_id = $1 limit 1", assignment_id)
            if not exists:
                api_error("NOT_FOUND", "Assignment has no units", {"assignment_id": assignment_id}, 404)
            rejected = await qc_decide_all_units(conn, assignment_id, "rejected", current_user.user_id, notes)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="rejecting assignment units",
                 context={"assignment_id": assignment_id})

    return item_response({"assignment_id": assignment_id, "rejected": rejected})


@router.get("/qc/reviews/{review_id}/files")
# A non-DICOM review's file units with their names, optionally one slice's.
# file_id feeds the raw download at /files/{file_id}/data. status_* come from
# the history entry that set the current status (e.g. a rejection's reason).
# in_draft is false once the file was removed or replaced in the draft.
async def list_review_files(
    review_id: int,
    assignment_id: Optional[int] = Query(default=None),
    db: Database = Depends()):

    values = [review_id]
    where = ["u.qc_review_id = $1", "u.unit_type = 'file'"]
    if assignment_id is not None:
        values.append(assignment_id)
        where.append(f"u.assignment_id = ${len(values)}")
    try:
        rows = await db.fetch(
            f"""
            select u.qc_unit_id, u.assignment_id, u.file_id, u.file_name, u.qc_status,
                h.notes as status_notes, h.who_updated as status_who, h.when_updated as status_when,
                exists (
                    select 1 from recordset_draft_file rdf
                    where rdf.recordset_draft_id = r.recordset_draft_id
                      and rdf.file_id = u.file_id
                      and rdf.file_name is not distinct from u.file_name
                ) as in_draft
            from qc_unit u
            join qc_review r on r.qc_review_id = u.qc_review_id
            left join lateral (
                select notes, who_updated, when_updated
                from qc_unit_history
                where qc_unit_id = u.qc_unit_id and new_status = u.qc_status
                order by history_id desc
                limit 1
            ) h on true
            where {" and ".join(where)}
            order by u.file_name nulls last, u.file_id
            """,
            values)
    except Exception as e:
        db_error(e, operation="listing review files", context={"review_id": review_id})
    return list_response([dict(r) for r in rows])


# ---------------------------- QC SERIES (viz tool consumes) --------------------------

@router.get("/qc/assignments/{assignment_id}/series")
# List an assignment's series, optionally filtered by status / modality
async def list_assignment_series(
    assignment_id: int,
    qc_status: Optional[str] = Query(default=None),
    modality: Optional[str] = Query(default=None),
    page: Optional[int] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    db: Database = Depends()):

    # DICOM series only -- this is the Mirabelle-facing list; non-DICOM file units
    # are reviewed through a different path.
    where = ["assignment_id = $1", "unit_type = 'series'"]
    values = [assignment_id]
    if qc_status:
        values.append(qc_status)
        where.append(f"qc_status = ${len(values)}")
    if modality:
        values.append(modality)
        where.append(f"modality = ${len(values)}")
    where_sql = "where " + " and ".join(where)

    list_q = f"""
        select qc_review_id, series_instance_uid, qc_status, unit_hash as series_file_hash, modality, assignment_id, notes
        from qc_unit
        {where_sql}
        order by series_instance_uid
        {page_clause(page, limit)}
    """
    count_q = f"select count(*) as total from qc_unit {where_sql}"

    try:
        rows = await db.fetch(list_q, values)
        total = (await db.fetch(count_q, values))[0]["total"]
    except Exception as e:
        db_error(e, operation="listing assignment series", context={"assignment_id": assignment_id})
    return paged_response(rows, total, page, limit)


@router.get("/qc/assignments/{assignment_id}/series/summary")
# Status / modality counts for an assignment (filter chips + progress)
async def assignment_series_summary(assignment_id: int, db: Database = Depends()):
    by_status = await db.fetch(
        "select qc_status, count(*) as count from qc_unit where assignment_id = $1 group by qc_status",
        [assignment_id])
    by_modality = await db.fetch(
        "select coalesce(modality, '(none)') as modality, qc_status, count(*) as count "
        "from qc_unit where assignment_id = $1 group by coalesce(modality, '(none)'), qc_status",
        [assignment_id])
    return item_response({
        "by_status": [dict(r) for r in by_status],
        "by_modality": [dict(r) for r in by_modality],
    })



def instance_number_key(row):
    """Sort key for a file with no usable geometry.

    InstanceNumber is a DICOM string and is not always a clean integer, so this
    takes the leading digits rather than casting. The previous query did
    `instance_number::int` guarded only against null and '', which raised -- and
    500'd the whole file list -- on anything else non-numeric.

    Files with no parseable number sort last rather than colliding at 0 with a
    real instance 0. sop_instance_uid breaks remaining ties so the order is
    total: without it, equal keys come back in whatever order the plan yields
    and can differ between identical calls."""
    match = re.match(r"\s*(\d{1,9})", row["instance_number"] or "")
    number = int(match.group(1)) if match else None
    return (number is None, number or 0, row["sop_instance_uid"] or "")


def sort_series_files(rows):
    """Orders one series' files for display.

    Geometry first: projecting ImagePositionPatient onto the slice normal is the
    physical stacking order, and unlike InstanceNumber it cannot be wrong.
    `consistent()` does exactly that projection (util/models.py, already used by
    the IEC and masking frame endpoints) and reports whether it managed to sort.

    It returns the list untouched when any slice is missing iop/ipp -- which
    happens here: a good share of series carry no geometry at all. Those fall
    back to InstanceNumber, which is what this endpoint used to use for
    everything.

    The boolean is used only to detect that fallback, not reported: whether a
    series is volumetric is a different question from what order to list it in,
    and masking.py has a standing TODO saying the flag is unreliable."""
    files = [
        File.from_raw(
            r["file_id"], r["file_path"], None, r["num_of_frames"], r["iop"], r["ipp"]
        )
        for r in rows
    ]
    ordered_files, sorted_by_geometry = consistent(files)
    if not sorted_by_geometry:
        return sorted(rows, key=instance_number_key)
    position = {f.file_id: i for i, f in enumerate(ordered_files)}
    return sorted(rows, key=lambda r: position[r["file_id"]])


async def fetch_assignment_series_files(db, assignment_id, series_instance_uid):
    """The files of one series in an assignment, in display order. Shared by the
    file list and the download, so the zip holds exactly what QC shows."""
    series = await db.fetch_one(
        "select qc_review_id from qc_unit where assignment_id = $1 and series_instance_uid = $2",
        [assignment_id, series_instance_uid])
    if not series:
        api_error("NOT_FOUND", "Series not found in this assignment",
                  {"assignment_id": assignment_id, "series_instance_uid": series_instance_uid}, 404)

    # "distinct on (file_id)", not a plain "distinct": file_location and
    # file_image both lack a unique index on file_id, so either can multiply a
    # file into several rows -- 15x has been observed for file_location. A plain
    # DISTINCT only collapses those rows when every selected column matches,
    # which is luck rather than a guarantee: with a second image_id that has no
    # image_geometry row, iop/ipp differ and the duplicate survives. Verified by
    # injecting exactly that -- plain DISTINCT still returned 108 rows for 107
    # files. DISTINCT ON returns one row per file whatever the joins hold.
    #
    # The ORDER BY only picks which duplicate wins, deterministically. Display
    # order is decided in Python below, which is what makes DISTINCT ON usable
    # here at all -- it requires ORDER BY to lead with the distinct key.
    #
    # Still a workaround. The fix is to dedupe those tables and constrain them.
    rows = await db.fetch(
        """
        select distinct on (rdf.file_id)
            rdf.file_id,
            fl.file_storage_root_id || '/' || fl.rel_path     as file_path,
            coalesce(i.number_of_frames, 1) as num_of_frames,
            fsc.instance_number,
            fsc.sop_instance_uid,
            fsr.root_path || '/' || fl.rel_path              as full_path,
            ig.iop,
            ig.ipp
        from qc_unit qs
        join qc_review qr           on qr.qc_review_id    = qs.qc_review_id
        join recordset_draft_file rdf on rdf.recordset_draft_id = qr.recordset_draft_id
        join file_series fs          on fs.file_id         = rdf.file_id
                                    and fs.series_instance_uid = qs.series_instance_uid
        left join file_location fl      on fl.file_id             = rdf.file_id
        left join file_storage_root fsr on fsr.file_storage_root_id = fl.file_storage_root_id
        left join file_image fi         on fi.file_id             = rdf.file_id
        left join image i               on i.image_id             = fi.image_id
        left join image_geometry ig     on ig.image_id            = fi.image_id
        left join file_sop_common fsc   on fsc.file_id            = rdf.file_id
        where qs.assignment_id = $1 and qs.series_instance_uid = $2
        -- Prefer a row that actually carries geometry and a path. Picking the
        -- lowest image_id blindly can keep a duplicate image that has no
        -- image_geometry row, and consistent() gives up on the *whole series*
        -- if any one slice lacks iop/ipp -- so one bad pick would silently
        -- demote every file to instance_number ordering. false sorts before
        -- true, so "is null" puts the populated row first.
        order by rdf.file_id,
                 (ig.ipp is null), (ig.iop is null), (fl.rel_path is null),
                 fl.file_storage_root_id, fl.rel_path, fi.image_id
        """,
        [assignment_id, series_instance_uid])

    return sort_series_files(rows)


@router.get("/qc/assignments/{assignment_id}/series/{series_instance_uid}/files")
# Files for a single series in an assignment, in display order
async def list_assignment_series_files(
    assignment_id: int,
    series_instance_uid: str,
    db: Database = Depends()):

    ordered = await fetch_assignment_series_files(db, assignment_id, series_instance_uid)
    data = [
        {
            "file_id": r["file_id"],
            "num_of_frames": r["num_of_frames"],
            "file_path": r["file_path"],
        }
        for r in ordered
    ]
    return {
        "data": data,
        "meta": {
            "count": len(data),
            "assignment_id": assignment_id,
            "series_instance_uid": series_instance_uid,
        },
    }


def safe_entry_name(text):
    """Reduce a UID (or anything else) to characters safe in a zip entry name
    and a Content-Disposition header."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(text))[:200]


@router.get("/qc/assignments/{assignment_id}/series/{series_instance_uid}/download")
# A zip of the series' files, exactly as QC shows them. Entries are named by
# display position and SOP Instance UID, never by server path.
async def download_assignment_series_files(
    assignment_id: int,
    series_instance_uid: str,
    db: Database = Depends()):

    ordered = await fetch_assignment_series_files(db, assignment_id, series_instance_uid)
    files = [r for r in ordered if r["full_path"] is not None]
    if not files:
        api_error("NOT_FOUND", "No stored files for this series",
                  {"assignment_id": assignment_id, "series_instance_uid": series_instance_uid}, 404)

    width = max(4, len(str(len(files))))
    entries = []
    for position, r in enumerate(files, start=1):
        uid = r["sop_instance_uid"] or "file{}".format(r["file_id"])
        name = "{:0{}d}_{}.dcm".format(position, width, safe_entry_name(uid))
        entries.append((r["full_path"], name))

    zip_name = "qc{}_{}.zip".format(assignment_id, safe_entry_name(series_instance_uid))
    return await asynczip.stream_named_files(entries, zip_name)


@router.put("/qc/assignments/{assignment_id}/series/{series_instance_uid}/status")
# Set one series' QC status (writes history; any authorized user)
async def set_series_status(
    assignment_id: int,
    series_instance_uid: str,
    payload: QCSeriesStatusUpdate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    if payload.qc_status not in VALID_QC_STATUS:
        api_error("VALIDATION_ERROR", "Invalid qc_status", {"allowed": list(VALID_QC_STATUS)}, 422)

    try:
        async with db.transaction() as conn:
            row = await conn.fetch(
                "select qc_unit_id, qc_status from qc_unit "
                "where assignment_id = $1 and series_instance_uid = $2",
                assignment_id, series_instance_uid)
            if not row:
                api_error("NOT_FOUND", "Series not found in this assignment",
                          {"assignment_id": assignment_id, "series_instance_uid": series_instance_uid}, 404)
            unit_id = row[0]["qc_unit_id"]
            previous = row[0]["qc_status"]

            updated = await conn.fetch(
                "update qc_unit set qc_status = $1, notes = coalesce($2, notes) "
                "where qc_unit_id = $3 returning *",
                payload.qc_status, payload.notes, unit_id)

            await conn.execute(
                "insert into qc_unit_history (qc_unit_id, previous_status, "
                "new_status, who_updated, notes) values ($1, $2, $3, $4, $5)",
                unit_id, previous, payload.qc_status, current_user.user_id, payload.notes)

            await qc_sync_assignment_status(conn, assignment_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="setting series status", context={"assignment_id": assignment_id})

    return item_response(dict(updated[0]))


@router.put("/qc/assignments/{assignment_id}/series/status")
# Batch-set status for many series in one transaction (history per series)
async def set_series_status_batch(
    assignment_id: int,
    payload: QCSeriesBatchStatus,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    if payload.qc_status not in VALID_QC_STATUS:
        api_error("VALIDATION_ERROR", "Invalid qc_status", {"allowed": list(VALID_QC_STATUS)}, 422)
    if not payload.series_instance_uids:
        api_error("VALIDATION_ERROR", "series_instance_uids must be non-empty", {}, 422)

    try:
        async with db.transaction() as conn:
            rows = await conn.fetch(
                "select qc_unit_id, qc_status from qc_unit "
                "where assignment_id = $1 and series_instance_uid = any($2::text[])",
                assignment_id, payload.series_instance_uids)
            if not rows:
                api_error("NOT_FOUND", "No matching series in this assignment",
                          {"assignment_id": assignment_id}, 404)

            await conn.execute(
                "update qc_unit set qc_status = $1, notes = coalesce($2, notes) "
                "where assignment_id = $3 and series_instance_uid = any($4::text[])",
                payload.qc_status, payload.notes, assignment_id, payload.series_instance_uids)

            for r in rows:
                await conn.execute(
                    "insert into qc_unit_history (qc_unit_id, previous_status, "
                    "new_status, who_updated, notes) values ($1, $2, $3, $4, $5)",
                    r["qc_unit_id"], r["qc_status"], payload.qc_status,
                    current_user.user_id, payload.notes)

            await qc_sync_assignment_status(conn, assignment_id)
    except HTTPException:
        raise
    except Exception as e:
        db_error(e, operation="batch setting series status", context={"assignment_id": assignment_id})

    return item_response({"updated": len(rows)})


@router.get("/qc/assignments/{assignment_id}/series/{series_instance_uid}/history")
# Read the status-change history for one series
async def get_series_history(assignment_id: int, series_instance_uid: str, db: Database = Depends()):
    row = await db.fetch_one(
        "select qc_unit_id from qc_unit where assignment_id = $1 and series_instance_uid = $2",
        [assignment_id, series_instance_uid])
    if not row:
        api_error("NOT_FOUND", "Series not found in this assignment",
                  {"assignment_id": assignment_id, "series_instance_uid": series_instance_uid}, 404)
    history = await db.fetch(
        "select * from qc_unit_history where qc_unit_id = $1 order by when_updated desc",
        [row["qc_unit_id"]])
    return list_response([dict(r) for r in history])


# ----------------------------------- USER FLAGS --------------------------------------

@router.post("/flags")
# Create a per-user action-item flag (launch scope: object_type='qc_review')
async def create_user_flag(
    payload: UserFlagCreate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    if payload.object_type != "qc_review":
        api_error("VALIDATION_ERROR", "object_type must be 'qc_review' (launch scope)",
                  {"object_type": payload.object_type}, 422)

    try:
        created = await db.fetch_one(
            """
            insert into user_flag (object_type, object_id, series_instance_uid, flagged_for,
                                   flagged_by, note, flag_status, when_created)
            values ($1, $2, $3, $4, $5, $6, 'open', now())
            returning *
            """,
            [payload.object_type, payload.object_id, payload.series_instance_uid,
             payload.flagged_for, current_user.user_id, payload.note])
    except Exception as e:
        db_error(e, operation="creating user flag")
    return item_response(created)


@router.get("/flags")
# List flags (dashboard action items via flagged_for=me&status=open, or flags on an object)
async def list_user_flags(
    flagged_for: Optional[str] = Query(default=None),
    flagged_by: Optional[int] = Query(default=None),
    status: Optional[str] = Query(default=None),
    object_type: Optional[str] = Query(default=None),
    object_id: Optional[int] = Query(default=None),
    page: Optional[int] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    current_user: User = logged_in_user,
    db: Database = Depends()):

    where = []
    values = []
    if flagged_for is not None:
        target = current_user.user_id if flagged_for == "me" else int(flagged_for)
        values.append(target)
        where.append(f"flagged_for = ${len(values)}")
    if flagged_by is not None:
        values.append(flagged_by)
        where.append(f"flagged_by = ${len(values)}")
    if status:
        values.append(status)
        where.append(f"flag_status = ${len(values)}")
    if object_type:
        values.append(object_type)
        where.append(f"object_type = ${len(values)}")
    if object_id is not None:
        values.append(object_id)
        where.append(f"object_id = ${len(values)}")
    where_sql = ("where " + " and ".join(where)) if where else ""

    list_q = f"select * from user_flag {where_sql} order by when_created desc {page_clause(page, limit)}"
    count_q = f"select count(*) as total from user_flag {where_sql}"

    try:
        rows = await db.fetch(list_q, values)
        total = (await db.fetch(count_q, values))[0]["total"]
    except Exception as e:
        db_error(e, operation="listing user flags")
    return paged_response(rows, total, page, limit)


@router.put("/flags/{user_flag_id}")
# Resolve / reopen / edit a flag (any authorized user)
async def update_user_flag(
    user_flag_id: int,
    payload: UserFlagUpdate,
    current_user: User = logged_in_user,
    db: Database = Depends()):

    flag = await db.fetch_one("select * from user_flag where user_flag_id = $1", [user_flag_id])
    if not flag:
        api_error("NOT_FOUND", "Flag not found", {"user_flag_id": user_flag_id}, 404)

    if payload.flag_status is not None and payload.flag_status not in ("open", "resolved"):
        api_error("VALIDATION_ERROR", "flag_status must be 'open' or 'resolved'", {}, 422)

    resolving = payload.flag_status == "resolved"
    reopening = payload.flag_status == "open"

    try:
        updated = await db.fetch_one(
            """
            update user_flag set
                flag_status = coalesce($2, flag_status),
                note = coalesce($3, note),
                flagged_for = coalesce($4, flagged_for),
                when_resolved = case when $5 then now() when $6 then null else when_resolved end,
                who_resolved  = case when $5 then $7   when $6 then null else who_resolved  end
            where user_flag_id = $1
            returning *
            """,
            [user_flag_id, payload.flag_status, payload.note, payload.flagged_for,
             resolving, reopening, current_user.user_id])
    except Exception as e:
        db_error(e, operation="updating user flag", context={"user_flag_id": user_flag_id})

    return item_response(updated)
