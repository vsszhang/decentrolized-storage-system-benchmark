import json
import sys

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window

from storage_benchmark import prepare_v21_samples as samples


@pytest.mark.parametrize("window", [None, Window(12, 12, 64, 64)])
def test_sample_verifies_pixels_and_mask_before_publishing(tmp_path, window):
    source_path = tmp_path / "source.tif"
    pixels = np.arange(128 * 128, dtype=np.uint16).reshape(128, 128)
    mask = np.full_like(pixels, 255, dtype=np.uint8)
    mask[16:24, 20:26] = 0
    transform = from_origin(300_000, 6_000_000, 10, 10)
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True):
        with rasterio.open(source_path, "w", driver="GTiff", width=128, height=128,
                           count=1, dtype="uint16", crs="EPSG:32639", transform=transform) as writer:
            writer.write(pixels, 1)
            writer.write_mask(mask)
        state = samples.file_identity(source_path)
        digest = samples.file_digest(source_path)
        recipe = samples.Sample("reference", window)
        rejecting_validator = ([sys.executable, "-c", "raise SystemExit(1)"], "test")
        with pytest.raises(ValueError, match="COG validation failed"):
            samples.prepare("S01", recipe, source_path, state, tmp_path, rejecting_validator)
        assert not (tmp_path / "S01").exists()

        accepting_validator = ([sys.executable, "-c", "raise SystemExit(0)"], "test")
        record = samples.prepare("S01", recipe, source_path, state, tmp_path, accepting_validator)
    assert samples.file_digest(source_path) == digest
    assert record["pixel_verification"]["checked_windows"] == 1
    expected_transform = rasterio.windows.transform(window, transform) if window else transform
    assert record["transform_gdal"] == expected_transform.to_gdal()
    assert json.loads((tmp_path / "S01" / "manifest.json").read_text())["sha256"] == record["sha256"]
