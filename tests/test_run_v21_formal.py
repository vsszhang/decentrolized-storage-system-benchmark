from dataclasses import replace
import json
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from scripts import run_v21_formal as runner
from storage_benchmark import cli
from storage_benchmark.cog_gdal import run_cog_workloads
from storage_benchmark.cog_validation import describe_cog, validate_cog
from storage_benchmark.config import S3Settings, write_config
from storage_benchmark.configure_v21 import PAIR_ORDER, TARGETS, sample_profiles
from storage_benchmark.reporting import load_run_result
from test_preflight_v21 import PreflightClient


def test_formal_resumes_complete_pairs_and_preserves_reference_objects(tmp_path, monkeypatch):
    source = tmp_path / "source.tif"
    with rasterio.open(source, "w", driver="GTiff", width=40, height=40, count=1,
                       dtype="uint16", crs="EPSG:3857", transform=from_origin(10, 20, 1, 1)) as image:
        image.write(np.arange(1600, dtype=np.uint16).reshape(40, 40), 1)
    manifest = {**describe_cog(source), "sample_id": "S01", "path": str(source),
                "cog_validation": {"status": "passed"}}
    sample, candidates = sample_profiles("S01", manifest, tmp_path)
    actual_key = f"benchmark-inputs/v2.1/formal/test/S01/{manifest['sha256']}.tif"
    profiles = {}
    for kind, experiment in sample["experiments"].items():
        for side, profile in experiment["profiles"].items():
            base = candidates[profile["path"]]
            profiles["S01", kind, side] = replace(
                base, experiment=replace(base.experiment, experiment_id=experiment["formal_id"]),
                cog_workloads=[replace(w, object_key=actual_key) for w in base.cog_workloads],
            )
    monkeypatch.delenv("S3_BUCKET", raising=False)
    for name, value in {"S3_ENDPOINT_URL": "http://rgw.test", "S3_REGION": "test",
                        "S3_USE_SSL": "false", "S3_ACCESS_KEY_ID": "test-access",
                        "S3_SECRET_ACCESS_KEY": "test-secret"}.items():
        monkeypatch.setenv(name, value)
    clients = {side: PreflightClient() for side in TARGETS}
    settings = {}
    for side, client in clients.items():
        settings[side] = S3Settings.from_config_and_env(profiles["S01", "io", side].s3)
        client.bucket = settings[side].bucket
        client.objects["unrelated"] = b"keep"
    store = {client.bucket: client for client in clients.values()}
    monkeypatch.setattr(cli, "BotoS3Client", lambda s3: store[s3.bucket])

    def open_local(settings, bucket, key):
        assert store[bucket].objects[key] == source.read_bytes()
        return rasterio.open(source)

    monkeypatch.setattr(cli, "run_cog_workloads", lambda *args, **kw: run_cog_workloads(
        *args, opener=open_local, **kw,
    ))
    monkeypatch.setattr(cli, "validate_cog", lambda *args: validate_cog(*args, opener=open_local))
    pending_failures = {("io", 2, "rep"), ("cog", 3, "ec")}
    order = []

    def run_locally(config, directory, kind, lock_fd):
        side = directory.name
        attempt = (kind, config.experiment.pair_index, side)
        order.append(attempt)
        directory.mkdir()
        profile = directory / "profile.toml"
        write_config(profile, replace(config, run=replace(config.run, output_dir=directory)))
        client = clients[side]
        if attempt in pending_failures:
            pending_failures.remove(attempt)
            if kind == "cog":
                raise RuntimeError("simulated COG failure")
            old_delete = client.delete_object
            client.delete_object = lambda key: trigger_io_failure(client, old_delete)
        if cli.run(profile):
            raise RuntimeError("simulated IO cleanup failure")
        result, = (directory / kind).iterdir()
        return load_run_result(result)

    def trigger_io_failure(client, original):
        client.delete_object = original
        raise RuntimeError("simulated delete failure")

    monkeypatch.setattr(runner, "run_side", run_locally)
    for reason in ("simulated IO cleanup failure", "simulated COG failure"):
        with pytest.raises(RuntimeError, match=reason):
            runner.run_sample(sample, tmp_path, profiles, settings, clients, 0)
    assert all(actual_key in client.objects for client in clients.values())
    result = runner.run_sample(sample, tmp_path, profiles, settings, clients, 0)
    assert (result["valid_pairs"], len(result["runs"]), result["timed_samples"]) == (8, 16, 96)
    for kind in ("io", "cog"):
        for index, sides in enumerate(PAIR_ORDER, 1):
            attempts = sorted((tmp_path / f"S01/{kind}/p{index:02d}").glob("attempt-*"))
            latest = json.loads((attempts[-1] / "attempt.json").read_text())
            assert latest["status"] == "passed" and latest["actual_order"] == list(sides)
            if (kind, index) in {("io", 2), ("cog", 3)}:
                assert len(attempts) == 2 and latest["replaces"] == "attempt-001"
                for side in sides:
                    assert order.count((kind, index, side)) == 2
            else:
                assert len(attempts) == 1
    for client in clients.values():
        assert client.objects == {"unrelated": b"keep"}
        assert client.put_calls.count(actual_key) == 1
    assert runner.run_sample(sample, tmp_path, profiles, settings, clients, 0) == result


def test_recovery_with_unknown_upload_id_checks_only_the_owned_key(tmp_path):
    client = PreflightClient()
    key = "owned/sample"
    client.objects[key] = b"old"
    client.objects[key + "-extra"] = b"keep"
    operations = []
    client._client = SimpleNamespace(get_paginator=lambda name: SimpleNamespace(
        paginate=lambda **kwargs: [{"Uploads": [
            {"Key": key, "UploadId": "actual"}, {"Key": key + "-extra", "UploadId": "other"},
        ]}],
    ))
    client.abort_multipart_upload = lambda key, number: operations.append((key, number)) or "aborted"
    runner.save(tmp_path / "created_objects.json", [
        {"key": key, "bucket": client.bucket, "multipart_status": "initiating", "upload_id": None},
    ])
    runner.dispose(client, tmp_path, lambda candidate: candidate == key)
    assert operations == [(key, "actual")]
    assert client.objects == {key + "-extra": b"keep"}
    assert runner.read(tmp_path / "disposal.json")["status"] == "passed"
