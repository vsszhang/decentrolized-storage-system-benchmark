"""Run or resume the frozen v2.1 formal matrix on s3node1."""

import argparse
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from storage_benchmark.cog_validation import _hash_stream, available_linux_memory
from storage_benchmark.config import S3Settings, effective_config, load_config, write_config
from storage_benchmark.configure_v21 import PAIR_ORDER, SAMPLE_IDS, TARGETS, sample_profiles
from storage_benchmark.io_basic import _measure_upload, content_identity
from storage_benchmark.pairing import validate_pairs
from storage_benchmark.preflight_v21 import verify_io_cleanup
from storage_benchmark.reporting import load_run_result
from storage_benchmark.run_state import RunJournal, _environment, object_prefix
from storage_benchmark.s3_check import CheckFailure, verify_object_absent
from storage_benchmark.s3_client import BotoS3Client


PLAN_SHA = "9d0d5f066dab3f894468d24ec1c33d8ce9a8fc0524e1137a32c7321d7475502a"
CODE_SHA = "48d571232a0201373c80ece3f0cff6be5c2c6d67bcf9feed7270078996a34c03"
VERSIONS = {"boto3": "1.43.9", "botocore": "1.43.9", "rasterio": "1.5.0", "gdal": "3.12.1"}
CLIENT_OPTIONS = {"connect_timeout": 60, "read_timeout": 60, "retries": {"mode": "legacy"},
                  "signature_version": "s3v4", "addressing_style": "path"}


def now():
    return datetime.now(UTC).isoformat()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, data):
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def safe_error(error):
    # SDK messages may contain signed requests. Preserve service codes and local diagnostics.
    if hasattr(error, "response"):
        return error.response.get("Error", {}).get("Code", type(error).__name__)
    return str(error) if type(error) in (ValueError, RuntimeError) else type(error).__name__


def build_profiles(plan, samples_dir, batch_id):
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if digest != PLAN_SHA:
        raise ValueError("The input plan differs from the T21-04 frozen plan")
    profiles = {}
    for sample in plan["samples"]:
        sid = sample["sample_id"]
        record, candidates = sample_profiles(sid, read(samples_dir / sid / "manifest.json"), Path("unused"))
        if record != sample:
            raise ValueError(f"{sid} manifest differs from the frozen plan")
        key = f"benchmark-inputs/v2.1/formal/{batch_id}/{sid}/{sample['sha256']}.tif"
        for kind, experiment in sample["experiments"].items():
            for side, profile in experiment["profiles"].items():
                config = candidates[profile["path"]]
                config = replace(config, experiment=replace(config.experiment, experiment_id=experiment["formal_id"]),
                                 run=replace(config.run, name=f"{experiment['formal_id']}-{side}"))
                if kind == "cog":
                    config = replace(config, cog_workloads=[replace(w, object_key=key) for w in config.cog_workloads])
                profiles[sid, kind, side] = config
    return profiles


def client_environment(profiles):
    settings = {side: S3Settings.from_config_and_env(profiles["S01", "io", side].s3) for side in TARGETS}
    environment = _environment(settings["rep"])
    checks = {"hostname": "s3node1", "python": "3.12.13", "versions": VERSIONS, "git_dirty": False,
              "code_sha256": CODE_SHA, "endpoint_url": "http://192.168.20.59", "region": "eu-north-1",
              "use_ssl": False}
    differences = [name for name, expected in checks.items() if environment.get(name) != expected]
    extra_vars = ("S3_BUCKET", "AWS_RETRY_MODE", "AWS_MAX_ATTEMPTS", "CPL_DEBUG", "CPL_CURL_VERBOSE")
    if differences or any(value is not None for value in environment["gdal_cache_options"].values()) or any(
        name in os.environ for name in extra_vars
    ):
        raise ValueError(f"Client environment differs from freeze: {', '.join(differences) or 'environment overrides'}")
    clients = {side: BotoS3Client(setting) for side, setting in settings.items()}
    if any(client.bucket != TARGETS[side][0] or client.connection_options() != CLIENT_OPTIONS
           for side, client in clients.items()):
        raise ValueError("Bucket or S3 client options differ from the freeze")
    environment["client_options"] = CLIENT_OPTIONS
    environment["runner_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return environment, settings, clients


def absent(client, key):
    try:
        verify_object_absent(client, key)
    except CheckFailure as error:
        if error.code != "deleted_object_still_present":
            raise
        return False
    return True


def dispose(client, directory, owns):
    objects = directory / "created_objects.json"
    receipt = directory / "disposal.json"
    if receipt.exists():
        previous = read(receipt)
        if previous["status"] == "passed":
            return
        receipt.replace(directory / f"disposal-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.json")
    items = read(objects) if objects.exists() else []
    result = {"status": "running", "objects": [], "started_at_utc": now()}
    save(receipt, result)
    try:
        for item in items:
            key = item["key"]
            if not owns(key) or item["bucket"] != client.bucket:
                raise ValueError("Object journal does not belong to this run")
            entry = {"bucket": client.bucket, "key": key, "aborts": []}
            result["objects"].append(entry)
            save(receipt, result)
            if item.get("multipart_status") in {"initiating", "uploading", "completing"}:
                upload_id = item.get("upload_id")
                upload_ids = [upload_id] if upload_id else []
                if not upload_ids:
                    # A lost create response has no recorded ID. Probe only this owned key.
                    pages = client._client.get_paginator("list_multipart_uploads").paginate(
                        Bucket=client.bucket, Prefix=key,
                    )
                    upload_ids = [upload["UploadId"] for page in pages for upload in page.get("Uploads", [])
                                  if upload["Key"] == key]
                for operation in upload_ids:
                    disposition = client.abort_multipart_upload(key, operation)
                    entry["aborts"].append({"upload_id": operation, "status": disposition})
                    save(receipt, result)
            if not absent(client, key):
                client.delete_object(key)
                verify_object_absent(client, key)
            entry["absent"] = True
            save(receipt, result)
    except (Exception, KeyboardInterrupt) as error:
        result.update(status="failed", error=safe_error(error), ended_at_utc=now())
        save(receipt, result)
        raise
    result.update(status="passed", ended_at_utc=now())
    save(receipt, result)


def remote_digest(client, key, reference):
    with closing(client.get_object_stream(key)) as stream:
        digest, size = _hash_stream(stream)
    if (digest, size) != (reference.sha256, reference.size_bytes):
        raise ValueError("COG object does not match the frozen digest and byte count")
    return {"key": key, "sha256": digest, "size_bytes": size, "verified_at_utc": now()}


def stage_reference(directory, config, upload, settings, client, key):
    directory.mkdir(parents=True, exist_ok=True)
    stages = sorted(directory.glob("stage-*"))
    previous = stages[-1] if stages else None
    reference = config.cog_reference
    if previous and (previous / "ready.json").exists() and not (previous / "disposal.json").exists():
        owned, = read(previous / "created_objects.json")
        if (owned["bucket"], owned["key"]) != (client.bucket, key):
            raise ValueError("Reference journal does not identify the expected owned object")
        if not absent(client, key):
            try:
                save(directory / "revalidation.json", remote_digest(client, key, reference))
            except ValueError as error:
                save(previous / "revalidation-failed.json", {"error": str(error), "at_utc": now()})
            else:
                return
    if previous:
        dispose(client, previous, lambda candidate: candidate == key)
    if not absent(client, key):
        raise ValueError("Formal reference key is occupied without a recoverable ownership record")
    stage = directory / f"stage-{len(stages) + 1:03d}"
    journal = RunJournal(stage, effective_config(config, settings), settings, "reference")
    journal.prefix = key.rsplit("/", 1)[0]
    try:
        journal.step = "reference_upload"
        with reference.path.open("rb") as source:
            _measure_upload(upload, client, key, source, journal=journal,
                            identity=content_identity(upload, 0, config.run.seed))
        journal.step = "reference_readback"
        save(stage / "ready.json", remote_digest(client, key, reference))
        journal.finish("completed")
    except (Exception, KeyboardInterrupt) as error:
        journal.finish("failed", error)
        dispose(client, stage, lambda candidate: candidate == key)
        raise


def run_side(config, directory, kind, lock_fd):
    directory.mkdir()
    profile = directory / "profile.toml"
    config = replace(config, run=replace(config.run, output_dir=directory))
    write_config(profile, config)
    if load_config(profile) != config:
        raise ValueError("Formal profile did not round-trip")
    with (directory / "console.log").open("w", encoding="utf-8") as log:
        process = subprocess.run(
            ["/usr/bin/time", "-v", "-o", str(directory / "resource.txt"), sys.executable,
             "-m", "storage_benchmark.cli", "run", "-c", str(profile)],
            stdout=log, stderr=subprocess.STDOUT, env={**os.environ, "LC_ALL": "C"}, pass_fds=(lock_fd,),
        )
    if process.returncode:
        raise RuntimeError(f"Benchmark exited {process.returncode}. See {directory / 'console.log'}")
    result, = (directory / kind).iterdir()
    return load_run_result(result)


def verify_order(runs, number, sides):
    if (len(runs) != 2 or [run.metadata["bucket"] for run in runs] != [TARGETS[side][0] for side in sides]
            or any(run.metadata["pair_index"] != number for run in runs)
            or runs[0].metadata["ended_at"] > runs[1].metadata["started_at"]):
        raise ValueError(f"Pair {number} does not match the frozen execution order")


def prior_runs(attempt, number, sides):
    record = read(attempt / "attempt.json")
    if record["actual_order"] != list(sides):
        raise ValueError(f"Recorded side order differs from the freeze: {attempt}")
    runs = [load_run_result(attempt / path) for path in record["runs"]]
    verify_order(runs, number, sides)
    return runs


def execute_direction(directory, kind, configs, clients, lock_fd):
    valid = []
    for number, sides in enumerate(PAIR_ORDER, 1):
        pair_dir = directory / f"p{number:02d}"
        pair_dir.mkdir(parents=True, exist_ok=True)
        attempts = sorted(pair_dir.glob("attempt-*"))
        last = attempts[-1] if attempts else None
        if last and (last / "attempt.json").exists():
            previous = read(last / "attempt.json")
            if previous["status"] == "passed":
                valid.extend(prior_runs(last, number, sides))
                continue
            if previous["status"] == "running":
                previous.update(status="interrupted", error="run stopped before pair acceptance", ended_at_utc=now())
                previous["run_artifacts"] = [str(p.parent.relative_to(last))
                                             for p in sorted(last.glob(f"*/{kind}/*/run_metadata.json"))]
                save(last / "attempt.json", previous)
        elif last:
            save(last / "attempt.json", {"status": "interrupted", "pair_index": number,
                                         "planned_order": sides, "actual_order": [], "runs": [],
                                         "error": "run stopped before starting the pair", "ended_at_utc": now()})
        if last and kind == "io":
            for side in sides:
                for run_dir in sorted((last / side / "io").glob("*")):
                    # The IO journal exists before any remote mutation is attempted.
                    if (run_dir / "created_objects.json").exists():
                        config = load_config(run_dir / "run_config.toml")
                        if config.experiment.experiment_id != configs[side].experiment.experiment_id:
                            raise ValueError("Recovery directory has a different experiment ID")
                        prefix = object_prefix(config, run_dir.name) + "/"
                        dispose(clients[side], run_dir, lambda key: key.startswith(prefix))
        attempt = pair_dir / f"attempt-{len(attempts) + 1:03d}"
        attempt.mkdir()
        record = {"status": "running", "pair_index": number, "planned_order": sides, "actual_order": [],
                  "runs": [], "replaces": last.name if last else None, "started_at_utc": now()}
        save(attempt / "attempt.json", record)
        print(f"{directory.parent.name} {kind} pair {number} {attempt.name}: {' -> '.join(sides)}", flush=True)
        runs = []
        try:
            for side in sides:
                record["actual_order"].append(side)
                save(attempt / "attempt.json", record)
                config = configs[side]
                config = replace(config, experiment=replace(config.experiment, pair_index=number))
                run = run_side(config, attempt / side, kind, lock_fd)
                if kind == "io":
                    verify_io_cleanup(run, clients[side], attempt / side)
                record["runs"].append(str(run.result_dir.relative_to(attempt)))
                save(attempt / "attempt.json", record)
                runs.append(run)
            verify_order(runs, number, sides)
            report = validate_pairs(valid + runs)
            save(attempt / "pairs.json", report)
            if (report["unpaired_runs"] or len(report["pairs"]) != number
                    or any(pair["status"] != "valid" for pair in report["pairs"])):
                raise ValueError(f"Pair validation failed. See {attempt / 'pairs.json'}")
        except (Exception, KeyboardInterrupt) as error:
            record.update(status="failed", error=safe_error(error), ended_at_utc=now())
            record["run_artifacts"] = [str(p.parent.relative_to(attempt))
                                       for p in sorted(attempt.glob(f"*/{kind}/*/run_metadata.json"))]
            save(attempt / "attempt.json", record)
            raise
        record.update(status="passed", ended_at_utc=now())
        save(attempt / "attempt.json", record)
        valid.extend(runs)
    report = validate_pairs(valid)
    if (report["unpaired_runs"] or len(report["pairs"]) != len(PAIR_ORDER)
            or any(pair["status"] != "valid" for pair in report["pairs"])):
        raise ValueError(f"Completed pair evidence cannot be validated for {directory}")
    save(directory / "pairs.json", report)
    return valid


def run_sample(sample, batch, profiles, settings, clients, lock_fd):
    sid = sample["sample_id"]
    directory = batch / sid
    directory.mkdir(exist_ok=True)
    finished = directory / "completed.json"
    if finished.exists():
        return read(finished)
    with Path(sample["path"]).open("rb") as source:
        if _hash_stream(source) != (sample["sha256"], sample["size_bytes"]):
            raise ValueError(f"{sid} local file differs from the frozen identity")
    io = {side: profiles[sid, "io", side] for side in TARGETS}
    cog = {side: profiles[sid, "cog", side] for side in TARGETS}
    key = cog["rep"].cog_workloads[0].object_key
    runs = execute_direction(directory / "io", "io", io, clients, lock_fd)
    cog_report = directory / "cog" / "pairs.json"
    if not cog_report.exists():
        minimum = sample["fullread_minimum_available_bytes"]
        available = available_linux_memory()
        save(directory / "cog-memory-before.json", {"minimum_available_bytes": minimum,
                                                    "available_bytes": available, "recorded_at_utc": now()})
        if minimum and (available is None or available < minimum):
            raise ValueError(f"{sid} has insufficient available memory for fullread")
        for side in TARGETS:
            stage_reference(directory / "reference" / side, cog[side], io[side].workloads[0],
                            settings[side], clients[side], key)
    runs.extend(execute_direction(directory / "cog", "cog", cog, clients, lock_fd))
    for side in TARGETS:
        stage = sorted((directory / "reference" / side).glob("stage-*"))[-1]
        dispose(clients[side], stage, lambda candidate: candidate == key)
    result = {"sample_id": sid, "valid_pairs": 8, "runs": [str(r.result_dir.relative_to(batch)) for r in runs],
              "timed_samples": sum(len(r.samples) for r in runs)}
    save(finished, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--through", choices=SAMPLE_IDS, default=SAMPLE_IDS[-1])
    parser.add_argument("--plan", type=Path, default=Path("results/t21-03-preflight/plan.json"))
    parser.add_argument("--sample-dir", type=Path, default=Path("results/t21-02-samples"))
    parser.add_argument("--check", action="store_true", help="validate the method and TOML without contacting S3")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", args.batch_id):
        parser.error("Invalid batch ID")
    try:
        plan = read(args.plan)
        profiles = build_profiles(plan, args.sample_dir, args.batch_id)
        if args.check:
            with TemporaryDirectory() as temporary:
                profile = Path(temporary) / "profile.toml"
                for config in profiles.values():
                    for number in range(1, 5):
                        candidate = replace(config, experiment=replace(config.experiment, pair_index=number))
                        write_config(profile, candidate)
                        if load_config(profile) != candidate:
                            raise ValueError("Formal profile did not round-trip")
            print("Frozen plan and 144 run configurations passed offline validation.")
            return 0
        if sys.platform != "linux" or not Path("/usr/bin/time").is_file():
            raise ValueError("Formal execution requires GNU time on the Linux experiment VPS")
        environment, settings, clients = client_environment(profiles)
        root = Path("results/v2.1-formal").resolve()
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Another formal batch is already running on this client") from None
            batch = root / args.batch_id
            batch.mkdir(exist_ok=True)
            execute_batch(args, batch, environment, plan, profiles, settings, clients, lock.fileno())
    except (Exception, KeyboardInterrupt) as error:
        parser.exit(1, f"Formal execution stopped: {safe_error(error)}\n")
    return 0


def execute_batch(args, batch, environment, plan, profiles, settings, clients, lock_fd):
    lock_record = batch / "environment.json"
    if lock_record.exists() and read(lock_record) != environment:
        raise ValueError("Client or runner changed relative to this batch")
    save(lock_record, environment)
    save(batch / "plan.json", plan)
    path = batch / "summary.json"
    completed = [read(batch / sid / "completed.json") for sid in SAMPLE_IDS
                 if (batch / sid / "completed.json").exists()]
    summary = {"phase": "formal", "batch_id": args.batch_id, "status": "running",
               "current_sample": None, "completed": completed}
    save(path, summary)
    try:
        for sample in plan["samples"][:SAMPLE_IDS.index(args.through) + 1]:
            sid = sample["sample_id"]
            if any(value["sample_id"] == sid for value in completed):
                continue
            summary.update(current_sample=sid, updated_at_utc=now())
            save(path, summary)
            completed.append(run_sample(sample, batch, profiles, settings, clients, lock_fd))
        all_runs = [load_run_result(batch / p) for record in completed for p in record["runs"]]
        report = validate_pairs(all_runs)
        save(batch / "pairs.json", report)
        total = sum(len(run.samples) for run in all_runs)
        count = len(completed)
        if (report["unpaired_runs"] or len(report["pairs"]) != count * 8 or len(all_runs) != count * 16
                or total != count * 96 or any(pair["status"] != "valid" for pair in report["pairs"])):
            raise ValueError("The formal matrix does not match the frozen method")
    except (Exception, KeyboardInterrupt) as error:
        summary.update(status="failed", error=safe_error(error), updated_at_utc=now())
        save(path, summary)
        raise
    status = "passed" if count == len(SAMPLE_IDS) else "partial"
    summary.update(status=status, current_sample=None, updated_at_utc=now(),
                   valid_pairs=len(report["pairs"]), runs=len(all_runs), timed_samples=total)
    save(path, summary)
    print(f"{status}: {len(report['pairs'])} valid pairs, {len(all_runs)} runs, {total} samples. {batch}")


if __name__ == "__main__":
    raise SystemExit(main())
