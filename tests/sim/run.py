"""CLI: python -m tests.sim.run --scenario S1 --days 3 [--policies constant,planner] [--report out.md]."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from .metrics import table
from .runner import POLICIES, run
from .scenarios import SCENARIOS, get


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--scenario", default="S1", help="S1, S2, ... or 'all'")
    ap.add_argument("--days", type=float, default=None)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--policies", default=",".join(POLICIES))
    ap.add_argument("--report", type=Path, default=None)
    args = ap.parse_args()
    names = list(SCENARIOS) if args.scenario == "all" else args.scenario.split(",")
    out = []
    for name in names:
        sc = get(name, args.days, **({"seed": args.seed} if args.seed is not None else {}))
        rows = []
        for pol in args.policies.split(","):
            t0 = time.monotonic()
            m, _ = run(sc, pol)
            rows.append(m)
            print(f"{sc.name} {pol}: {time.monotonic() - t0:.0f} s", flush=True)
        block = f"### {sc.name} ({sc.days:g} d, seed {sc.seed})\n\n{table(rows)}\n"
        print(block, flush=True)
        out.append(block)
    if args.report:
        args.report.write_text("\n".join(out), encoding="utf-8")


if __name__ == "__main__":
    main()
