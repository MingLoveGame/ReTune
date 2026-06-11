from __future__ import annotations

import argparse
import json

from latune.monitoring import CephMonitor, HostMonitor, PrometheusClient


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect read-only LaTune monitoring snapshots.")
    parser.add_argument("--ceph", action="store_true", help="Collect Ceph status commands.")
    parser.add_argument("--host", action="store_true", help="Collect host /proc metrics.")
    parser.add_argument("--prometheus-url", default=None)
    parser.add_argument("--prometheus-query", action="append", default=[])
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    snapshots = []
    if args.ceph:
        snapshots.append(CephMonitor().collect().__dict__)
    if args.host:
        snapshots.append(HostMonitor().collect().__dict__)
    if args.prometheus_url:
        client = PrometheusClient(args.prometheus_url)
        snapshots.append(
            {
                "source": "prometheus",
                "metrics": {query: client.query(query) for query in args.prometheus_query},
            }
        )
    print(json.dumps(snapshots, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

