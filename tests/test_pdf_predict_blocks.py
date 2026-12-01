"""Regression test: the PDF shows one verdict per construct (block), not only per indicator.
Runs with plain `python tests/test_pdf_predict_blocks.py` (no pytest needed) or under pytest.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from reportlab.platypus import Table  # noqa: E402

from app import export_pdf as e  # noqa: E402


def _tables(flow):
    out = []
    for f in flow:
        if isinstance(f, Table):
            out.append([[c.getPlainText() if hasattr(c, "getPlainText") else str(c) for c in row]
                        for row in f._cellvalues])
    return out


def test_construct_level_verdict_table():
    e._register_fonts()
    pred = {"overall_verdict": [
        {"lv": "REC", "n_indicators": 4, "n_beats_lm": 4, "n_beats_naive": 4,
         "overall_verdict": "high predictive power"},
        {"lv": "ADA", "n_indicators": 4, "n_beats_lm": 0, "n_beats_naive": 4,
         "overall_verdict": "lacks predictive relevance"}]}
    tables = _tables(e._build_predictive(pred, e._build_styles()))
    block = [t for t in tables if t[0][:2] == ["Construct", "Indicators"]]
    assert block, "construct-level verdict table missing"
    rows = {r[0]: r for r in block[0][1:]}
    assert rows["REC"][2] == "4/4" and rows["REC"][4] == "high predictive power", rows["REC"]
    assert rows["ADA"][2] == "0/4" and rows["ADA"][4] == "lacks predictive relevance", rows["ADA"]


if __name__ == "__main__":
    test_construct_level_verdict_table()
    print("PDF predict-block test OK")
