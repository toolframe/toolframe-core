"""Verify that a registry index maps each Linux architecture to its tested digest."""

import argparse
import json
import re
import sys


def verify(manifest, image, amd64, arm64):
    expected = {}
    for arch, ref in (("amd64", amd64), ("arm64", arm64)):
        repository, _, digest = ref.partition("@")
        if repository != image or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid tested image reference for {arch}: {ref}")
        expected[("linux", arch)] = digest
    if amd64 == arm64:
        raise ValueError("Each architecture needs its own tested digest")

    descriptors = manifest.get("manifests", [])
    if manifest.get("schemaVersion") != 2 or len(descriptors) != 2:
        raise ValueError("Expected exactly two tested images in a schema 2 image index")
    actual = {
        (item["platform"]["os"], item["platform"]["architecture"]): item["digest"]
        for item in descriptors
    }
    if actual != expected:
        raise ValueError(
            f"Platform digest mismatch: expected {expected}, found {actual}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument("amd64")
    parser.add_argument("arm64")
    args = parser.parse_args()
    verify(json.load(sys.stdin), args.image, args.amd64, args.arm64)
