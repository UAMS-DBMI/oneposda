"""Tests for posda.faspex: public link parsing and package contents."""

import base64
import json
from pathlib import Path, PurePosixPath

import pytest

from posda.faspex import (
    FaspexError,
    package_files,
    parse_public_link,
    stub_file_name,
)

BASE = "https://faspex.example.org/aspera/faspex"


def make_link(context_json: dict, strip_padding: bool = False) -> str:
    context = base64.b64encode(json.dumps(context_json).encode()).decode()
    if strip_padding:
        context = context.rstrip("=")
    return f"{BASE}/public/package?context={context}&redirected=true"


def test_parse_public_link_returns_base_context_and_package_id() -> None:
    link = make_link({"package_id": "1043", "passcode": "x"})

    base, context, package_id = parse_public_link(link)

    assert base == BASE
    assert package_id == "1043"
    assert context in link


def test_parse_public_link_accepts_stripped_padding() -> None:
    link = make_link({"package_id": "7", "passcode": "ab"}, strip_padding=True)

    assert parse_public_link(link)[2] == "7"


@pytest.mark.parametrize("path", ["/", ""])
def test_parse_public_link_accepts_short_form(path: str) -> None:
    query = make_link({"package_id": "1317", "passcode": "x"}).partition("?")[2]

    base, _, package_id = parse_public_link(f"https://faspex.example.org{path}?{query}")

    assert base == BASE
    assert package_id == "1317"


def test_parse_public_link_rejects_other_path() -> None:
    query = make_link({"package_id": "1317"}).partition("?")[2]

    with pytest.raises(FaspexError):
        parse_public_link(f"https://faspex.example.org/elsewhere?{query}")


def test_parse_public_link_rejects_link_without_context() -> None:
    with pytest.raises(FaspexError):
        parse_public_link(f"{BASE}/public/package?redirected=true")


def test_parse_public_link_rejects_unreadable_context() -> None:
    with pytest.raises(FaspexError):
        parse_public_link(f"{BASE}/public/package?context=not-json")


def test_stub_file_name_drops_dot_and_suffix() -> None:
    stub = PurePosixPath("CMB-OV/.MSB-00464-03-02.svs.asp-trapd-lnk")

    assert stub_file_name(stub) == "CMB-OV/MSB-00464-03-02.svs"


def make_package(tmp_path: Path) -> tuple[Path, Path]:
    nas = tmp_path / "nas"
    target = nas / "pathology" / "curated" / "a.svs"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"slide")

    folder = nas / "faspex" / "Pkg - 1234.aspera-package"
    content = folder / "PKG - Pkg" / "CMB-OV"
    content.mkdir(parents=True)
    (content / ".a.svs.asp-trapd-lnk").write_text("pathology/curated/a.svs\n")
    (content / "notes.xml").write_text("<x/>")
    return folder, nas


def test_package_files_names_below_wrapper_and_resolves_stubs(
    tmp_path: Path,
) -> None:
    folder, nas = make_package(tmp_path)

    files = dict(package_files(folder, nas_root=nas))

    assert files == {
        "CMB-OV/a.svs": nas / "pathology" / "curated" / "a.svs",
        "CMB-OV/notes.xml": folder / "PKG - Pkg" / "CMB-OV" / "notes.xml",
    }


def test_package_files_leaves_out_checksums_and_os_files(tmp_path: Path) -> None:
    folder, nas = make_package(tmp_path)
    content = folder / "PKG - Pkg"
    (content / "Pkg.sums").write_text("abc  CMB-OV/a.svs")
    (content / ".Other.sums.asp-trapd-lnk").write_text("pathology/Other.sums")
    (content / "CMB-OV" / "Desktop.ini").write_text("")
    (content / "CMB-OV" / ".DS_Store").write_text("")

    names = {name for name, _ in package_files(folder, nas_root=nas)}

    assert names == {"CMB-OV/a.svs", "CMB-OV/notes.xml"}


def test_package_files_rejects_stub_with_missing_target(tmp_path: Path) -> None:
    folder, nas = make_package(tmp_path)
    (nas / "pathology" / "curated" / "a.svs").unlink()

    with pytest.raises(FaspexError):
        list(package_files(folder, nas_root=nas))
