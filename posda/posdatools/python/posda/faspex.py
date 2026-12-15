"""Resolve Faspex 5 public links and the contents of Aspera packages on /nas.

A public link (``.../aspera/faspex/public/package?context=<base64 JSON>``, or
the short ``https://<host>/?context=...``) names one package. Faspex stores each
package under /nas/faspex as
``<title> - <package_uuid>.aspera-package``, with its files below a
``PKG - <title>/`` wrapper folder. An entry is either a real file or a trapd
link stub (``.<name>.asp-trapd-lnk``), a small text file holding a
``<bucket>/<path>`` target that lives under /nas.
"""

import base64
import binascii
import json
import os
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlsplit, urlunsplit

import requests

# The Faspex web app's OAuth client id (the `aud` claim of its tokens). A public
# link carries no credentials of its own; it is exchanged under this client.
WEB_APP_CLIENT_ID = "ff9aa63a-72e1-436f-82ef-5677eb1f7aee"
PACKAGES_ROOT = Path("/nas/faspex")
NAS_ROOT = Path("/nas")
FASPEX_PATH = "/aspera/faspex"
PACKAGE_FOLDER_SUFFIX = ".aspera-package"
WRAPPER_PREFIX = "PKG - "
STUB_SUFFIX = ".asp-trapd-lnk"
# Not data: checksum lists and folder settings left by Windows and macOS.
SKIPPED_SUFFIXES = (".sums",)
SKIPPED_NAMES = {"desktop.ini", ".ds_store"}
TIMEOUT_SECONDS = 30


class FaspexError(Exception):
    """A public link or a package could not be resolved."""


def parse_public_link(url: str) -> tuple[str, str, str]:
    """Return (base_url, context, package_id) from a Faspex 5 public link."""
    parts = urlsplit(url)
    contexts = parse_qs(parts.query).get("context")
    # The short form has no path; Faspex still lives under FASPEX_PATH.
    path = FASPEX_PATH if parts.path in ("", "/") else parts.path
    marker = path.find(FASPEX_PATH)
    if not contexts or marker < 0:
        raise FaspexError(f"not a Faspex public link: {url}")
    # parse_qs turns an unescaped '+' into a space; base64 needs it back.
    context = contexts[0].replace(" ", "+")
    try:
        padded = context + "=" * (-len(context) % 4)
        package_id = json.loads(base64.b64decode(padded))["package_id"]
    except (binascii.Error, ValueError, KeyError, TypeError) as e:
        raise FaspexError(f"unreadable public link context: {url}") from e
    base = urlunsplit(
        (parts.scheme, parts.netloc, path[: marker + len(FASPEX_PATH)], "", "")
    )
    return base, context, str(package_id)


def get_public_link_token(base: str, context: str) -> str:
    """Exchange a public link's context for a bearer token (OAuth code flow)."""
    authorize = requests.get(
        f"{base}/auth/authorize_public_link",
        params={
            "response_type": "code",
            "client_id": WEB_APP_CLIENT_ID,
            "redirect_uri": base,
            "state": context,
        },
        allow_redirects=False,
        timeout=TIMEOUT_SECONDS,
    )
    location = authorize.headers.get("Location", "")
    codes = parse_qs(urlsplit(location).query).get("code")
    if authorize.status_code != 302 or not codes:
        raise FaspexError(f"public link not authorized: HTTP {authorize.status_code}")

    token = requests.post(
        f"{base}/auth/token",
        data={
            "grant_type": "authorization_code",
            "code": codes[0],
            "client_id": WEB_APP_CLIENT_ID,
            "redirect_uri": base,
        },
        timeout=TIMEOUT_SECONDS,
    )
    if not token.ok:
        raise FaspexError(f"token exchange failed: HTTP {token.status_code}")
    return token.json()["access_token"]


def get_package(base: str, package_id: str, token: str) -> dict:
    """Return the Faspex package record (title, package_uuid, ...)."""
    response = requests.get(
        f"{base}/api/v5/packages/{package_id}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=TIMEOUT_SECONDS,
    )
    if not response.ok:
        raise FaspexError(
            f"package {package_id} not readable: HTTP {response.status_code}"
        )
    return response.json()


def find_package_folder(package_uuid: str, root: Path = PACKAGES_ROOT) -> Path:
    """Return the one folder under root that holds the package."""
    matches = list(root.glob(f"* - {package_uuid}{PACKAGE_FOLDER_SUFFIX}"))
    if len(matches) != 1:
        raise FaspexError(
            f"expected one folder for package {package_uuid}, found {len(matches)}"
        )
    return matches[0]


def resolve_public_link(url: str, root: Path = PACKAGES_ROOT) -> Path:
    """Return the package folder a Faspex public link points to."""
    base, context, package_id = parse_public_link(url)
    token = get_public_link_token(base, context)
    package = get_package(base, package_id, token)
    return find_package_folder(package["package_uuid"], root)


def stub_file_name(relative: PurePosixPath) -> str:
    """Name a stub by the file it stands for: '.a.svs.asp-trapd-lnk' -> 'a.svs'."""
    name = relative.name.removesuffix(STUB_SUFFIX).removeprefix(".")
    return (relative.parent / name).as_posix()


def is_skipped(file_name: str) -> bool:
    """Whether a package file is left out of the listing (and so of imports)."""
    name = PurePosixPath(file_name).name.lower()
    return name in SKIPPED_NAMES or name.endswith(SKIPPED_SUFFIXES)


def package_files(
    folder: Path, nas_root: Path = NAS_ROOT
) -> Iterator[tuple[str, Path]]:
    """Yield (file_name, path) for each data file in a package.

    file_name is the path inside the package, below the PKG wrapper. For a
    stub, path is the stub's target under nas_root rather than the stub.
    Checksum lists and OS folder settings are left out (see is_skipped).
    """
    wrappers = [
        p for p in folder.iterdir() if p.is_dir() and p.name.startswith(WRAPPER_PREFIX)
    ]
    if len(wrappers) != 1:
        raise FaspexError(f"expected one '{WRAPPER_PREFIX}' folder in {folder}")
    content = wrappers[0]

    listed: dict[Path, set[str]] = {}
    for path in sorted(content.rglob("*")):
        if not path.is_file():
            continue
        relative = PurePosixPath(path.relative_to(content).as_posix())
        if path.name.endswith(STUB_SUFFIX):
            file_name = stub_file_name(relative)
            if not is_skipped(file_name):
                yield file_name, resolve_stub(path, nas_root, listed)
        elif not is_skipped(relative.name):
            yield relative.as_posix(), path


def resolve_stub(stub: Path, nas_root: Path, listed: dict[Path, set[str]]) -> Path:
    """Return the file a stub points to.

    geesefs reports a path missing until its parent folder has been listed, at
    every level, so each folder from nas_root down to the target is listed
    (once, cached in ``listed``) and checked to contain the next part.
    """
    target = nas_root / stub.read_text().strip()
    folder = nas_root
    for part in target.relative_to(nas_root).parts:
        if folder not in listed:
            listed[folder] = set(os.listdir(folder))
        if part not in listed[folder]:
            raise FaspexError(f"stub {stub} points to missing file {target}")
        folder = folder / part
    return target
