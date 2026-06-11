from __future__ import annotations

import argparse
import json
from pathlib import Path

from latune.selection import SampleBank, Workload
from latune.workflow import LaTuneWorkflow, TuningRequest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run LaTune operation-phase one-shot recommendation.")
    parser.add_argument("--sample-bank", required=True)
    parser.add_argument("--maintenance-queue", default=None, help="Optional JSONL file to append uncovered requests.")
    parser.add_argument("--io-size-kb", type=float, required=True)
    parser.add_argument("--read-ratio", type=float, required=True)
    parser.add_argument("--randomness", type=float, required=True)
    parser.add_argument("--concurrency", type=float, required=True)
    parser.add_argument("--goal", default="throughput")
    parser.add_argument("--objective", default="iops")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    bank = SampleBank.from_file(args.sample_bank)
    workflow = LaTuneWorkflow(bank)
    request = TuningRequest(
        workload=Workload(
            io_size_kb=args.io_size_kb,
            read_ratio=args.read_ratio,
            randomness=args.randomness,
            concurrency=args.concurrency,
        ),
        goal=args.goal,
        objective=args.objective,
    )
    result = workflow.operation_phase(request)
    payload = {
        "matched": result.matched,
        "similarity": result.similarity,
        "queued_for_maintenance": result.queued_for_maintenance,
        "configuration": result.configuration,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))

    if args.maintenance_queue and result.queued_for_maintenance:
        queue_path = Path(args.maintenance_queue)
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        with queue_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "workload": request.workload.__dict__,
                        "goal": request.goal,
                        "objective": request.objective,
                        "metadata": request.metadata,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )


if __name__ == "__main__":
    main()

