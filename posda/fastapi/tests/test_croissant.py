"""Run from posda/fastapi/app:  pytest ../tests/test_croissant.py"""

from typing import Any

import pytest

from papi.util.croissant import build_croissant, file_name_from_url

VERSIONS = [
    {"version_number": "1", "version_date": "2025-03-01"},
    {"version_number": "2", "version_date": "2025-09-14"},
]

MANIFEST_URL = "https://wp.example/wp-content/uploads/eval.tcia"


def collection_page() -> dict[str, Any]:
    """Collection 55832, as format_collection returns it (trimmed)."""
    return {
        "id": 55832,
        "view_url": "https://www.cancerimagingarchive.net/collection/pseudo/",
        "collection_doi": "10.7937/s17z-r072",
        "collection_title": "A DICOM dataset for evaluation of de-identification",
        "collection_short_title": "Pseudo-Clone-Test",
        "collection_abstract": "",
        "collection_downloads": [55836],
        "data_types": False,
        "species": ["Human"],
        "cancer_types": ["Various"],
        "program": ["MIDI"],
        "subjects": "21",
        "version_number": "2",
        "date_updated": "2026-11-20",
    }


def download_page(**overrides: Any) -> dict[str, Any]:
    """Download 55836, as format_download returns it, plus the resolved URL."""
    page = {
        "id": 55836,
        "title": "PSEUDO-CLONE-TEST-EVAL",
        "download_title": "Images - Evaluation dataset",
        "download_type": "Radiology Images",
        "data_type": ["PT", "MR", "CT"],
        "file_type": ["DICOM"],
        "download_access": "Public",
        "download_file": "56390",
        "download_url": "",
        "download_requirements": "Requires TCIA Data Retriever",
        "data_license": "CC BY 4.0",
        "search_url": "",
        "download_size": [],
        "download_size_unit": "",
        "subjects": [],
        "study_count": [],
        "series_count": [],
        "image_count": [],
        "date_updated": "2026-09-03",
        "description": "",
        "download_file_url": MANIFEST_URL,
        "download_metadata_url": "",
    }
    page.update(overrides)
    return page


def properties(item: dict[str, Any]) -> dict[str, Any]:
    return {p["name"]: p["value"] for p in item.get("additionalProperty", [])}


def test_dataset_fields_come_from_page_and_release() -> None:
    doc = build_croissant(
        collection_page(), "collection", [download_page()], versions=VERSIONS
    )

    assert doc["@id"] == "https://doi.org/10.7937/s17z-r072"
    assert doc["conformsTo"] == "http://mlcommons.org/croissant/1.1"
    assert doc["alternateName"] == "Pseudo-Clone-Test"
    assert doc["version"] == "2"
    assert doc["datePublished"] == "2025-03-01"
    assert doc["dateModified"] == "2026-11-20"
    assert doc["citeAs"].endswith("2025. https://doi.org/10.7937/s17z-r072")
    assert doc["license"] == ["https://creativecommons.org/licenses/by/4.0/"]
    assert "isBasedOn" not in doc


def test_retriever_download_becomes_manifest_row() -> None:
    doc = build_croissant(collection_page(), "collection", [download_page()])

    (file_object,) = doc["distribution"]
    assert file_object["@id"] == "file-55836"
    assert file_object["contentUrl"] == MANIFEST_URL
    assert file_object["encodingFormat"] == ["text/plain"]
    props = properties(file_object)
    assert props["TCIA download artifact role"] == "manifest"
    assert props["TCIA access mechanism"] == "TCIA Data Retriever"
    assert props["TCIA downstream access system"] == "Imaging Data Commons (IDC)"

    (record_set,) = doc["recordSet"]
    assert record_set["@id"] == "download-55836"
    assert record_set["name"] == "Images - Evaluation dataset"
    row = record_set["data"][0]
    assert row["download-55836/file_object_id"] == "file-55836"
    assert row["download-55836/access_level"] == "open"


def test_aspera_download_is_transfer_package() -> None:
    aspera = download_page(
        download_requirements="Requires IBM Aspera Connect",
        download_file_url="",
        download_url="https://faspex.example/public/package?context=x",
    )
    doc = build_croissant(collection_page(), "collection", [aspera])

    props = properties(doc["distribution"][0])
    assert props["TCIA download artifact role"] == "transfer package"


def test_download_url_used_when_no_file_attached() -> None:
    direct = download_page(
        download_requirements="",
        download_file_url="",
        download_url="https://wp.example/clinical.xlsx",
    )
    doc = build_croissant(collection_page(), "collection", [direct])

    file_object = doc["distribution"][0]
    assert file_object["contentUrl"] == "https://wp.example/clinical.xlsx"
    assert properties(file_object)["TCIA download artifact role"] == "data file"


def test_download_without_url_has_recordset_but_no_file() -> None:
    empty = download_page(download_file_url="", download_url="")
    doc = build_croissant(collection_page(), "collection", [empty])

    assert doc["distribution"] == []
    assert len(doc["recordSet"]) == 1


def test_limited_download_is_controlled_and_dataset_mixed() -> None:
    limited = download_page(id=55838, download_access="Limited")
    doc = build_croissant(
        collection_page(), "collection", [download_page(), limited]
    )

    levels = [rs["data"][0][f"{rs['@id']}/access_level"] for rs in doc["recordSet"]]
    assert levels == ["open", "controlled"]
    assert properties(doc)["TCIA access level"] == "mixed"


def test_analysis_result_lists_sources_under_is_based_on() -> None:
    page = {
        "view_url": "https://www.cancerimagingarchive.net/analysis-result/x/",
        "result_doi": "10.7937/abcd-1234",
        "result_title": "Segmentations",
        "result_short_title": "Segs",
        # A prose table in WordPress; must not become a source.
        "collections": "Below is a list of the Collections used: <table>…</table>",
        "related_collections": [55832],
    }
    doc = build_croissant(
        page,
        "analysis_result",
        [download_page(id=60001)],
        source_downloads=[download_page()],
        source_collections=[collection_page()],
    )

    collection, source = doc["isBasedOn"]
    assert collection == {
        "@type": "Dataset",
        "name": "Pseudo-Clone-Test",
        "@id": "https://doi.org/10.7937/s17z-r072",
        "identifier": "https://doi.org/10.7937/s17z-r072",
        "url": "https://www.cancerimagingarchive.net/collection/pseudo/",
    }
    assert source["@type"] == "DataDownload"
    assert source["@id"] == "source-image-access-55836"


def test_file_object_named_by_file_with_title_as_description() -> None:
    doc = build_croissant(collection_page(), "collection", [download_page()])

    file_object = doc["distribution"][0]
    assert file_object["name"] == "eval.tcia"
    assert file_object["description"] == "Images - Evaluation dataset"
    props = properties(file_object)
    assert props["TCIA download title"] == "Images - Evaluation dataset"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://wp.example/up/a%20b.csv?x=1", "a b.csv"),
        ("https://wp.example/up/..%2F..%2Fetc%2Fpasswd", "passwd"),
        ("https://wp.example/up/..", "fallback"),
        ("https://wp.example/up/bad%0Aname.csv", "bad_name.csv"),
    ],
)
def test_file_name_from_url_takes_only_the_last_segment(
    url: str, expected: str
) -> None:
    assert file_name_from_url(url, "fallback") == expected


def test_idc_search_url_is_named() -> None:
    idc = download_page(search_url="https://portal.imaging.datacommons.cancer.gov/x")
    doc = build_croissant(collection_page(), "collection", [idc])

    assert properties(doc["distribution"][0])["TCIA search system"] == (
        "Imaging Data Commons (IDC)"
    )


def test_provenance_has_no_self_link() -> None:
    doc = build_croissant(collection_page(), "collection", [download_page()])

    provenance = doc["subjectOf"]
    assert "@id" not in provenance and "url" not in provenance
    assert provenance["prov:wasGeneratedBy"]["@id"] == "#metadata-generation"
    assert provenance["prov:wasDerivedFrom"][0]["@id"] == doc["url"]
    assert doc["recordSet"][0]["prov:wasGeneratedBy"] == {"@id": "#metadata-generation"}
    assert "prov" in doc["@context"]


CITATIONS = [
    {
        "tcia_citation_type": "Data Citation",
        "tcia_citation_statement": "",
        "tcia_citation_text": "<p>Hugo, G. D. (2016). <strong>Data</strong> (Version 2)</p>",
        "tcia_citation_doi": "10.7937/K9/TCIA.2016.ELN8YGLE",
    },
    {
        "tcia_citation_type": "Publication Citation",
        "tcia_citation_statement": "",
        "tcia_citation_text": "<p>Balik, S. (2013). Evaluation.</p>",
        "tcia_citation_doi": "10.1016/j.ijrobp.2012.12.023",
    },
]


def test_cite_as_is_the_data_citation_and_others_are_citations() -> None:
    doc = build_croissant(
        collection_page(), "collection", [download_page()], citations=CITATIONS
    )

    assert doc["citeAs"] == "Hugo, G. D. (2016). Data (Version 2)"
    assert doc["citation"] == [
        {
            "@type": "CreativeWork",
            "name": "Balik, S. (2013). Evaluation.",
            "identifier": "10.1016/j.ijrobp.2012.12.023",
            "url": "https://doi.org/10.1016/j.ijrobp.2012.12.023",
        }
    ]


def test_dates_fall_back_to_date_updated_without_versions() -> None:
    doc = build_croissant(collection_page(), "collection", [download_page()])

    assert doc["datePublished"] == "2026-11-20"
    assert doc["dateModified"] == "2026-11-20"


REQUIREMENTS = [
    {
        "download_requirement_label": "IBM-Aspera-Connect plugin",
        "requirement_text": "<p>Download requires the <a>IBM Aspera Connect</a></p>",
    },
    {
        "download_requirement_label": "TCIA Data Retriever",
        "requirement_text": "<p>Download requires the <a>TCIA Data Retriever</a></p>",
    },
]


def test_requirement_text_comes_from_the_requirement_post() -> None:
    doc = build_croissant(
        collection_page(), "collection", [download_page()], requirements=REQUIREMENTS
    )

    props = properties(doc["distribution"][0])
    assert props["TCIA download requirements"] == (
        "Download requires the TCIA Data Retriever"
    )
    assert props["TCIA download artifact role"] == "manifest"


def test_unknown_page_type_is_rejected() -> None:
    with pytest.raises(ValueError):
        build_croissant(collection_page(), "download", [])
