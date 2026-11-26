# SLURM Partition Analyzer

This repository provides tools to analyze SLURM partitions and detect their architectures.

## Overview

1. **`analyse_slurm_partitions.py`** – Generates a JSON file (`slurm_profile.json`) describing SLURM partitions,
   accounts, limits, and hardware.
2. **Copy & tweak** – Copy the JSON (e.g., `cluster.json`) and edit it to retain only partitions/accounts of interest.
3. **`detect_partition_architecture.py`** – Uses the JSON cluster description to submit architecture detection jobs
   (using [EESSI](https://www.eessi.io/docs/) tooling) and collect CPU/GPU architecture information.

## Quick start

```bash
# Step 1: Generate the full partition list (JSON)
python analyse_slurm_partitions.py

# Step 2: Copy and edit the JSON as needed
cp slurm_profile.json my_cluster.json
# Edit my_cluster.json to remove unwanted partitions/accounts

# Step 3: Submit detection jobs
python detect_partition_architecture.py submit --cluster-json my_cluster.json --site config/site.yaml

# Optional: Check job status
python detect_partition_architecture.py status --jobs-json jobs.json

# Optional: Collect results
python detect_partition_architecture.py collect --cluster-json my_cluster.json --jobs-json jobs.json
```

## Configuration

- `config/site.yaml` – Contains site‑specific settings such as SLURM command paths and default output locations.
- `templates/default.sh.j2` – Jinja2 template used by `detect_partition_architecture.py` to generate temporary SLURM scripts.

## Dependencies

- Python 3.8+ 
- `PyYAML` and `Jinja2` (install via `pip install -r requirements.txt` if a `requirements.txt` is provided).
- The architecture detection scripts assume that EESSI is available on the compute nodes of the partitions.
