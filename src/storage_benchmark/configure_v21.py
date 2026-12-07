"""Generate v2.1 functional preflight profiles from the nine verified sample manifests."""

import argparse
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from storage_benchmark.cog_validation import fullread_memory
from storage_benchmark.config import (
    BenchmarkConfig, CogOperation, CogReferenceConfig, CogWorkloadConfig,
    ExperimentConfig, MultipartConfig, Operation, RunConfig, S3Config, WorkloadConfig,
    load_config, write_config,
)


SAMPLE_IDS = tuple(f"S{i:02d}" for i in range(1, 10))
TARGETS = {"rep": ("zhang-rep", "rep3"), "ec": ("zhang-ec", "ec4_2")}
BANDS = [1]
PART_SIZE = 64 * 1024**2
PAIR_ORDER = (("rep", "ec"), ("ec", "rep"), ("rep", "ec"), ("ec", "rep"))


def prepare_profiles(sample_dir: Path, output_dir: Path) -> dict:
    output_dir = output_dir.resolve()
    if output_dir.exists():
        raise FileExistsError(f"Output directory already exists: {output_dir}")
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    result = {"phase": "preflight", "formal_pair_order": PAIR_ORDER, "samples": []}

    with TemporaryDirectory(dir=output_dir.parent, prefix=".v21-config-") as temporary:
        staging = Path(temporary) / "profiles"
        staging.mkdir()
        for sample_id in SAMPLE_IDS:
            manifest = json.loads((sample_dir / sample_id / "manifest.json").read_text())
            record, profiles = sample_profiles(sample_id, manifest, output_dir / "runs")
            for name, config in profiles.items():
                path = staging / name
                write_config(path, config)
                if load_config(path) != config:
                    raise ValueError(f"Profile does not round-trip through load_config: {name}")
            result["samples"].append(record)
        (staging / "plan.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        staging.rename(output_dir)
    return result


def sample_profiles(sample_id: str, manifest: dict, run_root: Path) -> tuple[dict, dict[str, BenchmarkConfig]]:
    if manifest.get("sample_id") != sample_id or manifest.get("cog_validation", {}).get("status") != "passed":
        raise ValueError(f"{sample_id} needs its verified T21-02 manifest")
    reference = CogReferenceConfig(Path(manifest["path"]), manifest["size_bytes"], manifest["sha256"])
    if (not reference.path.is_absolute() or type(reference.size_bytes) is not int
            or reference.size_bytes <= 0 or not re.fullmatch(r"[0-9a-f]{64}", reference.sha256)):
        raise ValueError(f"Invalid sample identity for {sample_id}")
    width, height = manifest["width"], manifest["height"]
    if any(type(value) is not int or value < 2 for value in (width, height)):
        raise ValueError(f"{sample_id} needs at least two pixels per axis for multi-position windows")
    # Use the largest power of two up to 512 that fits at multiple positions on both axes.
    window = 1 << (min(512, width - 1, height - 1).bit_length() - 1)
    key = f"benchmark-inputs/v2.1/preflight/{sample_id}/{reference.sha256}.tif"
    multipart = MultipartConfig(threshold=PART_SIZE, part_size=PART_SIZE)
    io = [
        WorkloadConfig("seq-write", Operation.SEQWRITE, reference.size_bytes, multipart=multipart,
                       source_file=reference.path, source_sha256=reference.sha256),
        WorkloadConfig("seq-read", Operation.SEQREAD, reference.size_bytes, source_workload="seq-write"),
    ]
    cog = [
        CogWorkloadConfig("cog-info", CogOperation.COGINFO, key, band_indexes=BANDS),
        CogWorkloadConfig("cog-full-read", CogOperation.FULLREAD, key, band_indexes=BANDS),
        CogWorkloadConfig("cog-random-window", CogOperation.RANDOMWINDOW, key, band_indexes=BANDS,
                          window_width=window, window_height=window, iterations=4),
        CogWorkloadConfig("cog-tile-window", CogOperation.TILEWINDOW, key, band_indexes=BANDS,
                          window_width=window, window_height=window, iterations=4),
    ]
    decoded, minimum = fullread_memory(width, height, manifest["dtypes"], BANDS)
    record = {
        "sample_id": sample_id, "path": str(reference.path), "size_bytes": reference.size_bytes,
        "sha256": reference.sha256, "width": width, "height": height,
        "cog_key": key, "band_indexes": BANDS, "window_size": [window, window],
        "fullread_decoded_bytes": decoded, "fullread_minimum_available_bytes": minimum,
        "upload": multipart.upload_details(reference.size_bytes), "experiments": {},
    }
    profiles = {}
    for kind in ("io", "cog"):
        preflight_id = f"ceph-v21-preflight-{sample_id.lower()}-{kind}"
        experiment = {
            "preflight_id": preflight_id, "formal_id": f"ceph-v21-{sample_id.lower()}-{kind}",
            "profiles": {},
        }
        record["experiments"][kind] = experiment
        for side, (bucket, policy) in TARGETS.items():
            name = f"{preflight_id}-{side}"
            filename = f"{name}.toml"
            run = RunConfig(name=name, output_dir=run_root / sample_id / side, cleanup=kind == "io")
            profiles[filename] = BenchmarkConfig(
                s3=S3Config(endpoint_url="", bucket=bucket, region=""),
                run=run, experiment=ExperimentConfig(preflight_id, "ceph", policy),
                workloads=io if kind == "io" else [],
                cog_workloads=cog if kind == "cog" else [],
                cog_reference=reference if kind == "cog" else None,
            )
            experiment["profiles"][side] = {"path": filename, "bucket": bucket}
    return record, profiles


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-dir", type=Path, default=Path("results/t21-02-samples"))
    parser.add_argument("--output-dir", type=Path, default=Path("results/t21-03-preflight"))
    args = parser.parse_args()
    try:
        plan = prepare_profiles(args.sample_dir, args.output_dir)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Profile generation failed: {error}\n")
    print(f"Validated {len(plan['samples']) * 4} preflight profiles: {args.output_dir / 'plan.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
