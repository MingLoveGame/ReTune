from __future__ import annotations

import json
import math
import os
import re
import shlex
import signal
import statistics
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from common.logging_utils import get_logger
from controllers.env_config import (
    DEVICE as _DEVICE,
    DIRTY_BACKGROUND_RATIO_PATH as _DIRTY_BACKGROUND_RATIO_PATH,
    DIRTY_EXPIRE_CENTISECS_PATH as _DIRTY_EXPIRE_CENTISECS_PATH,
    DIRTY_RATIO_PATH as _DIRTY_RATIO_PATH,
    DIRTY_WRITEBACK_CENTISECS_PATH as _DIRTY_WRITEBACK_CENTISECS_PATH,
    DROP_CACHES_PATH as _DROP_CACHES_PATH,
    MONGODB_WORKDIR as _MONGODB_WORKDIR,
    MOUNT_POINT as _MOUNT_POINT,
    READAHEAD_PATH as _READAHEAD_PATH,
    SCHEDULER_PATH as _SCHEDULER_PATH,
    VFS_CACHE_PRESSURE_PATH as _VFS_CACHE_PRESSURE_PATH,
    expand_workload,
    validate_host_config,
)

try:
    from pymongo import MongoClient, UpdateOne, WriteConcern
except Exception:
    MongoClient = None  # type: ignore[assignment]
    UpdateOne = None  # type: ignore[assignment]
    WriteConcern = None  # type: ignore[assignment]

LOGGER = get_logger(__name__)

_CONTINUOUS_INT_RANGES: dict[str, tuple[int, int, int]] = {
    "commit_interval": (1, 120, 1),
    "readahead": (64, 4096, 64),
    "dirty_background_ratio": (1, 40, 1),
    "dirty_ratio": (20, 90, 1),
    "dirty_writeback_centisecs": (100, 2000, 100),
    "dirty_expire_centisecs": (500, 10000, 500),
    "vfs_cache_pressure": (50, 300, 10),
}

_RUNTIME_INT_KEYS = {
    "readahead",
    "dirty_background_ratio",
    "dirty_ratio",
    "dirty_writeback_centisecs",
    "dirty_expire_centisecs",
    "vfs_cache_pressure",
}

_DEFAULT_WORKLOAD: dict[str, Any] = {
    "mongod_bin": "",
    "mongo_uri": "mongodb://127.0.0.1:27017/?directConnection=true&retryWrites=false",
    "service_name": "mongod",
    "bind_ip": "127.0.0.1",
    "port": 27017,
    "db_path": f"{_MONGODB_WORKDIR}/data",
    "log_path": f"{_MONGODB_WORKDIR}/log/mongod.log",
    "pid_path": f"{_MONGODB_WORKDIR}/run/mongod.pid",
    "db_name": "bench",
    "collection_name": "accounts",
    "auth_enabled": 0,
    "username": "",
    "password": "",
    "wired_tiger_cache_size_gb": 4,
    "prepare_docs": 500_000,
    "prepare_batch_size": 10_000,
    "doc_pad_bytes": 128,
    "threads": 8,
    "driver_max_connection_pool_size": 32,
    "benchmark_duration_secs": 60,
    "benchmark_total_ops": 0,
    "benchmark_batch_size": 10,
    "update_payload_bytes": 256,
    "benchmark_mode": "update_docs_partitioned_journal",
}


class MongoDBController:
    def __init__(self, config_path: str = "configs/ext4_search_space.json", workload_path: str | None = None):
        self._config_path = Path(config_path)
        self._params: dict[str, dict[str, Any]] = {}
        self._workload: dict[str, Any] = {}
        self._mongod_bin = ""
        self._mongod_proc: subprocess.Popen[str] | None = None
        self._mongod_log_fp = None
        self._validate_constants()
        self._load_config()
        self._load_workload(workload_path)
        self._mongod_bin = self._resolve_mongod()
        LOGGER.info(f"[MongoDBController] mongod binary: {self._mongod_bin}")

    def set_param(self, key: str, value: Any) -> None:
        if key not in self._params:
            raise KeyError(f"Unknown parameter: '{key}'. Available parameters: {list(self._params)}")

        value = self._normalize_param_value(key, value)
        p = self._params[key]
        candidates = p.get("candidates", [])
        if candidates and value not in candidates and key not in _CONTINUOUS_INT_RANGES:
            raise ValueError(f"Parameter '{key}' value {value!r} is not in candidates {candidates}")

        if key == "inode_size":
            bs = self._params.get("block_size", {}).get("current", 4096)
            if isinstance(value, int) and value >= bs:
                raise ValueError(f"Inode Size ({value}) cannot be greater than or equal to Block Size ({bs})")
        if key == "block_size":
            isize = self._params.get("inode_size", {}).get("current", 256)
            if isinstance(isize, int) and isize >= value:
                raise ValueError(
                    f"Current Inode Size ({isize}) exceeds the new Block Size ({value}), adjust Inode Size first"
                )

        if key == "dirty_background_ratio":
            dirty_ratio = self._params.get("dirty_ratio", {}).get("current", 20)
            if isinstance(value, int) and value >= dirty_ratio:
                raise ValueError(f"Dirty Background Ratio ({value}) must be less than Dirty Ratio ({dirty_ratio})")
        if key == "dirty_ratio":
            dirty_bg = self._params.get("dirty_background_ratio", {}).get("current", 10)
            if isinstance(dirty_bg, int) and dirty_bg >= value:
                raise ValueError(
                    f"Dirty Background Ratio ({dirty_bg}) must be less than Dirty Ratio ({value}), "
                    "adjust Dirty Background Ratio first"
                )

        p["current"] = value

    def apply_params(self, overrides: dict[str, Any]) -> None:
        pending = dict(overrides)
        last_errors: dict[str, str] = {}
        for _ in range(len(pending) + 2):
            if not pending:
                return
            progressed = False
            for key in list(pending.keys()):
                try:
                    self.set_param(key, pending[key])
                    pending.pop(key)
                    progressed = True
                except (KeyError, ValueError) as e:
                    last_errors[key] = str(e)
            if not progressed:
                break
        if pending:
            detail = "; ".join(f"{k}: {last_errors.get(k, 'unknown error')}" for k in pending)
            raise ValueError(f"Failed to apply parameters: {detail}")

    def force_default_params(self) -> None:
        self._reset_params()

    def enable_runtime_continuous_candidates(self) -> None:
        self._expand_runtime_candidates()

    def get_current_config(self) -> dict[str, Any]:
        return {name: p["current"] for name, p in self._params.items()}

    def show_config(self, show_workload: bool = False) -> None:
        LOGGER.info(f"\n{'='*58}")
        LOGGER.info(f"  MongoDBController current configuration  ({self._config_path})")
        LOGGER.info(f"{'='*58}")
        for key, p in self._params.items():
            current = p.get("current")
            default = p.get("default")
            phase = p.get("phase", "")
            name = p.get("name", key)
            candidates = p.get("candidates", [])
            changed = "  <- changed" if current != default else ""
            LOGGER.info(f"\n  [{phase}] {name} ({key})")
            LOGGER.info(f"    current    : {current}{changed}")
            LOGGER.info(f"    default    : {default}")
            LOGGER.info(f"    candidates : {candidates}")
        if show_workload:
            LOGGER.info(f"\n{'='*58}")
            LOGGER.info("  MongoDB Workload parameters")
            LOGGER.info(f"{'='*58}")
            for k, v in self._workload.items():
                LOGGER.info(f"  {k:30s}: {v}")
        LOGGER.info(f"\n{'='*58}\n")

    def reset_environment(self) -> None:
        LOGGER.info("[MongoDBController] Resetting parameters to defaults...")
        self._reset_params()
        LOGGER.info("[MongoDBController] Reinitializing environment...")
        self._apply_env_reset()
        LOGGER.info("[MongoDBController] Environment reset complete")

    def shutdown(self) -> None:
        self._stop_mongod()

    def evaluate(self, drop_caches: bool = False) -> dict[str, Any]:
        config = self.get_current_config()
        t0 = time.time()

        LOGGER.info("[MongoDBController] Starting evaluation...")
        self._apply_env_reset()

        LOGGER.info("[MongoDBController] Starting MongoDB...")
        self._start_mongod()

        LOGGER.info("[MongoDBController] Preparing collection data...")
        self._prepare_dataset()

        if drop_caches:
            LOGGER.info("[MongoDBController] Dropping system caches...")
            self._drop_caches()

        LOGGER.info("[MongoDBController] Running MongoDB benchmark...")
        metrics = self._run_benchmark()
        metrics["wall_time_s"] = round(time.time() - t0, 1)
        metrics["score"] = self._score(metrics)
        metrics["config"] = {
            "ext4": config,
            "workload": dict(self._workload),
        }
        LOGGER.info(
            f"[MongoDBController] Evaluation complete in {metrics['wall_time_s']:.1f} seconds, "
            f"OPS={metrics['ops_per_sec']:.1f}, score={metrics['score']:.1f}"
        )
        return metrics

    def _apply_env_reset(self) -> None:
        LOGGER.info("[MongoDBController] [1/10] Stopping MySQL to release the mount point...")
        self._stop_mysql()

        LOGGER.info("[MongoDBController] [2/10] Stopping MongoDB...")
        self._stop_mongod()

        LOGGER.info("[MongoDBController] [3/10] Unmounting partition...")
        self._umount()

        LOGGER.info("[MongoDBController] [4/10] Formatting partition (mkfs.ext4)...")
        self._mkfs()

        LOGGER.info("[MongoDBController] [5/10] Mounting partition...")
        self._mount()

        LOGGER.info("[MongoDBController] [6/10] Setting I/O scheduler...")
        self._set_scheduler()

        LOGGER.info("[MongoDBController] [7/10] Setting readahead...")
        self._set_readahead()

        LOGGER.info("[MongoDBController] [8/10] Setting dirty ratios...")
        self._set_dirty_ratio()

        LOGGER.info("[MongoDBController] [9/10] Setting dirty writeback/expire...")
        self._set_dirty_writeback_expire()

        LOGGER.info("[MongoDBController] [10/10] Setting VFS cache pressure and preparing workdir...")
        self._set_vfs_cache_pressure()
        self._prepare_workdir()

    def _load_config(self) -> None:
        with self._config_path.open(encoding="utf-8") as f:
            data = json.load(f)
        for p in data["parameters"]:
            self._params[p["key"]] = dict(p)
        self._expand_runtime_candidates()
        self._read_system_state()

    def _load_workload(self, workload_path: str | None) -> None:
        wl = dict(_DEFAULT_WORKLOAD)
        if workload_path is not None:
            p = Path(workload_path)
            if p.exists():
                with p.open(encoding="utf-8") as f:
                    data = json.load(f)
                overrides = expand_workload(data.get("workload", {}))
                unknown = set(overrides) - set(_DEFAULT_WORKLOAD)
                if unknown:
                    LOGGER.warning("[MongoDBController] Ignoring unknown workload fields: %s", unknown)
                wl.update({k: v for k, v in overrides.items() if k in _DEFAULT_WORKLOAD})
                LOGGER.info(f"[MongoDBController] Loaded workload: {p}")
            else:
                LOGGER.warning("[MongoDBController] Workload file not found: %s; using defaults", p)
        else:
            LOGGER.info("[MongoDBController] No workload file specified; using defaults")

        self._workload = wl
        LOGGER.info("[MongoDBController] workload parameters:")
        for k, v in self._workload.items():
            LOGGER.info(f"[MongoDBController]   {k}: {v}")

    def _normalize_param_value(self, key: str, value: Any) -> Any:
        if key in _RUNTIME_INT_KEYS:
            if isinstance(value, bool):
                raise ValueError(f"Parameter '{key}' does not accept bool: {value!r}")
            if isinstance(value, float):
                if not value.is_integer():
                    raise ValueError(f"Parameter '{key}' requires an integer, got float: {value!r}")
                value = int(value)
            if not isinstance(value, int):
                raise ValueError(f"Parameter '{key}' requires an integer, got type: {type(value).__name__}")
            return value
        if key not in _CONTINUOUS_INT_RANGES:
            return value
        if isinstance(value, bool):
            raise ValueError(f"Parameter '{key}' does not accept bool: {value!r}")
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError(f"Parameter '{key}' requires an integer, got float: {value!r}")
            value = int(value)
        if not isinstance(value, int):
            raise ValueError(f"Parameter '{key}' requires an integer, got type: {type(value).__name__}")
        min_v, max_v, _step = _CONTINUOUS_INT_RANGES[key]
        if value < min_v or value > max_v:
            raise ValueError(f"Parameter '{key}' value {value!r} out of allowed range [{min_v}, {max_v}]")
        return value

    def _expand_runtime_candidates(self) -> None:
        for key, (min_v, max_v, step) in _CONTINUOUS_INT_RANGES.items():
            if key in self._params:
                self._params[key]["candidates"] = list(range(min_v, max_v + 1, step))

    def _read_system_state(self) -> None:
        try:
            raw = Path(_SCHEDULER_PATH).read_text()
            m = re.search(r"\[([^\]]+)\]", raw)
            if m and "io_scheduler" in self._params:
                self._params["io_scheduler"]["current"] = m.group(1)
        except OSError:
            pass

        result = subprocess.run(
            f"findmnt -n -o OPTIONS {_MOUNT_POINT}",
            shell=True,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            opts = result.stdout.strip()
            m = re.search(r"data=(\w+)", opts)
            if m and "journal_option" in self._params:
                self._params["journal_option"]["current"] = f"data={m.group(1)}"
            m = re.search(r"commit=(\d+)", opts)
            if m and "commit_interval" in self._params:
                self._params["commit_interval"]["current"] = int(m.group(1))
            if "atime_option" in self._params:
                if re.search(r"(^|,)noatime(,|$)", opts):
                    self._params["atime_option"]["current"] = "noatime"
                elif re.search(r"(^|,)strictatime(,|$)", opts):
                    self._params["atime_option"]["current"] = "strictatime"
                else:
                    self._params["atime_option"]["current"] = "relatime"
            if "barrier" in self._params:
                if re.search(r"(^|,)nobarrier(,|$)|(^|,)barrier=0(,|$)", opts):
                    self._params["barrier"]["current"] = "barrier=0"
                else:
                    self._params["barrier"]["current"] = "barrier=1"

        result = subprocess.run(
            f"sudo dumpe2fs -h {_DEVICE}",
            shell=True,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            out = result.stdout
            m = re.search(r"Block size:\s+(\d+)", out)
            if m and "block_size" in self._params:
                self._params["block_size"]["current"] = int(m.group(1))
            m = re.search(r"Inode size:\s+(\d+)", out)
            if m and "inode_size" in self._params:
                self._params["inode_size"]["current"] = int(m.group(1))
            m = re.search(r"Flex block group size:\s+(\d+)", out)
            if m and "flex_block_group" in self._params:
                self._params["flex_block_group"]["current"] = int(m.group(1))

        for path, key in [
            (_READAHEAD_PATH, "readahead"),
            (_DIRTY_BACKGROUND_RATIO_PATH, "dirty_background_ratio"),
            (_DIRTY_RATIO_PATH, "dirty_ratio"),
            (_DIRTY_WRITEBACK_CENTISECS_PATH, "dirty_writeback_centisecs"),
            (_DIRTY_EXPIRE_CENTISECS_PATH, "dirty_expire_centisecs"),
            (_VFS_CACHE_PRESSURE_PATH, "vfs_cache_pressure"),
        ]:
            try:
                value = Path(path).read_text().strip()
                if key in self._params:
                    self._params[key]["current"] = int(value)
            except OSError:
                pass

    def _run(self, cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            cmd,
            shell=True,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode,
                cmd,
                output=result.stdout,
                stderr=result.stderr,
            )
        return result

    def _stop_mysql(self) -> None:
        self._run("sudo systemctl stop mysql", check=False)

    def _stop_mongod_service(self) -> None:
        service = str(self._workload.get("service_name", "mongod")).strip() or "mongod"
        self._run(f"sudo systemctl stop {shlex.quote(service)}", check=False)
        if service != "mongodb":
            self._run("sudo systemctl stop mongodb", check=False)
        if service != "mongod":
            self._run("sudo systemctl stop mongod", check=False)

    def _stop_mongod(self) -> None:
        self._stop_mongod_service()
        proc = self._mongod_proc
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=5)
        self._mongod_proc = None
        if self._mongod_log_fp is not None:
            try:
                self._mongod_log_fp.close()
            except Exception:
                pass
            self._mongod_log_fp = None
        safe_pattern = re.escape(_MONGODB_WORKDIR)
        self._run(f"pkill -f 'mongod.*{safe_pattern}'", check=False)

    def _umount(self) -> None:
        r = self._run(f"mountpoint -q {_MOUNT_POINT}", check=False)
        if r.returncode == 0:
            self._run(f"sudo umount {_MOUNT_POINT}")

    def _mkfs(self) -> None:
        block_size = self._get_current("block_size") or 4096
        inode_size = self._get_current("inode_size") or 256
        cmd = f"sudo mkfs.ext4 -F -b {block_size} -I {inode_size}"
        flex_bg = self._get_current("flex_block_group")
        if flex_bg is not None:
            cmd += f" -G {int(flex_bg)}"
        cmd += f" {_DEVICE}"
        self._run(cmd)

    def _mount(self) -> None:
        opts = self._build_mount_options()
        self._run(f"sudo mount -o {opts} {_DEVICE} {_MOUNT_POINT}")

    def _build_mount_options(self) -> str:
        parts: list[str] = []
        atime_opt = self._get_current("atime_option")
        parts.append(str(atime_opt) if atime_opt else "relatime")
        if journal := self._get_current("journal_option"):
            parts.append(journal)
        if barrier := self._get_current("barrier"):
            parts.append(str(barrier))
        if (commit := self._get_current("commit_interval")) is not None:
            parts.append(f"commit={commit}")
        return ",".join(parts)

    def _set_scheduler(self) -> None:
        if scheduler := self._get_current("io_scheduler"):
            self._run(f"echo {scheduler} | sudo tee {_SCHEDULER_PATH}")

    def _set_readahead(self) -> None:
        if readahead := self._get_current("readahead"):
            self._run(f"echo {readahead} | sudo tee {_READAHEAD_PATH}")

    def _set_dirty_ratio(self) -> None:
        dirty_bg = self._get_current("dirty_background_ratio")
        dirty_ratio = self._get_current("dirty_ratio")
        if dirty_bg is not None and dirty_ratio is not None and dirty_bg >= dirty_ratio:
            raise ValueError(f"Dirty Background Ratio ({dirty_bg}) must be less than Dirty Ratio ({dirty_ratio})")
        if dirty_bg is not None:
            self._run(f"echo {dirty_bg} | sudo tee {_DIRTY_BACKGROUND_RATIO_PATH}")
        if dirty_ratio is not None:
            self._run(f"echo {dirty_ratio} | sudo tee {_DIRTY_RATIO_PATH}")

    def _set_dirty_writeback_expire(self) -> None:
        writeback = self._get_current("dirty_writeback_centisecs")
        expire = self._get_current("dirty_expire_centisecs")
        if writeback is not None:
            self._run(f"echo {int(writeback)} | sudo tee {_DIRTY_WRITEBACK_CENTISECS_PATH}")
        if expire is not None:
            self._run(f"echo {int(expire)} | sudo tee {_DIRTY_EXPIRE_CENTISECS_PATH}")

    def _set_vfs_cache_pressure(self) -> None:
        val = self._get_current("vfs_cache_pressure")
        if val is not None:
            self._run(f"echo {int(val)} | sudo tee {_VFS_CACHE_PRESSURE_PATH}")

    def _prepare_workdir(self) -> None:
        self._run(f"sudo rm -rf {_MONGODB_WORKDIR}")
        for sub in ("", "/data", "/log", "/run"):
            self._run(f"sudo install -d -m 755 {_MONGODB_WORKDIR}{sub}")

    def _drop_caches(self) -> None:
        self._run("sync")
        self._run(f"echo 3 | sudo tee {_DROP_CACHES_PATH}")

    def _resolve_mongod(self) -> str:
        from_workload = str(self._workload.get("mongod_bin", "")).strip()
        if from_workload:
            path = Path(from_workload).expanduser()
            if path.exists():
                return str(path.resolve())
            raise RuntimeError(f"mongod path does not exist: {path}")
        which_bin = shutil_which("mongod")
        if which_bin:
            return which_bin
        raise RuntimeError("mongod not found; set PATH or workload.mongod_bin")

    def _ensure_pymongo(self) -> None:
        if MongoClient is None or UpdateOne is None or WriteConcern is None:
            raise RuntimeError("Missing Python package pymongo; install it with `pip install pymongo`")

    def _mongo_client(self) -> Any:
        self._ensure_pymongo()
        uri = str(self._workload.get("mongo_uri", "mongodb://127.0.0.1:27017/?directConnection=true&retryWrites=false"))
        max_pool = int(self._workload.get("driver_max_connection_pool_size", 32))
        return MongoClient(uri, appname="ext4-mongodb-bench", maxPoolSize=max_pool, retryWrites=False)

    def _wait_mongod_ready(self, timeout_s: int = 30) -> None:
        deadline = time.time() + timeout_s
        last_error = ""
        while time.time() < deadline:
            try:
                client = self._mongo_client()
                client.admin.command("ping")
                client.close()
                return
            except Exception as e:
                last_error = str(e)
                time.sleep(1)
        raise RuntimeError(f"MongoDB startup timed out; last error: {last_error}")

    def _start_mongod(self) -> None:
        if int(self._workload.get("auth_enabled", 0)) != 0:
            raise ValueError("MongoDB auth_enabled=1 is not currently supported")

        log_path = Path(str(self._workload["log_path"]))
        pid_path = Path(str(self._workload["pid_path"]))
        db_path = Path(str(self._workload["db_path"]))
        port = int(self._workload["port"])
        bind_ip = str(self._workload["bind_ip"])
        wt_cache = float(self._workload["wired_tiger_cache_size_gb"])

        log_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        db_path.mkdir(parents=True, exist_ok=True)

        self._mongod_log_fp = log_path.open("a", encoding="utf-8")
        cmd = [
            self._mongod_bin,
            "--dbpath", str(db_path),
            "--bind_ip", bind_ip,
            "--port", str(port),
            "--logpath", str(log_path),
            "--logappend",
            "--pidfilepath", str(pid_path),
            "--wiredTigerCacheSizeGB", str(wt_cache),
            "--nounixsocket",
        ]
        self._mongod_proc = subprocess.Popen(
            cmd,
            stdout=self._mongod_log_fp,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        self._wait_mongod_ready()

    def _prepare_dataset(self) -> None:
        client = self._mongo_client()
        try:
            db = client[str(self._workload["db_name"])]
            db.drop_collection(str(self._workload["collection_name"]))
            coll = db.get_collection(
                str(self._workload["collection_name"]),
                write_concern=WriteConcern(w=1, j=False),
            )
            total = int(self._workload["prepare_docs"])
            batch_size = max(1, int(self._workload["prepare_batch_size"]))
            pad = "x" * int(self._workload["doc_pad_bytes"])
            now_ts = int(time.time())
            for start in range(0, total, batch_size):
                docs = []
                end = min(total, start + batch_size)
                for doc_id in range(start, end):
                    docs.append(
                        {
                            "_id": doc_id,
                            "pad": pad,
                            "counter": 0,
                            "updated_at": now_ts,
                            "bucket": doc_id % max(1, int(self._workload["threads"])),
                        }
                    )
                coll.insert_many(docs, ordered=False)
        finally:
            client.close()

    def _partition_range(self, worker_id: int, workers: int, total: int) -> tuple[int, int]:
        base = total // workers
        rem = total % workers
        start = worker_id * base + min(worker_id, rem)
        end = start + base + (1 if worker_id < rem else 0)
        return start, end

    def _server_status_value(self, status: dict[str, Any], path: tuple[str, ...], default: float = 0.0) -> float:
        cur: Any = status
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                return default
            cur = cur[key]
        try:
            return float(cur)
        except Exception:
            return default

    def _percentile(self, values: list[float], pct: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        if len(ordered) == 1:
            return ordered[0]
        pos = (len(ordered) - 1) * pct
        lo = int(math.floor(pos))
        hi = int(math.ceil(pos))
        if lo == hi:
            return ordered[lo]
        frac = pos - lo
        return ordered[lo] * (1.0 - frac) + ordered[hi] * frac

    def _run_worker_duration(
        self,
        worker_id: int,
        deadline: float,
        payload: str,
        batch_size: int,
        total_docs: int,
    ) -> dict[str, Any]:
        client = self._mongo_client()
        try:
            db = client[str(self._workload["db_name"])]
            coll = db.get_collection(
                str(self._workload["collection_name"]),
                write_concern=WriteConcern(w=1, j=True),
            )
            start_id, end_id = self._partition_range(worker_id, max(1, int(self._workload["threads"])), total_docs)
            if end_id <= start_id:
                return {"ops": 0, "tx": 0, "lat_ms": []}
            next_id = start_id
            seq = 0
            ops_done = 0
            tx_done = 0
            lat_ms: list[float] = []
            while time.perf_counter() < deadline:
                ops = []
                for _ in range(batch_size):
                    doc_id = next_id
                    next_id += 1
                    if next_id >= end_id:
                        next_id = start_id
                    seq += 1
                    ops.append(
                        UpdateOne(
                            {"_id": doc_id},
                            {
                                "$inc": {"counter": 1},
                                "$set": {
                                    "payload": payload,
                                    "updated_by": worker_id,
                                    "updated_seq": seq,
                                },
                            },
                        )
                    )
                t0 = time.perf_counter()
                coll.bulk_write(ops, ordered=False)
                lat_ms.append((time.perf_counter() - t0) * 1000.0)
                ops_done += len(ops)
                tx_done += 1
            return {"ops": ops_done, "tx": tx_done, "lat_ms": lat_ms}
        finally:
            client.close()

    def _run_worker_total_ops(
        self,
        worker_id: int,
        shared: dict[str, Any],
        payload: str,
        batch_size: int,
        total_docs: int,
    ) -> dict[str, Any]:
        client = self._mongo_client()
        try:
            db = client[str(self._workload["db_name"])]
            coll = db.get_collection(
                str(self._workload["collection_name"]),
                write_concern=WriteConcern(w=1, j=True),
            )
            start_id, end_id = self._partition_range(worker_id, max(1, int(self._workload["threads"])), total_docs)
            if end_id <= start_id:
                return {"ops": 0, "tx": 0, "lat_ms": []}
            next_id = start_id
            seq = 0
            ops_done = 0
            tx_done = 0
            lat_ms: list[float] = []
            while True:
                with shared["lock"]:
                    remaining = int(shared["remaining"])
                    if remaining <= 0:
                        break
                    this_batch = min(batch_size, remaining)
                    shared["remaining"] = remaining - this_batch
                ops = []
                for _ in range(this_batch):
                    doc_id = next_id
                    next_id += 1
                    if next_id >= end_id:
                        next_id = start_id
                    seq += 1
                    ops.append(
                        UpdateOne(
                            {"_id": doc_id},
                            {
                                "$inc": {"counter": 1},
                                "$set": {
                                    "payload": payload,
                                    "updated_by": worker_id,
                                    "updated_seq": seq,
                                },
                            },
                        )
                    )
                t0 = time.perf_counter()
                coll.bulk_write(ops, ordered=False)
                lat_ms.append((time.perf_counter() - t0) * 1000.0)
                ops_done += len(ops)
                tx_done += 1
            return {"ops": ops_done, "tx": tx_done, "lat_ms": lat_ms}
        finally:
            client.close()

    def _run_benchmark(self) -> dict[str, Any]:
        mode = str(self._workload.get("benchmark_mode", "update_docs_partitioned_journal")).strip().lower()
        if mode != "update_docs_partitioned_journal":
            raise ValueError(f"Unsupported benchmark_mode: {mode}")

        threads = max(1, int(self._workload["threads"]))
        total_docs = int(self._workload["prepare_docs"])
        batch_size = max(1, int(self._workload["benchmark_batch_size"]))
        duration = max(0, int(self._workload.get("benchmark_duration_secs", 0)))
        total_ops = max(0, int(self._workload.get("benchmark_total_ops", 0)))
        payload_bytes = int(self._workload.get("update_payload_bytes", 256))
        payload = "y" * payload_bytes

        before_client = self._mongo_client()
        try:
            before_status = before_client.admin.command("serverStatus")
        finally:
            before_client.close()

        t0 = time.perf_counter()
        results: list[dict[str, Any]] = []
        if duration > 0:
            deadline = time.perf_counter() + duration
            with ThreadPoolExecutor(max_workers=threads) as pool:
                futures = [
                    pool.submit(self._run_worker_duration, worker_id, deadline, payload, batch_size, total_docs)
                    for worker_id in range(threads)
                ]
                for fut in futures:
                    results.append(fut.result())
        else:
            shared = {"remaining": total_ops, "lock": threading.Lock()}
            with ThreadPoolExecutor(max_workers=threads) as pool:
                futures = [
                    pool.submit(self._run_worker_total_ops, worker_id, shared, payload, batch_size, total_docs)
                    for worker_id in range(threads)
                ]
                for fut in futures:
                    results.append(fut.result())
        driver_wall = time.perf_counter() - t0

        after_client = self._mongo_client()
        try:
            after_status = after_client.admin.command("serverStatus")
        finally:
            after_client.close()

        all_lat = [lat for row in results for lat in row["lat_ms"]]
        total_done_ops = sum(int(row["ops"]) for row in results)
        total_done_tx = sum(int(row["tx"]) for row in results)
        ops_per_sec = total_done_ops / max(driver_wall, 1e-9)
        tx_per_sec = total_done_tx / max(driver_wall, 1e-9)
        bw_mb_s = (ops_per_sec * payload_bytes) / (1024.0 * 1024.0)
        lat_avg = statistics.mean(all_lat) if all_lat else 0.0
        lat_stddev = statistics.pstdev(all_lat) if len(all_lat) > 1 else 0.0

        return {
            "benchmark": mode,
            "ops_per_sec": float(ops_per_sec),
            "tx_per_sec": float(tx_per_sec),
            "ops_per_tx": float(total_done_ops / max(total_done_tx, 1)),
            "bw_mb_s": float(bw_mb_s),
            "payload_bytes": int(payload_bytes),
            "latency_samples_count": int(len(all_lat)),
            "lat_ms": float(lat_avg),
            "lat_avg_ms": float(lat_avg),
            "lat_stddev_ms": float(lat_stddev),
            "lat_min_ms": float(min(all_lat) if all_lat else 0.0),
            "lat_max_ms": float(max(all_lat) if all_lat else 0.0),
            "lat_p50_ms": float(self._percentile(all_lat, 0.50)),
            "lat_p75_ms": float(self._percentile(all_lat, 0.75)),
            "lat_p90_ms": float(self._percentile(all_lat, 0.90)),
            "lat_p95_ms": float(self._percentile(all_lat, 0.95)),
            "lat_p99_ms": float(self._percentile(all_lat, 0.99)),
            "lat_p99_9_ms": float(self._percentile(all_lat, 0.999)),
            "lat_p99_99_ms": float(self._percentile(all_lat, 0.9999)),
            "total_ops": int(total_done_ops),
            "total_tx": int(total_done_tx),
            "driver_wall_time_s": float(driver_wall),
            "server_opcounters_update": self._server_status_value(after_status, ("opcounters", "update")) - self._server_status_value(before_status, ("opcounters", "update")),
            "server_metrics_document_updated": self._server_status_value(after_status, ("metrics", "document", "updated")) - self._server_status_value(before_status, ("metrics", "document", "updated")),
            "server_wt_log_bytes_written": self._server_status_value(after_status, ("wiredTiger", "log", "log bytes written")) - self._server_status_value(before_status, ("wiredTiger", "log", "log bytes written")),
            "server_wt_cache_bytes": self._server_status_value(after_status, ("wiredTiger", "cache", "bytes currently in the cache")),
            "server_connections_current": self._server_status_value(after_status, ("connections", "current")),
        }

    def _score(self, metrics: dict[str, Any]) -> float:
        return round(float(metrics["ops_per_sec"]), 4)

    def _validate_constants(self) -> None:
        validate_host_config("MongoDBController")

    def _reset_params(self) -> None:
        for p in self._params.values():
            p["current"] = p["default"]

    def _get_current(self, name: str) -> Any:
        return self._params.get(name, {}).get("current")


def shutil_which(cmd: str) -> str:
    result = subprocess.run(f"command -v {shlex.quote(cmd)}", shell=True, capture_output=True, text=True)
    if result.returncode == 0:
        return result.stdout.strip()
    return ""
