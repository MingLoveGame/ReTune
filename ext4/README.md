# Ext4 Workload Tuning

English | [简体中文](README.zh-CN.md)

This repository contains CEM-based ext4 parameter tuning code for five benchmark workloads:

- Filebench OLTP: `workloads/filebench/oltp_stress.json`
- MySQL sysbench: `workloads/mysql/sysbench_stress.json`
- MongoDB update workload: `workloads/mongodb/update_stress.json`
- Neo4j update workload: `workloads/neo4j/update_stress.json`
- RocksDB db_bench workload: `workloads/rocksdb/db_bench_stress.json`

The shared ext4 parameter search space is `configs/ext4_search_space.json`.

## Repository Layout

- `configs/`: shared ext4 search-space configuration.
- `tuner/cem/`: CEM optimizer entrypoint and sampling implementation.
- `envs/`: workload environment adapters used by the optimizer.
- `controllers/`: benchmark setup, ext4 parameter application, execution, and metric parsing.
- `workloads/`: workload JSON files for the five retained benchmarks.
- `benchmarks/`: one baseline-vs-tuned rerun module per workload.
- `scripts/`: shell wrappers for tuning and rerun jobs.

## Python Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

System tools are not installed by `requirements.txt`. Install the binaries required by the workload you plan to run: `filebench`, `sysbench`, `mysql`, `mongod`, `neo4j`, or `db_bench`.

For formatting and linting:

```bash
pip install -r requirements-dev.txt
ruff check .
black .
```

## Host Configuration

Host-specific device and mount paths are read from `ext4_env`. The real file is ignored by git; start from the checked-in example:

```bash
cp ext4_env.example ext4_env
vim ext4_env
```

The most important values are:

```bash
DEVICE="/dev/<partition>"
BLOCK_DEVICE="<block-device>"
MOUNT_POINT="/mnt/<safe-ext4-test-dir>"
SAFETY_MOUNT_KEYWORD="<safe-ext4-test-dir-name>"
```

Process environment variables can override `ext4_env`, for example:

```bash
DEVICE=/dev/nvme0n1p1 BLOCK_DEVICE=nvme0n1 MOUNT_POINT=/mnt/ext4_tune_mysql \
  sudo -E bash scripts/tune_filebench.sh
```

## Run Tuning

Tuning outputs are written under `tuner/cem/info/`, which is ignored by git.

```bash
sudo bash scripts/tune_filebench.sh
sudo bash scripts/tune_mysql.sh
sudo bash scripts/tune_mongodb.sh
sudo bash scripts/tune_neo4j.sh
sudo bash scripts/tune_rocksdb.sh
```

Common overrides:

```bash
sudo POP_SIZE=8 STEP_SIZE=36 DROP_CACHES=1 bash scripts/tune_mongodb.sh
sudo PYTHON_BIN=/path/to/python SAVE_DIR=tuner/cem/info/rocksdb_search bash scripts/tune_rocksdb.sh
```

Python entrypoints use the shared logging helper in `common/logging_utils.py`. Set `EXT4_TUNER_LOG_LEVEL=DEBUG` to increase verbosity:

```bash
sudo EXT4_TUNER_LOG_LEVEL=DEBUG bash scripts/tune_mysql.sh
```

## Rerun Baseline Vs Tuned

After a tuning run has produced `reward.txt`, use the matching rerun script:

```bash
sudo bash scripts/rerun_filebench.sh
sudo bash scripts/rerun_mysql.sh
sudo bash scripts/rerun_mongodb.sh
sudo bash scripts/rerun_neo4j.sh
sudo bash scripts/rerun_rocksdb.sh
```

The Python modules behind these wrappers are:

- `benchmarks/rerun_filebench.py`
- `benchmarks/rerun_mysql.py`
- `benchmarks/rerun_mongodb.py`
- `benchmarks/rerun_neo4j.py`
- `benchmarks/rerun_rocksdb.py`

Outputs are written under `outputs/`, which is ignored by git.

## Safety Notes

The controllers format and mount the `DEVICE` configured in `ext4_env`, then apply ext4 runtime parameters. Review `ext4_env`, `configs/ext4_search_space.json`, and controller safety checks before running on a new host.

No license file is included yet. Add a license before publishing this repository as an open-source project.
