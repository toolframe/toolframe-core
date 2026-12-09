"""Expose the verified first-party wheels to uv while leaving other projects on PyPI."""

import argparse
import hashlib
import html
import json
import shutil
import sys
import time
import tomllib
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote

from selection import download, file_hash, record, verify_directory


def published_core_wheel(version, filename, expected=None):
    """Wait for the just-published Core file to appear across PyPI's CDN edges."""
    url = f"https://pypi.org/pypi/toolframe-core/{version}/json"
    for delay in (0, 5, 10, 20, 40, 60):
        if delay:
            print(f"Waiting {delay}s for PyPI to serve {filename}", file=sys.stderr)
            time.sleep(delay)
        try:
            release = json.loads(download(url))
            matches = [item for item in release["urls"] if item["filename"] == filename]
            if release.get("info", {}).get("yanked") or any(
                item["yanked"] for item in matches
            ):
                raise ValueError(f"PyPI withdrew the expected Core wheel: {filename}")
            if not matches:
                continue
            if len(matches) != 1:
                raise ValueError(f"Expected one PyPI Core wheel: {filename}")
            item = matches[0]
            artifact = record({"url": item["url"], "hashes": item["digests"]})
            if artifact["filename"] != filename:
                raise ValueError("Published Core wheel URL differs from its filename")
            if expected is not None and artifact["sha256"] != expected:
                raise ValueError(
                    "Published Core wheel differs from the candidate validated in this run"
                )
            data = download(artifact["url"])
        except HTTPError as error:
            if error.code != 404:
                raise
            continue
        if hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise ValueError(
                f"Public PyPI file differs from its recorded SHA-256: {filename}"
            )
        return artifact, data
    raise ValueError(f"PyPI did not serve the expected Core wheel: {filename}")


def build_index(
    selection,
    output,
    *,
    core_wheel=None,
    public=False,
    published_core=False,
    download_core=None,
    image_core=False,
):
    packages = verify_directory(selection)["packages"]
    files = output / "files"
    output.mkdir(parents=True, exist_ok=False)
    files.mkdir()
    checksums = {}

    def add(name, filename, checksum, url, wheel=None):
        if wheel is not None:
            shutil.copyfile(wheel, files / filename)
            url = "../files/" + quote(filename)
        checksums[name] = checksum
        project = output / name
        project.mkdir()
        link = html.escape(f"{url}#sha256={checksum}", quote=True)
        (project / "index.html").write_text(
            f'<!doctype html><a href="{link}">{html.escape(filename)}</a>\n'
        )

    for name, package in packages.items():
        wheel = package["wheel"]
        source = None if public else selection / "wheels" / wheel["filename"]
        add(name, wheel["filename"], wheel["sha256"], wheel["url"], source)
    if core_wheel is None and download_core is None:
        return output.resolve().as_uri()
    with (Path(__file__).resolve().parents[2] / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)["project"]
    filename = f"toolframe_core-{project['version']}-py3-none-any.whl"
    if core_wheel is not None and core_wheel.name != filename:
        raise ValueError("Expected the current candidate Core wheel")
    if published_core or download_core is not None:
        expected = file_hash(core_wheel) if core_wheel is not None else None
        artifact, data = published_core_wheel(project["version"], filename, expected)
        if download_core is not None:
            download_core.mkdir(parents=True, exist_ok=False)
            (download_core / filename).write_bytes(data)
        add(project["name"], filename, artifact["sha256"], artifact["url"])
    elif image_core:
        # This location stays valid in the final image after the build mount is gone.
        add(
            project["name"],
            filename,
            file_hash(core_wheel),
            f"file:///opt/toolframe/wheels/{filename}",
        )
    else:
        add(project["name"], filename, file_hash(core_wheel), None, core_wheel)
    (output / "wheel-hashes.json").write_text(
        json.dumps(
            {
                "selection_sha256": file_hash(selection / "selection.json"),
                "wheels": checksums,
            },
            sort_keys=True,
        )
        + "\n"
    )
    return output.resolve().as_uri()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", type=Path)
    parser.add_argument("output", type=Path)
    core = parser.add_mutually_exclusive_group()
    core.add_argument(
        "--core-wheel", type=Path, help="Copy the validated candidate Core wheel"
    )
    core.add_argument(
        "--image-core-wheel",
        type=Path,
        help="Use the validated Core wheel installed in the image",
    )
    core.add_argument(
        "--published-core-wheel",
        type=Path,
        help="Require these candidate Core bytes on PyPI",
    )
    core.add_argument(
        "--download-core",
        type=Path,
        help="Download this version's published Core wheel to verify its provenance",
    )
    parser.add_argument(
        "--public",
        action="store_true",
        help="Use the selected public PyPI artifact URLs",
    )
    args = parser.parse_args()
    print(
        build_index(
            args.selection,
            args.output,
            core_wheel=args.core_wheel
            or args.image_core_wheel
            or args.published_core_wheel,
            public=args.public,
            published_core=args.published_core_wheel is not None,
            image_core=args.image_core_wheel is not None,
            download_core=args.download_core,
        )
    )
