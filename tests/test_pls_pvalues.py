"""Regression test: PLS-SEM path p-values.

PLS-SEM bootstraps standard errors; p-values are derived from the bootstrap t-statistic
(estimate / bootstrap SE) with a two-sided normal approximation, which is how PLS software reports them.
Synthetic data with known paths: ADA <- AIU = 0.44 (strong), JUD <- AIU = 0.15 (weak).
Runs with plain `python tests/test_pls_pvalues.py` (no pytest needed) or under pytest.
"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.engine import fit_model, two_sided_p_from_z  # noqa: E402


def test_helper_known_values():
    assert abs(two_sided_p_from_z(1.96) - 0.0500) < 0.0005
    assert abs(two_sided_p_from_z(-2.576) - 0.0100) < 0.0005
    assert two_sided_p_from_z(0) == 1.0
    assert two_sided_p_from_z(12) < 1e-12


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


def test_pls_parameters_have_p_values():
    df, syntax = _synthetic()
    result = fit_model(df, syntax, algorithm="pls", bootstrap_n=200)
    tested = [p for p in result.parameters if p.op in ("~", "=~")]
    assert tested, "no hypothesis-tested parameters"
    for p in tested:
        assert p.p_value is not None, f"{p.lhs} {p.op} {p.rhs}: p_value missing"
        assert abs(p.p_value - two_sided_p_from_z(p.z_value)) < 1e-3, (p.lhs, p.rhs, p.z_value, p.p_value)
    ada = next(p for p in tested if (p.lhs, p.op, p.rhs) == ("ADA", "~", "AIU"))
    assert ada.p_value < 0.001, f"strong path should be highly significant, got p={ada.p_value}"


if __name__ == "__main__":
    test_helper_known_values()
    test_pls_parameters_have_p_values()
    print("PLS p-value test OK")
