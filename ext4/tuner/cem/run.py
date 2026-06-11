from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path

from common.logging_utils import configure_logging, get_logger

from .cem import SepCEM


ROOT_DIR = Path(__file__).resolve().parents[2]
LOGGER = get_logger(__name__)

DEFAULT_CONFIG = ROOT_DIR / "configs/ext4_search_space.json"
DEFAULT_INFO_DIR = ROOT_DIR / "tuner" / "cem" / "info"
DEFAULT_WORKLOADS = {
    "filebench": ROOT_DIR / "workloads" / "filebench" / "oltp_stress.json",
    "mysql": ROOT_DIR / "workloads" / "mysql" / "sysbench_stress.json",
    "mongodb": ROOT_DIR / "workloads" / "mongodb" / "update_stress.json",
    "neo4j": ROOT_DIR / "workloads" / "neo4j" / "update_stress.json",
    "rocksdb": ROOT_DIR / "workloads" / "rocksdb" / "db_bench_stress.json",
}
ENV_MODULES = {
    "filebench": "envs.filebench_env",
    "mysql": "envs.mysql_env",
    "mongodb": "envs.mongodb_env",
    "neo4j": "envs.neo4j_env",
    "rocksdb": "envs.rocksdb_env",
}


def get_image(data, x_name: str, y_name: str, fig_title: str, file_path: Path) -> None:
    try:
        import matplotlib.pyplot as plt
    except Exception as exc:
        LOGGER.warning("matplotlib unavailable, skip plot %s: %s", fig_title, exc)
        return

    file_path.parent.mkdir(parents=True, exist_ok=True)
    plt.close("all")
    plt.plot(data)
    plt.xlabel(x_name)
    plt.ylabel(y_name)
    plt.title(fig_title)
    plt.tight_layout()
    plt.savefig(file_path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run CEM tuner for selected ext4 workload")
    parser.add_argument(
        "--env",
        default="filebench",
        choices=sorted(DEFAULT_WORKLOADS),
        help="Workload environment adapter to use",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG),
        help="Path to ext4 target config JSON",
    )
    parser.add_argument(
        "--workload",
        default=None,
        help="Optional workload JSON path; defaults to the selected --env workload",
    )
    parser.add_argument(
        "--purpose",
        default="IOPS",
        choices=["IOPS", "LATENCY", "BW", "TPS", "THROUGHPUT", "SCORE"],
        help="Optimization target",
    )
    parser.add_argument("--test-name", default=None, help="Test name tag")
    parser.add_argument("--pop-size", type=int, default=10, help="Population size")
    parser.add_argument("--step-size", type=int, default=10, help="Optimization steps")
    parser.add_argument("--scale", type=float, default=0.9, help="CEM sampling scale")
    parser.add_argument("--damp", type=float, default=1e-1, help="CEM damp")
    parser.add_argument(
        "--save-dir",
        default=None,
        help="Directory to save rewards and figures",
    )
    parser.add_argument(
        "--drop-caches",
        action="store_true",
        help="Call evaluate(drop_caches=True) in each step",
    )
    return parser.parse_args()


def load_env(env_name: str):
    try:
        module_name = ENV_MODULES[env_name]
    except KeyError:
        raise ValueError(f"Unsupported env: {env_name}")
    return importlib.import_module(module_name).Env


def main() -> None:
    configure_logging()
    args = parse_args()

    Env = load_env(args.env)
    workload_path = args.workload or str(DEFAULT_WORKLOADS[args.env])
    save_path = Path(args.save_dir) if args.save_dir else DEFAULT_INFO_DIR / args.env
    save_action_path = save_path / "action"
    save_step_path = save_path / "step"
    save_path.mkdir(parents=True, exist_ok=True)
    save_action_path.mkdir(parents=True, exist_ok=True)
    save_step_path.mkdir(parents=True, exist_ok=True)

    test_name = args.test_name or args.env
    LOGGER.info(
        "Start Tuning! Env=[%s], Test Name=[%s], Purpose=[%s], pop_size=%s, step_size=%s",
        args.env,
        test_name,
        args.purpose,
        args.pop_size,
        args.step_size,
    )

    env = Env(
        knob_path=args.config,
        test_name=test_name,
        purpose=args.purpose,
        workload_path=workload_path,
        drop_caches=args.drop_caches,
    )

    important_knob = env.important_knobs
    _ = env.env_init()

    cemy = SepCEM(
        num_params=len(important_knob),
        scale=args.scale,
        damp=args.damp,
        pop_size=args.pop_size,
        elitism=True,
    )

    best_score_fig: list[float] = []
    best_act_fig = [[] for _ in range(len(important_knob))]

    sys.stdout.flush()

    for i in range(args.step_size):
        step_title = f"Step-{i}"
        LOGGER.info(step_title)

        candidates = cemy.ask(args.pop_size)
        scores: list[float] = []

        for x in range(args.pop_size):
            score = env.step(candidates[x])[0]
            scores.append(score)

        cemy.tell(candidates, scores)
        act, best_score = cemy.get_elite()

        best_act = env.get_action(act)
        for x in range(len(act)):
            best_act_fig[x].append(float(act[x]))

        fig_path = save_step_path / f"{step_title}.png"
        get_image(data=scores, x_name="num", y_name="reward", fig_title=step_title, file_path=fig_path)

        best_reward = -float(best_score)
        best_score_fig.append(best_reward)

        with (save_path / "reward.txt").open("a+", encoding="utf-8") as file:
            file.write(f"Step: {i}\n")
            file.write(f"Action: {best_act}\n")
            file.write(f"reward: {best_reward}\n\n")

        sys.stdout.flush()

    env.env_close()

    get_image(
        data=best_score_fig,
        x_name="step",
        y_name="reward",
        fig_title="best_reward",
        file_path=save_path / "best_reward.png",
    )

    for i in range(len(best_act_fig)):
        tem_path = save_action_path / f"best_action_{important_knob[i]}.png"
        get_image(
            data=best_act_fig[i],
            x_name="step",
            y_name="action",
            fig_title="best_action",
            file_path=tem_path,
        )

    mu, cov = cemy.get_distrib_params()
    LOGGER.info("mu: %s", mu)
    LOGGER.info("cov: %s", cov)


if __name__ == "__main__":
    main()
