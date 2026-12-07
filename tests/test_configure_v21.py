from dataclasses import replace
import json

import numpy as np
import rasterio
from rasterio.transform import from_origin

from conftest import FakeS3Client
from storage_benchmark import cli
from storage_benchmark.cog_gdal import run_cog_workloads
from storage_benchmark.cog_validation import available_linux_memory, describe_cog, validate_cog
from storage_benchmark.config import load_config, write_config
from storage_benchmark.configure_v21 import SAMPLE_IDS, prepare_profiles
from storage_benchmark.pairing import validate_pairs
from storage_benchmark.reporting import load_run_result


def test_generated_profiles_run_through_existing_cli(tmp_path, monkeypatch):
    reference = tmp_path / "sample.tif"
    with rasterio.open(reference, "w", driver="GTiff", width=104, height=104, count=1,
                       dtype="uint16", crs="EPSG:3857", transform=from_origin(1, 2, 1, 1)) as image:
        image.write(np.arange(104**2, dtype=np.uint16).reshape(104, 104), 1)
    identity = describe_cog(reference)
    manifests = tmp_path / "samples"
    for sample_id in SAMPLE_IDS:
        directory = manifests / sample_id
        directory.mkdir(parents=True)
        manifest = {**identity, "sample_id": sample_id, "path": str(reference),
                    "cog_validation": {"status": "passed"}}
        if sample_id == "S09":
            manifest.update(width=40173, height=40111, size_bytes=15_201_639_618,
                            dtypes=["uint16"] * 4)
        (directory / "manifest.json").write_text(json.dumps(manifest))

    output = tmp_path / "profiles"
    plan = prepare_profiles(manifests, output)
    assert len(list(output.glob("*.toml"))) == 36
    assert plan["formal_pair_order"] == (("rep", "ec"), ("ec", "rep"), ("rep", "ec"), ("ec", "rep"))
    heavy = plan["samples"][-1]
    assert heavy["fullread_decoded_bytes"] == 3_222_758_406
    assert heavy["upload"] == {"method": "multipart", "part_size": 67_108_864,
                               "part_count": 227, "concurrency": 1}

    monkeypatch.delenv("S3_BUCKET", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://rgw.test")
    monkeypatch.setenv("S3_REGION", "test")
    monkeypatch.setenv("S3_USE_SSL", "false")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "fake-access")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "fake-secret")
    small = plan["samples"][0]
    assert small["window_size"] == [64, 64]
    assert small["upload"] == {"method": "single_put"}

    def fake_client(settings):
        client = FakeS3Client()
        client.bucket = settings.bucket
        client.objects[small["cog_key"]] = reference.read_bytes()
        client.connection_options = lambda: {
            "connect_timeout": 60, "read_timeout": 60, "retries": {},
            "signature_version": "s3v4", "addressing_style": "path",
        }
        return client

    def open_local(*args):
        return rasterio.open(reference)

    monkeypatch.setattr(cli, "BotoS3Client", fake_client)
    monkeypatch.setattr(cli, "run_cog_workloads",
                        lambda *args, **kwargs: run_cog_workloads(*args, opener=open_local, **kwargs))
    monkeypatch.setattr(cli, "validate_cog",
                        lambda *args: validate_cog(*args, opener=open_local))
    for kind in ("io", "cog"):
        runs = []
        for side in ("rep", "ec"):
            profile = output / small["experiments"][kind]["profiles"][side]["path"]
            config = load_config(profile)
            assert cli.main(["run", "-c", str(profile), "--pair-index", "4"]) == 0
            directory, = (config.run.output_dir / kind).iterdir()
            runs.append(load_run_result(directory))
        pair, = validate_pairs(runs)["pairs"]
        assert pair["status"] == "valid" and pair["pair_index"] == 4, pair
        if kind == "cog":
            for operation in ("randomwindow", "tilewindow"):
                windows = [json.loads(s["details"])["window"]
                           for s in runs[0].samples if s["operation"] == operation]
                assert len({(w["col_off"], w["row_off"]) for w in windows}) == 4
            # Metadata fallback and four actual windows per access type were all checked.
            assert runs[0].metadata["dataset_manifest"][0]["pixel_checks"] == 9

    profile = output / heavy["experiments"]["cog"]["profiles"]["rep"]["path"]
    config = load_config(profile)
    assert cli.main(["run", "-c", str(profile)]) == 2  # Wrong local reference length.
    write_config(profile, replace(config, cog_reference=replace(
        config.cog_reference, size_bytes=identity["size_bytes"],
    )))
    monkeypatch.setattr(cli, "describe_cog", lambda path: {
        **identity, "width": 40173, "height": 40111, "dtypes": ["uint16"] * 4,
    })
    monkeypatch.setattr(cli, "available_linux_memory", lambda: 4 * 1024**3)
    def unexpected_client(settings):
        raise AssertionError("must stop before S3")

    monkeypatch.setattr(cli, "BotoS3Client", unexpected_client)
    assert cli.main(["run", "-c", str(profile)]) == 1
    directory, = (config.run.output_dir / "cog").iterdir()
    failed = load_run_result(directory)
    assert failed.metadata["error"]["step"] == "cog_memory_preflight"
    assert failed.metadata["cog_memory_preflight"]["minimum_available_bytes"] > 4 * 1024**3
    assert not failed.samples


def test_linux_memory_accounts_for_parent_cgroup_headroom(tmp_path):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "meminfo").write_text("MemAvailable: 8388608 kB\n")
    (proc / "self/cgroup").write_text("0::/user.slice/session.scope\n")
    cgroup = tmp_path / "cgroup"
    slice_dir = cgroup / "user.slice"
    session = slice_dir / "session.scope"
    session.mkdir(parents=True)
    (session / "memory.max").write_text("max\n")
    (slice_dir / "memory.max").write_text("8589934592\n")
    (slice_dir / "memory.current").write_text("3221225472\n")
    assert available_linux_memory(proc, cgroup) == 5 * 1024**3
