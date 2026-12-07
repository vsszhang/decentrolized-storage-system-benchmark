from __future__ import annotations

import hashlib
from pathlib import Path
from typing import BinaryIO

from storage_benchmark.cog_gdal import DatasetOpener, _dataset_details
from storage_benchmark.config import S3Settings
from storage_benchmark.gdal_client import open_raster
from storage_benchmark.run_state import RunJournal
from storage_benchmark.s3_client import S3Client


def fullread_memory(width: int, height: int, dtypes: list[str], bands: list[int]) -> tuple[int, int]:
    import numpy as np

    if any(not 1 <= band <= len(dtypes) for band in bands):
        raise ValueError("Configured fullread band does not exist in the COG reference")
    selected = [dtypes[band - 1] for band in bands]
    decoded = width * height * sum(
        np.dtype("complex64" if dtype == "complex_int16" else dtype).itemsize
        for dtype in selected
    )
    # A preflight allowance for arrays and GDAL/process overhead, not a peak RSS prediction.
    minimum = 2 * decoded + 512 * 1024**2 if decoded >= 1024**3 else 0
    return decoded, minimum


def available_linux_memory(
    proc: Path = Path("/proc"), cgroup: Path = Path("/sys/fs/cgroup"),
) -> int | None:
    meminfo = proc / "meminfo"
    if not meminfo.is_file():
        return None
    values = meminfo.read_text().splitlines()
    available = next((int(row.split()[1]) * 1024 for row in values
                      if row.startswith("MemAvailable:")), None)
    membership = proc / "self/cgroup"
    if available is not None and membership.is_file():
        group = next((row[3:] for row in membership.read_text().splitlines()
                      if row.startswith("0::")), None)
        if group is not None:
            current = cgroup / group.lstrip("/")
            for directory in (current, *current.parents):
                maximum = directory / "memory.max"
                if maximum.is_file():
                    limit = maximum.read_text().strip()
                    if limit != "max":
                        used = int((directory / "memory.current").read_text())
                        available = min(available, max(0, int(limit) - used))
                if directory == cgroup:
                    break
    return available


def _hash_stream(stream: BinaryIO) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def describe_cog(path: Path) -> dict:
    import rasterio

    with path.open("rb") as stream:
        sha256, size = _hash_stream(stream)
    with rasterio.open(path) as dataset:
        details = _dataset_details(dataset)
    return {**details, "sha256": sha256, "size_bytes": size}


def validate_cog(
    client: S3Client, settings: S3Settings, key: str, reference: Path,
    expected: dict, journal: RunJournal, *, opener: DatasetOpener = open_raster,
) -> None:
    import json
    import numpy as np
    import rasterio
    from rasterio.windows import Window

    journal.step = "cog_verification"
    entry = next(item for item in journal.metadata["dataset_manifest"]
                 if item["kind"] == "cog" and item["bucket"] == client.bucket and item["object_key"] == key)
    entry.update(verification="running", reference_sha256=expected["sha256"], pixel_checks=0)
    journal.save()
    try:
        stream = client.get_object_stream(key)
        try:
            sha256, size = _hash_stream(stream)
        finally:
            stream.close()
        entry.update(sha256=sha256, size_bytes=size)
        if sha256 != expected["sha256"] or size != expected["size_bytes"]:
            entry["error"] = "file_identity_mismatch"
            raise ValueError("Remote COG bytes differ from local reference")
        with rasterio.open(reference) as local, opener(settings, client.bucket, key) as remote:
            observed = _dataset_details(remote)
            if observed != {name: expected[name] for name in observed}:
                entry["error"] = "raster_metadata_mismatch"
                raise ValueError("Remote raster metadata differs from local reference")
            entry.update(observed)
            # Bound the checks for each access type so random reads cannot crowd out tiles.
            selections: dict[tuple[tuple[int, ...], str], list[tuple[int, ...]]] = {}
            for sample in journal.samples:
                if sample.object_key != key or sample.operation not in {"coginfo", "fullread", "randomwindow", "tilewindow"}:
                    continue
                details = json.loads(sample.details)
                if details["bucket"] != client.bucket:
                    continue
                bands = tuple(details["band_indexes"])
                window = details.get("window")
                access = sample.operation if window else "reference"
                windows = selections.setdefault((bands, access), [])
                coordinates = tuple(window[n] for n in ("col_off", "row_off", "width", "height")) if window else (0, 0, min(64, local.width), min(64, local.height))
                if coordinates not in windows and len(windows) < 4:
                    windows.append(coordinates)
            for (bands, _), windows in selections.items():
                for coordinates in windows:
                    window = Window(*coordinates)
                    actual = remote.read(list(bands), window=window)
                    wanted = local.read(list(bands), window=window)
                    if actual.dtype != wanted.dtype or not np.array_equal(actual, wanted, equal_nan=True):
                        entry["error"] = "pixel_mismatch"
                        raise ValueError("Remote COG pixels differ from local reference")
                    entry["pixel_checks"] += 1
            if entry["pixel_checks"] == 0:
                raise ValueError("No COG performance samples available for reference checks")
        entry["verification"] = "passed"
    except (Exception, KeyboardInterrupt):
        entry["verification"] = "failed"
        raise
    finally:
        journal.save()
