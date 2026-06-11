from __future__ import annotations

import argparse
import json
from pathlib import Path

from latune.cem import SepCEM
from latune.envs.icfs import ICFSBenchmark, ICFSEnv


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run LaTune CEM numeric tuning on ICFS.")
    parser.add_argument("--knobs", required=True, help="Path to a knob JSON file.")
    parser.add_argument("--objective", default="bandwidth")
    parser.add_argument("--ses-command", required=True)
    parser.add_argument("--ses-report-path", required=True)
    parser.add_argument("--restart-command", action="append", default=[])
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--population", type=int, default=10)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--output", default="outputs/icfs_cem.jsonl")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    env = ICFSEnv(
        knob_path=args.knobs,
        benchmark=ICFSBenchmark(ses_command=args.ses_command, ses_report_path=args.ses_report_path),
        objective=args.objective,
        restart_commands=args.restart_command,
    )
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    default_result = env.env_init()
    optimizer = SepCEM(num_params=len(env.important_knobs), pop_size=args.population, elitism=True, seed=args.seed)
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
            optimizer.tell(candidates, rewards)


if __name__ == "__main__":
    main()

