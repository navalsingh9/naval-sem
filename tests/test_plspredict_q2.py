"""Regression test: Q2_predict must be measured against the NAIVE benchmark
(training-fold mean), per Shmueli et al. (2016, 2019): Q2 = 1 - SSE_model / SSE_naive.

Runs with plain `python tests/test_plspredict_q2.py` (no pytest needed) or under pytest.
Synthetic data with known paths: ADA <- AIU = 0.44 (a real effect), JUD <- AIU = 0.15 (weak).
"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.engine import compute_plspredict  # noqa: E402


def _synthetic():
    rng = np.random.default_rng(7)
    n = 300

    def block(lat, name, k=4, lam=0.84):
        return {f"{name}{i + 1}": lam * lat + np.sqrt(1 - lam ** 2) * rng.standard_normal(n)
                for i in range(k)}

    aiu = rng.standard_normal(n)
    ada = 0.44 * aiu + np.sqrt(1 - 0.44 ** 2) * rng.standard_normal(n)
    jud = 0.15 * aiu + np.sqrt(1 - 0.15 ** 2) * rng.standard_normal(n)
    cols = {}
    for lat, nm in ((aiu, "AIU"), (ada, "ADA"), (jud, "JUD")):
        cols.update(block(lat, nm))
    syntax = ("AIU =~ AIU1+AIU2+AIU3+AIU4\nADA =~ ADA1+ADA2+ADA3+ADA4\n"
              "JUD =~ JUD1+JUD2+JUD3+JUD4\nADA ~ AIU\nJUD ~ AIU\n")
    return pd.DataFrame(cols), syntax


def test_q2_predict_uses_naive_benchmark():
    df, syntax = _synthetic()
    entries, _ = compute_plspredict(df, syntax, k_folds=10, n_repeats=3, seed=42)
    assert entries, "no PLSpredict entries returned"
    for e in entries:
        expected = 1 - e.rmse_model ** 2 / e.rmse_naive ** 2
        assert abs(e.q2_predict - expected) < 0.002, (
            f"{e.indicator}: q2_predict={e.q2_predict:.4f} is not 1-(RMSE_model/RMSE_naive)^2={expected:.4f}")
    ada = [e.q2_predict for e in entries if e.indicator.startswith("ADA")]
    jud = [e.q2_predict for e in entries if e.indicator.startswith("JUD")]
    assert all(0.05 <= q <= 0.20 for q in ada), f"ADA Q2_predict outside 0.05-0.20: {ada}"
    assert all(-0.03 <= q <= 0.03 for q in jud), f"JUD Q2_predict should be about 0: {jud}"


if __name__ == "__main__":
    test_q2_predict_uses_naive_benchmark()
    print("Q2_predict test OK")
