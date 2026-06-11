from __future__ import annotations

import argparse
import json

from latune.selection import SampleBank, Workload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Recommend a validated configuration from a LaTune sample bank.")
    parser.add_argument("--sample-bank", required=True)
    parser.add_argument("--io-size-kb", type=float, required=True)
    parser.add_argument("--read-ratio", type=float, required=True, help="0.0 write-only, 1.0 read-only.")
    parser.add_argument("--randomness", type=float, required=True, help="0.0 sequential, 1.0 random.")
    parser.add_argument("--concurrency", type=float, required=True)
    parser.add_argument("--goal", default=None, help="Optional tuning goal filter, e.g. throughput or latency.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    bank = SampleBank.from_file(args.sample_bank)
    sample, similarity = bank.recommend(
        Workload(
            io_size_kb=args.io_size_kb,
            read_ratio=args.read_ratio,
            randomness=args.randomness,
            concurrency=args.concurrency,
        ),
        goal=args.goal,
    )
    payload = {"similarity": similarity, "matched": sample is not None}
    if sample:
        payload["configuration"] = sample.configuration
        payload["sample"] = {
            "workload": sample.workload.__dict__,
            "goal": sample.goal,
            "score": sample.score,
            "performance": sample.performance,
            "theta": sample.theta,
            "metadata": sample.metadata,
        }
    print(json.dumps(payload, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
