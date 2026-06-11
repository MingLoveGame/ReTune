from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from common.logging_utils import configure_logging, get_logger
from controllers.mysql_controller import MySQLController

ROOT_DIR = Path(__file__).resolve().parents[1]
LOGGER = get_logger(__name__)


def _is_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


class Action:
    """Map CEM actions in [-1, 1] to MySQL tuning parameter values."""

    def __init__(
        self,
        config_path: Path,
        continuous_int_keys: set[str] | None = None,
        continuous_int_ranges: dict[str, tuple[int, int] | tuple[int, int, int]] | None = None,
    ):
        self._config_path = config_path
        self._continuous_int_keys = continuous_int_keys or set()
        self._continuous_int_ranges = continuous_int_ranges or {}

        with self._config_path.open("r", encoding="utf-8") as f:
            data = json.load(f)

        parameters = data.get("parameters")
        if not isinstance(parameters, list) or not parameters:
            raise ValueError(f"Invalid config file format: {self._config_path}")

        self.params_dict: dict[str, dict[str, Any]] = {}
        self.action: list[str] = []
        self.param_specs: dict[str, dict[str, Any]] = {}

        for p in parameters:
            key = p["key"]
            self.action.append(key)
            self.params_dict[key] = dict(p)
            self.param_specs[key] = self._build_param_spec(key, p)

        self.action_dim = len(self.action)

    def _build_param_spec(self, key: str, p: dict[str, Any]) -> dict[str, Any]:
        candidates = p.get("candidates", [])
        has_numeric_candidates = isinstance(candidates, list) and candidates and all(_is_number(x) for x in candidates)

        if key in self._continuous_int_keys and has_numeric_candidates:
            if key in self._continuous_int_ranges:
                raw = self._continuous_int_ranges[key]
                if len(raw) == 2:
                    min_v, max_v = int(raw[0]), int(raw[1])
                    step = 1
                elif len(raw) == 3:
                    min_v, max_v, step = int(raw[0]), int(raw[1]), int(raw[2])
                else:
                    raise ValueError(f"Invalid continuous parameter range: {key} -> {raw}")
            else:
                min_v = int(math.floor(min(candidates)))
                max_v = int(math.ceil(max(candidates)))
                step = 1
            return {
                "mode": "continuous_int",
                "min": min_v,
                "max": max_v,
                "step": step,
            }

        return {
            "mode": "discrete",
            "candidates": candidates,
        }

    def set_best_value(self, param_name: str, value: Any) -> None:
        if param_name in self.params_dict:
            self.params_dict[param_name]["best_value"] = value

    def get_now_action(self) -> list[Any]:
        res: list[Any] = []
        for key in self.action:
            res.append(self.params_dict[key].get("value", self.params_dict[key].get("current")))
        return res

    def _clip_unit(self, a: float) -> float:
        return max(-1.0, min(1.0, float(a)))

    def _decode_discrete(self, candidates: list[Any], a: float) -> Any:
        if not candidates:
            raise ValueError("Discrete parameter has no candidates; cannot decode action")
        if len(candidates) == 1:
            return candidates[0]
        idx = int(round((a + 1.0) * 0.5 * (len(candidates) - 1)))
        idx = max(0, min(len(candidates) - 1, idx))
        return candidates[idx]

    def _decode_continuous_int(self, min_v: int, max_v: int, step: int, a: float) -> int:
        x = min_v + (a + 1.0) * 0.5 * (max_v - min_v)
        v = int(round(x / step) * step)
        return max(min_v, min(max_v, v))

    def _nearest_discrete(self, candidates: list[Any], target: float, prefer_less_than: float | None = None) -> Any:
        nums = [x for x in candidates if _is_number(x)]
        if not nums:
            return candidates[0]
        if prefer_less_than is not None:
            lower = [x for x in nums if x < prefer_less_than]
            if lower:
                return max(lower)
        return min(nums, key=lambda x: abs(float(x) - float(target)))

    def _repair_inode_block(self, values: dict[str, Any]) -> None:
        if "block_size" not in values or "inode_size" not in values:
            return

        block = int(values["block_size"])
        inode = int(values["inode_size"])
        if inode < block:
            return

        inode_spec = self.param_specs.get("inode_size", {})
        if inode_spec.get("mode") == "continuous_int":
            min_v = inode_spec["min"]
            max_v = inode_spec["max"]
            values["inode_size"] = max(min_v, min(max_v, block - 1))
            return

        inode_cands = self.params_dict["inode_size"].get("candidates", [])
        candidate = self._nearest_discrete(inode_cands, target=block - 1, prefer_less_than=block)
        values["inode_size"] = int(candidate)

        if int(values["inode_size"]) >= block:
            block_spec = self.param_specs.get("block_size", {})
            if block_spec.get("mode") == "continuous_int":
                values["block_size"] = max(block + 1, block_spec["min"])
            else:
                block_cands = self.params_dict["block_size"].get("candidates", [])
                higher = [x for x in block_cands if _is_number(x) and int(x) > int(values["inode_size"])]
                if higher:
                    values["block_size"] = int(min(higher))

    def _repair_dirty_pair(self, values: dict[str, Any]) -> None:
        if "dirty_background_ratio" not in values or "dirty_ratio" not in values:
            return

        bg = int(values["dirty_background_ratio"])
        dr = int(values["dirty_ratio"])
        if bg < dr:
            return

        bg_spec = self.param_specs.get("dirty_background_ratio", {})
        dr_spec = self.param_specs.get("dirty_ratio", {})

        # Prefer lowering dirty_background_ratio to dirty_ratio - 1.
        if bg_spec.get("mode") == "continuous_int":
            min_v = int(bg_spec["min"])
            max_v = int(bg_spec["max"])
            bg = max(min_v, min(max_v, dr - 1))
            values["dirty_background_ratio"] = bg
        else:
            cands = self.params_dict["dirty_background_ratio"].get("candidates", [])
            values["dirty_background_ratio"] = int(
                self._nearest_discrete(cands, target=dr - 1, prefer_less_than=dr)
            )
            bg = int(values["dirty_background_ratio"])

        if bg < dr:
            return

        # If the pair is still invalid, raise dirty_ratio.
        if dr_spec.get("mode") == "continuous_int":
            min_v = int(dr_spec["min"])
            max_v = int(dr_spec["max"])
            dr = max(min_v, min(max_v, bg + 1))
            values["dirty_ratio"] = dr
        else:
            cands = self.params_dict["dirty_ratio"].get("candidates", [])
            higher = [x for x in cands if _is_number(x) and int(x) > bg]
            if higher:
                values["dirty_ratio"] = int(min(higher))

    def _repair_constraints(self, values: dict[str, Any]) -> None:
        self._repair_inode_block(values)
        self._repair_dirty_pair(values)

    def decode_vector(self, action_vec: list[float] | tuple[float, ...]) -> dict[str, Any]:
        if len(action_vec) < self.action_dim:
            raise ValueError(f"Action vector length mismatch: got={len(action_vec)} expected={self.action_dim}")

        decoded: dict[str, Any] = {}
        for i, key in enumerate(self.action):
            a = self._clip_unit(float(action_vec[i]))
            spec = self.param_specs[key]

            if spec["mode"] == "continuous_int":
                value = self._decode_continuous_int(
                    min_v=spec["min"],
                    max_v=spec["max"],
                    step=spec["step"],
                    a=a,
                )
            else:
                value = self._decode_discrete(spec["candidates"], a)

            decoded[key] = value

        self._repair_constraints(decoded)

        for key, value in decoded.items():
            self.params_dict[key]["value"] = value

        return decoded

    def get_value(self, param_name: str, a: float) -> Any:
        if param_name not in self.params_dict:
            raise KeyError(f"Unknown parameter: {param_name}")
        idx = self.action.index(param_name)
        vec = [0.0] * self.action_dim
        vec[idx] = float(a)
        decoded = self.decode_vector(vec)
        return decoded[param_name]

    def get_all_act_info(self) -> dict[str, dict[str, Any]]:
        return self.params_dict

    def get_knob_name(self) -> list[str]:
        return self.action


class Env:
    """MySQL tuning environment adapter used by the optimizer."""

    def __init__(
        self,
        knob_path: str | None = None,
        test_name: str | None = None,
        purpose: str | None = None,
        workload_path: str | None = None,
        drop_caches: bool = False,
        continuous_int_keys: set[str] | None = None,
        continuous_int_ranges: dict[str, tuple[int, int] | tuple[int, int, int]] | None = None,
    ):
        self.test_name = test_name or "mysql"
        self.purpose = (purpose or "IOPS").upper()
        self.drop_caches = drop_caches

        self.config_path = Path(knob_path) if knob_path else ROOT_DIR / "configs/ext4_search_space.json"
        if not self.config_path.exists():
            raise FileNotFoundError(f"Config file not found: {self.config_path}")

        self.workload_path = Path(workload_path) if workload_path else None
        if self.workload_path and not self.workload_path.exists():
            raise FileNotFoundError(f"Workload file not found: {self.workload_path}")

        continuous_int_keys = continuous_int_keys or {
            "commit_interval",
            "readahead",
            "dirty_background_ratio",
            "dirty_ratio",
            "dirty_writeback_centisecs",
            "dirty_expire_centisecs",
            "vfs_cache_pressure",
        }
        continuous_int_ranges = continuous_int_ranges or {
            "commit_interval": (1, 120, 1),
            "readahead": (64, 4096, 64),
            "dirty_background_ratio": (1, 40, 1),
            "dirty_ratio": (20, 90, 1),
            "dirty_writeback_centisecs": (100, 2000, 100),
            "dirty_expire_centisecs": (500, 10000, 500),
            "vfs_cache_pressure": (50, 300, 10),
        }

        self.action = Action(
            self.config_path,
            continuous_int_keys=continuous_int_keys,
            continuous_int_ranges=continuous_int_ranges,
        )
        self.important_knobs: list[str] = self.action.get_knob_name()

        self.ctrl = MySQLController(
            config_path=str(self.config_path),
            workload_path=str(self.workload_path) if self.workload_path else None,
        )
        self._enable_continuous_candidates()

        self.default_score = -1.0
        self.default_tps = -1.0
        self.default_latency = -1.0
        self.default_bw = -1.0  # Compatibility field; mapped to TPS.

        self.now_score = -1.0
        self.now_avg_iops = -1.0  # Legacy field name; mapped to TPS.
        self.now_avg_latency = -1.0
        self.now_bw = -1.0  # Compatibility field; mapped to TPS.
        self.now_result: dict[str, Any] = {}

        self.step_num = 0

    def _enable_continuous_candidates(self) -> None:
        """Expand controller candidates for runtime continuous integer knobs."""
        self.ctrl.enable_runtime_continuous_candidates()

    def _apply_config_values(self, decoded: dict[str, Any]) -> None:
        self.ctrl.apply_params(decoded)

    def _evaluate(self) -> dict[str, Any]:
        return self.ctrl.evaluate(drop_caches=self.drop_caches)

    def _force_default_params(self) -> None:
        """Reset controller memory to defaults before a baseline evaluation."""
        self.ctrl.force_default_params()

    def _calc_reward(self, result: dict[str, Any]) -> float:
        eps = 1e-9

        # Ceph-style reward: (now - default) / default; latency is negated.
        if self.purpose in {"IOPS", "TPS", "THROUGHPUT"}:
            now_iops = float(result["tps"])
            base = self.default_tps if self.default_tps > 0 else max(now_iops, 1.0)
            diff = now_iops - self.default_tps
            return diff / max(base, eps)

        if self.purpose in {"LAT", "LATENCY"}:
            now_lat = float(result["lat_avg_ms"])
            base = self.default_latency if self.default_latency > 0 else max(now_lat, 1.0)
            diff = -(now_lat - self.default_latency)
            return diff / max(base, eps)

        if self.purpose in {"BW", "BANDWIDTH"}:
            # MySQL has no direct bandwidth metric, so TPS is used as a proxy.
            now_bw = float(result["tps"])
            base = self.default_bw if self.default_bw > 0 else max(now_bw, 1.0)
            diff = now_bw - self.default_bw
            return diff / max(base, eps)

        # Backward-compatible SCORE mode.
        base = self.default_score if abs(self.default_score) > eps else max(abs(result.get("score", 1.0)), 1.0)
        return (result["score"] - self.default_score) / max(abs(base), eps)

    def env_init(self) -> list[float]:
        # Keep baseline fixed at defaults so host state does not pollute rewards.
        self._force_default_params()
        baseline = self._evaluate()

        self.default_score = float(baseline["score"])
        self.default_tps = float(baseline["tps"])
        self.default_latency = float(baseline["lat_avg_ms"])
        self.default_bw = self.default_tps

        self.now_result = baseline
        self.now_score = self.default_score
        self.now_avg_iops = self.default_tps
        self.now_avg_latency = self.default_latency
        self.now_bw = self.default_bw

        LOGGER.info(
            f"[MySQL Env] baseline => "
            f"score={self.default_score:.4f}, "
            f"tps={self.default_tps:.4f}, "
            f"lat_avg_ms={self.default_latency:.4f}"
        )

        return [self.default_tps, self.default_latency]

    def env_close(self) -> None:
        pass

    def step(self, action: list[float] | tuple[float, ...]) -> tuple[float, list[float]]:
        self.step_num += 1
        decoded = self.action.decode_vector(action)

        try:
            self._apply_config_values(decoded)
            result = self._evaluate()
        except Exception as e:
            # Keep the optimizer running and return a negative reward.
            LOGGER.info(f"[MySQL Env] step={self.step_num} failed: {e}")
            return -1.0, [self.now_avg_iops, self.now_avg_latency]

        self.now_result = result
        self.now_score = float(result["score"])
        self.now_avg_iops = float(result["tps"])
        self.now_avg_latency = float(result["lat_avg_ms"])
        self.now_bw = self.now_avg_iops

        reward = self._calc_reward(result)

        LOGGER.info(
            f"[MySQL Env] step={self.step_num} reward={reward:.6f} "
            f"score={self.now_score:.4f} tps={self.now_avg_iops:.4f} "
            f"lat_avg_ms={self.now_avg_latency:.4f}"
        )

        state = [self.now_avg_iops, self.now_avg_latency]
        return reward, state

    def get_action(self, act: list[float] | tuple[float, ...]) -> dict[str, Any]:
        return self.action.decode_vector(act)

    def get_act_list(self) -> list[Any]:
        return self.action.get_now_action()

    def get_now_iops(self) -> float:
        return self.now_avg_iops

    def step_for_BO(self, config: dict[str, Any], seed: int = 1) -> float:
        del seed
        self.step_num += 1

        try:
            self._apply_config_values(config)
            result = self._evaluate()
        except Exception as e:
            LOGGER.info(f"[MySQL Env] BO step={self.step_num} failed: {e}")
            return -1.0

        self.now_result = result
        self.now_score = float(result["score"])
        self.now_avg_iops = float(result["tps"])
        self.now_avg_latency = float(result["lat_avg_ms"])
        self.now_bw = self.now_avg_iops
        return self._calc_reward(result)


if __name__ == "__main__":
    configure_logging()
    # Minimal connectivity test. Requires root privileges plus MySQL/sysbench.
    env = Env(knob_path=str(ROOT_DIR / "configs/ext4_search_space.json"), purpose="SCORE")
    env.env_init()
    zero_act = [0.0] * len(env.important_knobs)
    r, s = env.step(zero_act)
    LOGGER.info("reward=%s state=%s", r, s)
