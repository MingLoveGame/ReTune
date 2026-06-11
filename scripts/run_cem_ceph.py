from __future__ import annotations

import argparse
import json
from pathlib import Path

from latune.cem import SepCEM
from latune.envs.ceph import CephBenchmark, CephEnv


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run LaTune CEM numeric tuning on Ceph.")
    parser.add_argument("--knobs", required=True, help="Path to a knob JSON file.")
    parser.add_argument("--workload", default="write", help="write, seq, rand, or PERF_*.")
    parser.add_argument("--objective", default="bandwidth", help="bandwidth, iops, or latency.")
    parser.add_argument("--pool", default="testpool")
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--block-size", default="16K")
    parser.add_argument("--threads", type=int, default=4096)
    parser.add_argument("--osd-ids", default="", help="Comma-separated OSD IDs to restart after config changes.")
    parser.add_argument("--ses-command", default=None)
    parser.add_argument("--ses-report-path", default=None)
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--population", type=int, default=10)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--output", default="outputs/ceph_cem.jsonl")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    osd_ids = [int(item) for item in args.osd_ids.split(",") if item.strip()]
    benchmark = CephBenchmark(
        workload=args.workload,
        pool=args.pool,
        seconds=args.seconds,
        block_size=args.block_size,
        threads=args.threads,
        ses_command=args.ses_command,
        ses_report_path=args.ses_report_path,
    )
    env = CephEnv(
        knob_path=args.knobs,
        benchmark=benchmark,
        objective=args.objective,
        osd_ids=osd_ids,
    )
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    default_result = env.env_init()
    optimizer = SepCEM(
        num_params=len(env.important_knobs),
        pop_size=args.population,
        elitism=True,
        seed=args.seed,
    )
    with output.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"event": "default", "metrics": default_result.__dict__}, ensure_ascii=False) + "\n")
        for step in range(args.iterations):
            candidates = optimizer.ask(args.population)
            rewards = []
            for candidate in candidates:
                result = env.step(candidate.tolist())
                rewards.append(result.reward)
                handle.write(
                    json.dumps(
                        {
                            "event": "trial",
                            "step": step,
                            "reward": result.reward,
                            "action": result.action,
                            "metrics": result.state.__dict__,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                handle.flush()
            state = optimizer.tell(candidates, rewards)
            handle.write(
                json.dumps(
                    {
                        "event": "cem_update",
                        "step": step,
                        "elite_score": state.elite_score,
                        "elite": state.elite.tolist(),
                        "mean": state.mean.tolist(),
                        "covariance": state.covariance.tolist(),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    env.env_close()


if __name__ == "__main__":
    main()

