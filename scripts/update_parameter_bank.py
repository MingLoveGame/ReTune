from __future__ import annotations

import argparse
import json
from pathlib import Path

from latune.parameter_bank import ParameterBank, ParameterProfile


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Merge dual-LLM parameter profiles into a parameter bank.")
    parser.add_argument("--bank", required=True, help="Parameter bank JSON path to read/write.")
    parser.add_argument("--profile-json", action="append", default=[], help="Profile JSON file from run_dual_llm_selection.py.")
    parser.add_argument("--profile-jsonl", action="append", default=[], help="JSONL file containing parameter profiles.")
    parser.add_argument("--min-importance", type=float, default=0.0)
    return parser.parse_args()


def load_profiles(args: argparse.Namespace) -> list[ParameterProfile]:
    profiles: list[ParameterProfile] = []
    for path in args.profile_json:
        with Path(path).open("r", encoding="utf-8") as handle:
            profiles.append(ParameterProfile.from_mapping(json.load(handle)))
    for path in args.profile_jsonl:
        with Path(path).open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    profiles.append(ParameterProfile.from_mapping(json.loads(line)))
    return profiles


def main() -> None:
    args = parse_args()
    bank_path = Path(args.bank)
    bank = ParameterBank.from_file(bank_path) if bank_path.exists() else ParameterBank()
    for profile in load_profiles(args):
        bank.add(profile)
    bank.to_file(bank_path)
    numeric, categorical = bank.split(min_importance=args.min_importance)
    print(
        json.dumps(
            {
                "profiles": len(bank.profiles()),
                "selected_numeric": [profile.name for profile in numeric],
                "selected_categorical": [profile.name for profile in categorical],
            },
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()

