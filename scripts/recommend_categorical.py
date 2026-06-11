from __future__ import annotations

import argparse
import json

from latune.llm import CategoricalRecommender, XinferenceChatClient


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Recommend a categorical file-system parameter value.")
    parser.add_argument("--parameter", required=True)
    parser.add_argument("--candidates", required=True, help="Comma-separated candidate values.")
    parser.add_argument("--workload-context", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--endpoint", default="http://127.0.0.1:9997")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    candidates = [item.strip() for item in args.candidates.split(",") if item.strip()]
    recommender = CategoricalRecommender(XinferenceChatClient(args.model, endpoint=args.endpoint))
    result = recommender.recommend(args.parameter, candidates, args.workload_context)
    print(json.dumps(result.__dict__, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

