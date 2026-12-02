"""用一致的场景、订单和运营口径回放任意调车策略。"""

import argparse
import csv
from importlib import import_module
import json
from pathlib import Path
from statistics import mean

from simulator import DEFAULT_DECISION_STEPS, SPLITS, Simulator, iter_episodes, load_regions


def evaluate(policy, split="test", limit=None, decision_steps=DEFAULT_DECISION_STEPS):
    """Call policy(observation) -> iterable[Move]; return summary and episode rows."""
    regions = load_regions()
    rows = []
    for episode in iter_episodes(split, limit=limit):
        reset = getattr(policy, "reset", None)
        if reset is not None:
            reset()
        sim = Simulator(episode, regions, decision_steps)
        obs = sim.observe()
        while not sim.done:
            obs, _, _, _ = sim.step(policy(obs))
        rows.append({"episode_id": episode.episode_id, **sim.metrics()})
    if not rows:
        raise ValueError("No episodes found")
    return {
        "split": split,
        "episodes": len(rows),
        "decision_steps": decision_steps,
        "episode_mean": {key: mean(row[key] for row in rows) for key in rows[0] if key != "episode_id"},
        "pooled_service_rate": sum(row["served_orders"] for row in rows)
        / max(1, sum(row["requests"] for row in rows)),
    }, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", default="no_rebalance:policy", help="策略入口，格式为 module:function")
    parser.add_argument("--split", choices=SPLITS, default="test")
    parser.add_argument("--limit", type=int, help="只回放前几个场景")
    parser.add_argument("--decision-steps", type=int, default=DEFAULT_DECISION_STEPS)
    parser.add_argument("--output", type=Path, help="逐场景指标 CSV")
    args = parser.parse_args()
    module, func = args.policy.split(":", 1)
    summary, rows = evaluate(getattr(import_module(module), func), args.split, args.limit,
                             args.decision_steps)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
