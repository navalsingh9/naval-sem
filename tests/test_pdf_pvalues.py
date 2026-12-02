"""Regression test: when p-values exist (PLS-SEM bootstrap t-based), the PDF parameter table shows them
with significance stars, and 'ns' for non-significant paths. Without p-values it falls back to the
bootstrap significance flag. Runs with plain `python tests/test_pdf_pvalues.py` or under pytest.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from reportlab.platypus import Table  # noqa: E402

from app import export_pdf as e  # noqa: E402


def _rows(flow):
    out = []
    for f in flow:
        if isinstance(f, Table):
            out += [[c.getPlainText() if hasattr(c, "getPlainText") else str(c) for c in row]
                    for row in f._cellvalues]
    return out


def _param(lhs, rhs, est, p):
    return {"lhs": lhs, "op": "~", "rhs": rhs, "std_estimate": est, "std_error": 0.05,
            "z_value": est / 0.05, "p_value": p, "ci_lower": est - 0.1, "ci_upper": est + 0.1,
            "significant": p is not None and p < 0.05}


def test_stars_and_ns():
    e._register_fonts()
    st = e._build_styles()
    rows = _rows(e._build_parameters({"parameters": [_param("ADA", "AIU", 0.44, 0.00004),
                                                      _param("REC", "AIU", 0.10, 0.21)]}, st))
    ada = next(r for r in rows if r and r[0].startswith("ADA ~"))
    rec = next(r for r in rows if r and r[0].startswith("REC ~"))
    assert "***" in ada, ada
    assert "ns" in rec, rec


if __name__ == "__main__":
    test_stars_and_ns()
    print("PDF p-value test OK")
