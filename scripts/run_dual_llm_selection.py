from __future__ import annotations

import argparse
import json
from pathlib import Path

from latune.llm import DualLLMSelector, XinferenceChatClient


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run LaTune dual-LLM parameter analysis.")
    parser.add_argument("--parameter", required=True)
    parser.add_argument("--source-context", required=True, help="File containing source/document context.")
    parser.add_argument("--official-context", default=None, help="Optional file containing official help text.")
    parser.add_argument("--hardware-context", default="")
    parser.add_argument("--maven-model", required=True)
    parser.add_argument("--admin-model", required=True)
    parser.add_argument("--endpoint", default="http://127.0.0.1:9997")
    parser.add_argument("--max-rounds", type=int, default=3)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    source_context = Path(args.source_context).read_text(encoding="utf-8")
    official_context = Path(args.official_context).read_text(encoding="utf-8") if args.official_context else ""
    selector = DualLLMSelector(
        maven=XinferenceChatClient(args.maven_model, endpoint=args.endpoint),
        admin=XinferenceChatClient(args.admin_model, endpoint=args.endpoint),
        max_rounds=args.max_rounds,
    )
    result = selector.analyze_parameter(
        parameter_name=args.parameter,
        source_context=source_context,
        official_context=official_context,
        hardware_context=args.hardware_context,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

