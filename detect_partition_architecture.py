#!/usr/bin/env python3

import argparse
import json
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader


ARCH_SCRIPT = "/cvmfs/software.eessi.io/versions/2026.06/init/eessi_archdetect.sh"


# ---------------------------------------------------------
# General utilities
# ---------------------------------------------------------


def now():
    return datetime.now(timezone.utc).isoformat()


def load_json(path):
    with open(path) as f:
        return json.load(f)


def save_json(path, data):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")

    temporary.write_text(json.dumps(data, indent=2) + "\n")

    temporary.replace(path)


def read_file(path):
    path = Path(path)

    if not path.exists():
        return None

    return path.read_text(errors="replace").strip()


def read_exitcode(path):
    value = read_file(path)

    if value is None:
        return None

    try:
        return int(value)
    except ValueError:
        return None


def run(command):
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
    )


# ---------------------------------------------------------
# Configuration
# ---------------------------------------------------------


def load_site(path):
    with open(path) as f:
        return yaml.safe_load(f)


def choose_account(cluster, site):
    account = site.get("account")

    if account:
        if account not in cluster["allowed_accounts"]:
            raise ValueError(f"Account {account} is not allowed")
        return account

    candidates = [a for a in cluster["allowed_accounts"] if a != "default_no_jobs"]

    if not candidates:
        raise ValueError("No usable account found")

    return candidates[0]


def get_options(cluster, site, partition):
    config = cluster["partitions"][partition]

    return {
        "job_name": config.get("job_name", site.get("job_name", f"archdetect_{partition}")),
        "constraint": config.get("constraint", site.get("constraint")),
        "account": site["account"],
        "qos": site.get("qos", config["allowed_qos"][0]),
        "memory": site.get("memory", "2G"),
        "time": site.get("time", "00:10:00"),
        "cpus": site.get("cpus", 1),
        "nodes": site.get("nodes", 1),
        "gpu_directive": site.get("gpu_directive", "--gpus=1"),
        "environment": site.get("environment", ""),
    }


# ---------------------------------------------------------
# Hardware and constraint validation
# ---------------------------------------------------------


def has_gpu(config):
    return any(group["profile"].get("gpus_per_node", 0) > 0 for group in config["hardware"]["node_groups"])


def validate_constraint(config, constraint):
    if not constraint:
        return True

    features = {
        feature
        for group in config["hardware"]["node_groups"]
        for feature in group["profile"].get("available_features", [])
    }

    return constraint in features


# ---------------------------------------------------------
# Architecture inventory
# ---------------------------------------------------------


def detection_missing(architecture, name):
    result = architecture.get(name)

    return not (result and result.get("detected") is True and result.get("exit_code") == 0 and result.get("value"))


def get_missing(cluster):
    missing = {}

    for partition, config in cluster["partitions"].items():

        architecture = config.get("architecture", {})
        gpu = has_gpu(config)

        run_cpu = detection_missing(architecture, "cpu")
        run_gpu = gpu and detection_missing(architecture, "gpu")

        if run_cpu or run_gpu:
            missing[partition] = {
                "cpu": run_cpu,
                "gpu": run_gpu,
            }

    return missing


# ---------------------------------------------------------
# Job generation
# ---------------------------------------------------------


def generate_job(
    cluster,
    site,
    partition,
    detection,
    output_dir,
    template_dir,
):
    config = cluster["partitions"][partition]

    options = get_options(cluster, site, partition)

    if not validate_constraint(config, options["constraint"]):
        print(f"Skipping {partition}: " f"constraint {options['constraint']} unavailable")
        return None

    gpu_partition = has_gpu(config)

    if detection["gpu"] and not gpu_partition:
        raise ValueError(f"GPU detection requested on CPU-only partition {partition}")

    job_dir = output_dir / partition
    job_dir.mkdir(parents=True, exist_ok=True)

    context = {
        **options,
        "partition": partition,
        "job_dir": str(job_dir),
        "arch_script": shlex.quote(ARCH_SCRIPT),
        "run_cpu": detection["cpu"],
        "run_gpu": detection["gpu"],
        "cpu_stdout": shlex.quote(str(job_dir / "cpu.stdout")),
        "cpu_stderr": shlex.quote(str(job_dir / "cpu.stderr")),
        "cpu_exitcode": shlex.quote(str(job_dir / "cpu.exitcode")),
        "gpu_stdout": shlex.quote(str(job_dir / "gpu.stdout")),
        "gpu_stderr": shlex.quote(str(job_dir / "gpu.stderr")),
        "gpu_exitcode": shlex.quote(str(job_dir / "gpu.exitcode")),
    }

    # Render the site-specific template.
    template = Environment(loader=FileSystemLoader(str(template_dir))).get_template(site["template"])

    script = template.render(**context)

    script_path = job_dir / "job.sh"
    script_path.write_text(script)

    return {
        "partition": partition,
        "job_name": options["job_name"],
        "account": options["account"],
        "constraint": options["constraint"],
        "gpu_partition": gpu_partition,
        "detection": detection,
        "resources": {
            "nodes": options["nodes"],
            "cpus": options["cpus"],
            "memory": options["memory"],
            "time": options["time"],
            "gpu_directive": (options["gpu_directive"] if detection["gpu"] else None),
        },
        "script": str(script_path),
        "job_dir": str(job_dir),
    }


# ---------------------------------------------------------
# Persistent job database
# ---------------------------------------------------------


def load_jobs(path):
    if not Path(path).exists():
        return {"jobs": {}}

    return load_json(path)


def submit_job(job, jobs, jobs_path):
    response = run(
        [
            "sbatch",
            "--parsable",
            job["script"],
        ]
    )

    if response.returncode != 0:
        print(f"Submission failed for {job['partition']}: " f"{response.stderr.strip()}")
        return None

    job_id = response.stdout.strip().split(";")[0]

    record = {
        **job,
        "job_id": job_id,
        "submitted_at": now(),
        "status": "SUBMITTED",
        "collected": False,
    }

    jobs["jobs"][job_id] = record
    save_json(jobs_path, jobs)

    print(f"Submitted {job['partition']}: job {job_id}")

    return job_id


# ---------------------------------------------------------
# Slurm status
# ---------------------------------------------------------


def get_slurm_status(job_id):
    response = run(
        [
            "sacct",
            "-n",
            "-P",
            "-j",
            str(job_id),
            "--format=JobIDRaw,State,ExitCode",
        ]
    )

    if response.returncode != 0:
        return None

    for line in response.stdout.splitlines():
        fields = line.split("|")

        if len(fields) >= 3 and fields[0] == str(job_id):
            return {
                "state": fields[1].split()[0],
                "exit_code": fields[2],
            }

    # sacct may not have recorded the job yet.
    return None


def update_status(jobs, jobs_path):
    for job_id, job in jobs["jobs"].items():

        if job.get("collected"):
            continue

        status = get_slurm_status(job_id)

        if status:
            job["status"] = status["state"]
            job["slurm_exit_code"] = status["exit_code"]

        else:
            # Check whether it is still in the queue.
            response = run(
                [
                    "squeue",
                    "-h",
                    "-j",
                    str(job_id),
                    "-o",
                    "%T",
                ]
            )

            if response.returncode == 0:
                state = response.stdout.strip()

                if state:
                    job["status"] = state

        print(f"{job_id}: {job['status']} " f"({job['partition']})")

    save_json(jobs_path, jobs)


# ---------------------------------------------------------
# Result collection
# ---------------------------------------------------------


def collect_detection(job_dir, name):
    exit_code = read_exitcode(job_dir / f"{name}.exitcode")

    stdout = read_file(job_dir / f"{name}.stdout")

    stderr = read_file(job_dir / f"{name}.stderr")

    detected = exit_code == 0 and stdout is not None and bool(stdout.strip())

    return {
        "value": stdout if detected else None,
        "detected": detected,
        "exit_code": exit_code,
        "stderr": stderr,
        "detected_at": now() if detected else None,
    }


def collect_job(job, cluster):
    partition = job["partition"]

    config = cluster["partitions"][partition]

    architecture = config.setdefault("architecture", {})

    job_dir = Path(job["job_dir"])

    detection = job["detection"]

    # Update only the architectures requested by this job.
    if detection["cpu"]:
        result = collect_detection(job_dir, "cpu")

        if result["detected"]:
            architecture["cpu"] = result

        print(f"{partition} CPU: " f"{'OK' if result['detected'] else 'FAILED'}")

    if detection["gpu"]:
        result = collect_detection(job_dir, "gpu")

        if result["detected"]:
            architecture["gpu"] = result

        print(f"{partition} GPU: " f"{'OK' if result['detected'] else 'FAILED'}")

    # Mark collected only when all requested detections succeeded.
    cpu_ok = not detection["cpu"] or not detection_missing(architecture, "cpu")

    gpu_ok = not detection["gpu"] or not detection_missing(architecture, "gpu")

    job["collected"] = cpu_ok and gpu_ok
    job["collected_at"] = now()

    return job["collected"]


def collect_all(jobs, cluster, jobs_path):
    for job_id, job in jobs["jobs"].items():

        if job.get("collected"):
            continue

        # Never collect while the job is still running or pending.
        if job.get("status") not in {
            "COMPLETED",
            "FAILED",
            "CANCELLED",
            "TIMEOUT",
            "OUT_OF_MEMORY",
            "NODE_FAIL",
            "PREEMPTED",
            "BOOT_FAIL",
        }:
            print(f"Skipping {job_id}: " f"job state is {job.get('status')}")
            continue

        print(f"\nCollecting {job_id} " f"({job['partition']})")

        collect_job(job, cluster)

        save_json(jobs_path, jobs)


# ---------------------------------------------------------
# Commands
# ---------------------------------------------------------


def command_submit(args):
    base_cluster = load_json(args.cluster_json)
    site = load_site(args.site)

    # Merge architecture info from any existing output file
    arch_path = Path(args.cluster_json).with_name(Path(args.cluster_json).stem + "_architecture.json")
    if arch_path.exists():
        arch_cluster = load_json(str(arch_path))
        # Deep merge architecture data into base_cluster without overwriting other fields
        for part_name, part_data in arch_cluster.get("partitions", {}).items():
            if part_name in base_cluster.get("partitions", {}):
                existing_arch = base_cluster["partitions"][part_name].setdefault("architecture", {})
                new_arch = part_data.get("architecture", {})
                if isinstance(new_arch, dict):
                    existing_arch.update(new_arch)

    cluster = base_cluster
    account = choose_account(cluster, site)
    site["account"] = account

    missing = get_missing(cluster)

    jobs = load_jobs(args.jobs_json)

    # Do not submit another job for a partition that already
    # has an uncollected active job.
    active_partitions = {
        job["partition"]
        for job in jobs["jobs"].values()
        if not job.get("collected")
        and job.get("status")
        not in {
            "COMPLETED",
            "FAILED",
            "CANCELLED",
            "TIMEOUT",
            "OUT_OF_MEMORY",
            "NODE_FAIL",
            "PREEMPTED",
            "BOOT_FAIL",
        }
    }

    template_dir = Path(args.site).resolve().parent.parent / "templates"

    original_account = site.get("account")
    all_accounts = cluster.get("allowed_accounts", [])
    for partition, detection in missing.items():

        if partition in active_partitions:
            print(f"Skipping {partition}: " "an existing job is not yet collected")
            continue

        print(f"\nPreparing {partition}")

        # Try each possible account until submission succeeds
        submitted = False
        tried_accounts = []
        # Ensure current account is first
        account_list = [site.get("account")] + [a for a in all_accounts if a != site.get("account")]
        for acct in account_list:
            if not acct or acct in tried_accounts:
                continue
            tried_accounts.append(acct)
            site["account"] = acct
            job = generate_job(
                cluster,
                site,
                partition,
                detection,
                Path(args.output_dir).resolve(),
                template_dir,
            )
            if job is None:
                continue
            if args.dry_run:
                print(f"Generated (account {acct}): {job['script']}")
                submitted = True
                break
            job_id = submit_job(job, jobs, args.jobs_json)
            if job_id:
                submitted = True
                break
            # else try next account
        if not submitted:
            print(f"Failed to submit {partition} with all accounts.")
            # Restore original account for subsequent partitions
            site["account"] = original_account


def command_status(args):
    jobs = load_jobs(args.jobs_json)

    update_status(jobs, args.jobs_json)


def command_collect(args):
    # Load base cluster description
    base_cluster = load_json(args.cluster_json)

    # Merge any existing architecture data from previous runs
    arch_path = Path(args.cluster_json).with_name(Path(args.cluster_json).stem + "_architecture.json")
    if arch_path.exists():
        arch_cluster = load_json(str(arch_path))
        for part_name, part_data in arch_cluster.get("partitions", {}).items():
            if part_name in base_cluster.get("partitions", {}):
                existing_arch = base_cluster["partitions"][part_name].setdefault("architecture", {})
                new_arch = part_data.get("architecture", {})
                if isinstance(new_arch, dict):
                    existing_arch.update(new_arch)

    cluster = base_cluster
    jobs = load_jobs(args.jobs_json)

    # Refresh Slurm status before collection.
    update_status(jobs, args.jobs_json)

    collect_all(
        jobs,
        cluster,
        args.jobs_json,
    )
    # Write updated cluster to a new JSON file without user/account info
    output_path = Path(args.cluster_json).with_name(Path(args.cluster_json).stem + "_architecture.json")
    # Create a shallow copy to modify
    output_cluster = dict(cluster)
    output_cluster.pop("user", None)
    output_cluster.pop("allowed_accounts", None)
    save_json(output_path, output_cluster)

    print("\nArchitecture inventory updated.")


def main():
    parser = argparse.ArgumentParser(description="EESSI architecture detection across Slurm partitions")

    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
    )

    # Submit
    submit = subparsers.add_parser("submit")

    submit.add_argument(
        "--cluster-json",
        default="cluster.json",
    )

    submit.add_argument(
        "--site",
        required=True,
    )

    submit.add_argument(
        "--jobs-json",
        default="jobs.json",
    )

    submit.add_argument(
        "--output-dir",
        default="results",
    )

    submit.add_argument(
        "--dry-run",
        action="store_true",
    )

    # Status
    status = subparsers.add_parser("status")

    status.add_argument(
        "--jobs-json",
        default="jobs.json",
    )

    # Collect
    collect = subparsers.add_parser("collect")

    collect.add_argument(
        "--cluster-json",
        default="cluster.json",
    )

    collect.add_argument(
        "--jobs-json",
        default="jobs.json",
    )

    args = parser.parse_args()

    if args.command == "submit":
        command_submit(args)

    elif args.command == "status":
        command_status(args)

    elif args.command == "collect":
        command_collect(args)


if __name__ == "__main__":
    main()
