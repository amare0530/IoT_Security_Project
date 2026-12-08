import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from analysis.stability_analysis import compute_stability_per_uid
from demo.chiplab import ChipLab, load_chips, synthetic_chips
from tests.test_export_demo_bundle import _write_dataset

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def lab() -> ChipLab:
    lab = ChipLab(synthetic_chips(devices=4, seed=7))
    lab.enroll(0)
    return lab


def test_enroll_selects_2816_bits_outside_deterministic_rows(lab: ChipLab) -> None:
    e = lab.enrolled
    s = e["summary"]
    assert s["selected"] == 2816
    idx = np.asarray(e["helper"]["stable_indices"])
    rows = set((idx // 4096).tolist())
    assert not rows & set(s["deterministic_rows"])
    assert len(e["cells"]) == len(e["chosen"]) == 160 * 64
    assert sum(e["chosen"]) == 2816


def test_unused_boot_passes_other_chip_fails(lab: ChipLab) -> None:
    holdout = lab.authenticate(0, 8)
    assert holdout["ok"] and holdout["fp_rebuilt"] == holdout["fp_registered"]
    assert not holdout["used_in_enrollment"]
    other = lab.authenticate(1, 8)
    assert not other["ok"] and not other["same_chip"]
    assert other["full_diff"] > 10 * holdout["full_diff"]
    assert len(other["votes"]) == 256


def test_noise_is_capped_and_heavy_noise_fails(lab: ChipLab) -> None:
    r = lab.authenticate(0, 8, noise=5.0)          # capped at 30 %
    assert r["noise"] == pytest.approx(0.30)
    assert not r["ok"]


def test_authenticate_needs_enrollment() -> None:
    with pytest.raises(ValueError):
        ChipLab(synthetic_chips(devices=2, seed=1)).authenticate(0, 0)


def test_vectorised_stability_matches_paper_function() -> None:
    m = np.random.default_rng(3).integers(0, 2, (7, 64)).astype(np.uint8)
    expected = [r.stability for r in compute_stability_per_uid(m, "x")]
    p1 = m.mean(axis=0)
    assert np.allclose(np.maximum(p1, 1 - p1), expected)


def test_export_script_round_trip(tmp_path: Path) -> None:
    crps = tmp_path / "crps.csv"
    _write_dataset(crps, boots=9, uids=("demo-uid", "other-a", "other-b"))
    out = tmp_path / "chips.npz"
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "export_chip_lab.py"), "--crps", str(crps),
         "--out", str(out), "--uid", "other-b", "--count", "3"],
        cwd=ROOT, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    chips = load_chips(out)
    assert not chips.synthetic
    assert chips.uids[0] == "other-b" and len(chips.uids) == 3
    assert chips.packed.shape == (3, 9, 81_920)
    assert chips.device_count == 3


def test_walkthrough_values_are_consistent(lab: ChipLab) -> None:
    w = lab.enrolled["walk"]
    g0, g1 = w["groups"]
    assert w["key_bits"][g0] != w["key_bits"][g1]          # one 0-bit and one 1-bit example
    c, r, wv = (np.asarray(w[k]) for k in ("C", "R", "W"))
    assert len(c) == 22 and np.array_equal(c ^ r, wv)       # W = C xor R, as shown on screen
    assert np.array_equal(c[:11], np.full(11, w["key_bits"][g0]))
    assert bytes.fromhex(w["key_hex"]) == lab.enrolled["key"]
    assert len(w["boots"]) == 7 and len(w["boots"][0]) == len(w["stability"]) == 32

    a = lab.authenticate(0, 8)["walk"]
    assert np.array_equal(np.asarray(a["C2"]), wv ^ np.asarray(a["R2"]))
    assert a["key_hex"] == w["key_hex"] and a["tag_device"] == a["tag_server"]
    bad = lab.authenticate(1, 8)["walk"]
    assert bad["key_hex"] != w["key_hex"] and bad["tag_device"] != bad["tag_server"]
