from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from latune.actions import ParameterSpace
from latune.cem import SepCEM
from latune.llm.categorical import CategoricalRecommender
from latune.metrics import BenchmarkResult, parse_rados_bench, score_result
from latune.parameter_bank import ParameterBank, ParameterProfile
from latune.selection import SampleBank, Workload
from latune.workflow import LaTuneWorkflow, TuningRequest


class CoreTests(unittest.TestCase):
    def test_parameter_space_denormalizes_actions(self) -> None:
        payload = {
            "bluefs_alloc_size": {
                "min_value": 524288,
                "max_value": 1572864,
                "default_value": 1048576,
                "type": "int",
            },
            "objecter_tick_interval": {
                "min_value": 0.0,
                "max_value": 15.0,
                "default_value": 5.0,
                "type": "float",
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "knobs.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            space = ParameterSpace.from_file(path)
        config = space.vector_to_config([1.0, -1.0])
        self.assertEqual(config["bluefs_alloc_size"] % 4096, 0)
        self.assertEqual(config["objecter_tick_interval"], 0.0)

    def test_cem_improves_simple_objective(self) -> None:
        optimizer = SepCEM(num_params=2, pop_size=20, seed=7)

        def objective(candidate: np.ndarray) -> float:
            return -float(np.sum(candidate**2))

        _elite, score = optimizer.optimize(objective, iterations=8)
        self.assertIsNotNone(score)
        self.assertGreater(score, -0.2)

    def test_rados_parser_and_score(self) -> None:
        output = """
        Bandwidth (MB/sec): 123.4
        Average IOPS: 789
        Average Latency(s): 0.012
        """
        result = parse_rados_bench(output)
        self.assertEqual(result.bandwidth, 123.4)
        self.assertEqual(result.iops, 789.0)
        reward = score_result(BenchmarkResult(bandwidth=100.0), result, "bandwidth")
        self.assertAlmostEqual(reward, 0.234)

    def test_sample_bank_recommends_nearest_workload(self) -> None:
        bank = SampleBank(threshold=0.8)
        bank.add(
            Workload(io_size_kb=16, read_ratio=0, randomness=0, concurrency=32),
            {"a": 1},
            score=1.2,
        )
        sample, similarity = bank.recommend(Workload(io_size_kb=16, read_ratio=0, randomness=0, concurrency=32))
        self.assertIsNotNone(sample)
        self.assertEqual(sample.configuration["a"], 1)
        self.assertAlmostEqual(similarity, 1.0)

    def test_sample_bank_round_trips_paper_fields(self) -> None:
        bank = SampleBank(threshold=0.3)
        bank.add(
            Workload(io_size_kb=1024, read_ratio=1, randomness=1, concurrency=64),
            {"cache": 8},
            goal="latency",
            score=1.7,
            performance={"p95_latency": 12.5},
            theta={"mean": [0.1], "covariance": [0.2]},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bank.json"
            bank.to_file(path)
            loaded = SampleBank.from_file(path)
        sample, similarity = loaded.recommend(
            Workload(io_size_kb=1024, read_ratio=1, randomness=1, concurrency=64),
            goal="latency",
        )
        self.assertIsNotNone(sample)
        self.assertAlmostEqual(similarity, 1.0)
        self.assertEqual(sample.goal, "latency")
        self.assertEqual(sample.performance["p95_latency"], 12.5)
        self.assertEqual(sample.theta["mean"], [0.1])

    def test_operation_phase_queues_uncovered_requests(self) -> None:
        bank = SampleBank(threshold=0.95)
        bank.add(Workload(io_size_kb=16, read_ratio=0, randomness=0, concurrency=32), {"a": 1})
        workflow = LaTuneWorkflow(bank)
        request = TuningRequest(
            workload=Workload(io_size_kb=1024, read_ratio=1, randomness=1, concurrency=64),
            goal="throughput",
        )
        result = workflow.operation_phase(request)
        self.assertFalse(result.matched)
        self.assertTrue(result.queued_for_maintenance)
        task = workflow.next_maintenance_task()
        self.assertIsNotNone(task)
        self.assertEqual(task.request.workload.io_size_kb, 1024)

    def test_categorical_recommender_accepts_candidate_value(self) -> None:
        class FakeClient:
            def chat(self, system: str, prompt: str) -> str:
                return '{"value": "client", "reason": "read-heavy workload"}'

        result = CategoricalRecommender(FakeClient()).recommend(
            "mclock_profile",
            ["balanced", "client", "recovery"],
            "read-heavy workload",
        )
        self.assertEqual(result.value, "client")

    def test_parameter_bank_splits_verified_profiles(self) -> None:
        bank = ParameterBank(
            [
                ParameterProfile(name="cache_size", param_type="numeric", importance=0.9, verified=True),
                ParameterProfile(name="mclock_profile", param_type="categorical", importance=0.8, verified=True),
                ParameterProfile(name="debug_mode", param_type="categorical", importance=1.0, verified=False),
            ]
        )
        numeric, categorical = bank.split(min_importance=0.5)
        self.assertEqual([profile.name for profile in numeric], ["cache_size"])
        self.assertEqual([profile.name for profile in categorical], ["mclock_profile"])


if __name__ == "__main__":
    unittest.main()
