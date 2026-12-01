"""Regression test: PDF fit-index labelling.

PLS-SEM: only SRMR carries a pass/fail verdict; CFI/RMSEA and the other CB-SEM indices are shown as
approximations without a verdict. CB-SEM runs keep their verdicts. The algorithm shows as 'PLS-SEM'.
Runs with plain `python tests/test_pdf_fit_labels.py` (no pytest needed) or under pytest.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from reportlab.platypus import Table  # noqa: E402

from app import export_pdf as e  # noqa: E402

FIT = {"fit": {"cfi": 0.998, "rmsea": 0.016, "srmr": 0.052}}


def _rows(flow):
    for f in flow:
        if isinstance(f, Table):
            return [[c.getPlainText() if hasattr(c, "getPlainText") else str(c) for c in row]
                    for row in f._cellvalues]
    raise AssertionError("no fit table in the returned flowables")


def test_pls_only_srmr_has_a_verdict():
    e._register_fonts()
    rows = {r[0]: r for r in _rows(e._build_fit_indices(FIT, e._build_styles(), "pls"))[1:]}
    assert "Acceptable" in rows["SRMR"][3], rows["SRMR"]
    assert rows["CFI (approx.)"][3] == "", rows["CFI (approx.)"]
    assert rows["RMSEA (approx.)"][3] == "", rows["RMSEA (approx.)"]


def test_cb_sem_keeps_verdicts():
    e._register_fonts()
    rows = {r[0]: r for r in _rows(e._build_fit_indices(FIT, e._build_styles(), "cb"))[1:]}
    assert "Acceptable" in rows["CFI"][3] and "Acceptable" in rows["RMSEA"][3], rows


def test_algorithm_labels():
    assert e._ALGO_LABELS["pls"] == "PLS-SEM"
    assert e._ALGO_LABELS["cb"] == "CB-SEM (ML)"


if __name__ == "__main__":
    test_pls_only_srmr_has_a_verdict()
    test_cb_sem_keeps_verdicts()
    test_algorithm_labels()
    print("PDF fit-label tests OK")
