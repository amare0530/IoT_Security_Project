"""Chip lab: enroll and authenticate real SRAM boots live, with the project's own code.

The page picks a device, enrolls it from its first 7 boots, then tries any boot
of any device (plus optional bit-flip noise) against that enrollment. Every step
calls the same functions the paper's pipeline uses:

  analysis/stability_analysis.py  compute_stability_per_uid   bit stability
  puf/selection.py                select_balanced_positions   2,816 key bits
  puf/fuzzy_extractor.py          FuzzyExtractor.gen / .rep    helper data, key
  puf/selection.py                reorder_helper_data          round-robin order
  auth/hmac_auth.py               PUFAuthenticator             HMAC check

Data: demo/chips/chips.npz from scripts/export_chip_lab.py. Without it a
synthetic set is generated and the page says so in yellow.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from analysis.stability_analysis import compute_stability_per_uid
from auth.hmac_auth import PUFAuthenticator
from puf.fuzzy_extractor import FuzzyExtractor
from puf.selection import reorder_helper_data, select_balanced_positions

ROOT = Path(__file__).resolve().parents[1]
CHIPS_FILE = ROOT / "demo" / "chips" / "chips.npz"
TOTAL_BITS = 655_360
ROWS, BITS_PER_ROW = 160, 4_096
CELLS_PER_ROW = 64                      # heat map: 160 x 64 cells of 64 bits
KEY_BITS, REPETITION = 256, 11
THRESHOLD = 0.90
MAX_NOISE = 0.30
WINDOW = 32                             # boot bits shown side by side


def fingerprint(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:8]


@dataclass
class ChipSet:
    uids: list[str]
    packed: np.ndarray          # (devices, boots, 81920) uint8
    times: list[list[str]]
    golden_sum: np.ndarray      # (655360,) sum of every device's training golden
    device_count: int
    deterministic_rows: set[int]
    train_boots: int
    synthetic: bool

    def boot(self, chip: int, boot: int) -> np.ndarray:
        return np.unpackbits(self.packed[chip, boot])


def load_chips(path: Path = CHIPS_FILE) -> ChipSet:
    if path.exists():
        with np.load(path) as z:
            return ChipSet(
                uids=[str(u) for u in z["uids"]],
                packed=np.asarray(z["boots"], dtype=np.uint8),
                times=[[str(t) for t in row] for row in z["boot_times"]],
                golden_sum=np.asarray(z["golden_sum"], dtype=np.int64),
                device_count=int(z["device_count"]),
                deterministic_rows=set(int(r) for r in z["deterministic_rows"]),
                train_boots=int(z["train_boots"]),
                synthetic=False,
            )
    return synthetic_chips()


def synthetic_chips(devices: int = 8, boots: int = 9, seed: int = 2026) -> ChipSet:
    """Random stand-in with the dataset's shape: rehearsal only, not SRAM data."""
    rng = np.random.default_rng(seed)
    deterministic = {0, *range(2, 13), 158, 159}
    det_bits = np.zeros(TOTAL_BITS, dtype=bool)
    for row in deterministic:
        det_bits[row * BITS_PER_ROW:(row + 1) * BITS_PER_ROW] = True
    shared = rng.integers(0, 2, TOTAL_BITS, dtype=np.uint8)
    packed, goldens = [], []
    for _ in range(devices):
        golden = rng.integers(0, 2, TOTAL_BITS, dtype=np.uint8)
        golden[det_bits] = shared[det_bits]
        flip_p = rng.choice([0.0, 0.02, 0.3], size=TOTAL_BITS, p=[0.86, 0.09, 0.05])
        chip = []
        for _ in range(boots):
            flips = rng.random(TOTAL_BITS) < flip_p
            chip.append(np.packbits(golden ^ flips.astype(np.uint8)))
        packed.append(chip)
        goldens.append(golden)
    train = 7
    sums = np.zeros(TOTAL_BITS, dtype=np.int64)
    for chip in packed:
        m = np.unpackbits(np.asarray(chip[:train]), axis=1)
        sums += (m.mean(axis=0) >= 0.5)
    return ChipSet(
        uids=[f"SYNTHETIC-CHIP-{i + 1:02d}" for i in range(devices)],
        packed=np.asarray(packed, dtype=np.uint8),
        times=[[f"boot {b + 1}" for b in range(boots)] for _ in range(devices)],
        golden_sum=sums, device_count=devices, deterministic_rows=deterministic,
        train_boots=train, synthetic=True)


class ChipLab:
    def __init__(self, chips: ChipSet | None = None, path: Path = CHIPS_FILE):
        self._path = path
        self._chips = chips
        self._lock = threading.Lock()
        self.enrolled: dict | None = None
        self.extractor = FuzzyExtractor(bits_needed=KEY_BITS, repetition=REPETITION)

    @property
    def chips(self) -> ChipSet:
        with self._lock:
            if self._chips is None:
                self._chips = load_chips(self._path)
            return self._chips

    def info(self) -> dict:
        c = self.chips
        return {
            "synthetic": c.synthetic,
            "train_boots": c.train_boots,
            "population": c.device_count,
            "chips": [{"uid": u, "boots": len(c.times[i]), "times": c.times[i]}
                      for i, u in enumerate(c.uids)],
            "enrolled": None if self.enrolled is None else self._enrolled_public(),
        }

    # -- enrollment -----------------------------------------------------------
    def enroll(self, chip: int) -> dict:
        c = self.chips
        if not 0 <= chip < len(c.uids):
            raise ValueError("no such chip")
        uid, steps = c.uids[chip], []
        t = time.perf_counter()

        def step(name: str, where: str) -> None:
            nonlocal t
            now = time.perf_counter()
            steps.append({"name": name, "where": where, "ms": round((now - t) * 1000)})
            t = now

        training = np.unpackbits(c.packed[chip, :c.train_boots], axis=1)
        step(f"讀取前 {c.train_boots} 次開機", f"{c.train_boots} × {TOTAL_BITS:,} bits")

        results = compute_stability_per_uid(training, uid)
        stability = np.fromiter((r.stability for r in results), dtype=float, count=TOTAL_BITS)
        golden = (training.mean(axis=0) >= 0.5).astype(np.uint8)
        stable = (stability >= THRESHOLD).astype(np.uint8)
        step("算每個位元的穩定度", "analysis/stability_analysis.py compute_stability_per_uid")

        p1_others = (c.golden_sum - golden) / max(c.device_count - 1, 1)
        selected = select_balanced_positions(
            stable, p1_others, c.deterministic_rows, BITS_PER_ROW,
            KEY_BITS * REPETITION, np.random.default_rng())
        mask = np.zeros(TOTAL_BITS, dtype=np.uint8)
        mask[selected] = 1
        step(f"挑出 {KEY_BITS * REPETITION:,} 個金鑰位元", "puf/selection.py select_balanced_positions")

        key, helper = self.extractor.gen(golden, mask, uid=uid)
        helper = reorder_helper_data(golden, key, helper, "round_robin")
        step("產生金鑰與 helper data", "puf/fuzzy_extractor.py FuzzyExtractor.gen")

        idx = np.asarray(helper["stable_indices"], dtype=np.int64)
        w = np.asarray(helper["W"], dtype=np.uint8)
        r_bits = golden[idx]
        codeword = w ^ r_bits                       # = C, since R is the enrolled golden
        key_bits = codeword[::REPETITION]
        assert FuzzyExtractor._bits_to_key(key_bits, uid) == key
        walk = self._walkthrough(c, chip, training, stability, idx, r_bits, codeword, w,
                                 key_bits, key, helper)

        det_bits = sum(int(stable[r * BITS_PER_ROW:(r + 1) * BITS_PER_ROW].sum())
                       for r in c.deterministic_rows)
        cells = stable.reshape(ROWS, CELLS_PER_ROW, -1).sum(axis=2)
        chosen = mask.reshape(ROWS, CELLS_PER_ROW, -1).sum(axis=2)
        self.enrolled = {
            "chip": chip, "uid": uid, "key": key, "helper": helper, "golden": golden,
            "walk": walk,
            "summary": {
                "total": TOTAL_BITS,
                "stable": int(stable.sum()),
                "unstable": int(TOTAL_BITS - stable.sum()),
                "deterministic_rows": sorted(c.deterministic_rows),
                "deterministic_stable": det_bits,
                "selected": int(mask.sum()),
                "threshold": THRESHOLD,
            },
            "cells": cells.astype(int).ravel().tolist(),
            "chosen": chosen.astype(int).ravel().tolist(),
            "steps": steps,
        }
        return self._enrolled_public()

    def _enrolled_public(self) -> dict:
        e = self.enrolled
        return {"chip": e["chip"], "uid": e["uid"], "fingerprint": fingerprint(e["key"]),
                "summary": e["summary"], "cells": e["cells"], "chosen": e["chosen"],
                "steps": e["steps"], "cells_per_row": CELLS_PER_ROW, "rows": ROWS,
                "walk": e["walk"]}

    @staticmethod
    def example_groups(key_bits: np.ndarray) -> list[int]:
        """Key bit 0 plus the first key bit with the other value, so C is not all one value."""
        other = np.flatnonzero(key_bits != key_bits[0])
        return [0, int(other[0]) if len(other) else 1]

    @staticmethod
    def _walkthrough(c: ChipSet, chip: int, training: np.ndarray, stability: np.ndarray,
                     idx: np.ndarray, r_bits: np.ndarray, codeword: np.ndarray,
                     w: np.ndarray, key_bits: np.ndarray, key: bytes, helper: dict) -> dict:
        """Real values at each enrollment stage, for the step-by-step page."""
        # a 48-bit stretch of one row where a few bits change between boots
        flips = stability < 1.0
        window = None
        for start in range(0, TOTAL_BITS - WINDOW, WINDOW):
            row = start // BITS_PER_ROW
            if row in c.deterministic_rows:
                continue
            n = int(flips[start:start + WINDOW].sum())
            if 3 <= n <= 8:
                window = start
                break
        if window is None:
            window = int(np.argmax(flips)) // WINDOW * WINDOW
        sl = slice(window, window + WINDOW)
        groups = ChipLab.example_groups(key_bits)
        pick = np.concatenate([np.arange(g * REPETITION, (g + 1) * REPETITION) for g in groups])
        return {
            "boots": training[:, sl].astype(int).tolist(),
            "boot_row": window // BITS_PER_ROW,
            "boot_col": window % BITS_PER_ROW,
            "stability": [round(float(x), 2) for x in stability[sl]],
            "positions": [[int(i) // BITS_PER_ROW, int(i) % BITS_PER_ROW] for i in idx[pick]],
            "R": r_bits[pick].astype(int).tolist(),
            "C": codeword[pick].astype(int).tolist(),
            "W": w[pick].astype(int).tolist(),
            "key_bits": key_bits.astype(int).tolist(),
            "key_input_hex": np.packbits(key_bits).tobytes().hex(),
            "uid": helper["uid"],
            "key_hex": key.hex(),
            "helper_bits": int(len(w)),
            "repetition": REPETITION,
            "groups": groups,
        }

    # -- authentication ---------------------------------------------------------
    def authenticate(self, chip: int, boot: int, noise: float = 0.0) -> dict:
        e = self.enrolled
        if e is None:
            raise ValueError("先註冊一顆晶片")
        c = self.chips
        if not 0 <= chip < len(c.uids) or not 0 <= boot < c.packed.shape[1]:
            raise ValueError("no such boot")
        noise = min(max(float(noise), 0.0), MAX_NOISE)
        response = c.boot(chip, boot)
        flipped = 0
        if noise > 0:
            flipped = int(round(noise * TOTAL_BITS))
            where = np.random.default_rng().choice(TOTAL_BITS, size=flipped, replace=False)
            response[where] ^= 1

        helper, golden = e["helper"], e["golden"]
        idx = np.asarray(helper["stable_indices"], dtype=np.int64)
        w = np.asarray(helper["W"], dtype=np.uint8)
        true_bits = FuzzyExtractor._majority_vote_with_params(w ^ golden[idx], KEY_BITS, REPETITION)
        codeword = (w ^ response[idx]).reshape(KEY_BITS, REPETITION)
        votes = (codeword == true_bits[:, None]).sum(axis=1)       # 11 = all agree

        rebuilt = self.extractor.rep(response, helper)
        auth = PUFAuthenticator()
        challenge = auth.generate_challenge()
        tag = auth.generate_response(rebuilt, e["uid"], challenge)
        ok, message = auth.verify_response(e["key"], e["uid"], challenge, tag)

        expected = auth.generate_response(e["key"], e["uid"], challenge)
        groups = e["walk"]["groups"]
        pick = np.concatenate([np.arange(g * REPETITION, (g + 1) * REPETITION) for g in groups])
        r_new = response[idx[pick]]
        rebuilt_bits = (codeword.sum(axis=1) > REPETITION // 2).astype(int)
        walk = {
            "R2": r_new.astype(int).tolist(),
            "C2": (w[pick] ^ r_new).astype(int).tolist(),
            "ones": codeword.sum(axis=1)[groups].astype(int).tolist(),
            "key_bits": rebuilt_bits.tolist(),
            "key_hex": rebuilt.hex(),
            "nonce": challenge["nonce"], "timestamp": challenge["timestamp"],
            "tag_device": tag, "tag_server": expected,
        }
        sel_err = int(np.count_nonzero(response[idx] != golden[idx]))
        return {
            "ok": bool(ok), "message": message,
            "chip": chip, "boot": boot, "uid": c.uids[chip],
            "same_chip": chip == e["chip"],
            "used_in_enrollment": chip == e["chip"] and boot < c.train_boots,
            "noise": noise, "flipped": flipped,
            "full_diff": float(np.mean(response != golden)),
            "selected_errors": sel_err, "selected_total": int(len(idx)),
            "votes": votes.astype(int).tolist(),
            "agree": int(np.count_nonzero(votes == REPETITION)),
            "rescued": int(np.count_nonzero((votes < REPETITION) & (votes > REPETITION // 2))),
            "wrong": int(np.count_nonzero(votes <= REPETITION // 2)),
            "fp_registered": fingerprint(e["key"]), "fp_rebuilt": fingerprint(rebuilt),
            "nonce": challenge["nonce"], "hmac": tag,
            "walk": walk,
        }
