"""Helpers for maintaining rows in the posda_files.file_nifti table."""

from ..queries import Query
from .parser import NiftiParser


def file_nifti_column_values(nifti: NiftiParser) -> list:
    """Values for every file_nifti column except file_id, in table order.

    This is the argument order of both CreateFileNifti (after file_id) and
    UpdateFileNifti (before file_id).
    """
    p = nifti.header_parsed
    return [
        p["magic"],
        nifti.is_zipped,
        p["descrip"],
        p["aux_file"],
        p["bitpix"],
        p["datatype"],
        *p["dim"][0:8],
        *p["pixdim"][0:8],
        p["intent_code"],
        p["intent_name"],
        p["intent_p1"],
        p["intent_p2"],
        p["intent_p3"],
        p["cal_max"],
        p["cal_min"],
        p["scl_slope"],
        p["scl_inter"],
        p["slice_start"],
        p["slice_end"],
        p["slice_code"],
        p["sform_code"],
        *p["srow_x"][0:4],
        *p["srow_y"][0:4],
        *p["srow_z"][0:4],
        p["xyzt_units"],
        p["qform_code"],
        p["quatern_b"],
        p["quatern_c"],
        p["quatern_d"],
        p["qoffset_x"],
        p["qoffset_y"],
        p["qoffset_z"],
        p["vox_offset"],
    ]


def create_file_nifti_row(file_id: int, file_path: str) -> None:
    """Parse the nifti at file_path and insert its file_nifti row."""
    nifti = NiftiParser(file_path)
    try:
        Query("CreateFileNifti").execute(file_id, *file_nifti_column_values(nifti))
    finally:
        nifti.close()
