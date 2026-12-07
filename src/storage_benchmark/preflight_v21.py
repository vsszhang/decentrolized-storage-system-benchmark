"""Run v2.1 functional preflight pairs and save their resource and cleanup evidence."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

from storage_benchmark.cog_validation import _hash_stream, available_linux_memory
from storage_benchmark.config import CogReferenceConfig, S3Settings, effective_config, load_config, write_config
from storage_benchmark.configure_v21 import SAMPLE_IDS, TARGETS
from storage_benchmark.io_basic import _measure_upload, content_identity
from storage_benchmark.pairing import validate_pairs
from storage_benchmark.reporting import load_run_result
from storage_benchmark.run_state import RunJournal, object_prefix
from storage_benchmark.s3_check import verify_deleted, verify_object_absent
from storage_benchmark.s3_client import BotoS3Client


def save_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def run_benchmark(config, side_dir, kind):
    profile = side_dir / f"{kind}.toml"
    write_config(profile, replace(config, run=replace(config.run, output_dir=side_dir)))
    log = side_dir / f"{kind}.log"
    with log.open("w", encoding="utf-8") as output:
        process = subprocess.run(
            ["/usr/bin/time", "-v", "-o", str(side_dir / f"{kind}.resource.txt"),
             sys.executable, "-m", "storage_benchmark.cli", "run", "-c", str(profile)],
            stdout=output, stderr=subprocess.STDOUT, env={**os.environ, "LC_ALL": "C"},
        )
    if process.returncode:
        raise RuntimeError(f"{kind} failed with exit {process.returncode}. See {log}")
    run_dir, = (side_dir / kind).iterdir()
    return load_run_result(run_dir)


def verify_io_cleanup(run, client, side_dir):
    objects = json.loads((run.result_dir / "created_objects.json").read_text())
    prefix = object_prefix(load_config(run.result_dir / "run_config.toml"), run.run_id)
    if not objects or run.metadata["cleanup_status"] != "completed":
        raise ValueError(f"IO cleanup is incomplete for {run.run_id}")
    for item in objects:
        if (item["bucket"] != client.bucket or item["state"] != "deleted"
                or not item["key"].startswith(prefix + "/")):
            raise ValueError(f"Invalid IO cleanup evidence for {run.run_id}")
        verify_object_absent(client, item["key"])
    save_json(side_dir / "io-deletion.json", {
        "status": "passed", "bucket": client.bucket, "keys": [item["key"] for item in objects],
    })


@contextmanager
def reference_object(config, settings, client, workload, reference, directory):
    journal = RunJournal(directory, config, settings, "reference")
    key = f"{journal.prefix}/{reference.sha256}.tif"
    failure = None
    try:
        journal.step = "reference_key_absent"
        verify_object_absent(client, key)
        journal.step = "reference_upload"
        with reference.path.open("rb") as source:
            _measure_upload(workload, client, key, source, journal=journal,
                            identity=content_identity(workload, 0, config.run.seed))
        journal.step = "reference_readback"
        with closing(client.get_object_stream(key)) as stream:
            digest, size = _hash_stream(stream)
        verified = (digest, size) == (reference.sha256, reference.size_bytes)
        journal.metadata["reference_readback"] = {
            "key": key, "bytes_checked": size, "sha256": digest,
            "status": "passed" if verified else "failed",
        }
        journal.save()
        if not verified:
            raise ValueError("Staged COG bytes differ from the verified sample")
        journal.step = "reference_consumer"
        yield key
    except (Exception, KeyboardInterrupt) as error:
        failure = error
        raise
    finally:
        step = journal.step
        cleanup_error = None
        if key in journal.objects:
            journal.cleanup(client)
            try:
                if journal.metadata["cleanup_status"] != "completed":
                    raise RuntimeError("Reference cleanup failed")
                verify_deleted(client, journal, key)
            except (Exception, KeyboardInterrupt) as error:
                cleanup_error = error
        if failure is not None:
            journal.step = step
        error = failure or cleanup_error
        journal.finish("failed" if error else "completed", error)
        if cleanup_error is not None and failure is None:
            raise cleanup_error


def run_sample(sample, plan_dir, batch, batch_id):
    sid = sample["sample_id"]
    sample_dir = batch / sid
    sample_dir.mkdir(parents=True)
    minimum = sample["fullread_minimum_available_bytes"]
    available = available_linux_memory()
    save_json(sample_dir / "resource-before.json", {
        "minimum_available_bytes": minimum, "available_bytes": available,
        "disk_free_bytes": shutil.disk_usage(sample_dir).free,
    })
    if minimum and (available is None or available < minimum):
        raise RuntimeError(f"{sid} lacks the estimated memory for full-band preflight")
    reference = CogReferenceConfig(Path(sample["path"]), sample["size_bytes"], sample["sha256"])
    with reference.path.open("rb") as source:
        if _hash_stream(source) != (reference.sha256, reference.size_bytes):
            raise ValueError(f"{sid} bytes differ from the T21-02 manifest")
    runs = []
    for side, (bucket, policy) in TARGETS.items():
        print(f"{sid} {side}: IO then COG", flush=True)
        directory = sample_dir / side
        directory.mkdir()
        io, cog = [load_config(plan_dir / f"ceph-v21-preflight-{sid.lower()}-{kind}-{side}.toml")
                   for kind in ("io", "cog")]
        for kind, config in (("io", io), ("cog", cog)):
            expected = f"ceph-v21-preflight-{sid.lower()}-{kind}"
            if (config.s3.bucket, config.experiment.storage_policy, config.experiment.experiment_id) != (
                bucket, policy, expected
            ):
                raise ValueError(f"Unexpected target or experiment ID for {sid} {kind} {side}")
        upload = io.workloads[0]
        if (not io.run.cleanup or cog.run.cleanup or cog.cog_reference != reference
                or (upload.source_file, upload.object_size, upload.source_sha256) != (
                    reference.path, reference.size_bytes, reference.sha256
                ) or any(w.object_key != sample["cog_key"] for w in cog.cog_workloads)):
            raise ValueError(f"Profile settings differ from the plan for {sid} {side}")
        io_settings = S3Settings.from_config_and_env(io.s3)
        cog_settings = S3Settings.from_config_and_env(cog.s3)
        effective_config(io, io_settings)
        staging = effective_config(cog, cog_settings)
        io_run = run_benchmark(io, directory, "io")
        verify_io_cleanup(io_run, BotoS3Client(io_settings), directory)
        runs.append(io_run)
        with reference_object(staging, cog_settings, BotoS3Client(cog_settings),
                              upload, reference, directory / "reference" / batch_id) as key:
            actual = replace(cog, cog_workloads=[replace(w, object_key=key) for w in cog.cog_workloads])
            runs.append(run_benchmark(actual, directory, "cog"))
    report = validate_pairs(runs)
    save_json(sample_dir / "pairs.json", report)
    if (report["unpaired_runs"] or len(report["pairs"]) != 2
            or any(pair["status"] != "valid" for pair in report["pairs"])):
        raise ValueError(f"{sid} pair verification failed. See {sample_dir / 'pairs.json'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, default=Path("results/t21-03-preflight/plan.json"))
    parser.add_argument("--samples", nargs="+", choices=SAMPLE_IDS, default=SAMPLE_IDS)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    if not Path("/usr/bin/time").is_file() or sys.platform != "linux":
        parser.exit(1, "Preflight requires Linux and /usr/bin/time.\n")
    batch = args.output_dir.resolve()
    try:
        plan = json.loads(args.plan.read_text())
        samples = {row["sample_id"]: row for row in plan["samples"]}
        if plan["phase"] != "preflight" or set(samples) != set(SAMPLE_IDS):
            raise ValueError("Expected the complete v2.1 preflight plan")
        batch.mkdir(parents=True)
        save_json(batch / "plan.json", plan)
        selected = list(dict.fromkeys(args.samples))
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Cannot initialize preflight: {error}\n")
    summary = {"phase": "preflight", "selected": selected, "passed": [], "status": "running"}
    batch_id = uuid4().hex
    for sid in selected:
        summary.update(current_sample=sid, updated_at_utc=datetime.now(UTC).isoformat())
        save_json(batch / "summary.json", summary)
        try:
            run_sample(samples[sid], args.plan.parent, batch, batch_id)
        except (Exception, KeyboardInterrupt) as error:
            summary.update(status="failed", error_type=type(error).__name__)
            save_json(batch / "summary.json", summary)
            # SDK exceptions can contain credentials or signed requests.
            detail = str(error) if type(error) in (ValueError, RuntimeError) else type(error).__name__
            parser.exit(1, f"{sid} preflight stopped. Evidence: {batch}. {detail}\n")
        summary["passed"].append(sid)
    summary.update(status="passed", current_sample=None, updated_at_utc=datetime.now(UTC).isoformat())
    save_json(batch / "summary.json", summary)
    print(f"Preflight passed for {len(selected)} samples. Evidence: {batch}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
