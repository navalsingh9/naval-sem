"""Regression test: PLSpredict verdict follows the decision rule (Shmueli et al. 2019).

  PLS beats LM (lower RMSE) for ALL indicators -> high predictive power
  ... for the MAJORITY                          -> medium
  ... for a MINORITY (at least one)             -> low
  ... for NONE                                  -> lacks predictive relevance
  PLS does not beat the naive mean benchmark for at least half of the indicators
                                                -> lacks predictive relevance
Runs with plain `python tests/test_predict_verdict.py` (no pytest needed) or under pytest.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.engine import _predict_verdict as v  # noqa: E402


def test_decision_rule():
    # arguments: (n_beats_lm, n_beats_naive, n_total)
    assert v(4, 4, 4) == "high predictive power"
    assert v(3, 4, 4) == "medium"
    assert v(2, 4, 4) == "medium"          # exact tie counts as majority
    assert v(1, 4, 4) == "low"
    assert v(0, 4, 4) == "lacks predictive relevance"   # beats LM for none
    assert v(4, 1, 4) == "lacks predictive relevance"   # fails the naive benchmark
    assert v(0, 1, 1) == "lacks predictive relevance"   # single indicator, no improvement
    assert v(1, 1, 1) == "high predictive power"
    assert v(0, 0, 0) == "lacks predictive relevance"


if __name__ == "__main__":
    test_decision_rule()
    print("PLSpredict verdict test OK")
