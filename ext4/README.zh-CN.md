# Ext4 Workload Tuning

[English](README.md) | 简体中文

本仓库包含基于 CEM 的 ext4 参数调优代码，保留五个 benchmark workload：

- Filebench OLTP：`workloads/filebench/oltp_stress.json`
- MySQL sysbench：`workloads/mysql/sysbench_stress.json`
- MongoDB update workload：`workloads/mongodb/update_stress.json`
- Neo4j update workload：`workloads/neo4j/update_stress.json`
- RocksDB db_bench workload：`workloads/rocksdb/db_bench_stress.json`

共享的 ext4 参数搜索空间位于 `configs/ext4_search_space.json`。

## 目录结构

- `configs/`：共享 ext4 搜索空间配置。
- `tuner/cem/`：CEM 优化器入口和采样实现。
- `envs/`：优化器使用的 workload 环境适配器。
- `controllers/`：benchmark 初始化、ext4 参数应用、执行和指标解析。
- `workloads/`：五个保留 benchmark 的 workload JSON。
- `benchmarks/`：每个 workload 一个 baseline-vs-tuned 复测模块。
- `scripts/`：调优和复测任务的 shell wrapper。

## Python 环境

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

`requirements.txt` 不会安装系统 benchmark 工具。请按实际 workload 安装对应二进制：`filebench`、`sysbench`、`mysql`、`mongod`、`neo4j` 或 `db_bench`。

代码格式化和检查：

```bash
pip install -r requirements-dev.txt
ruff check .
black .
```

## 主机配置

设备和挂载点等主机相关路径从 `ext4_env` 读取。真实配置文件已被 git 忽略，请从示例复制：

```bash
cp ext4_env.example ext4_env
vim ext4_env
```

最关键的配置项：

```bash
DEVICE="/dev/<partition>"
BLOCK_DEVICE="<block-device>"
MOUNT_POINT="/mnt/<safe-ext4-test-dir>"
SAFETY_MOUNT_KEYWORD="<safe-ext4-test-dir-name>"
```

也可以通过进程环境变量覆盖 `ext4_env`，例如：

```bash
DEVICE=/dev/nvme0n1p1 BLOCK_DEVICE=nvme0n1 MOUNT_POINT=/mnt/ext4_tune_mysql \
  sudo -E bash scripts/tune_filebench.sh
```

## 运行调优

调优输出写入 `tuner/cem/info/`，该目录已被 git 忽略。

```bash
sudo bash scripts/tune_filebench.sh
sudo bash scripts/tune_mysql.sh
sudo bash scripts/tune_mongodb.sh
sudo bash scripts/tune_neo4j.sh
sudo bash scripts/tune_rocksdb.sh
```

常用覆盖参数：

```bash
sudo POP_SIZE=8 STEP_SIZE=36 DROP_CACHES=1 bash scripts/tune_mongodb.sh
sudo PYTHON_BIN=/path/to/python SAVE_DIR=tuner/cem/info/rocksdb_search bash scripts/tune_rocksdb.sh
```

Python 入口统一使用 `common/logging_utils.py` 中的 logging 封装。需要更详细日志时，可以设置 `EXT4_TUNER_LOG_LEVEL=DEBUG`：

```bash
sudo EXT4_TUNER_LOG_LEVEL=DEBUG bash scripts/tune_mysql.sh
```

## 复测 Baseline Vs Tuned

调优任务生成 `reward.txt` 后，使用对应复测脚本：

```bash
sudo bash scripts/rerun_filebench.sh
sudo bash scripts/rerun_mysql.sh
sudo bash scripts/rerun_mongodb.sh
sudo bash scripts/rerun_neo4j.sh
sudo bash scripts/rerun_rocksdb.sh
```

这些 shell wrapper 对应的 Python 模块是：

- `benchmarks/rerun_filebench.py`
- `benchmarks/rerun_mysql.py`
- `benchmarks/rerun_mongodb.py`
- `benchmarks/rerun_neo4j.py`
- `benchmarks/rerun_rocksdb.py`

复测输出写入 `outputs/`，该目录已被 git 忽略。

## 安全说明

controller 会格式化并挂载 `ext4_env` 中配置的 `DEVICE`，随后应用 ext4 运行时参数。换机器运行前，请检查 `ext4_env`、`configs/ext4_search_space.json` 和 controller 中的安全检查。

当前还没有 LICENSE 文件。正式开源发布前请补充许可证。
