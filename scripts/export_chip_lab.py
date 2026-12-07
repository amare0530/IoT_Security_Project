"""Export SRAM boots of several real devices for the chip lab page of the demo.

Run once on the machine that has data/crps.csv:

    py -3.11 scripts/export_chip_lab.py --crps data/crps.csv

Writes demo/chips/chips.npz with, for each exported device, every boot of the
public dataset (packed bits, 9 x 81,920 bytes), plus the population statistics
that balanced bit selection needs (the per-bit sum of all devices' training
goldens and the deterministic rows). No keys and no helper data: the demo
enrolls and authenticates live from these raw boots.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from analysis.stability_analysis import load_dataset  # noqa: E402
from export_demo_bundle import _boot_matrix, _population_training  # noqa: E402

DEMO_UID = "3038470130373036003B0034"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export real SRAM boots for the demo chip lab")
    parser.add_argument("--crps", required=True, type=Path)
    parser.add_argument("--out", default=ROOT / "demo" / "chips" / "chips.npz", type=Path)
    parser.add_argument("--count", default=12, type=int, help="number of devices to export")
    parser.add_argument("--uid", default=DEMO_UID, help="device always included, listed first")
    parser.add_argument("--train-boots", default=7, type=int)
    parser.add_argument("--population-cache", type=Path)
    return parser.parse_args(argv)


def export(args: argparse.Namespace) -> Path:
    if not args.crps.exists():
        raise FileNotFoundError(f"CRPS input not found: {args.crps}")
    if args.count < 2:
        raise ValueError("--count must be at least 2")
    df = load_dataset(args.crps)
    all_uids = sorted(df["uid"].astype(str).unique())
    order = ([args.uid] if args.uid in all_uids else []) + [u for u in all_uids if u != args.uid]

    uids, boots, times = [], [], []
    for uid in order:
        if len(uids) == args.count:
            break
        try:
            stamps, matrix = _boot_matrix(df, uid)
        except ValueError as exc:
            print(f"  skip {uid}: {exc}")
            continue
        if boots and matrix.shape[0] != boots[0].shape[0]:
            print(f"  skip {uid}: {matrix.shape[0]} boots, others have {boots[0].shape[0]}")
            continue
        if matrix.shape[0] <= args.train_boots:
            print(f"  skip {uid}: only {matrix.shape[0]} boots")
            continue
        uids.append(uid)
        boots.append(np.packbits(matrix.astype(np.uint8), axis=1))
        times.append([str(s) for s in stamps])
        print(f"  {len(uids):2d}. {uid}  {matrix.shape[0]} boots")
    if len(uids) < 2:
        raise ValueError("fewer than two usable devices")

    print("population statistics over all devices (for balanced selection) ...")
    golden_sum, device_count, deterministic = _population_training(
        df, args.train_boots, 0.90, args.population_cache)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        args.out,
        uids=np.asarray(uids),
        boots=np.stack(boots),
        boot_times=np.asarray(times),
        golden_sum=np.asarray(golden_sum, dtype=np.uint16),
        device_count=np.asarray(device_count, dtype=np.int64),
        deterministic_rows=np.asarray(sorted(deterministic), dtype=np.int64),
        train_boots=np.asarray(args.train_boots, dtype=np.int64),
        source=np.asarray(str(args.crps.name)),
    )
    size = args.out.stat().st_size / 1e6
    print(f"exported {len(uids)} devices x {boots[0].shape[0]} boots "
          f"(population {device_count} devices, {len(deterministic)} deterministic rows) "
          f"-> {args.out} ({size:.1f} MB)")
    return args.out


def main() -> int:
    try:
        export(parse_args())
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
