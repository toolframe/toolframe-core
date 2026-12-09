"""Expose the verified first-party wheels to uv while leaving other projects on PyPI."""

import argparse
import html
import json
import shutil
import tomllib
from pathlib import Path
from urllib.parse import quote

from selection import download, file_hash, record, verify_directory


def published_core_wheel(version, filename):
    release = json.loads(
        download(f"https://pypi.org/pypi/toolframe-core/{version}/json")
    )
    matches = [
        item
        for item in release["urls"]
        if item["filename"] == filename and not item["yanked"]
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected one available PyPI Core wheel: {filename}")
    artifact = matches[0]
    result = record({"url": artifact["url"], "hashes": artifact["digests"]})
    if result["filename"] != filename:
        raise ValueError("Published Core wheel URL differs from its filename")
    return result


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
        artifact = published_core_wheel(project["version"], filename)
        if download_core is not None:
            download_core.mkdir(parents=True, exist_ok=False)
            core_wheel = download_core / filename
            core_wheel.write_bytes(download(artifact["url"]))
        if file_hash(core_wheel) != artifact["sha256"]:
            raise ValueError(
                "Published Core wheel differs from the candidate validated in this run"
            )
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
