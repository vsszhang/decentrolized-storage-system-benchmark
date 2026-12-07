from dataclasses import replace
import json

from botocore.exceptions import ClientError
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from conftest import FakeS3Client
from storage_benchmark import cli, preflight_v21
from storage_benchmark.cog_gdal import run_cog_workloads
from storage_benchmark.cog_validation import describe_cog, validate_cog
from storage_benchmark.config import load_config, write_config
from storage_benchmark.configure_v21 import sample_profiles
from storage_benchmark.reporting import load_run_result
from storage_benchmark.s3_check import CheckFailure


class PreflightClient(FakeS3Client):
    def head_object(self, key):
        if key not in self.objects:
            raise ClientError({"Error": {"Code": "404"},
                               "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        return {"ContentLength": len(self.objects[key])}

    def connection_options(self):
        return {"connect_timeout": 60, "read_timeout": 60, "retries": {},
                "signature_version": "s3v4", "addressing_style": "path"}


def test_preflight_stages_verifies_and_disposes_only_owned_objects(tmp_path, monkeypatch):
    source = tmp_path / "sample.tif"
    with rasterio.open(source, "w", driver="GTiff", width=40, height=40, count=1,
                       dtype="uint16", crs="EPSG:3857", transform=from_origin(10, 20, 1, 1)) as dataset:
        dataset.write(np.arange(1600, dtype=np.uint16).reshape(40, 40), 1)
    manifest = {**describe_cog(source), "sample_id": "S01", "path": str(source),
                "cog_validation": {"status": "passed"}}
    plan, profiles = sample_profiles("S01", manifest, tmp_path)
    for filename, config in profiles.items():
        write_config(tmp_path / filename, config)

    monkeypatch.delenv("S3_BUCKET", raising=False)
    for name, value in {"S3_ENDPOINT_URL": "http://rgw.test", "S3_REGION": "test",
                        "S3_USE_SSL": "false", "S3_ACCESS_KEY_ID": "test-access",
                        "S3_SECRET_ACCESS_KEY": "test-secret"}.items():
        monkeypatch.setenv(name, value)
    clients = {}
    for side in ("rep", "ec"):
        bucket = f"zhang-{side}"
        client = clients[bucket] = PreflightClient()
        client.bucket = bucket
        client.objects["unrelated/sentinel"] = b"keep"
    monkeypatch.setattr(preflight_v21, "BotoS3Client", lambda settings: clients[settings.bucket])
    monkeypatch.setattr(cli, "BotoS3Client", lambda settings: clients[settings.bucket])

    def open_local(settings, bucket, key):
        assert clients[bucket].objects[key] == source.read_bytes()
        return rasterio.open(source)

    monkeypatch.setattr(cli, "run_cog_workloads", lambda *args, **kw: run_cog_workloads(
        *args, opener=open_local, **kw,
    ))
    monkeypatch.setattr(cli, "validate_cog",
                        lambda *args: validate_cog(*args, opener=open_local))

    def run_locally(config, directory, kind):
        profile = directory / f"{kind}.toml"
        write_config(profile, replace(config, run=replace(config.run, output_dir=directory)))
        assert cli.run(profile) == 0
        run, = (directory / kind).iterdir()
        return load_run_result(run)

    monkeypatch.setattr(preflight_v21, "run_benchmark", run_locally)
    preflight_v21.run_sample(plan, tmp_path, tmp_path / "batch", "test-reference")
    pairs = json.loads((tmp_path / "batch/S01/pairs.json").read_text())["pairs"]
    assert [p["status"] for p in pairs] == ["valid", "valid"]
    for side in ("rep", "ec"):
        client = clients[f"zhang-{side}"]
        assert client.objects == {"unrelated/sentinel": b"keep"}
        stage = tmp_path / "batch/S01" / side / "reference/test-reference"
        metadata = json.loads((stage / "run_metadata.json").read_text())
        assert metadata["reference_readback"]["status"] == "passed"
        assert metadata["cleanup_status"] == "completed"
        assert any(item["step"] == "delete_verify" for item in metadata["checks"])

    cog = load_config(tmp_path / "ceph-v21-preflight-s01-cog-rep.toml")
    io = load_config(tmp_path / "ceph-v21-preflight-s01-io-rep.toml")
    settings = preflight_v21.S3Settings.from_config_and_env(cog.s3)
    client = clients[settings.bucket]
    key = f"benchmark/{cog.experiment.experiment_id}/test-reference/{manifest['sha256']}.tif"
    client.objects[key] = b"existing"
    with pytest.raises(CheckFailure, match="deleted_object_still_present"):
        with preflight_v21.reference_object(cog, settings, client, io.workloads[0],
                                            cog.cog_reference, tmp_path / "test-reference"):
            pytest.fail("An existing object must never be used as a temporary input")
    assert client.objects[key] == b"existing"
