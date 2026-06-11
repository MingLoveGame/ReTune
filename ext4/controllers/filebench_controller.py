"""Controller for ext4 + Filebench experiments."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from common.logging_utils import configure_logging, get_logger
from controllers.env_config import (
    DEVICE as _DEVICE,
    DIRTY_BACKGROUND_RATIO_PATH as _DIRTY_BACKGROUND_RATIO_PATH,
    DIRTY_EXPIRE_CENTISECS_PATH as _DIRTY_EXPIRE_CENTISECS_PATH,
    DIRTY_RATIO_PATH as _DIRTY_RATIO_PATH,
    DIRTY_WRITEBACK_CENTISECS_PATH as _DIRTY_WRITEBACK_CENTISECS_PATH,
    DROP_CACHES_PATH as _DROP_CACHES_PATH,
    FILEBENCH_WORKDIR as _FILEBENCH_WORKDIR,
    MOUNT_POINT as _MOUNT_POINT,
    NR_REQUESTS_PATH as _NR_REQUESTS_PATH,
    READAHEAD_PATH as _READAHEAD_PATH,
    SCHEDULER_PATH as _SCHEDULER_PATH,
    VFS_CACHE_PRESSURE_PATH as _VFS_CACHE_PRESSURE_PATH,
    expand_workload,
    validate_host_config,
)

LOGGER = get_logger(__name__)

# key -> (min, max, step)
_CONTINUOUS_INT_RANGES: dict[str, tuple[int, int, int]] = {
    # Filebench uses wider ranges to explore more aggressive writeback and cache settings.
    "commit_interval": (1, 120, 1),
    "readahead": (64, 4096, 64),
    "dirty_background_ratio": (1, 40, 1),
    "dirty_ratio": (20, 90, 1),
    "dirty_writeback_centisecs": (100, 2000, 100),
    "dirty_expire_centisecs": (500, 10000, 500),
    "vfs_cache_pressure": (50, 300, 10),
}

_RUNTIME_INT_KEYS: set[str] = {
    "nr_requests",
    "dirty_writeback_centisecs",
    "dirty_expire_centisecs",
    "vfs_cache_pressure",
}

_PROFILE_TEMPLATES: dict[str, str] = {
    "fileserver": """
set $dir={dir}
set $nfiles={nfiles}
set $meandirwidth={meandirwidth}
set $filesize={filesize}
set $nthreads={nthreads}
set $iosize={iosize}
set $meanappendsize={meanappendsize}
set $runtime={runtime}

define fileset name=bigfileset,path=$dir,size=$filesize,entries=$nfiles,dirwidth=$meandirwidth,prealloc=80

define process name=filereader,instances=1 {{
  thread name=filereaderthread,memsize=10m,instances=$nthreads {{
    flowop createfile name=createfile1,filesetname=bigfileset,fd=1
    flowop writewholefile name=wrtfile1,srcfd=1,fd=1,iosize=$iosize
    flowop closefile name=closefile1,fd=1
    flowop openfile name=openfile1,filesetname=bigfileset,fd=1
    flowop appendfilerand name=appendfilerand1,iosize=$meanappendsize,fd=1
    flowop closefile name=closefile2,fd=1
    flowop openfile name=openfile2,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile1,fd=1,iosize=$iosize
    flowop closefile name=closefile3,fd=1
    flowop deletefile name=deletefile1,filesetname=bigfileset
    flowop statfile name=statfile1,filesetname=bigfileset
  }}
}}

echo "File-server personality loaded"
run $runtime
""".strip(),
    "varmail": """
set $dir={dir}
set $nfiles={nfiles}
set $meandirwidth={meandirwidth}
set $filesize={filesize}
set $nthreads={nthreads}
set $iosize={iosize}
set $meanappendsize={meanappendsize}
set $runtime={runtime}

define fileset name=bigfileset,path=$dir,size=$filesize,entries=$nfiles,dirwidth=$meandirwidth,prealloc=80

define process name=filereader,instances=1 {{
  thread name=filereaderthread,memsize=10m,instances=$nthreads {{
    flowop deletefile name=deletefile1,filesetname=bigfileset
    flowop createfile name=createfile2,filesetname=bigfileset,fd=1
    flowop appendfilerand name=appendfilerand2,iosize=$meanappendsize,fd=1
    flowop fsync name=fsyncfile2,fd=1
    flowop closefile name=closefile2,fd=1
    flowop openfile name=openfile3,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile3,fd=1,iosize=$iosize
    flowop appendfilerand name=appendfilerand3,iosize=$meanappendsize,fd=1
    flowop fsync name=fsyncfile3,fd=1
    flowop closefile name=closefile3,fd=1
    flowop openfile name=openfile4,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile4,fd=1,iosize=$iosize
    flowop closefile name=closefile4,fd=1
  }}
}}

echo "Varmail personality loaded"
run $runtime
""".strip(),
    "webserver": """
set $dir={dir}
set $nfiles={nfiles}
set $meandirwidth={meandirwidth}
set $filesize={filesize}
set $nthreads={nthreads}
set $iosize={iosize}
set $meanappendsize={meanappendsize}
set $runtime={runtime}

define fileset name=bigfileset,path=$dir,size=$filesize,entries=$nfiles,dirwidth=$meandirwidth,prealloc=100,readonly
define fileset name=logfiles,path=$dir,size=$filesize,entries=1,dirwidth=$meandirwidth,prealloc

define process name=filereader,instances=1 {{
  thread name=filereaderthread,memsize=10m,instances=$nthreads {{
    flowop openfile name=openfile1,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile1,fd=1,iosize=$iosize
    flowop closefile name=closefile1,fd=1
    flowop openfile name=openfile2,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile2,fd=1,iosize=$iosize
    flowop closefile name=closefile2,fd=1
    flowop openfile name=openfile3,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile3,fd=1,iosize=$iosize
    flowop closefile name=closefile3,fd=1
    flowop openfile name=openfile4,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile4,fd=1,iosize=$iosize
    flowop closefile name=closefile4,fd=1
    flowop openfile name=openfile5,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile5,fd=1,iosize=$iosize
    flowop closefile name=closefile5,fd=1
    flowop openfile name=openfile6,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile6,fd=1,iosize=$iosize
    flowop closefile name=closefile6,fd=1
    flowop openfile name=openfile7,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile7,fd=1,iosize=$iosize
    flowop closefile name=closefile7,fd=1
    flowop openfile name=openfile8,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile8,fd=1,iosize=$iosize
    flowop closefile name=closefile8,fd=1
    flowop openfile name=openfile9,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile9,fd=1,iosize=$iosize
    flowop closefile name=closefile9,fd=1
    flowop openfile name=openfile10,filesetname=bigfileset,fd=1
    flowop readwholefile name=readfile10,fd=1,iosize=$iosize
    flowop closefile name=closefile10,fd=1
    flowop appendfilerand name=appendlog,filesetname=logfiles,iosize=$meanappendsize,fd=2
  }}
}}

echo "Web-server personality loaded"
run $runtime
""".strip(),
    "videoserver": """
set $dir={dir}
set $nfiles={nfiles}
set $meandirwidth={meandirwidth}
set $filesize={filesize}
set $nthreads={nthreads}
set $iosize={iosize}
set $meanappendsize={meanappendsize}
set $runtime={runtime}

define fileset name=videofiles,path=$dir,size=$filesize,entries=$nfiles,dirwidth=$meandirwidth,prealloc=100,readonly
define fileset name=logfiles,path=$dir,size=$filesize,entries=1,dirwidth=$meandirwidth,prealloc

define process name=videoreader,instances=1 {{
  thread name=videoreaderthread,memsize=10m,instances=$nthreads {{
    flowop openfile name=openfile1,filesetname=videofiles,fd=1
    flowop readwholefile name=readfile1,fd=1,iosize=$iosize
    flowop closefile name=closefile1,fd=1
    flowop openfile name=openfile2,filesetname=videofiles,fd=1
    flowop readwholefile name=readfile2,fd=1,iosize=$iosize
    flowop closefile name=closefile2,fd=1
    flowop openfile name=openfile3,filesetname=videofiles,fd=1
    flowop readwholefile name=readfile3,fd=1,iosize=$iosize
    flowop closefile name=closefile3,fd=1
    flowop appendfilerand name=appendlog,filesetname=logfiles,iosize=$meanappendsize,fd=2
  }}
}}

echo "Video-server personality loaded"
run $runtime
""".strip(),
    "oltp": """
set $dir={dir}
set $eventrate={eventrate}
set $runtime={runtime}
set $iosize={iosize}
set $nshadows={nshadows}
set $ndbwriters={ndbwriters}
set $usermode={usermode}
set $filesize={filesize}
set $memperthread={memperthread}
set $workingset={workingset}
set $logfilesize={logfilesize}
set $nfiles={nfiles}
set $nlogfiles={nlogfiles}
set $directio={directio}

eventgen rate = $eventrate

define fileset name=datafiles,path=$dir,size=$filesize,entries=$nfiles,dirwidth=1024,prealloc=100,reuse
define fileset name=logfile,path=$dir,size=$logfilesize,entries=$nlogfiles,dirwidth=1024,prealloc=100,reuse

define process name=lgwr,instances=1 {{
  thread name=lgwr,memsize=$memperthread,useism {{
    flowop aiowrite name=lg-write,filesetname=logfile,iosize=256k,random,directio=$directio,dsync
    flowop aiowait name=lg-aiowait
    flowop semblock name=lg-block,value=3200,highwater=1000
  }}
}}

define process name=dbwr,instances=$ndbwriters {{
  thread name=dbwr,memsize=$memperthread,useism {{
    flowop aiowrite name=dbwrite-a,filesetname=datafiles,iosize=$iosize,workingset=$workingset,random,iters=100,opennext,directio=$directio,dsync
    flowop hog name=dbwr-hog,value=10000
    flowop semblock name=dbwr-block,value=1000,highwater=2000
    flowop aiowait name=dbwr-aiowait
  }}
}}

define process name=shadow,instances=$nshadows {{
  thread name=shadow,memsize=$memperthread,useism {{
    flowop read name=shadowread,filesetname=datafiles,iosize=$iosize,workingset=$workingset,random,opennext,directio=$directio
    flowop hog name=shadowhog,value=$usermode
    flowop sempost name=shadow-post-lg,value=1,target=lg-block,blocking
    flowop sempost name=shadow-post-dbwr,value=1,target=dbwr-block,blocking
    flowop eventlimit name=random-rate
  }}
}}

echo "OLTP personality loaded"
run $runtime
""".strip(),
}

_PROFILE_DEFAULTS: dict[str, dict[str, Any]] = {
    "fileserver": {
        "dir": _FILEBENCH_WORKDIR,
        "nfiles": 10000,
        "meandirwidth": 20,
        "filesize": "128k",
        "nthreads": 50,
        "iosize": "1m",
        "meanappendsize": "16k",
        "runtime": 60,
    },
    "varmail": {
        "dir": _FILEBENCH_WORKDIR,
        "nfiles": 1000,
        "meandirwidth": 1000000,
        "filesize": "16k",
        "nthreads": 16,
        "iosize": "1m",
        "meanappendsize": "16k",
        "runtime": 60,
    },
    "webserver": {
        "dir": _FILEBENCH_WORKDIR,
        "nfiles": 1000,
        "meandirwidth": 20,
        "filesize": "16k",
        "nthreads": 100,
        "iosize": "1m",
        "meanappendsize": "16k",
        "runtime": 60,
    },
    "videoserver": {
        "dir": _FILEBENCH_WORKDIR,
        "nfiles": 2000,
        "meandirwidth": 20,
        "filesize": "1m",
        "nthreads": 64,
        "iosize": "1m",
        "meanappendsize": "16k",
        "runtime": 60,
    },
    "oltp": {
        "dir": _FILEBENCH_WORKDIR,
        "eventrate": 0,
        "runtime": 60,
        "iosize": "2k",
        "nshadows": 200,
        "ndbwriters": 10,
        "usermode": 200000,
        "filesize": "10m",
        "memperthread": "1m",
        "workingset": 0,
        "logfilesize": "10m",
        "nfiles": 10,
        "nlogfiles": 1,
        "directio": 0,
    },
}

_DEFAULT_WORKLOAD: dict[str, Any] = {
    "profile": "fileserver",
    **_PROFILE_DEFAULTS["fileserver"],
}


class FilebenchController:
    def __init__(self, config_path: str = "configs/ext4_search_space.json", workload_path: str | None = None):
        self._config_path = Path(config_path)
        self._params: dict[str, dict[str, Any]] = {}
        self._workload: dict[str, Any] = {}
        self._validate_constants()
        self._load_config()
        self._load_workload(workload_path)
        self._filebench_bin, self._filebench_cwd = self._resolve_filebench_runtime()
        LOGGER.info(f"[FilebenchController] filebench binary: {self._filebench_bin}")
        if self._filebench_cwd is not None:
            LOGGER.info(f"[FilebenchController] filebench cwd: {self._filebench_cwd}")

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
        LOGGER.info(f"  FilebenchController current configuration  ({self._config_path})")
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
            LOGGER.info("  Filebench Workload parameters")
            LOGGER.info(f"{'='*58}")
            for k, v in self._workload.items():
                LOGGER.info(f"  {k:30s}: {v}")
        LOGGER.info(f"\n{'='*58}\n")

    def reset_environment(self) -> None:
        LOGGER.info("[FilebenchController] Resetting parameters to defaults...")
        self._reset_params()
        LOGGER.info("[FilebenchController] Reinitializing environment...")
        self._apply_env_reset()
        LOGGER.info("[FilebenchController] Environment reset complete")

    def evaluate(self, drop_caches: bool = False) -> dict[str, Any]:
        config = self.get_current_config()
        t0 = time.time()

        LOGGER.info("[FilebenchController] Starting evaluation...")
        self._apply_env_reset()

        if drop_caches:
            LOGGER.info("[FilebenchController] Dropping system caches...")
            self._drop_caches()

        LOGGER.info("[FilebenchController] Running filebench...")
        raw = self._filebench_run()

        wall_time = time.time() - t0
        metrics = self._parse_filebench(raw)
        metrics["wall_time_s"] = round(wall_time, 1)
        metrics["score"] = self._score(metrics)
        metrics["config"] = {
            "ext4": config,
            "workload": dict(self._workload),
        }
        LOGGER.info(
            f"[FilebenchController] Evaluation complete in {metrics['wall_time_s']:.1f} seconds, "
            f"OPS={metrics['ops_per_sec']:.1f}, score={metrics['score']:.1f}"
        )
        return metrics

    def _apply_env_reset(self) -> None:
        LOGGER.info("[FilebenchController] [1/11] Stopping MySQL to release the mount point...")
        self._stop_mysql()

        LOGGER.info("[FilebenchController] [2/11] Unmounting partition...")
        self._umount()

        LOGGER.info("[FilebenchController] [3/11] Formatting partition (mkfs.ext4)...")
        self._mkfs()

        LOGGER.info("[FilebenchController] [4/11] Mounting partition...")
        self._mount()

        LOGGER.info("[FilebenchController] [5/11] Setting I/O scheduler...")
        self._set_scheduler()

        LOGGER.info("[FilebenchController] [6/11] Setting NR requests...")
        self._set_nr_requests()

        LOGGER.info("[FilebenchController] [7/11] Setting readahead...")
        self._set_readahead()

        LOGGER.info("[FilebenchController] [8/11] Setting dirty ratios...")
        self._set_dirty_ratio()

        LOGGER.info("[FilebenchController] [9/11] Setting dirty writeback/expire...")
        self._set_dirty_writeback_expire()

        LOGGER.info("[FilebenchController] [10/11] Setting VFS cache pressure...")
        self._set_vfs_cache_pressure()

        LOGGER.info("[FilebenchController] [11/11] Preparing Filebench workdir...")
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
                wl.update(overrides)
                LOGGER.info(f"[FilebenchController] Loaded workload: {p}")
            else:
                LOGGER.warning("[FilebenchController] Workload file not found: %s; using defaults", p)
        else:
            LOGGER.info("[FilebenchController] No workload file specified; using defaults")

        profile = str(wl.get("profile", "fileserver")).lower()
        if profile not in _PROFILE_TEMPLATES:
            raise ValueError(f"Unsupported filebench profile: {profile}")

        merged = dict(_PROFILE_DEFAULTS[profile])
        merged.update(wl)
        merged["profile"] = profile
        self._workload = merged

        LOGGER.info("[FilebenchController] workload parameters:")
        for k, v in self._workload.items():
            LOGGER.info(f"[FilebenchController]   {k}: {v}")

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

        try:
            value = Path(_READAHEAD_PATH).read_text().strip()
            if "readahead" in self._params:
                self._params["readahead"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_DIRTY_BACKGROUND_RATIO_PATH).read_text().strip()
            if "dirty_background_ratio" in self._params:
                self._params["dirty_background_ratio"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_DIRTY_RATIO_PATH).read_text().strip()
            if "dirty_ratio" in self._params:
                self._params["dirty_ratio"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_NR_REQUESTS_PATH).read_text().strip()
            if "nr_requests" in self._params:
                self._params["nr_requests"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_DIRTY_WRITEBACK_CENTISECS_PATH).read_text().strip()
            if "dirty_writeback_centisecs" in self._params:
                self._params["dirty_writeback_centisecs"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_DIRTY_EXPIRE_CENTISECS_PATH).read_text().strip()
            if "dirty_expire_centisecs" in self._params:
                self._params["dirty_expire_centisecs"]["current"] = int(value)
        except OSError:
            pass
        try:
            value = Path(_VFS_CACHE_PRESSURE_PATH).read_text().strip()
            if "vfs_cache_pressure" in self._params:
                self._params["vfs_cache_pressure"]["current"] = int(value)
        except OSError:
            pass

    def _run(self, cmd: str, check: bool = True, cwd: str | None = None) -> subprocess.CompletedProcess:
        result = subprocess.run(
            cmd,
            shell=True,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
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
        if atime_opt:
            parts.append(str(atime_opt))
        else:
            # Historical default: force noatime to avoid atime write amplification.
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

    def _set_nr_requests(self) -> None:
        if nr := self._get_current("nr_requests"):
            cmd = f"echo {int(nr)} | sudo tee {_NR_REQUESTS_PATH}"
            result = self._run(cmd, check=False)
            if result.returncode != 0:
                current = "unknown"
                try:
                    current = Path(_NR_REQUESTS_PATH).read_text().strip()
                    if "nr_requests" in self._params and current.isdigit():
                        self._params["nr_requests"]["current"] = int(current)
                except OSError:
                    pass
                err = (result.stderr or "").strip()
                LOGGER.warning(
                    f"Failed to set nr_requests={nr}; keeping current value={current}. "
                    f"stderr={err}"
                )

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
        self._run(f"sudo rm -rf {_FILEBENCH_WORKDIR}")
        self._run(f"sudo install -d -m 755 {_FILEBENCH_WORKDIR}")

    def _drop_caches(self) -> None:
        self._run("sync")
        self._run(f"echo 3 | sudo tee {_DROP_CACHES_PATH}")

    def _render_workload_script(self) -> str:
        wl = dict(self._workload)
        profile = str(wl.pop("profile")).lower()
        template = _PROFILE_TEMPLATES[profile]
        return template.format(**wl)

    def _resolve_filebench_runtime(self) -> tuple[str, str | None]:
        candidates: list[Path] = []
        env_bin = os.environ.get("FILEBENCH_BIN")
        if env_bin:
            candidates.append(Path(env_bin))
        which_bin = shutil.which("filebench")
        if which_bin:
            candidates.append(Path(which_bin))

        seen: set[str] = set()
        for candidate in candidates:
            try:
                real = candidate.resolve(strict=True)
            except FileNotFoundError:
                continue
            real_str = str(real)
            if real_str in seen:
                continue
            seen.add(real_str)

            # Source-tree builds usually keep cvars next to the executable.
            if (real.parent / "cvars").is_dir():
                return real_str, str(real.parent)

            # Some installs place the executable in bin/ and resources one level up.
            if (real.parent.parent / "cvars").is_dir():
                return real_str, str(real.parent.parent)

            # Return the executable even without cvars; filebench will report details.
            return real_str, None

        raise RuntimeError("filebench executable not found; set FILEBENCH_BIN or PATH")

    def _filebench_run(self) -> str:
        script_text = self._render_workload_script()
        with tempfile.NamedTemporaryFile("w", suffix=".f", delete=False, encoding="utf-8") as tmp:
            tmp.write(script_text)
            script_path = tmp.name
        try:
            cmd = f"{shlex.quote(self._filebench_bin)} -f {shlex.quote(script_path)}"
            result = self._run(cmd, check=False, cwd=self._filebench_cwd)
            if result.returncode != 0:
                raise RuntimeError(
                    "filebench failed\n"
                    f"script_path: {script_path}\n"
                    f"filebench_bin: {self._filebench_bin}\n"
                    f"filebench_cwd: {self._filebench_cwd}\n"
                    f"stdout:\n{result.stdout}\n"
                    f"stderr:\n{result.stderr}\n"
                    f"script:\n{script_text}"
                )
            Path(script_path).unlink(missing_ok=True)
            return result.stdout
        except Exception:
            # Keep the script on failure so the run can be reproduced directly.
            raise

    def _parse_filebench(self, output: str) -> dict[str, float]:
        summaries = re.findall(
            r"IO Summary:\s+\d+\s+ops\s+([0-9.]+)\s+ops/s\s+.*?\s+([0-9.]+)\s*([kmg]?b/s)\s+([0-9.]+)\s*([mun]?s|ms)/op",
            output,
            flags=re.IGNORECASE,
        )
        if not summaries:
            raise ValueError("Failed to parse IO Summary from filebench output")

        ops_per_sec_s, bw_value_s, bw_unit, lat_value_s, lat_unit = summaries[-1]
        ops_per_sec = float(ops_per_sec_s)
        bw_value = float(bw_value_s)
        bw_unit = bw_unit.lower()
        lat_value = float(lat_value_s)
        lat_unit = lat_unit.lower()

        bw_mb_s = bw_value
        if bw_unit.startswith("kb"):
            bw_mb_s = bw_value / 1024.0
        elif bw_unit.startswith("gb"):
            bw_mb_s = bw_value * 1024.0

        lat_ms = lat_value
        if lat_unit == "us":
            lat_ms = lat_value / 1000.0
        elif lat_unit == "ns":
            lat_ms = lat_value / 1_000_000.0
        elif lat_unit == "s":
            lat_ms = lat_value * 1000.0

        total_ops = 0.0
        m = re.search(r"IO Summary:\s+(\d+)\s+ops", output, flags=re.IGNORECASE)
        if m:
            total_ops = float(m.group(1))

        return {
            "ops": total_ops,
            "ops_per_sec": ops_per_sec,
            "bw_mb_s": bw_mb_s,
            "lat_ms": lat_ms,
        }

    def _score(self, metrics: dict[str, Any]) -> float:
        return round(float(metrics["ops_per_sec"]), 4)

    def _validate_constants(self) -> None:
        validate_host_config("FilebenchController")

    def _reset_params(self) -> None:
        for p in self._params.values():
            p["current"] = p["default"]

    def _get_current(self, name: str) -> Any:
        return self._params.get(name, {}).get("current")


if __name__ == "__main__":
    import sys

    configure_logging()
    config_path = sys.argv[1] if len(sys.argv) > 1 else "configs/ext4_search_space.json"
    workload_path = sys.argv[2] if len(sys.argv) > 2 else None
    controller = FilebenchController(config_path, workload_path)
    controller.reset_environment()
    controller.show_config(show_workload=True)
