from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any

from common.logging_utils import get_logger

ROOT_DIR = Path(__file__).resolve().parents[1]
ENV_FILE = Path(os.getenv("EXT4_TUNER_ENV_FILE", ROOT_DIR / "ext4_env"))
LOGGER = get_logger(__name__)


DEFAULTS: dict[str, Any] = {
    "DEVICE": "/dev/sda1",
    "BLOCK_DEVICE": "sda",
    "MOUNT_POINT": "/mnt/mysql_ext4",
    "DROP_CACHES_PATH": "/proc/sys/vm/drop_caches",
    "DIRTY_BACKGROUND_RATIO_PATH": "/proc/sys/vm/dirty_background_ratio",
    "DIRTY_RATIO_PATH": "/proc/sys/vm/dirty_ratio",
    "DIRTY_WRITEBACK_CENTISECS_PATH": "/proc/sys/vm/dirty_writeback_centisecs",
    "DIRTY_EXPIRE_CENTISECS_PATH": "/proc/sys/vm/dirty_expire_centisecs",
    "VFS_CACHE_PRESSURE_PATH": "/proc/sys/vm/vfs_cache_pressure",
    "SAFETY_MOUNT_KEYWORD": "mysql",
    "MYSQL_SOCK": "/var/run/mysqld/mysqld.sock",
    "MYSQL_USER": "root",
    "MYSQL_DB": "test",
    "MYSQL_SERVICE": "mysql",
    "MYSQL_TUNE_CNF": "/etc/mysql/mysql.conf.d/zz-ext4-tune.cnf",
    "MYSQL_MEMORY_MAX": "16G",
    "MYSQL_BUFFER_POOL_SIZE": "4G",
    "MYSQL_BUFFER_POOL_INSTANCES": 8,
    "MYSQL_LOG_BUFFER_SIZE": "64M",
    "NEO4J_HOME": "/var/lib/neo4j",
    "NEO4J_BASE_CONF_DIR": "/etc/neo4j",
}


def _parse_value(raw: str) -> Any:
    raw = raw.strip()
    if not raw:
        return ""
    try:
        return ast.literal_eval(raw)
    except Exception:
        return raw


def _load_file(path: Path) -> dict[str, Any]:
    values: dict[str, Any] = {}
    if not path.exists():
        return values
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"Invalid ext4 env line {path}:{lineno}: {raw_line!r}")
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"Invalid ext4 env key {path}:{lineno}: {key!r}")
        values[key] = _parse_value(value)
    return values


_FILE_VALUES = _load_file(ENV_FILE)


def get(name: str, default: Any | None = None) -> Any:
    if name in os.environ:
        return _parse_value(os.environ[name])
    if name in _FILE_VALUES:
        return _FILE_VALUES[name]
    if name in DEFAULTS:
        return DEFAULTS[name]
    return default


DEVICE = str(get("DEVICE"))
BLOCK_DEVICE = str(get("BLOCK_DEVICE"))
MOUNT_POINT = str(get("MOUNT_POINT"))


def _expand_string(value: str, values: dict[str, str]) -> str:
    for key, replacement in values.items():
        value = value.replace("${" + key + "}", replacement)
    return value

_BASE_TEMPLATE_VALUES = {
    "DEVICE": DEVICE,
    "BLOCK_DEVICE": BLOCK_DEVICE,
    "MOUNT_POINT": MOUNT_POINT,
}

SCHEDULER_PATH = _expand_string(
    str(get("SCHEDULER_PATH", f"/sys/block/{BLOCK_DEVICE}/queue/scheduler")),
    _BASE_TEMPLATE_VALUES,
)
READAHEAD_PATH = _expand_string(
    str(get("READAHEAD_PATH", f"/sys/block/{BLOCK_DEVICE}/queue/read_ahead_kb")),
    _BASE_TEMPLATE_VALUES,
)
NR_REQUESTS_PATH = _expand_string(
    str(get("NR_REQUESTS_PATH", f"/sys/block/{BLOCK_DEVICE}/queue/nr_requests")),
    _BASE_TEMPLATE_VALUES,
)

DROP_CACHES_PATH = str(get("DROP_CACHES_PATH"))
DIRTY_BACKGROUND_RATIO_PATH = str(get("DIRTY_BACKGROUND_RATIO_PATH"))
DIRTY_RATIO_PATH = str(get("DIRTY_RATIO_PATH"))
DIRTY_WRITEBACK_CENTISECS_PATH = str(get("DIRTY_WRITEBACK_CENTISECS_PATH"))
DIRTY_EXPIRE_CENTISECS_PATH = str(get("DIRTY_EXPIRE_CENTISECS_PATH"))
VFS_CACHE_PRESSURE_PATH = str(get("VFS_CACHE_PRESSURE_PATH"))

FILEBENCH_WORKDIR = _expand_string(str(get("FILEBENCH_WORKDIR", f"{MOUNT_POINT}/filebench")), _BASE_TEMPLATE_VALUES)
MYSQL_DATADIR = _expand_string(str(get("MYSQL_DATADIR", f"{MOUNT_POINT}/mysql")), _BASE_TEMPLATE_VALUES)
MONGODB_WORKDIR = _expand_string(str(get("MONGODB_WORKDIR", f"{MOUNT_POINT}/mongodb")), _BASE_TEMPLATE_VALUES)
NEO4J_WORKDIR = _expand_string(str(get("NEO4J_WORKDIR", f"{MOUNT_POINT}/neo4j")), _BASE_TEMPLATE_VALUES)
ROCKSDB_WORKDIR = _expand_string(str(get("ROCKSDB_WORKDIR", f"{MOUNT_POINT}/rocksdb")), _BASE_TEMPLATE_VALUES)
NEO4J_HOME = _expand_string(str(get("NEO4J_HOME")), _BASE_TEMPLATE_VALUES)
NEO4J_BASE_CONF_DIR = _expand_string(str(get("NEO4J_BASE_CONF_DIR")), _BASE_TEMPLATE_VALUES)

MYSQL_SOCK = str(get("MYSQL_SOCK"))
MYSQL_USER = str(get("MYSQL_USER"))
MYSQL_DB = str(get("MYSQL_DB"))
MYSQL_SERVICE = str(get("MYSQL_SERVICE"))
MYSQL_TUNE_CNF = str(get("MYSQL_TUNE_CNF"))
MYSQL_SYSTEMD_DROPIN_DIR = _expand_string(
    str(get("MYSQL_SYSTEMD_DROPIN_DIR", f"/etc/systemd/system/{MYSQL_SERVICE}.service.d")),
    {"MYSQL_SERVICE": MYSQL_SERVICE},
)
MYSQL_SYSTEMD_DROPIN = _expand_string(
    str(get("MYSQL_SYSTEMD_DROPIN", f"{MYSQL_SYSTEMD_DROPIN_DIR}/zz-ext4-tune-memory.conf")),
    {"MYSQL_SYSTEMD_DROPIN_DIR": MYSQL_SYSTEMD_DROPIN_DIR, "MYSQL_SERVICE": MYSQL_SERVICE},
)
MYSQL_MEMORY_MAX = str(get("MYSQL_MEMORY_MAX"))
MYSQL_BUFFER_POOL_SIZE = str(get("MYSQL_BUFFER_POOL_SIZE"))
MYSQL_BUFFER_POOL_INSTANCES = int(get("MYSQL_BUFFER_POOL_INSTANCES"))
MYSQL_LOG_BUFFER_SIZE = str(get("MYSQL_LOG_BUFFER_SIZE"))

SAFETY_MOUNT_KEYWORD = str(get("SAFETY_MOUNT_KEYWORD", "mysql"))

_TEMPLATE_VALUES = {
    "DEVICE": DEVICE,
    "BLOCK_DEVICE": BLOCK_DEVICE,
    "MOUNT_POINT": MOUNT_POINT,
    "FILEBENCH_WORKDIR": FILEBENCH_WORKDIR,
    "MYSQL_DATADIR": MYSQL_DATADIR,
    "MONGODB_WORKDIR": MONGODB_WORKDIR,
    "NEO4J_WORKDIR": NEO4J_WORKDIR,
    "NEO4J_HOME": NEO4J_HOME,
    "NEO4J_BASE_CONF_DIR": NEO4J_BASE_CONF_DIR,
    "ROCKSDB_WORKDIR": ROCKSDB_WORKDIR,
}


def expand_value(value: Any) -> Any:
    if isinstance(value, str):
        for key, replacement in _TEMPLATE_VALUES.items():
            value = value.replace("${" + key + "}", replacement)
        return value
    return value


def expand_workload(workload: dict[str, Any]) -> dict[str, Any]:
    return {key: expand_value(value) for key, value in workload.items()}


def validate_host_config(label: str) -> None:
    if not DEVICE.startswith("/dev/"):
        raise RuntimeError(f"Safety error: device path must be under /dev, got {DEVICE}")
    if not MOUNT_POINT.startswith("/"):
        raise RuntimeError(f"Safety error: mount point must be absolute, got {MOUNT_POINT}")
    if ".." in DEVICE or ".." in MOUNT_POINT:
        raise RuntimeError("Safety error: device path or mount point contains '..'")
    if str(Path(DEVICE).resolve()) != DEVICE:
        raise RuntimeError("Safety error: device path changes after normalization")
    if str(Path(MOUNT_POINT).resolve()) != MOUNT_POINT:
        raise RuntimeError("Safety error: mount point changes after normalization")
    if SAFETY_MOUNT_KEYWORD and SAFETY_MOUNT_KEYWORD.lower() not in MOUNT_POINT.lower():
        raise RuntimeError(
            f"Safety error: mount point does not contain safety keyword {SAFETY_MOUNT_KEYWORD!r}, "
            f"current value {MOUNT_POINT}"
        )
    LOGGER.info(f"[{label}] Safety check passed:")
    LOGGER.info(f"  Device: {DEVICE}")
    LOGGER.info(f"  Mount point: {MOUNT_POINT}")
