#!/usr/bin/env python3
"""Prepare the nine v2.1 samples and emit one verified manifest record per sample."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import numpy as np
import rasterio
from rasterio.enums import MaskFlags
from rasterio.shutil import copy as copy_raster
from rasterio.windows import Window


GIB = 1024**3
SOURCE_DIGESTS = {
    "reference": "22ab9133c56496a29f9416c3d2ebb288f4441c3577ac0818c55e14eccbb7fcc5",
    "heavy1": "da6c9759a5b639df46b2ddb810a57db387558f6d82536ff85050e3aad65a7f38",
    "heavy2": "a1291a6865ec703e7ff8d5b3d8edffc563f114da35d6518f17c6734175fe7722",
}


@dataclass(frozen=True)
class Sample:
    source: str
    window: Window | None = None
    reuse_source: bool = False
    compression: str = "DEFLATE"
    overview_compression: str = "DEFLATE"


SAMPLES = {
    "S01": Sample("reference", Window(4172, 4300, 104, 104)),
    "S02": Sample("reference", Window(4112, 4240, 224, 224)),
    "S03": Sample("reference", Window(3952, 4080, 544, 544)),
    "S04": Sample("reference", Window(2976, 3104, 2496, 2496)),
    "S05": Sample("reference", Window(2048, 2176, 4352, 4352)),
    "S06": Sample("reference", reuse_source=True),
    "S07": Sample("heavy2", Window(13056, 13056, 14080, 14080),
                  compression="NONE", overview_compression="NONE"),
    "S08": Sample("heavy2", compression="NONE"),
    "S09": Sample("heavy1", compression="NONE"),
}


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_identity(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def translated_window(crop: Window, block: Window) -> Window:
    return Window(crop.col_off + block.col_off, crop.row_off + block.row_off,
                  block.width, block.height)


def write_crop(source, crop: Window, path: Path) -> None:
    profile = dict(source.meta, width=int(crop.width), height=int(crop.height),
                   transform=source.window_transform(crop), tiled=True,
                   blockxsize=256, blockysize=256, BIGTIFF="IF_SAFER")
    with rasterio.open(path, "w", **profile) as output:
        output.scales = source.scales
        output.offsets = source.offsets
        output.colorinterp = source.colorinterp
        dataset_mask = any(MaskFlags.per_dataset in flags and MaskFlags.alpha not in flags
                           for flags in source.mask_flag_enums)
        for _, block in output.block_windows(1):
            source_block = translated_window(crop, block)
            output.write(source.read(window=source_block), window=block)
            if dataset_mask:
                output.write_mask(source.dataset_mask(window=source_block), window=block)


def verify_image(source, output_path: Path, crop: Window,
                 reuse_source: bool) -> dict:
    with rasterio.open(output_path) as output:
        structure = output.tags(ns="IMAGE_STRUCTURE")
        if output.driver != "GTiff" or structure.get("LAYOUT") != "COG":
            raise ValueError("GDAL did not identify the output as a COG")
        if (
            source.crs is None or output.crs != source.crs
            or not output.transform.almost_equals(source.window_transform(crop), precision=1e-8)
            or (output.width, output.height) != (crop.width, crop.height)
            or output.dtypes != source.dtypes
            or output.colorinterp != source.colorinterp
            or output.scales != source.scales or output.offsets != source.offsets
            or not np.array_equal(np.array(output.nodatavals, dtype=float),
                                  np.array(source.nodatavals, dtype=float), equal_nan=True)
        ):
            raise ValueError("Output raster metadata differs from the source window")

        checked_windows = 0
        if not reuse_source:
            # Read aligned 1024×1024 windows so full-resolution verification stays bounded.
            for row in range(0, output.height, 1024):
                for col in range(0, output.width, 1024):
                    block = Window(col, row, min(1024, output.width - col),
                                   min(1024, output.height - row))
                    source_block = translated_window(crop, block)
                    if not np.array_equal(output.read(window=block),
                                          source.read(window=source_block), equal_nan=True):
                        raise ValueError(f"Output pixels differ at {block}")
                    if not np.array_equal(output.read_masks(window=block),
                                          source.read_masks(window=source_block)):
                        raise ValueError(f"Output validity masks differ at {block}")
                    checked_windows += 1

        return {
            "width": output.width,
            "height": output.height,
            "band_count": output.count,
            "dtypes": output.dtypes,
            "crs": output.crs.to_string(),
            "crs_wkt": output.crs.to_wkt(),
            "transform_gdal": output.transform.to_gdal(),
            "compression": structure.get("COMPRESSION", "NONE"),
            "interleave": structure.get("INTERLEAVE"),
            "block_shapes_rows_columns": output.block_shapes,
            "overview_factors_per_band": [output.overviews(band) for band in output.indexes],
            "pixel_verification": {
                "method": "same_file" if reuse_source else "exact_pixels_and_masks_all_bands",
                "checked_windows": checked_windows,
            },
        }


def validator(kind: str, python: str) -> tuple[list[str], str]:
    if kind == "gdal":
        version = subprocess.check_output([
            python, "-c", "from osgeo import gdal; print(gdal.VersionInfo('--version'))",
        ], text=True).strip()
        return [python, "-m", "osgeo_utils.samples.validate_cloud_optimized_geotiff",
                "--full-check=yes"], version
    version = subprocess.check_output([
        python, "-c", "from importlib.metadata import version; print(version('rio-cogeo'))",
    ], text=True).strip()
    return [str(Path(python).with_name("rio")), "cogeo", "validate", "--strict"], version


def prepare(sample_id: str, sample: Sample, source_path: Path, source_state: tuple[int, ...],
            root: Path, validation: tuple[list[str], str]) -> dict:
    destination = root / sample_id
    if destination.exists():
        raise FileExistsError(f"{destination} already exists. Select unfinished samples with --samples.")

    command, validator_version = validation
    print(f"{sample_id}: preparing {source_path}", file=sys.stderr, flush=True)
    with TemporaryDirectory(prefix=f".{sample_id}.", dir=root) as temporary:
        staging = Path(temporary) / sample_id
        staging.mkdir()
        output = source_path if sample.reuse_source else staging / f"{sample_id}.tif"
        options = {"BLOCKSIZE": 256, "COMPRESS": sample.compression,
                   "OVERVIEW_COMPRESS": sample.overview_compression, "RESAMPLING": "NEAREST",
                   "BIGTIFF": "YES" if sample_id == "S09" else "IF_SAFER"}
        with rasterio.open(source_path) as source:
            crop = sample.window or Window(0, 0, source.width, source.height)
            if (crop.col_off < 0 or crop.row_off < 0 or crop.width <= 0 or crop.height <= 0
                    or crop.col_off + crop.width > source.width
                    or crop.row_off + crop.height > source.height):
                raise ValueError(f"Invalid source window {crop} for {source_path}")
            if not sample.reuse_source:
                input_path = source_path
                if sample.window:
                    input_path = Path(temporary) / "crop.tif"
                    write_crop(source, crop, input_path)
                copy_raster(input_path, output, driver="COG", **options)
            details = verify_image(source, output, crop, sample.reuse_source)

        size = output.stat().st_size
        if sample_id == "S09" and size <= 10 * GIB:
            raise ValueError(f"S09 must exceed 10 GiB, output is {size} bytes")
        print(f"{sample_id}: validating COG structure and hashing {size} bytes",
              file=sys.stderr, flush=True)
        check = subprocess.run([*command, str(output)], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, check=False)
        if check.returncode:
            raise ValueError(f"COG validation failed for {sample_id}:\n{check.stdout.strip()}")
        digest = SOURCE_DIGESTS[sample.source] if sample.reuse_source else file_digest(output)
        if file_identity(source_path) != source_state:
            raise ValueError(f"{source_path} changed while making {sample_id}")

        record = {
            "sample_id": sample_id,
            "source_path": str(source_path),
            "source_sha256": SOURCE_DIGESTS[sample.source],
            "source_mode": "reuse_original" if sample.reuse_source else (
                "crop" if sample.window else "full_extent_copy"
            ),
            "source_window": dict(zip(("col_off", "row_off", "width", "height"), crop.flatten())),
            "path": str(source_path if sample.reuse_source else destination / output.name),
            "size_bytes": size,
            "sha256": digest,
            **details,
            "creation_options": None if sample.reuse_source else options,
            "rasterio_version": rasterio.__version__,
            "gdal_version": rasterio.__gdal_version__,
            "cog_validation": {"status": "passed", "command": command,
                               "version": validator_version, "output": check.stdout.strip()},
            "validated_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        (staging / "manifest.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        staging.rename(destination)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--samples", nargs="+", choices=SAMPLES, default=list(SAMPLES))
    parser.add_argument("--reference", type=Path, default=Path.home() / "medium-uint16-tile512-b04.tif")
    parser.add_argument("--heavy1", type=Path, default=Path("/data/heavy/heavy1.tif"))
    parser.add_argument("--heavy2", type=Path, default=Path("/data/heavy/heavy2.tif"))
    parser.add_argument("--validator", choices=("gdal", "rio-cogeo"), default="gdal")
    parser.add_argument("--validator-python", default="/usr/bin/python3")
    args = parser.parse_args()
    root = args.output_dir.resolve()
    source_states = {}
    try:
        validation = validator(args.validator, args.validator_python)
        root.mkdir(parents=True, exist_ok=True)
        with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True, GDAL_CACHEMAX=128 * 1024**2):
            for sample_id in dict.fromkeys(args.samples):
                sample = SAMPLES[sample_id]
                source_path = getattr(args, sample.source).resolve(strict=True)
                if (sample.source, source_path) not in source_states:
                    print(f"Verifying the source digest: {source_path}", file=sys.stderr, flush=True)
                    state = file_identity(source_path)
                    if file_digest(source_path) != SOURCE_DIGESTS[sample.source]:
                        raise ValueError(f"Source SHA-256 differs from the T21-01 record: {source_path}")
                    source_states[sample.source, source_path] = state
                record = prepare(sample_id, sample, source_path,
                                 source_states[sample.source, source_path], root, validation)
                print(json.dumps(record), flush=True)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Sample preparation stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
