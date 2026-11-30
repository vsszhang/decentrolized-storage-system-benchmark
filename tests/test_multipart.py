from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest
from botocore.exceptions import ReadTimeoutError
from botocore.stub import ANY, Stubber

from storage_benchmark import cli
from storage_benchmark.config import S3Settings, load_config
from storage_benchmark.io_basic import DeterministicBytesStream, content_identity, content_stream
from storage_benchmark.pairing import validate_pairs
from storage_benchmark.reporting import load_run_result
from storage_benchmark.s3_client import BotoS3Client

MIB = 1024**2
PART_SIZE = 5 * MIB
CHUNK_SIZE = 64 * 1024
TAIL_SIZE = 13
SIZE = PART_SIZE + TAIL_SIZE
BUCKET = "zhang-rep"
KEY = "benchmark/multipart-test/local-run/pilot/write/000000.bin"
UPLOAD_ID = "test-upload"
OBJECT = {"Bucket": BUCKET, "Key": KEY}
UPLOAD = {**OBJECT, "UploadId": UPLOAD_ID}


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    profile = tmp_path / "profile.toml"
    output = tmp_path / "io" / "local-run"
    monkeypatch.setattr(cli, "_create_output_dir", lambda root, kind: output)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://rgw.example.test")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    monkeypatch.setenv("S3_USE_SSL", "false")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "stub-access")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "stub-secret")
    monkeypatch.delenv("S3_BUCKET", raising=False)
    profile.write_text(f'''
[s3]
bucket = "{BUCKET}"
[run]
cleanup = true
[experiment]
experiment_id = "multipart-test"
backend = "ceph"
storage_policy = "rep3"
[[workloads]]
name = "write"
operation = "seqwrite"
object_size = {SIZE}
key_prefix = "pilot"
chunk_size = {CHUNK_SIZE}
multipart = {{ threshold = "5MiB", part_size = "5MiB", concurrency = 1 }}
[[workloads]]
name = "read"
operation = "seqread"
object_size = {SIZE}
chunk_size = {CHUNK_SIZE}
source_workload = "write"
''')
    settings = S3Settings.from_config_and_env(load_config(profile).s3)
    client = BotoS3Client(settings)
    monkeypatch.setattr(cli, "BotoS3Client", lambda settings: client)
    with Stubber(client._multipart_initiator) as create, Stubber(client._client) as transfer:
        yield profile, output, client, create, transfer
        create.assert_no_pending_responses()
        transfer.assert_no_pending_responses()


def _created_object(output):
    item, = json.loads((output / "created_objects.json").read_text())
    return item


def _create_upload(create):
    create.add_response("create_multipart_upload", {"UploadId": UPLOAD_ID}, OBJECT)


def _part_request(number, size, body=ANY):
    return {**UPLOAD, "PartNumber": number, "Body": body, "ContentLength": size}


def _complete_request(part_count):
    return {**UPLOAD, "MultipartUpload": {"Parts": [
        {"PartNumber": index, "ETag": f'"{index}"'} for index in range(1, part_count + 1)
    ]}}


@pytest.mark.parametrize("size", [TAIL_SIZE, PART_SIZE, SIZE], ids=["single-put", "threshold", "two-parts"])
def test_upload_streams_parts_then_reads_and_verifies(pilot, monkeypatch, size):
    profile, output, client, create, transfer = pilot
    profile.write_text(profile.read_text().replace(f"object_size = {SIZE}", f"object_size = {size}"))
    workload = load_config(profile).workloads[0]
    data = content_stream(content_identity(workload, 0, 42)).read(size)

    class BoundedDownload(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= CHUNK_SIZE
            return super().read(size)

    if size < PART_SIZE:
        transfer.add_response("put_object", {}, {**OBJECT, "Body": ANY, "ContentLength": size})
    else:
        assert client._multipart_initiator.meta.config.retries["total_max_attempts"] == 1
        _create_upload(create)
        lengths = []
        original_read = DeterministicBytesStream.read

        def bounded_source_read(self, size=-1):
            assert 0 < size <= PART_SIZE
            lengths.append(size)
            return original_read(self, size)

        monkeypatch.setattr(DeterministicBytesStream, "read", bounded_source_read)
        original_upload = client.upload_part

        def upload_after_journaling(key, upload_id, part_number, body):
            item = _created_object(output)
            assert (item["key"], item["upload_id"], item["multipart_status"]) == (KEY, UPLOAD_ID, "uploading")
            return original_upload(key, upload_id, part_number, body)

        monkeypatch.setattr(client, "upload_part", upload_after_journaling)
        transfer.add_response("upload_part", {"ETag": '"1"'}, _part_request(1, PART_SIZE, data[:PART_SIZE]))
        if size > PART_SIZE:
            transfer.add_response("upload_part", {"ETag": '"2"'}, _part_request(2, TAIL_SIZE, data[PART_SIZE:]))
        transfer.add_response("complete_multipart_upload", {}, _complete_request(1 if size == PART_SIZE else 2))

    downloads = [BoundedDownload(data), BoundedDownload(data)]
    for stream in downloads:
        transfer.add_response("get_object", {"Body": stream}, OBJECT)
    transfer.add_response("delete_object", {}, OBJECT)

    assert cli.run(profile, pair_index=2) == 0
    assert all(stream.closed for stream in downloads)
    run = load_run_result(output)
    assert run.metadata["cleanup_status"] == "completed"
    assert run.metadata["pair_index"] == 2
    verification, = run.metadata["io_verification"]
    assert (verification["status"], verification["bytes_checked"], verification["sha256"]) == (
        "passed", size, hashlib.sha256(data).hexdigest())
    assert [row["operation"] for row in run.samples] == ["seqwrite", "seqread"]
    details = json.loads(run.samples[0]["details"])
    item = _created_object(output)
    assert item["state"] == "deleted"
    if size < PART_SIZE:
        assert details["upload"] == {"method": "single_put"}
        assert item["upload_id"] is None
    else:
        parts = [PART_SIZE] if size == PART_SIZE else [PART_SIZE, TAIL_SIZE]
        assert lengths[:len(parts)] == parts
        assert details["upload"] == {
            "method": "multipart", "part_size": PART_SIZE, "part_count": len(parts), "concurrency": 1,
        }
        assert (item["upload_id"], item["multipart_status"]) == (UPLOAD_ID, "completed")
    assert load_config(output / "run_config.toml").workloads[0].multipart == workload.multipart

    reasons = validate_pairs([run])["pairs"][0]["reasons"]
    assert reasons == ["expected_one_rep3_and_one_ec4_2"]
    del details["upload"]
    run.samples[0]["details"] = json.dumps(details)
    assert "local-run:sample_upload_settings_mismatch" in validate_pairs([run])["pairs"][0]["reasons"]


@pytest.mark.parametrize("scenario", ["abort", "abort-denied", "complete-timeout", "create-timeout", "keep"])
def test_failed_multipart_records_owned_upload_and_cleanup(pilot, monkeypatch, scenario):
    profile, output, client, create, transfer = pilot
    expected_step = "multipart_part:2"

    def timeout(**kwargs):
        raise ReadTimeoutError(endpoint_url="http://rgw.example.test")

    if scenario == "create-timeout":
        expected_step = "multipart_create"
        monkeypatch.setattr(client._multipart_initiator, "create_multipart_upload", timeout)
    else:
        _create_upload(create)
        transfer.add_response("upload_part", {"ETag": '"1"'}, _part_request(1, PART_SIZE))
        if scenario == "complete-timeout":
            expected_step = "multipart_complete"
            transfer.add_response("upload_part", {"ETag": '"2"'}, _part_request(2, TAIL_SIZE))

            def complete_timeout(**kwargs):
                assert kwargs == _complete_request(2)
                timeout()

            monkeypatch.setattr(client._client, "complete_multipart_upload", complete_timeout)
            transfer.add_client_error("abort_multipart_upload", "NoSuchUpload", http_status_code=404,
                                      expected_params=UPLOAD)
            transfer.add_response("delete_object", {}, OBJECT)
        else:
            transfer.add_client_error("upload_part", "InternalError", http_status_code=500,
                                      expected_params=_part_request(2, TAIL_SIZE))
            if scenario == "keep":
                profile.write_text(profile.read_text().replace("cleanup = true", "cleanup = false"))
            elif scenario == "abort-denied":
                transfer.add_client_error("abort_multipart_upload", "AccessDenied", http_status_code=403,
                                          expected_params=UPLOAD)
            else:
                transfer.add_response("abort_multipart_upload", {}, UPLOAD)
                transfer.add_response("delete_object", {}, OBJECT)

    assert cli.run(profile) == 1
    run = load_run_result(output)
    assert run.metadata["status"] == "failed"
    assert run.metadata["error"]["step"] == f"seqwrite:write:{expected_step}"
    assert run.samples == []
    item = _created_object(output)
    assert item["key"] == KEY and item["bucket"] == BUCKET
    assert item["upload_id"] == (None if scenario == "create-timeout" else UPLOAD_ID)
    expected = {
        "abort": ("deleted", "aborted", "completed"),
        "abort-denied": ("abort_failed", "failed", "failed"),
        "complete-timeout": ("deleted", "not_found", "completed"),
        "create-timeout": ("abort_failed", "unknown_upload_id", "failed"),
        "keep": ("upload_uncertain", None, "not_requested"),
    }
    assert (item["state"], item.get("multipart_abort"), run.metadata["cleanup_status"]) == expected[scenario]
    if scenario in {"abort-denied", "create-timeout"}:
        error, = run.metadata["cleanup_errors"]
        assert error["step"] == "abort_multipart"
    if scenario == "abort-denied":
        assert run.metadata["error"]["code"] == "InternalError"
        assert error["code"] == "AccessDenied"


@pytest.mark.parametrize(("original", "replacement", "error"), [
    ("concurrency = 1", "concurrency = 2", "concurrency must be 1"),
    ('threshold = "5MiB"', 'threshold = "6GiB"', "threshold must be positive and at most"),
    ('part_size = "5MiB"', 'part_size = "4MiB"', "part_size must be between"),
    (f"object_size = {SIZE}", 'object_size = "50GiB"', "exceed 10000 parts"),
])
def test_invalid_multipart_settings_rejected(pilot, original, replacement, error):
    profile, *_ = pilot
    profile.write_text(profile.read_text().replace(original, replacement))
    with pytest.raises(ValueError, match=error):
        load_config(profile)


def test_pilot_profiles_have_equal_10gib_methods():
    configs = Path(__file__).resolve().parents[1] / "configs"
    rep, ec = (load_config(configs / f"ceph-{policy}-io-10gib-pilot.toml") for policy in ("rep", "ec"))
    assert (rep.s3.bucket, ec.s3.bucket) == ("zhang-rep", "zhang-ec")
    assert (rep.experiment.storage_policy, ec.experiment.storage_policy) == ("rep3", "ec4_2")
    assert rep.experiment.experiment_id == ec.experiment.experiment_id
    assert rep.experiment.pair_index == ec.experiment.pair_index == 1
    assert rep.run.cleanup and ec.run.cleanup and rep.run.repeats == ec.run.repeats == 1
    assert rep.run.seed == ec.run.seed
    assert rep.workloads == ec.workloads
    write, read = rep.workloads
    assert read.source_workload == write.name
    assert write.object_size == read.object_size == 10 * 1024**3
    assert write.chunk_size == read.chunk_size == 8 * MIB
    assert write.multipart.threshold == 64 * MIB
    assert write.multipart.upload_details(write.object_size) == {
        "method": "multipart", "part_size": 64 * MIB, "part_count": 160, "concurrency": 1,
    }


@pytest.mark.parametrize("case", ["match", "wrong_sha256", "wrong_size"])
def test_local_file_multipart_and_reference_verification(pilot, tmp_path, case):
    profile, output, _, create, transfer = pilot
    source = tmp_path / "source.tif"
    data = b"\xa7" * PART_SIZE + bytes(range(TAIL_SIZE))
    source.write_bytes(data if case != "wrong_size" else data[:-1])
    digest = hashlib.sha256(data).hexdigest()
    reference = "0" * 64 if case == "wrong_sha256" else digest
    profile.write_text(profile.read_text().replace(
        "multipart =", f"source_file = {json.dumps(str(source))}\nsource_sha256 = \"{reference}\"\nmultipart =",
    ))

    if case == "wrong_size":
        assert cli.run(profile) == 1
        run = load_run_result(output)
        assert run.samples == []
        assert json.loads((output / "created_objects.json").read_text()) == []
        assert run.metadata["error"]["step"] == "seqwrite:write"
        return

    _create_upload(create)
    transfer.add_response("upload_part", {"ETag": '"1"'}, _part_request(1, PART_SIZE, data[:PART_SIZE]))
    transfer.add_response("upload_part", {"ETag": '"2"'}, _part_request(2, TAIL_SIZE, data[PART_SIZE:]))
    transfer.add_response("complete_multipart_upload", {}, _complete_request(2))
    for _ in range(2):
        transfer.add_response("get_object", {"Body": io.BytesIO(data)}, OBJECT)
    transfer.add_response("delete_object", {}, OBJECT)

    assert cli.run(profile) == (0 if case == "match" else 1)
    run = load_run_result(output)
    assert source.read_bytes() == data
    assert run.config["workloads"][0]["source_file"] == str(source)
    assert run.config["workloads"][0]["source_sha256"] == reference
    assert {entry["kind"] for entry in run.metadata["dataset_manifest"]} == {"file_io"}
    assert run.metadata["cleanup_status"] == "completed"
    assert _created_object(output)["state"] == "deleted"
    assert [row["operation"] for row in run.samples] == ["seqwrite", "seqread"]
    verification, = run.metadata["io_verification"]
    assert (verification["coverage"], verification["bytes_checked"], verification["sha256"]) == (
        "full_object", SIZE, digest,
    )
    if case == "wrong_sha256":
        assert (verification["status"], verification["error"]) == ("failed", "sha256_mismatch")
        return

    assert verification["status"] == "passed"
    assert validate_pairs([run])["pairs"][0]["reasons"] == ["expected_one_rep3_and_one_ec4_2"]
    run.samples[-1]["object_key"] = "unverified-object"
    verification["sha256"] = "0" * 64
    reasons = validate_pairs([run])["pairs"][0]["reasons"]
    assert "local-run:sample_file_identity_mismatch" in reasons
    assert "local-run:io_content_not_verified" in reasons
