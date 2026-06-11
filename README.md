# ReTune Code

This directory is the cleaned open-source code for the paper "ReTune: Reliable LLM-Agent Parameter Tuning for Production File Systems".

## Paper-To-Code Map

| Paper component | Code location |
| --- | --- |
| Numeric configuration generation with CEM | `src/latune/cem.py`, `scripts/run_cem_ceph.py`, `scripts/run_cem_icfs.py` |
| Parameter schema and action-to-value mapping | `src/latune/actions.py`, `configs/*_knobs.json` |
| Ceph / ICFS production tuning environments | `src/latune/envs/ceph.py`, `src/latune/envs/icfs.py` |
| Dual-LLM parameter selection | `src/latune/llm/`, `src/latune/parameter_bank.py`, `scripts/run_dual_llm_selection.py`, `scripts/update_parameter_bank.py` |
| One-shot configuration selection | `src/latune/selection.py`, `src/latune/workflow.py`, `scripts/one_shot_recommend.py`, `scripts/run_operation_request.py`, `examples/sample_bank.json` |
| Runtime metric collection | `src/latune/monitoring.py`, `scripts/collect_metrics.py` |
| Baselines used in experiments | `src/latune/baselines/` |
| Ext4 workload tuning experiments | `ext4/` |

## Layout

```text
Code/
  configs/              # reusable knob ranges and benchmark config examples
  examples/             # sample-bank format for one-shot selection
  ext4/                 # self-contained Ext4 workload tuning code
  scripts/              # executable experiment / workflow entry points
  src/latune/           # installable package
  tests/                # local tests that do not require a real cluster
```

## Install

```bash
cd Code
python -m venv .venv
source .venv/bin/activate
pip install -e ".[reports,ssh]"
```

Install optional dependencies only when needed:

```bash
pip install -e ".[llm]"   # Xinference LLM workflows
pip install -e ".[bo]"    # Bayesian optimization baseline
pip install -e ".[rl]"    # DDPG / TD3 baselines
```

The Ext4 workload tuning code is kept as a self-contained subproject because
it formats and mounts a host block device and depends on workload-specific
system binaries:

```bash
cd Code/ext4
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run CEM On Ceph

```bash
PYTHONPATH=src python scripts/run_cem_ceph.py \
  --knobs configs/ceph_knobs.json \
  --workload write \
  --objective bandwidth \
  --osd-ids 6,7,8,14,15,16,19,20,21 \
  --iterations 10 \
  --population 10 \
  --output outputs/ceph_cem.jsonl
```

For SES workloads, pass `--workload PERF_002 --ses-command ... --ses-report-path ...`.

## Run CEM On ICFS

```bash
PYTHONPATH=src python scripts/run_cem_icfs.py \
  --knobs configs/icfs_knobs.json \
  --objective bandwidth \
  --ses-command "sudo /path/to/ses_zzj -s AI -f /path/to/config.xml -m 50G" \
  --ses-report-path /path/to/SESReport_AI.html \
  --restart-command "sudo systemctl restart icfs-oss@0.service" \
  --output outputs/icfs_cem.jsonl
```

## Run CEM On Ext4 Workloads

Ext4 tuning supports Filebench, MySQL, MongoDB, Neo4j, and RocksDB workloads.
Review `ext4/ext4_env.example`, then create the host-specific ignored
`ext4/ext4_env` before running any script.

```bash
cd Code/ext4
cp ext4_env.example ext4_env
vim ext4_env

sudo bash scripts/tune_filebench.sh
sudo bash scripts/tune_mysql.sh
sudo bash scripts/tune_mongodb.sh
sudo bash scripts/tune_neo4j.sh
sudo bash scripts/tune_rocksdb.sh
```

After a tuning run produces `tuner/cem/info/<workload>_offline/reward.txt`,
use the matching rerun script to compare baseline and tuned settings:

```bash
sudo bash scripts/rerun_filebench.sh
sudo bash scripts/rerun_mysql.sh
sudo bash scripts/rerun_mongodb.sh
sudo bash scripts/rerun_neo4j.sh
sudo bash scripts/rerun_rocksdb.sh
```

## One-Shot Recommendation

```bash
PYTHONPATH=src python scripts/one_shot_recommend.py \
  --sample-bank examples/sample_bank.json \
  --io-size-kb 16 \
  --read-ratio 0 \
  --randomness 0 \
  --concurrency 32
```

The operation-phase wrapper also records uncovered requests for later
maintenance-phase revisiting:

```bash
PYTHONPATH=src python scripts/run_operation_request.py \
  --sample-bank examples/sample_bank.json \
  --maintenance-queue outputs/maintenance_queue.jsonl \
  --io-size-kb 1024 \
  --read-ratio 1 \
  --randomness 1 \
  --concurrency 64 \
  --goal throughput
```

## Dual-LLM Parameter Selection

Start Xinference separately, then run:

```bash
PYTHONPATH=src python scripts/run_dual_llm_selection.py \
  --parameter bluestore_cache_size_ssd \
  --source-context /path/to/BlueStore.cc \
  --official-context /path/to/ceph_config_help.txt \
  --maven-model qwen3 \
  --admin-model qwen2.5-instruct
```

Persist verified parameter profiles into a hardware-specific parameter bank:

```bash
PYTHONPATH=src python scripts/update_parameter_bank.py \
  --bank outputs/parameter_bank.json \
  --profile-json outputs/bluestore_cache_size_ssd.json \
  --min-importance 0.5
```

Categorical parameters with small semantic value spaces can be recommended
through the same local LLM endpoint:

```bash
PYTHONPATH=src python scripts/recommend_categorical.py \
  --parameter mclock_profile \
  --candidates balanced,client,recovery \
  --workload-context "read-heavy object workload" \
  --model qwen3
```

## Monitoring

The monitoring helper collects read-only snapshots from Ceph, the Linux host,
or Prometheus:

```bash
PYTHONPATH=src python scripts/collect_metrics.py --ceph --host
PYTHONPATH=src python scripts/collect_metrics.py \
  --prometheus-url http://127.0.0.1:9090 \
  --prometheus-query 'sum(rate(ceph_osd_op_w[5m]))'
```

## Tests

```bash
cd Code
PYTHONPATH=src python -m unittest discover -s tests
```

The tests cover CEM, knob normalization, benchmark parsing, workflow queuing,
categorical recommendation parsing, and one-shot sample-bank recommendation
without touching a live file-system cluster.
