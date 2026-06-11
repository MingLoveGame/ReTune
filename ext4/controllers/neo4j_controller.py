"""
neo4j_controller.py
===================
Ext4 + Neo4j experiment controller.
"""

from __future__ import annotations

import json
import math
import os
import re
import signal
import statistics
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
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
    NEO4J_BASE_CONF_DIR as _NEO4J_BASE_CONF_DIR,
    NEO4J_HOME as _NEO4J_HOME,
    MOUNT_POINT as _MOUNT_POINT,
    NEO4J_WORKDIR as _NEO4J_WORKDIR,
    READAHEAD_PATH as _READAHEAD_PATH,
    SCHEDULER_PATH as _SCHEDULER_PATH,
    VFS_CACHE_PRESSURE_PATH as _VFS_CACHE_PRESSURE_PATH,
    expand_workload,
    validate_host_config,
)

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
    "neo4j_bin": "",
    "neo4j_home": _NEO4J_HOME,
    "base_conf_dir": _NEO4J_BASE_CONF_DIR,
    "service_name": "neo4j",
    "bolt_uri": "bolt://127.0.0.1:7687",
    "database": "neo4j",
    "auth_enabled": 0,
    "username": "neo4j",
    "password": "neo4j",
    "heap_initial_size": "2G",
    "heap_max_size": "4G",
    "pagecache_size": "4G",
    "prepare_accounts": 200000,
    "prepare_batch_size": 5000,
    "account_pad_bytes": 64,
    "threads": 8,
    "driver_max_connection_pool_size": 16,
    "benchmark_controller_mode": "current",
    "benchmark_duration_secs": 0,
    "benchmark_total_ops": 200000,
    "benchmark_batch_size": 1000,
    "benchmark_subtx_rows": 5,
    "event_payload_bytes": 256,
    "benchmark_mode": "create_events",
}


class Neo4jController:
    def __init__(self, config_path: str = "configs/ext4_search_space.json", workload_path: str | None = None):
        self._config_path = Path(config_path)
        self._params: dict[str, dict[str, Any]] = {}
        self._workload: dict[str, Any] = {}
        self._neo4j_proc: subprocess.Popen[str] | None = None
        self._neo4j_log_fh = None
        self._runtime_conf_dir: Path | None = None
        self._validate_constants()
        self._load_config()
        self._load_workload(workload_path)
        self._neo4j_bin = self._resolve_neo4j_bin()
        LOGGER.info(f"[Neo4jController] neo4j binary: {self._neo4j_bin}")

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
        LOGGER.info(f"  Neo4jController current configuration  ({self._config_path})")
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
            LOGGER.info("  Neo4j Workload parameters")
            LOGGER.info(f"{'='*58}")
            for k, v in self._workload.items():
                LOGGER.info(f"  {k:30s}: {v}")
        LOGGER.info(f"\n{'='*58}\n")

    def reset_environment(self) -> None:
        LOGGER.info("[Neo4jController] Resetting parameters to defaults...")
        self._reset_params()
        LOGGER.info("[Neo4jController] Reinitializing environment...")
        self._apply_env_reset()
        LOGGER.info("[Neo4jController] Environment reset complete")

    def shutdown(self) -> None:
        self._stop_neo4j()

    def evaluate(self, drop_caches: bool = False) -> dict[str, Any]:
        config = self.get_current_config()
        t0 = time.time()

        LOGGER.info("[Neo4jController] Starting evaluation...")
        self._apply_env_reset()

        LOGGER.info("[Neo4jController] Starting Neo4j...")
        self._start_neo4j()

        LOGGER.info("[Neo4jController] Preparing graph data...")
        self._prepare_graph()

        if drop_caches:
            LOGGER.info("[Neo4jController] Dropping system caches...")
            self._drop_caches()

        LOGGER.info("[Neo4jController] Running Neo4j benchmark...")
        metrics = self._run_benchmark()

        wall_time = time.time() - t0
        metrics["wall_time_s"] = round(wall_time, 1)
        metrics["score"] = self._score(metrics)
        metrics["config"] = {
            "ext4": config,
            "workload": dict(self._workload),
        }
        LOGGER.info(
            f"[Neo4jController] Evaluation complete in {metrics['wall_time_s']:.1f} seconds, "
            f"OPS={metrics['ops_per_sec']:.1f}, score={metrics['score']:.1f}"
        )
        return metrics

    def _apply_env_reset(self) -> None:
        LOGGER.info("[Neo4jController] [1/11] Stopping MySQL to release the mount point...")
        self._stop_mysql()

        LOGGER.info("[Neo4jController] [2/11] Stopping Neo4j...")
        self._stop_neo4j()

        LOGGER.info("[Neo4jController] [3/11] Unmounting partition...")
        self._umount()

        LOGGER.info("[Neo4jController] [4/11] Formatting partition (mkfs.ext4)...")
        self._mkfs()

        LOGGER.info("[Neo4jController] [5/11] Mounting partition...")
        self._mount()

        LOGGER.info("[Neo4jController] [6/11] Setting I/O scheduler...")
        self._set_scheduler()

        LOGGER.info("[Neo4jController] [7/11] Setting readahead...")
        self._set_readahead()

        LOGGER.info("[Neo4jController] [8/11] Setting dirty ratios...")
        self._set_dirty_ratio()

        LOGGER.info("[Neo4jController] [9/11] Setting dirty writeback/expire...")
        self._set_dirty_writeback_expire()

        LOGGER.info("[Neo4jController] [10/11] Setting VFS cache pressure...")
        self._set_vfs_cache_pressure()

        LOGGER.info("[Neo4jController] [11/11] Preparing Neo4j workdir...")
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
                    LOGGER.warning("[Neo4jController] Ignoring unknown workload fields: %s", unknown)
                wl.update({k: v for k, v in overrides.items() if k in _DEFAULT_WORKLOAD})
                LOGGER.info(f"[Neo4jController] Loaded workload: {p}")
            else:
                LOGGER.warning("[Neo4jController] Workload file not found: %s; using defaults", p)
        else:
            LOGGER.info("[Neo4jController] No workload file specified; using defaults")

        self._workload = wl
        LOGGER.info("[Neo4jController] workload parameters:")
        for k, v in self._workload.items():
            LOGGER.info(f"[Neo4jController]   {k}: {v}")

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

    def _run(self, cmd: str, check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        result = subprocess.run(
            cmd,
            shell=True,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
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

    def _cleanup_mountpoint_holders(self) -> None:
        if shutil.which("lsof"):
            holders = self._run(f"sudo lsof +D {_MOUNT_POINT}", check=False)
            text = "\n".join(x for x in [holders.stdout.strip(), holders.stderr.strip()] if x).strip()
            if text:
                LOGGER.warning("[Neo4jController] Mount point still has open files:")
                LOGGER.warning(text)

        # Also clean command-line matches to catch JVMs spawned by neo4j console.
        # Restrict matches to real neo4j/java processes, not wrapper commands.
        pgrep = self._run(
            f"ps -eo pid=,args= | grep -E 'neo4j|org.neo4j.server|{re.escape(_NEO4J_WORKDIR)}' | grep -v grep",
            check=False,
        )
        for line in pgrep.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if not parts:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            cmd = parts[1] if len(parts) > 1 else ""
            if pid == os.getpid():
                continue
            lower = cmd.lower()
            if any(x in lower for x in ["python", "bash", "sudo ", "timeout ", "grep "]):
                continue
            if not any(
                x in lower
                for x in [
                    "/usr/bin/neo4j",
                    "org.neo4j.server",
                    "java",
                    f"{_NEO4J_WORKDIR}/",
                ]
            ):
                continue
            self._run(f"sudo kill -9 {pid}", check=False)

    def _stop_neo4j(self) -> None:
        service = str(self._workload.get("service_name", "neo4j"))
        self._run(f"sudo systemctl stop {service}", check=False)
        if self._neo4j_proc is not None:
            if self._neo4j_proc.poll() is None:
                try:
                    pgid = os.getpgid(self._neo4j_proc.pid)
                    os.killpg(pgid, signal.SIGTERM)
                except Exception:
                    self._neo4j_proc.terminate()
                try:
                    self._neo4j_proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    try:
                        pgid = os.getpgid(self._neo4j_proc.pid)
                        os.killpg(pgid, signal.SIGKILL)
                    except Exception:
                        self._neo4j_proc.kill()
                    self._neo4j_proc.wait(timeout=10)
            self._neo4j_proc = None
        if self._neo4j_log_fh is not None:
            try:
                self._neo4j_log_fh.close()
            except Exception:
                pass
            self._neo4j_log_fh = None
        if self._runtime_conf_dir and self._runtime_conf_dir.exists():
            shutil.rmtree(self._runtime_conf_dir, ignore_errors=True)
            self._runtime_conf_dir = None
        self._cleanup_mountpoint_holders()

    def _umount(self) -> None:
        r = self._run(f"mountpoint -q {_MOUNT_POINT}", check=False)
        if r.returncode == 0:
            self._run("sync", check=False)
            first = self._run(f"sudo umount {_MOUNT_POINT}", check=False)
            if first.returncode == 0:
                return

            stderr = (first.stderr or "").strip()
            stdout = (first.stdout or "").strip()
            detail = stderr or stdout or "unknown error"
            LOGGER.warning("[Neo4jController] umount failed; diagnosing and retrying: %s", detail)

            if shutil.which("fuser"):
                holders = self._run(f"sudo fuser -vm {_MOUNT_POINT}", check=False)
                holders_text = "\n".join(x for x in [holders.stdout.strip(), holders.stderr.strip()] if x).strip()
                if holders_text:
                    LOGGER.warning("[Neo4jController] Mount point holders:")
                    LOGGER.warning(holders_text)
                self._run(f"sudo fuser -km {_MOUNT_POINT}", check=False)
                time.sleep(2.0)

            second = self._run(f"sudo umount {_MOUNT_POINT}", check=False)
            if second.returncode == 0:
                return

            if shutil.which("fuser"):
                holders = self._run(f"sudo fuser -vm {_MOUNT_POINT}", check=False)
                holders_text = "\n".join(x for x in [holders.stdout.strip(), holders.stderr.strip()] if x).strip()
                if holders_text:
                    LOGGER.warning("[Neo4jController] Mount point holders:")
                    LOGGER.warning(holders_text)

            raise subprocess.CalledProcessError(
                second.returncode,
                f"sudo umount {_MOUNT_POINT}",
                output=second.stdout,
                stderr=second.stderr,
            )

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
        if atime_opt:
            parts.append(str(atime_opt))
        else:
            parts.append("noatime")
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
        self._run(f"sudo rm -rf {_NEO4J_WORKDIR}")
        for subdir in ["data", "logs", "import", "run", "tmp"]:
            self._run(f"sudo install -d -m 755 {_NEO4J_WORKDIR}/{subdir}")

    def _drop_caches(self) -> None:
        self._run("sync")
        self._run(f"echo 3 | sudo tee {_DROP_CACHES_PATH}")

    def _resolve_neo4j_bin(self) -> str:
        from_workload = str(self._workload.get("neo4j_bin", "")).strip()
        if from_workload:
            path = Path(from_workload).expanduser()
            if path.exists():
                return str(path.resolve())
            raise RuntimeError(f"neo4j path does not exist: {path}")

        from_env = os.environ.get("NEO4J_BIN", "").strip()
        if from_env:
            path = Path(from_env).expanduser()
            if path.exists():
                return str(path.resolve())
            raise RuntimeError(f"NEO4J_BIN does not exist: {path}")

        which_bin = shutil.which("neo4j")
        if which_bin:
            return str(Path(which_bin).resolve())
        raise RuntimeError("neo4j not found; set PATH or NEO4J_BIN")

    def _runtime_paths(self) -> dict[str, Path]:
        return {
            "root": Path(_NEO4J_WORKDIR),
            "data": Path(_NEO4J_WORKDIR) / "data",
            "logs": Path(_NEO4J_WORKDIR) / "logs",
            "import": Path(_NEO4J_WORKDIR) / "import",
            "run": Path(_NEO4J_WORKDIR) / "run",
            "tmp": Path(_NEO4J_WORKDIR) / "tmp",
        }

    def _build_neo4j_runtime_conf(self) -> Path:
        wl = self._workload
        runtime_paths = self._runtime_paths()
        base_conf_dir = Path(str(wl["base_conf_dir"])).expanduser()
        conf_dir = runtime_paths["tmp"] / "neo4j-conf"
        conf_dir.mkdir(parents=True, exist_ok=True)

        if base_conf_dir.exists():
            for src in base_conf_dir.iterdir():
                if src.is_file():
                    shutil.copy2(src, conf_dir / src.name)

        base_conf = base_conf_dir / "neo4j.conf"
        base_lines: list[str] = []
        if base_conf.exists():
            base_lines = base_conf.read_text(encoding="utf-8").splitlines()

        override_keys = {
            "server.directories.data",
            "server.directories.logs",
            "server.directories.import",
            "server.directories.run",
            "server.memory.heap.initial_size",
            "server.memory.heap.max_size",
            "server.memory.pagecache.size",
            "dbms.security.auth_enabled",
            "initial.dbms.default_database",
            "server.default_listen_address",
            "server.default_advertised_address",
            "server.bolt.listen_address",
            "server.http.listen_address",
            "server.config.strict_validation.enabled",
        }

        filtered: list[str] = []
        for line in base_lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                filtered.append(line)
                continue
            key = stripped.split("=", 1)[0].strip()
            if key not in override_keys:
                filtered.append(line)

        filtered.extend(
            [
                "",
                "# ext4 tuning runtime overrides",
                "server.config.strict_validation.enabled=false",
                f"server.directories.data={runtime_paths['data']}",
                f"server.directories.logs={runtime_paths['logs']}",
                f"server.directories.import={runtime_paths['import']}",
                f"server.directories.run={runtime_paths['run']}",
                f"server.memory.heap.initial_size={wl['heap_initial_size']}",
                f"server.memory.heap.max_size={wl['heap_max_size']}",
                f"server.memory.pagecache.size={wl['pagecache_size']}",
                f"dbms.security.auth_enabled={'true' if int(wl['auth_enabled']) else 'false'}",
                f"initial.dbms.default_database={wl['database']}",
                "server.default_listen_address=127.0.0.1",
                "server.default_advertised_address=127.0.0.1",
                "server.bolt.listen_address=:7687",
                "server.http.listen_address=:7474",
            ]
        )
        (conf_dir / "neo4j.conf").write_text("\n".join(filtered) + "\n", encoding="utf-8")
        return conf_dir

    def _connect_driver(self):
        try:
            from neo4j import GraphDatabase
        except ImportError as e:
            raise RuntimeError("Missing Python package neo4j; install it with `pip install neo4j`") from e

        wl = self._workload
        uri = str(wl["bolt_uri"])
        kwargs: dict[str, Any] = {
            "max_connection_pool_size": int(wl.get("driver_max_connection_pool_size", 16)),
        }
        if int(wl["auth_enabled"]):
            auth = (str(wl["username"]), str(wl["password"]))
            return GraphDatabase.driver(uri, auth=auth, **kwargs)
        return GraphDatabase.driver(uri, **kwargs)

    def _wait_neo4j_ready(self, timeout_s: float = 60.0) -> None:
        deadline = time.time() + timeout_s
        last_error = ""
        while time.time() < deadline:
            if self._neo4j_proc is not None and self._neo4j_proc.poll() is not None:
                raise RuntimeError("Neo4j exited early; check neo4j_console.log")
            try:
                with self._connect_driver() as driver:
                    driver.verify_connectivity()
                    with driver.session(database=str(self._workload["database"])) as session:
                        session.run("RETURN 1 AS ok").consume()
                return
            except Exception as e:
                last_error = str(e)
                time.sleep(1.0)
        raise RuntimeError(f"Neo4j startup timed out; last error: {last_error}")

    def _start_neo4j(self) -> None:
        wl = self._workload
        home_dir = Path(str(wl["neo4j_home"])).expanduser()
        if not home_dir.exists():
            raise RuntimeError(f"neo4j_home does not exist: {home_dir}")

        conf_dir = self._build_neo4j_runtime_conf()
        self._runtime_conf_dir = conf_dir

        log_path = self._runtime_paths()["logs"] / "neo4j_console.log"
        self._neo4j_log_fh = open(log_path, "w", encoding="utf-8")
        env = os.environ.copy()
        env["NEO4J_HOME"] = str(home_dir)
        env["NEO4J_CONF"] = str(conf_dir)

        self._neo4j_proc = subprocess.Popen(
            [self._neo4j_bin, "console"],
            stdout=self._neo4j_log_fh,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            start_new_session=True,
        )
        self._wait_neo4j_ready()

    def _pad(self, size: int) -> str:
        if size <= 0:
            return ""
        return "x" * int(size)

    def _run_cypher(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        driver=None,
        session=None,
    ) -> list[dict[str, Any]]:
        if session is not None:
            result = session.run(query, parameters=params or {})
            records = [dict(r.data()) for r in result]
            result.consume()
            return records
        if driver is None:
            with self._connect_driver() as owned_driver:
                return self._run_cypher(query, params=params, driver=owned_driver)
        with driver.session(database=str(self._workload["database"])) as owned_session:
            return self._run_cypher(query, params=params, session=owned_session)

    def _prepare_graph(self) -> None:
        wl = self._workload
        mode = str(wl.get("benchmark_mode", "create_events")).strip().lower()
        prepare_accounts = int(wl["prepare_accounts"])
        batch_size = int(wl["prepare_batch_size"])
        pad = self._pad(int(wl["account_pad_bytes"]))

        if mode == "append_only_events" or prepare_accounts <= 0:
            return
        if batch_size <= 0:
            raise ValueError("prepare_batch_size must be > 0")

        with self._connect_driver() as driver:
            self._run_cypher(
                "CREATE CONSTRAINT account_id IF NOT EXISTS FOR (a:Account) REQUIRE a.id IS UNIQUE",
                driver=driver,
            )

            for start_id in range(1, prepare_accounts + 1, batch_size):
                end_id = min(prepare_accounts, start_id + batch_size - 1)
                self._run_cypher(
                    """
                    UNWIND range($start_id, $end_id) AS aid
                    CREATE (:Account {id: aid, event_count: 0, pad: $pad})
                    RETURN count(*) AS created
                    """,
                    {"start_id": start_id, "end_id": end_id, "pad": pad},
                    driver=driver,
                )

    def _run_batch(
        self,
        session,
        start_id: int,
        batch_ops: int,
        payload: str,
        account_count: int,
        worker_id: int = 0,
    ) -> tuple[int, float, int]:
        mode = str(self._workload.get("benchmark_mode", "create_events")).strip().lower()
        if mode == "append_only_events":
            query = """
            UNWIND range($start_id, $end_id) AS eid
            CREATE (:Event {id: eid, ts: timestamp(), payload: $payload})
            RETURN count(*) AS ops
            """
            params = {
                "start_id": start_id,
                "end_id": start_id + batch_ops - 1,
                "payload": payload,
            }
            tx_count = 1
        elif mode == "update_accounts_small_tx":
            query = """
            UNWIND range($start_id, $end_id) AS eid
            WITH eid, 1 + ((eid * 17) % $account_count) AS aid, $payload AS payload
            MATCH (a:Account {id: aid})
            SET a.event_count = a.event_count + 1,
                a.last_ts = timestamp(),
                a.last_payload = payload
            RETURN count(*) AS ops
            """
            params = {
                "start_id": start_id,
                "end_id": start_id + batch_ops - 1,
                "account_count": int(account_count),
                "payload": payload,
            }
            tx_count = 1
        elif mode == "update_accounts_partitioned_subtx":
            threads = max(1, int(self._workload["threads"]))
            partition_size = max(1, int(math.ceil(max(account_count, 1) / threads)))
            partition_start = worker_id * partition_size + 1
            partition_end = min(account_count, partition_start + partition_size - 1)
            partition_span = max(1, partition_end - partition_start + 1)
            subtx_rows = max(1, int(self._workload.get("benchmark_subtx_rows", 5)))
            query = f"""
            UNWIND range($start_id, $end_id) AS eid
            WITH $partition_start + ((eid - $start_id) % $partition_span) AS aid, $payload AS payload
            CALL (aid, payload) {{
              MATCH (a:Account {{id: aid}})
              SET a.event_count = a.event_count + 1,
                  a.last_ts = timestamp(),
                  a.last_payload = payload
            }} IN TRANSACTIONS OF {subtx_rows} ROWS
            RETURN count(*) AS ops
            """
            params = {
                "start_id": start_id,
                "end_id": start_id + batch_ops - 1,
                "partition_start": int(partition_start),
                "partition_span": int(partition_span),
                "payload": payload,
            }
            tx_count = int(math.ceil(batch_ops / subtx_rows))
        else:
            query = """
            UNWIND range($start_id, $end_id) AS eid
            WITH eid, 1 + ((eid - 1) % $account_count) AS aid, $payload AS payload
            MATCH (a:Account {id: aid})
            CREATE (e:Event {id: eid, ts: timestamp(), payload: payload})
            CREATE (a)-[:HAS_EVENT]->(e)
            SET a.event_count = a.event_count + 1, a.last_ts = e.ts
            RETURN count(*) AS ops
            """
            params = {
                "start_id": start_id,
                "end_id": start_id + batch_ops - 1,
                "account_count": int(account_count),
                "payload": payload,
            }
            tx_count = 1
        t0 = time.time()
        rows = self._run_cypher(query, params, session=session)
        elapsed = time.time() - t0
        ops = int(rows[0]["ops"]) if rows and "ops" in rows[0] else batch_ops
        return ops, elapsed, tx_count

    def _run_batch_legacy(self, driver, start_id: int, batch_ops: int, payload: str, account_count: int) -> tuple[int, float, int]:
        mode = str(self._workload.get("benchmark_mode", "create_events")).strip().lower()
        if mode == "append_only_events":
            query = """
            UNWIND range($start_id, $end_id) AS eid
            CREATE (:Event {id: eid, ts: timestamp(), payload: $payload})
            RETURN count(*) AS ops
            """
            params = {
                "start_id": start_id,
                "end_id": start_id + batch_ops - 1,
                "payload": payload,
            }
            tx_count = 1
        elif mode == "update_accounts_small_tx":
            query = """
            UNWIND range($start_id, $end_id) AS eid
            WITH eid, 1 + ((eid * 17) % $account_count) AS aid, $payload AS payload
            MATCH (a:Account {id: aid})
            SET a.event_count = a.event_count + 1,
                a.last_ts = timestamp(),
                a.last_payload = payload
            RETURN count(*) AS ops
            """
            params = {
                "start_id": start_id,
                "end_id": start_id + batch_ops - 1,
                "account_count": int(account_count),
                "payload": payload,
            }
            tx_count = 1
        else:
            query = """
            UNWIND range($start_id, $end_id) AS eid
            WITH eid, 1 + ((eid - 1) % $account_count) AS aid, $payload AS payload
            MATCH (a:Account {id: aid})
            CREATE (e:Event {id: eid, ts: timestamp(), payload: payload})
            CREATE (a)-[:HAS_EVENT]->(e)
            SET a.event_count = a.event_count + 1, a.last_ts = e.ts
            RETURN count(*) AS ops
            """
            params = {
                "start_id": start_id,
                "end_id": start_id + batch_ops - 1,
                "account_count": int(account_count),
                "payload": payload,
            }
            tx_count = 1
        t0 = time.time()
        rows = self._run_cypher(query, params, driver=driver)
        elapsed = time.time() - t0
        ops = int(rows[0]["ops"]) if rows and "ops" in rows[0] else batch_ops
        return ops, elapsed, tx_count

    def _run_worker(
        self,
        driver,
        worker_id: int,
        total_batches: int,
        batch_size: int,
        total_ops: int,
        payload: str,
        account_count: int,
        deadline: float | None = None,
    ) -> tuple[int, float, list[float], int]:
        total_done = 0
        total_elapsed = 0.0
        total_tx = 0
        latency_samples_ms: list[float] = []
        stride = max(1, int(self._workload["threads"]))
        with driver.session(database=str(self._workload["database"])) as session:
            batch_idx = worker_id
            while True:
                if deadline is not None:
                    if time.time() >= deadline:
                        break
                    ops = batch_size
                else:
                    if batch_idx >= total_batches:
                        break
                    ops = min(batch_size, total_ops - batch_idx * batch_size)
                start_id = batch_idx * batch_size + 1
                done, elapsed, tx_done = self._run_batch(
                    session,
                    start_id,
                    ops,
                    payload,
                    account_count,
                    worker_id=worker_id,
                )
                total_done += int(done)
                total_elapsed += float(elapsed)
                total_tx += int(tx_done)
                if done > 0:
                    latency_samples_ms.append((elapsed * 1000.0) / done)
                batch_idx += stride
        return total_done, total_elapsed, latency_samples_ms, total_tx

    def _run_benchmark_legacy_v6(self) -> dict[str, Any]:
        wl = self._workload
        mode = str(wl.get("benchmark_mode", "create_events")).strip().lower()
        total_ops = int(wl.get("benchmark_total_ops", 0))
        batch_size = int(wl["benchmark_batch_size"])
        threads = int(wl["threads"])
        account_count = int(wl["prepare_accounts"])
        payload = self._pad(int(wl["event_payload_bytes"]))

        if total_ops <= 0:
            raise ValueError("legacy v6 mode requires benchmark_total_ops > 0")
        if batch_size <= 0:
            raise ValueError("benchmark_batch_size must be > 0")
        if mode not in {"create_events", "append_only_events", "update_accounts_small_tx"}:
            raise ValueError(f"Unsupported benchmark_mode: {mode}")

        total_batches = int(math.ceil(total_ops / max(batch_size, 1)))
        latency_samples_ms: list[float] = []
        total_done = 0
        total_elapsed = 0.0
        total_tx = 0

        items: list[tuple[int, int]] = []
        for idx in range(total_batches):
            start_id = idx * batch_size + 1
            ops = min(batch_size, total_ops - idx * batch_size)
            items.append((start_id, ops))

        t0 = time.time()
        with self._connect_driver() as driver:
            with ThreadPoolExecutor(max_workers=max(1, threads)) as executor:
                futures = [
                    executor.submit(self._run_batch_legacy, driver, start_id, ops, payload, account_count)
                    for start_id, ops in items
                ]
                for future in as_completed(futures):
                    done, elapsed, tx_done = future.result()
                    total_done += int(done)
                    total_elapsed += float(elapsed)
                    total_tx += int(tx_done)
                    if done > 0:
                        latency_samples_ms.append((elapsed * 1000.0) / done)
        wall = time.time() - t0

        return self._build_benchmark_metrics(
            benchmark=mode,
            total_done=total_done,
            total_tx=total_tx,
            total_elapsed=total_elapsed,
            wall=wall,
            payload_len=len(payload),
            latency_samples_ms=latency_samples_ms,
        )

    def _run_benchmark(self) -> dict[str, Any]:
        wl = self._workload
        controller_mode = str(wl.get("benchmark_controller_mode", "current")).strip().lower()
        if controller_mode == "v6_legacy":
            return self._run_benchmark_legacy_v6()
        if controller_mode != "current":
            raise ValueError(f"Unsupported benchmark_controller_mode: {controller_mode}")

        mode = str(wl.get("benchmark_mode", "create_events")).strip().lower()
        total_ops = int(wl.get("benchmark_total_ops", 0))
        duration_secs = int(wl.get("benchmark_duration_secs", 0) or 0)
        batch_size = int(wl["benchmark_batch_size"])
        threads = int(wl["threads"])
        account_count = int(wl["prepare_accounts"])
        payload = self._pad(int(wl["event_payload_bytes"]))

        if batch_size <= 0:
            raise ValueError("benchmark_batch_size must be > 0")
        if total_ops <= 0 and duration_secs <= 0:
            raise ValueError("benchmark_total_ops or benchmark_duration_secs must be > 0")
        if mode not in {
            "create_events",
            "append_only_events",
            "update_accounts_small_tx",
            "update_accounts_partitioned_subtx",
        }:
            raise ValueError(f"Unsupported benchmark_mode: {mode}")

        total_batches = int(math.ceil(total_ops / max(batch_size, 1)))
        latency_samples_ms: list[float] = []
        total_done = 0
        total_elapsed = 0.0
        total_tx = 0

        with self._connect_driver() as driver:
            t0 = time.time()
            deadline = (t0 + duration_secs) if duration_secs > 0 else None
            with ThreadPoolExecutor(max_workers=max(1, threads)) as executor:
                futures = [
                    executor.submit(
                        self._run_worker,
                        driver,
                        worker_id,
                        total_batches,
                        batch_size,
                        total_ops,
                        payload,
                        account_count,
                        deadline,
                    )
                    for worker_id in range(max(1, threads))
                ]
                for future in as_completed(futures):
                    done, elapsed, lat_list, tx_done = future.result()
                    total_done += int(done)
                    total_elapsed += float(elapsed)
                    total_tx += int(tx_done)
                    latency_samples_ms.extend(lat_list)
        wall = time.time() - t0

        return self._build_benchmark_metrics(
            benchmark=mode,
            total_done=total_done,
            total_tx=total_tx,
            total_elapsed=total_elapsed,
            wall=wall,
            payload_len=len(payload),
            latency_samples_ms=latency_samples_ms,
        )

    def _build_benchmark_metrics(
        self,
        *,
        benchmark: str,
        total_done: int,
        total_tx: int,
        total_elapsed: float,
        wall: float,
        payload_len: int,
        latency_samples_ms: list[float],
    ) -> dict[str, Any]:
        ops_per_sec = total_done / max(wall, 1e-9)
        tx_per_sec = total_tx / max(wall, 1e-9)
        payload_mb_s = (total_done * payload_len) / max(wall, 1e-9) / (1024.0 * 1024.0)

        samples = sorted(float(x) for x in latency_samples_ms)

        def _pct(p: float) -> float:
            if not samples:
                return 0.0
            idx = int(round((len(samples) - 1) * p))
            idx = max(0, min(len(samples) - 1, idx))
            return float(samples[idx])

        lat_avg_ms = (total_elapsed * 1000.0) / max(total_done, 1)
        lat_min_ms = float(samples[0]) if samples else 0.0
        lat_max_ms = float(samples[-1]) if samples else 0.0
        lat_stddev_ms = float(statistics.pstdev(samples)) if len(samples) > 1 else 0.0

        return {
            "benchmark": benchmark,
            "ops_per_sec": float(ops_per_sec),
            "tx_per_sec": float(tx_per_sec),
            "ops_per_tx": float(total_done / max(total_tx, 1)),
            "bw_mb_s": float(payload_mb_s),
            "payload_bytes": int(payload_len),
            "lat_ms": float(lat_avg_ms),
            "lat_avg_ms": float(lat_avg_ms),
            "lat_avg_us": float(lat_avg_ms * 1000.0),
            "lat_min_ms": float(lat_min_ms),
            "lat_max_ms": float(lat_max_ms),
            "lat_stddev_ms": float(lat_stddev_ms),
            "lat_stddev_us": float(lat_stddev_ms * 1000.0),
            "lat_p50_ms": _pct(0.50),
            "lat_p75_ms": _pct(0.75),
            "lat_p90_ms": _pct(0.90),
            "lat_p95_ms": _pct(0.95),
            "lat_p99_ms": _pct(0.99),
            "lat_p99_9_ms": _pct(0.999),
            "lat_p99_99_ms": _pct(0.9999),
            "latency_samples_count": int(len(samples)),
            "total_ops": int(total_done),
            "total_tx": int(total_tx),
            "driver_wall_time_s": round(wall, 3),
        }

    def _score(self, metrics: dict[str, Any]) -> float:
        return round(float(metrics["ops_per_sec"]), 4)

    def _validate_constants(self) -> None:
        validate_host_config("Neo4jController")

    def _reset_params(self) -> None:
        for p in self._params.values():
            p["current"] = p["default"]

    def _get_current(self, name: str) -> Any:
        return self._params.get(name, {}).get("current")
