"""Run the diagnosis backtest and write the report the web app shows.

    python scripts/backtest.py --seeds 3

Writes paylens/agentic/data/backtest.json (served at /api/v2/agent/backtest)
and prints a summary table.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paylens.agentic.backtest import run  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "paylens" / "agentic" / "data" / "backtest.json"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seeds", type=int, default=3)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    report = run(seeds=args.seeds)
    report["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    args.out.write_text(json.dumps(report, indent=1, default=str) + "\n", encoding="utf-8")

    def pct(v):
        return "  n/a" if v is None else f"{100 * v:5.1f}%"
    print(f"{'mode':10} {'cause':>7} {'where':>7} {'change R':>9} {'change P':>9} {'false+':>7} {'queries':>8}")
    for mode, s in report["summary"].items():
        print(f"{mode:10} {pct(s['cause_accuracy']):>7} {pct(s['localisation_accuracy']):>7} "
              f"{pct(s['change_recall']):>9} {pct(s['change_precision']):>9} {pct(s['false_alarm_rate']):>7} "
              f"{s['mean_queries']:8.1f}")
    print("by kind:", {m: s["by_kind"] for m, s in report["summary"].items()})
    for row in report["cases"]:
        misses = [m for m, g in row["modes"].items() if not (g["cause_ok"] and g["change_ok"])]
        if misses:
            print(" miss", row["case"], {m: (row["modes"][m]["verdict"], row["modes"][m]["linked"]) for m in misses},
                  "want", row["truth"]["cause"], row["truth"]["change_id"])
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
