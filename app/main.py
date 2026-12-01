"""
NAVAL-SEM — FastAPI Backend + Static Frontend Server
Run standalone: uvicorn app.main:app --reload --port 8000
Run via launcher: python launcher.py
"""

import os
import io
import uuid
import json
import time
import asyncio
import hashlib
import sys
import platform
import datetime
import threading
from pathlib import Path
import logging
from contextlib import contextmanager, asynccontextmanager
from typing import Optional, List

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s %(message)s")

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import pandas as pd

# ── Single source of truth for the app version ───────────────────────────────
from app.version import APP_VERSION
from app.anchor import stamp_fingerprint, upgrade_proof, verify_proof, opentimestamps_available

_GITHUB_REPO = "navalsingh9/naval-sem"


# ── Per-run log store ─────────────────────────────────────────────────────────
# Keyed by run_id; entries are {"t": ms_epoch, "level": str, "msg": str}
# "done" is set True once the run completes so the SSE stream can terminate.
_run_store: dict[str, dict] = {}
_run_store_lock = threading.RLock()


# ── Upload guard ──────────────────────────────────────────────────────────────
# Every analysis endpoint reads the whole upload into memory before parsing —
# unavoidable, since pandas/pyreadstat want the full buffer. Without a ceiling
# a single oversized file OOMs the process, and in the desktop build the server
# runs in-process, so that takes the whole application down with it.
#
# 512 MB is far above any realistic survey dataset (a 100k x 500 CSV is ~200 MB)
# while still leaving headroom on a 4 GB machine. Override with
# NAVAL_SEM_MAX_UPLOAD_MB if you genuinely have something larger.
_MAX_UPLOAD_BYTES = int(os.environ.get("NAVAL_SEM_MAX_UPLOAD_MB", "512")) * 1024 * 1024
_UPLOAD_CHUNK = 1024 * 1024


async def _read_upload(file: UploadFile) -> bytes:
    """
    Read an UploadFile fully, refusing anything over _MAX_UPLOAD_BYTES.

    Reads in chunks and stops at the limit rather than calling .read() and
    discovering the size afterwards — by then the memory is already gone.
    """
    buf = bytearray()
    while True:
        chunk = await file.read(_UPLOAD_CHUNK)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > _MAX_UPLOAD_BYTES:
            raise HTTPException(
                413,
                f"File is larger than the {_MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit. "
                f"Set NAVAL_SEM_MAX_UPLOAD_MB to raise it, or filter the dataset first.",
            )
    if not buf:
        raise HTTPException(400, "Uploaded file is empty.")
    return bytes(buf)


def _upload_ext(filename: Optional[str]) -> str:
    """
    Extension of an uploaded file, lowercased, without the dot.

    `filename` is Optional on UploadFile: some multipart clients omit it, and
    `None.rsplit(...)` would surface as a 500 instead of the 400 the caller
    deserves.
    """
    if not filename or "." not in filename:
        raise HTTPException(400, "Upload has no filename extension; expected .csv, .xlsx, .xls or .sav.")
    return filename.rsplit(".", 1)[-1].lower()

import re as _re
_RUN_ID_RE = _re.compile(r'^[0-9a-f\-]{8,36}$')

def _validate_run_id(run_id: str) -> str:
    if not _RUN_ID_RE.fullmatch(run_id):
        raise HTTPException(status_code=400, detail="Invalid run_id format")
    return run_id


def _init_run(run_id: str):
    with _run_store_lock:
        _run_store[run_id] = {
            "logs": [], "done": False, "fingerprint": None, "audit": None,
            "anchor": None,  # opt-in OpenTimestamps status; None unless requested
        }
        if len(_run_store) > 500:
            all_keys = sorted(
                (k for k in _run_store if k != run_id),
                key=lambda k: _run_store[k]["logs"][0]["t"] if _run_store[k]["logs"] else 0
            )
            for k in all_keys[:300]:
                del _run_store[k]
        elif len(_run_store) > 200:
            completed = [k for k in _run_store if k != run_id and _run_store[k]["done"]]
            oldest = sorted(completed, key=lambda k: _run_store[k]["logs"][0]["t"] if _run_store[k]["logs"] else 0)
            for k in oldest[:max(0, len(_run_store) - 200)]:
                del _run_store[k]


def _make_log_fn(run_id: str):
    """Return a (level, msg) → None callback that appends to _run_store."""
    def log_fn(level: str, msg: str):
        with _run_store_lock:
            if run_id in _run_store:
                _run_store[run_id]["logs"].append({
                    "t": round(time.time() * 1000),
                    "level": level.lower(),
                    "msg": msg,
                })
    return log_fn


@contextmanager
def _run_context(run_id: str):
    """Guarantee _run_store[run_id]['done'] = True on exit regardless of how the route exits."""
    try:
        yield
    finally:
        with _run_store_lock:
            if run_id in _run_store:
                _run_store[run_id]["done"] = True


def _compute_fingerprint_generic(
    run_id: str,
    endpoint: str,
    params: dict,
    df: pd.DataFrame,
    results_summary: dict,
) -> tuple[str, dict]:
    """
    Compute a SHA-256 fingerprint for any analysis endpoint, not just SEM
    model fitting. Covers: endpoint name, request parameters (model syntax,
    algorithm, column selections, thresholds, etc. -- whatever the caller
    passes in ``params``), a hash of the input data, environment, and a
    small caller-supplied summary of key output numbers. Nothing sensitive
    (raw data) is included -- only hashes and aggregates.

    ``_compute_fingerprint`` (SEM-specific, used by /run and /export/docx)
    is a thin wrapper around this for backward-compatible audit shape.
    """
    try:
        data_hash = hashlib.sha256(
            pd.util.hash_pandas_object(df.sort_index(axis=1), index=True)
            .values.tobytes()
        ).hexdigest()
    except Exception:
        data_hash = hashlib.sha256(str(df.shape).encode()).hexdigest()

    env = {
        "naval_sem_version": APP_VERSION,
        "python": sys.version.split()[0],
        "platform": platform.system(),
        "numpy": getattr(__import__("numpy"), "__version__", "?"),
        "pandas": getattr(__import__("pandas"), "__version__", "?"),
    }
    try:
        import semopy
        env["semopy"] = getattr(semopy, "__version__", "?")
    except Exception:
        env["semopy"] = "unknown"

    payload = {
        "run_id": run_id,
        "endpoint": endpoint,
        "params": params,
        "data_hash": data_hash,
        "n_rows": len(df),
        "n_cols": len(df.columns),
        "results": results_summary,
        "env": env,
    }

    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

    audit = {**payload, "fingerprint": fingerprint, "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    return fingerprint, audit


def _compute_fingerprint(
    run_id: str,
    model_syntax: str,
    df: pd.DataFrame,
    algorithm: str,
    result,
) -> tuple[str, dict]:
    """
    Compute a SHA-256 fingerprint of a /run (or /export/docx) SEM fit for
    reproducibility anchoring. Thin wrapper around
    ``_compute_fingerprint_generic`` that preserves the original SEM-specific
    audit shape (model_syntax, algorithm, and CFI/RMSEA/etc. at the top
    level of ``results``) rather than nesting them under ``params``, since
    this is the original/most-used endpoint and existing tooling may expect
    that shape.
    """
    results_summary = {
        "n_obs": result.n_obs,
        "n_params": result.n_params,
        "converged": result.converged,
        "algorithm": result.algorithm,
        "cfi": result.fit.cfi,
        "rmsea": result.fit.rmsea,
        "srmr": result.fit.srmr,
        "aic": result.fit.aic,
        "bic": result.fit.bic,
    }
    fingerprint, generic_audit = _compute_fingerprint_generic(
        run_id, "/run", {"model_syntax": model_syntax.strip(), "algorithm": algorithm}, df, results_summary,
    )
    # Re-flatten to match the pre-existing /run audit shape exactly.
    audit = {
        "run_id": run_id,
        "model_syntax": model_syntax.strip(),
        "data_hash": generic_audit["data_hash"],
        "n_rows": generic_audit["n_rows"],
        "n_cols": generic_audit["n_cols"],
        "algorithm": algorithm,
        "results": results_summary,
        "env": generic_audit["env"],
        "fingerprint": fingerprint,
        "timestamp_utc": generic_audit["timestamp_utc"],
    }
    return fingerprint, audit

async def _attach_provenance(
    result,
    run_id: str,
    endpoint: str,
    params: dict,
    df: pd.DataFrame,
    results_summary: dict,
    anchor: bool,
    log=None,
):
    """
    Shared by every result-producing analysis endpoint: computes a
    fingerprint via ``_compute_fingerprint_generic``, optionally submits it
    for Bitcoin timestamping (only if ``anchor`` is True -- off by default),
    and attaches ``fingerprint``/``anchor_status`` onto ``result`` in place.
    Never raises -- a fingerprint/anchoring failure must not break the
    underlying analysis result. Also stores the fingerprint/audit/anchor
    status in ``_run_store[run_id]`` (when present) so /fingerprint/{run_id}
    and its proof/upgrade endpoints work for every analysis type, not just
    /run.
    """
    try:
        fingerprint, audit = _compute_fingerprint_generic(run_id, endpoint, params, df, results_summary)
        result.fingerprint = fingerprint
        anchor_status = None
        anchor_obj = None
        if anchor:
            if not opentimestamps_available():
                if log:
                    log("warn", "Bitcoin timestamping requested but the opentimestamps "
                                 "library is not usable on this server — skipping.")
                anchor_obj = {"status": "unavailable", "detail": "opentimestamps library not usable."}
            else:
                if log:
                    log("step", "Submitting fingerprint to public OpenTimestamps calendars "
                                 "(Bitcoin) — this may take a few seconds and requires internet…")
                anchor_obj = await asyncio.get_running_loop().run_in_executor(
                    None, stamp_fingerprint, fingerprint
                )
                if log:
                    if anchor_obj.get("status") == "pending":
                        log("ok", "Submitted for Bitcoin timestamping (pending confirmation). "
                                   "Download the .ots proof promptly — it is not stored on disk.")
                    else:
                        log("warn", f"Bitcoin timestamping not completed: {anchor_obj.get('detail', anchor_obj.get('status'))}")
            anchor_status = anchor_obj.get("status")
        result.anchor_status = anchor_status
        with _run_store_lock:
            if run_id in _run_store:
                _run_store[run_id]["fingerprint"] = fingerprint
                _run_store[run_id]["audit"] = audit
                _run_store[run_id]["anchor"] = anchor_obj
    except Exception as exc:
        logger.warning("Fingerprint/provenance computation failed for %s: %s", endpoint, exc)


from app.engine import (
    fit_model, run_bootstrap, compute_htmt, export_as_code,
    compute_indirect_effects, compute_cmb, compute_predict,
    compute_nomological_validity, compute_measurement_invariance,
    compute_cta, fit_multigroup_cbsem,
)
from app.scale import compute_efa, compute_cvi
from app.parser import (parse_spss, parse_excel, parse_lavaan, parse_csv_robust,)
from app.schemas import (
    ModelResult, BootstrapResult, HTMTResult, IndirectResult,
    CMBMarkerResult, PredictResult, MGAResult,
    ModerationResult, IPMAResult, NCAResult,          # v0.7
    NCAESSEResult,                                    # v0.9
    ModMediationResult,                               # v0.7 — moderated mediation
    RobustnessChecks, FIMIXResult, PLSPOSResult,      # v0.8
    GaussianCopulaResult, NonlinearResult,            # v0.8
    NomologicalResult,                                # v0.9
    NomologicalBatchResult,
    MeasurementInvarianceResult,                      # v0.9
    CVIResult, ScaleDevelopmentResult,                # v0.9 — scale development
    FsQCAResult,                                       # v1.0 — fsQCA
    ImputationResult, ImputeResponse,                 # v1.1 — imputation (A3)
    BayesianSemResponse,                               # v1.1 — Bayesian SEM (A10/A11)
    LCAResult,                                          # v1.1 — general LCA / finite mixture (A12-A15)
    CTAResult,                                          # v1.1 — Confirmatory Tetrad Analysis (S2)
    MultigroupCBSEMResult,                              # v1.1 — multi-group CB-SEM (A16)
)
from app.engine_bayesian      import fit_bayesian_sem_with_density                 # v1.1 — Bayesian SEM (A8)
from app.engine_mga import run_mga, fit_hoc_repeated_indicator, fit_hoc_two_stage
from app.engine_moderation    import run_moderation                                # v0.7
from app.engine_ipma          import compute_ipma                                  # v0.7
from app.nca                  import compute_nca                                   # v0.7
from app.nca_esse             import compute_nca_esse                              # v0.9
from app.engine_mod_mediation import run_mod_mediation                             # v0.7


def _manifest_moderation(
    df: pd.DataFrame,
    model_syntax: str,
    bootstrap_n: int = 0,
    log_fn=None,
) -> dict:
    """
    OLS fallback for moderation models that have no latent variables (no =~ lines).
    Handles ``Y ~ X + M + X*M`` syntax for observed variables only.
    Returns a dict shaped like ModerationResult so FastAPI can serialize it.
    """
    import re
    import numpy as np

    if log_fn:
        log_fn("info", "No latent variables detected — using OLS fallback for manifest moderation.")

    moderation_terms: list = []
    all_params: list = []

    for raw_line in model_syntax.strip().split("\n"):
        line = raw_line.strip()
        if not line or "=~" in line or "~~" in line or "~" not in line:
            continue

        lhs, rhs = line.split("~", 1)
        lhs = lhs.strip()
        if lhs not in df.columns:
            continue

        rhs_parts = [p.strip() for p in rhs.split("+")]
        interactions = [p for p in rhs_parts if "*" in p]
        plain_preds  = [p for p in rhs_parts if "*" not in p and p in df.columns]

        y = df[lhs].values.astype(float)
        ss_tot = float(np.sum((y - y.mean()) ** 2))

        if not interactions:
            # Plain OLS regression — emit parameters only
            if not plain_preds:
                continue
            X = np.column_stack([np.ones(len(y))] + [df[c].values.astype(float) for c in plain_preds])
            coeffs, *_ = np.linalg.lstsq(X, y, rcond=None)
            for i, col in enumerate(plain_preds):
                all_params.append({
                    "lhs": lhs, "op": "~", "rhs": col,
                    "estimate": round(float(coeffs[i + 1]), 6),
                    "std_estimate": None, "std_error": None,
                    "z_value": None, "p_value": None,
                    "ci_lower": None, "ci_upper": None, "significant": False,
                })
            continue

        for interaction in interactions:
            parts = [v.strip() for v in interaction.split("*")]
            if len(parts) != 2:
                continue
            iv, moderator = parts
            if iv not in df.columns or moderator not in df.columns:
                continue

            # Standardise IV and moderator for interpretable β and simple slopes
            iv_vals  = (df[iv].values.astype(float))
            mod_vals = (df[moderator].values.astype(float))
            iv_c     = iv_vals  - iv_vals.mean()
            mod_c    = mod_vals - mod_vals.mean()
            iv_s     = iv_c  / (iv_c.std()  or 1.0)
            mod_s    = mod_c / (mod_c.std() or 1.0)
            int_s    = iv_s * mod_s

            # Full model (with interaction)
            Xf = np.column_stack([np.ones(len(y)), iv_s, mod_s, int_s])
            cf, *_ = np.linalg.lstsq(Xf, y, rcond=None)
            yhat_f  = Xf @ cf
            r2_with = float(1.0 - np.sum((y - yhat_f) ** 2) / ss_tot) if ss_tot else 0.0

            # Reduced model (without interaction)
            Xr = np.column_stack([np.ones(len(y)), iv_s, mod_s])
            cr, *_ = np.linalg.lstsq(Xr, y, rcond=None)
            yhat_r  = Xr @ cr
            r2_without = float(1.0 - np.sum((y - yhat_r) ** 2) / ss_tot) if ss_tot else 0.0

            delta_r2 = max(0.0, r2_with - r2_without)
            f2 = delta_r2 / (1.0 - r2_with) if r2_with < 1.0 else 0.0

            # Bootstrap CIs for interaction β
            beta_int = float(cf[3])
            ci_lower_95 = ci_upper_95 = None
            if bootstrap_n > 0:
                rng = np.random.default_rng(42)
                n, boot = len(y), []
                for _ in range(bootstrap_n):
                    idx = rng.integers(0, n, size=n)
                    try:
                        cb, *_ = np.linalg.lstsq(Xf[idx], y[idx], rcond=None)
                        boot.append(float(cb[3]))
                    except (np.linalg.LinAlgError, ValueError):
                        # Singular or rank-deficient matrix on this bootstrap resample — skip sample
                        pass
                if boot:
                    ci_lower_95 = round(float(np.percentile(boot, 2.5)), 6)
                    ci_upper_95 = round(float(np.percentile(boot, 97.5)), 6)

            significant = bool(
                ci_lower_95 is not None and (ci_lower_95 > 0 or ci_upper_95 < 0)
            )

            # Simple slopes at −1 SD / mean / +1 SD of moderator
            mod_sd = float(mod_c.std() or 1.0)
            simple_slopes = []
            for label, level in [("low (−1 SD)", -1.0), ("mean (0)", 0.0), ("high (+1 SD)", 1.0)]:
                slope = round(float(cf[1] + cf[3] * level), 6)
                simple_slopes.append({
                    "moderator_level": label,
                    "moderator_value": round(level * mod_sd, 3),
                    "slope": slope,
                    "ci_lower_95": None, "ci_upper_95": None,
                    "significant": (
                        bool(ci_lower_95 is not None and ci_upper_95 is not None
                             and (ci_lower_95 > 0 or ci_upper_95 < 0))
                        if bootstrap_n > 0 else None
                    ),
                })

            moderation_terms.append({
                "iv": iv, "moderator": moderator, "outcome": lhs,
                "interaction_col": f"{iv}_x_{moderator}",
                "beta_iv": round(float(cf[1]), 6),
                "beta_moderator": round(float(cf[2]), 6),
                "beta_interaction": round(beta_int, 6),
                "ci_lower_95": ci_lower_95, "ci_upper_95": ci_upper_95,
                "significant": significant,
                "r2_with": round(r2_with, 4),
                "r2_without": round(r2_without, 4),
                "delta_r2": round(delta_r2, 4),
                "f2_interaction": round(f2, 4),
                "simple_slopes": simple_slopes,
            })

            for col_name, coeff in [
                (iv, cf[1]), (moderator, cf[2]), (f"{iv}_x_{moderator}", cf[3])
            ]:
                all_params.append({
                    "lhs": lhs, "op": "~", "rhs": col_name,
                    "estimate": round(float(coeff), 6),
                    "std_estimate": None, "std_error": None,
                    "z_value": None, "p_value": None,
                    "ci_lower": None, "ci_upper": None, "significant": False,
                })

    return {
        "algorithm": "ols",
        "n_obs": len(df),
        "bootstrap_n": bootstrap_n,
        "moderation_terms": moderation_terms,
        "parameters": all_params,
        "fit": {
            "cfi": None, "tli": None, "rmsea": None,
            "rmsea_ci_lower": None, "rmsea_ci_upper": None,
            "srmr": None, "chi_square": None, "df": None,
            "p_value": None, "aic": None, "bic": None,
            "r_squared": None,
        },
        "warnings": [
            "OLS fallback: model contains no latent variables (=~). "
            "Moderation computed via ordinary least squares on observed variables.",
        ],
    }

def _expand_covariances(model_syntax: str) -> str:
    """
    TC-52: Expand multi-target residual covariance lines into individual pairs.

    semopy requires each covariance to be on its own line.  lavaan allows shorthand
    like ``y2 ~~ y4 + y6`` which the parser may re-emit verbatim — semopy then fails
    with an eigenvalue convergence error because its model-implied covariance matrix
    is mis-specified.

    Transforms:
        y2 ~~ y4 + y6   →   y2 ~~ y4
                             y2 ~~ y6
    Single-target lines and all other syntax are left unchanged.
    """
    import re
    out = []
    for raw in model_syntax.split("\n"):
        line = raw.strip()
        if "~~" in line and "=~" not in line:
            m = re.match(r"^(\w+)\s*~~\s*([^\r\n]{1,500})$", line)
            if m:
                lhs = m.group(1).strip()
                rhs_parts = [p.strip() for p in m.group(2).split("+") if p.strip()]
                if len(rhs_parts) > 1:
                    out.extend(f"{lhs} ~~ {rhs}" for rhs in rhs_parts)
                    continue
        out.append(raw)
    return "\n".join(out)


def auto_reverse_score(df: pd.DataFrame, model_syntax: str, log_fn=None, reverse_items: Optional[str] = "") -> pd.DataFrame:
    """
    Reverse-scores variables before model fitting.

    Explicit mode (preferred): pass ``reverse_items='rVAR1,rVAR2'``.
      Only the listed names are reverse-scored.  Each name must start with
      'r' and the base variable (name[1:]) must exist in the DataFrame.

    Legacy heuristic mode (no reverse_items supplied):
      Scans the model syntax for 'r'-prefixed observed variables and
      reverse-scores them automatically.  Emits a deprecation warning
      encouraging callers to switch to the explicit form.
    """
    df = df.copy()  # prevent in-place mutation of the caller's DataFrame

    if reverse_items is None:
        reverse_items = ""

    explicit = [v.strip() for v in reverse_items.split(",") if v.strip()]

    if explicit:
        # ── Explicit mode ────────────────────────────────────────────────────
        for name in explicit:
            if name not in df.columns and len(name) > 1 and name[1:] in df.columns:
                base = name[1:]
                col_max, col_min = df[base].max(), df[base].min()
                df[name] = (col_max + col_min) - df[base]
                if log_fn:
                    log_fn("info", f"Reverse scored '{base}' into '{name}'")
    else:
        # ── Legacy r-prefix heuristic ────────────────────────────────────────
        if log_fn:
            log_fn("warn",
                   "auto_reverse_score: using implicit r-prefix heuristic. "
                   "Pass reverse_items='rVAR1,rVAR2' to be explicit and suppress this warning.")
        try:
            parsed = parse_lavaan(model_syntax)
            observed_vars = parsed.get("observed_vars", [])
        except Exception:
            return df  # If syntax is broken, do nothing and let the engine catch it later

        for var in observed_vars:
            if var not in df.columns:
                if var.startswith('r') and var[1:] in df.columns:
                    base_var = var[1:]
                    col_max = df[base_var].max()
                    col_min = df[base_var].min()
                    df[var] = (col_max + col_min) - df[base_var]
                    if log_fn:
                        log_fn("info", f"Auto-reverse scored '{base_var}' into '{var}' (Detected scale: {col_min} to {col_max})")

    return df

_STATIC_DIR = os.environ.get(
    "NAVAL_SEM_STATIC",
    str(Path(__file__).parent.parent / "static"),
)

@asynccontextmanager
async def _lifespan(app: FastAPI):
    """
    Startup/shutdown hook.

    Replaces @app.on_event("startup"), which FastAPI deprecated in 0.93 and
    which emits a DeprecationWarning on the pinned 0.141. Everything before
    the `yield` runs at startup; anything after would run at shutdown.
    """
    host = os.getenv("HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "CORS is open (allow_origins=['*']) and this server is bound to %s. "
            "The API has no authentication — do not expose to untrusted networks.",
            host
        )
    workers = int(os.environ.get("WEB_CONCURRENCY", os.environ.get("NAVAL_SEM_WORKERS", "1")))
    if workers > 1:
        logger.warning(
            "NAVAL-SEM: _run_store is process-local. SSE streaming (/logs/{run_id}) "
            "requires single-worker deployment (WEB_CONCURRENCY=1). "
            "For multi-worker setups, replace _run_store with a shared store (Redis)."
        )
    yield


app = FastAPI(title="NAVAL-SEM API", version=APP_VERSION, lifespan=_lifespan)

# --- ADDED: Catch Pydantic serialization errors (e.g., NaNs slipping through) ---
from fastapi.exceptions import ResponseValidationError
@app.exception_handler(ResponseValidationError)
async def validation_exception_handler(request, exc):
    logger.error(f"Response serialization error: {exc}")
    return JSONResponse(
        status_code=500,
        content={"detail": "Backend generated an invalid response (likely NaN estimates). Check server logs for details."}
    )
# --------------------------------------------------------------------------------
# CORS: allow_origins=["*"] is intentional for single-user local deployments.
# If deploying multi-tenant or over a network, restrict origins and add auth.
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

# Static files mounted at end of file — see bottom of module.



@app.get("/logs/{run_id}")
async def stream_logs(run_id: str):
    """
    Server-Sent Events stream for a running analysis.
    The client opens this immediately after submitting /run, passing the same run_id.
    Streams {"t","level","msg"} entries; terminates with {"done":true,"fingerprint":"..."}.
    """
    _validate_run_id(run_id)
    async def event_gen():
        # ── WebKit/Safari SSE buffering workaround ──────────────────────────
        # WKWebView (Safari's engine, also what pywebview uses on macOS) does
        # not dispatch EventSource messages incrementally like Chrome/Firefox
        # do — it buffers the whole response internally and only releases
        # data once ~2KB has accumulated (or the connection closes). Without
        # this, the live-log panel appears to receive nothing for the entire
        # run on macOS desktop builds, then (if anything) dumps everything at
        # once at the very end. A single oversized leading SSE *comment* line
        # (":" + padding — ignored by EventSource, never surfaced as a
        # message) pushes past that threshold immediately so real messages
        # start flowing right away. See:
        # https://github.com/EventSource/eventsource/issues/72
        yield ":" + " " * 2048 + "\n\n"

        wait_time = 0.0
        while True:
            with _run_store_lock:
                _exists = _run_store.get(run_id) is not None
            if _exists or wait_time >= 5.0:
                break
            await asyncio.sleep(0.5)
            wait_time += 0.5
        last = 0
        elapsed = 0.0
        last_heartbeat = 0.0
        while elapsed < 14400:
            with _run_store_lock:
                run = _run_store.get(run_id)
            if run is None:
                yield f"data: {json.dumps({'level': 'error', 'msg': 'run_id not found'})}\n\n"
                return
            for entry in run["logs"][last:]:
                yield f"data: {json.dumps(entry)}\n\n"
            last = len(run["logs"])
            if run["done"]:
                fp = run.get("fingerprint")
                audit = run.get("audit")
                anchor = run.get("anchor")
                anchor_out = {"status": anchor["status"]} if anchor else None
                yield f"data: {json.dumps({'done': True, 'fingerprint': fp, 'audit': audit, 'anchor': anchor_out})}\n\n"
                return
            await asyncio.sleep(0.2)
            elapsed += 0.2
            # Keep the connection actively flushing even during quiet stretches
            # (e.g. a long bootstrap loop between log lines) so WebKit doesn't
            # sit on a half-full buffer waiting for more bytes.
            last_heartbeat += 0.2
            if last_heartbeat >= 10.0:
                yield ": heartbeat\n\n"
                last_heartbeat = 0.0
        yield f"data: {json.dumps({'level': 'warn', 'msg': 'Live log closed after 4 h — computation still running in background. Results will appear when complete.'})}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/fingerprint/{run_id}")
async def get_fingerprint(run_id: str):
    """Return the full audit record for a completed run."""
    _validate_run_id(run_id)
    with _run_store_lock:
        run = _run_store.get(run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    if not run["done"]:
        raise HTTPException(425, "Run not yet complete")
    anchor = run.get("anchor")
    anchor_out = None
    if anchor:
        anchor_out = {k: v for k, v in anchor.items() if k != "ots_proof_b64"}
        anchor_out["has_proof"] = "ots_proof_b64" in anchor
    return {"run_id": run_id, "fingerprint": run["fingerprint"], "audit": run["audit"], "anchor": anchor_out}


@app.get("/fingerprint/{run_id}/proof")
async def get_anchor_proof(run_id: str):
    """
    Download the raw OpenTimestamps .ots proof file for a run (only present
    if anchor=True was passed to /run and stamping succeeded). This file,
    together with the fingerprint hex string, is what a third party needs
    to independently verify when the result was timestamped — no trust in
    NAVAL-SEM or Anthropic required.
    """
    _validate_run_id(run_id)
    with _run_store_lock:
        run = _run_store.get(run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    anchor = run.get("anchor")
    if not anchor or "ots_proof_b64" not in anchor:
        raise HTTPException(404, "No anchoring proof available for this run. "
                                   "Re-run with anchor=True, or check /fingerprint/{run_id} for status.")
    import base64 as _b64
    proof_bytes = _b64.b64decode(anchor["ots_proof_b64"])
    fp = run.get("fingerprint") or run_id
    return StreamingResponse(
        io.BytesIO(proof_bytes),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{fp}.txt.ots"'},
    )


@app.post("/fingerprint/{run_id}/upgrade")
async def upgrade_anchor_proof(run_id: str):
    """
    Re-check a pending OpenTimestamps proof and upgrade it to a complete,
    self-contained proof once the Bitcoin transaction has confirmed
    (usually within a few hours of the original stamp). Safe to call
    repeatedly; returns status='pending' again if not yet confirmed.
    """
    _validate_run_id(run_id)
    with _run_store_lock:
        run = _run_store.get(run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    anchor = run.get("anchor")
    fp = run.get("fingerprint")
    if not anchor or "ots_proof_b64" not in anchor or not fp:
        raise HTTPException(404, "No pending anchoring proof for this run.")
    result = await asyncio.get_running_loop().run_in_executor(
        None, upgrade_proof, fp, anchor["ots_proof_b64"]
    )
    with _run_store_lock:
        if run_id in _run_store and _run_store[run_id].get("anchor"):
            _run_store[run_id]["anchor"].update(result)
    return {"run_id": run_id, "anchor": {k: v for k, v in result.items() if k != "ots_proof_b64"}}


@app.get("/health")
def health():
    return {"status": "ok", "version": APP_VERSION}


# ── Update-check cache ────────────────────────────────────────────────────────
# GitHub's unauthenticated API allows 60 requests per hour per IP. The app
# checks on every launch, so a few restarts -- or several people behind one
# office NAT -- exhaust it, and GitHub then answers 403 for the rest of the
# hour. Caching the answer keeps normal use far under the limit; the toolbar
# button passes force=1 to bypass it.
_UPDATE_CACHE_TTL = 6 * 3600


def _update_cache_path() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    d = base / "NAVAL-SEM"
    d.mkdir(parents=True, exist_ok=True)
    return d / "update_check.json"


def _read_update_cache():
    # There is no cache file on first run, so a miss is the normal path rather
    # than a fault -- hence debug, not warning. But it does say something now.
    # A bare `except Exception: pass` here is the same shape of mistake that
    # made the rate-limit bug invisible: a handler that swallowed a 403 and
    # left the app log with nothing to say about it.
    try:
        raw = json.loads(_update_cache_path().read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:  # unreadable, or not valid JSON
        logger.debug("update cache unreadable (%s); asking GitHub instead", exc)
        return None
    if time.time() - raw.get("checked_at", 0) < _UPDATE_CACHE_TTL:
        return raw.get("payload")
    return None


def _write_update_cache(payload: dict) -> None:
    # Failing to cache is not fatal -- the next check simply asks GitHub again.
    # It still earns a line, because silently failing to write is precisely how
    # you end up wondering why the rate limit keeps running out.
    try:
        _update_cache_path().write_text(
            json.dumps({"checked_at": time.time(), "payload": payload})
        )
    except (OSError, TypeError) as exc:  # read-only or full disk, unserialisable
        logger.debug("could not write update cache (%s)", exc)


@app.get("/check-updates")
async def check_updates(force: bool = False):
    """
    Checks GitHub Releases for a version newer than APP_VERSION.
    Returns update_available=True/False (or status='offline' on network error).
    Uses only stdlib — no extra deps, no API key required.

    NOTE: the actual HTTP request is offloaded to a worker thread via
    run_in_executor (same pattern used by every other blocking/CPU-heavy
    call in this file, e.g. /run). This endpoint used to call urlopen()
    directly inline, which blocks the single asyncio event loop uvicorn
    runs on for up to the full 8s timeout — freezing every other request
    in flight at the same time, including the /logs/{run_id} SSE stream
    (making the live log appear to hang) and any results/tab data fetch
    the frontend was mid-request on (making the UI feel broadly sluggish/
    unresponsive right around the 4s-after-load automatic update check).
    """
    import json as _json
    from urllib.request import urlopen, Request
    from urllib.error import HTTPError, URLError

    if not force:
        cached = _read_update_cache()
        if cached is not None:
            return {**cached, "cached": True}

    api_url = f"https://api.github.com/repos/{_GITHUB_REPO}/releases/latest"

    def _ver_tuple(v: str):
        try:
            return tuple(int(x) for x in v.lstrip("v").split("."))
        except ValueError:
            return (0,)

    def _fetch_latest_release():
        import ssl
        try:
            import certifi
            _ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:  # certifi unavailable: fall back to system trust store
            _ctx = None
        req = Request(
            api_url,
            headers={
                "User-Agent": f"NAVAL-SEM/{APP_VERSION}",
                "Accept": "application/vnd.github+json",
            },
        )
        with urlopen(req, timeout=8, context=_ctx) as resp:  # nosec B310 – URL is a compile-time https:// constant, not user-supplied
            return _json.loads(resp.read())

    try:
        data = await asyncio.get_running_loop().run_in_executor(None, _fetch_latest_release)

        latest_tag  = data.get("tag_name", "").lstrip("v")
        release_url = data.get("html_url", f"https://github.com/{_GITHUB_REPO}/releases")
        release_name = data.get("name") or f"v{latest_tag}"

        update_available = _ver_tuple(latest_tag) > _ver_tuple(APP_VERSION)
        logger.info(
            "check-updates: running v%s, latest is v%s (%s)",
            APP_VERSION, latest_tag, "update available" if update_available else "up to date",
        )
        payload = {
            "current_version": APP_VERSION,
            "latest_version":  latest_tag,
            "release_name":    release_name,
            "release_url":     release_url,
            "update_available": update_available,
        }
        _write_update_cache(payload)
        return payload

    except HTTPError as exc:
        # MUST precede URLError -- HTTPError subclasses it, so the old handler
        # swallowed every 403/404/500 and reported them as "offline". A 403
        # means GitHub was reached and refused us, which is the opposite of
        # being offline, and it is what a user sees after the unauthenticated
        # rate limit (60/hour/IP) runs out.
        if exc.code == 403:
            reset = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            wait_min = None
            if reset:
                try:
                    wait_min = max(0, int((int(reset) - time.time()) // 60))
                except (TypeError, ValueError):
                    pass
            logger.info("check-updates: GitHub rate limit reached (resets in %s min)", wait_min)
            return {
                "current_version": APP_VERSION,
                "status": "rate_limited",
                "retry_after_minutes": wait_min,
            }
        logger.warning(f"check-updates: GitHub returned HTTP {exc.code}")
        return {"current_version": APP_VERSION, "status": "error", "http_status": exc.code}
    except URLError as exc:
        # Genuinely could not reach GitHub. Logged now -- the previous silent
        # handler is why the app log had nothing to say about any of this.
        logger.info(f"check-updates: cannot reach GitHub ({exc.reason})")
        return {"current_version": APP_VERSION, "status": "offline"}
    except RuntimeError as exc:
        # "cannot schedule new futures after interpreter shutdown" -- the update
        # check firing while the process is already tearing down. Expected during
        # a normal quit, so report it as offline rather than logging it as a
        # fault the way an unexpected failure should be.
        if "interpreter shutdown" in str(exc):
            return {"current_version": APP_VERSION, "status": "offline"}
        logger.warning(f"check-updates failed: {exc}")
        return {"current_version": APP_VERSION, "status": "error"}
    except Exception as exc:
        logger.warning(f"check-updates failed: {exc}")  # details stay server-side only
        return {"current_version": APP_VERSION, "status": "error"}


@app.post("/predict", response_model=PredictResult)
async def predictive_relevance(
    file: UploadFile = File(...),
    model: str = Form(...),
    omission_distance: int = Form(7),
    k_folds: int = Form(10),
    missing: str = Form("listwise"),
    reverse_items: Optional[str] = Form(None),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    """
    v0.5 predictive relevance suite.
    Returns Q² (blindfolding), PLSpredict (k-fold vs LM), and CVPAT.
    """
    content = await _read_upload(file)
    ext = _upload_ext(file.filename)
    try:
        if ext == "csv":
            df = parse_csv_robust(content)
        elif ext in ("xlsx", "xls"):
            df = parse_excel(content)
        elif ext == "sav":
            df = parse_spss(content)
        else:
            raise HTTPException(400, f"Unsupported file type: {ext}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("File parse error in /predict: %s", e, exc_info=True)
        raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

    if missing == "listwise":
        df = df.dropna()
    elif missing == "mean":
        df = df.fillna(df.mean(numeric_only=True))

    df = auto_reverse_score(df, model, reverse_items=reverse_items)
    model = _expand_covariances(model)   # M10: expand multi-target ~~ before engine sees the model
    try:
        result = compute_predict(
            df, model,
            omission_distance=omission_distance,
            k_folds=k_folds,
        )
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        logger.error("Unexpected error in /predict: %s", e, exc_info=True)
        raise HTTPException(500, "Predictive relevance analysis failed. Check server logs.")

    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    await _attach_provenance(
        result, run_id, "/predict",
        params={"model_syntax": model, "omission_distance": omission_distance, "k_folds": k_folds, "missing": missing},
        df=df,
        results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
        anchor=anchor,
    )
    return result


@app.post("/cmb", response_model=CMBMarkerResult)
async def cmb_analysis(
    file: UploadFile = File(...),
    model: str = Form(...),
    marker_variable: str = Form(...),
    missing: str = Form("listwise"),
    reverse_items: Optional[str] = Form(None),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    """
    Common Method Bias marker variable analysis (Lindell & Whitney 2001).
    Provide a marker variable theoretically unrelated to your constructs.
    """
    content = await _read_upload(file)
    ext = _upload_ext(file.filename)
    try:
        if ext == "csv":
            df = parse_csv_robust(content)
        elif ext in ("xlsx", "xls"):
            df = parse_excel(content)
        elif ext == "sav":
            df = parse_spss(content)
        else:
            raise HTTPException(400, f"Unsupported file type: {ext}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("File parse error in /cmb: %s", e, exc_info=True)
        raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

    if missing == "listwise":
        df = df.dropna()
    elif missing == "mean":
        df = df.fillna(df.mean(numeric_only=True))

    df = auto_reverse_score(df, model, reverse_items=reverse_items)
    model = _expand_covariances(model)
    try:
        result = compute_cmb(df, model, marker_variable=marker_variable)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        logger.error("Unexpected error in /cmb: %s", e, exc_info=True)
        raise HTTPException(500, "CMB analysis failed. Check server logs.")

    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    await _attach_provenance(
        result, run_id, "/cmb",
        params={"model_syntax": model, "marker_variable": marker_variable, "missing": missing},
        df=df,
        results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
        anchor=anchor,
    )
    return result


@app.post("/indirect", response_model=IndirectResult)
async def indirect_effects(
    file: UploadFile = File(...),
    model: str = Form(...),
    bootstrap_n: int = Form(500),
    missing: str = Form("listwise"),
    algorithm: str = Form("pls"),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    """
    Decompose indirect (mediation) effects for all variable pairs connected
    via paths of length ≥ 2. Returns indirect effects with bootstrapped 95% CIs
    and a total effects matrix (direct + indirect).

    Supports ``algorithm=cb`` for observed-variable (Hayes PROCESS-style) path
    models — no ``=~`` measurement blocks required when using CB-SEM.
    """
    bootstrap_n = min(bootstrap_n, 20_000)
    if algorithm not in ("pls", "cb", "wls"):
        raise HTTPException(400, f"Invalid algorithm '{algorithm}'. Use 'pls', 'cb', or 'wls'.")
    content = await _read_upload(file)
    ext = _upload_ext(file.filename)
    try:
        if ext == "csv":
            df = parse_csv_robust(content)
        elif ext in ("xlsx", "xls"):
            df = parse_excel(content)
        elif ext == "sav":
            df = parse_spss(content)
        else:
            raise HTTPException(400, f"Unsupported file type: {ext}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("File parse error in /indirect: %s", e, exc_info=True)
        raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

    if missing == "listwise":
        df = df.dropna()
    elif missing == "mean":
        df = df.fillna(df.mean(numeric_only=True))

    df = auto_reverse_score(df, model)
    try:
        result = compute_indirect_effects(df, model, n_bootstrap=bootstrap_n, algorithm=algorithm)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        logger.error("Unexpected error in /indirect: %s", e, exc_info=True)
        raise HTTPException(500, "Indirect effects computation failed. Check server logs.")

    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    await _attach_provenance(
        result, run_id, "/indirect",
        params={"model_syntax": model, "bootstrap_n": bootstrap_n, "missing": missing, "algorithm": algorithm},
        df=df,
        results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
        anchor=anchor,
    )
    return result


@app.post("/upload/preview")
async def upload_preview(file: UploadFile = File(...)):
    content = await _read_upload(file)
    ext = _upload_ext(file.filename)
    try:
        if ext == "csv":
            df = parse_csv_robust(content)
        elif ext in ("xlsx", "xls"):
            df = parse_excel(content)
        elif ext == "sav":
            df = parse_spss(content)
        else:
            raise HTTPException(400, f"Unsupported file type: {ext}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("File parse error in /upload/preview: %s", e, exc_info=True)
        raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")
    return {
        "columns": df.columns.tolist(),
        "n_rows": len(df),
        "preview": df.head(5).fillna("").to_dict(orient="records"),
        "dtypes": {col: str(dtype) for col, dtype in df.dtypes.items()},
    }


@app.post("/run", response_model=ModelResult)
async def run_model(
    file: UploadFile = File(...),
    model: str = Form(...),
    algorithm: str = Form("pls"),
    bootstrap_n: int = Form(0),
    missing: str = Form("listwise"),
    run_id: str = Form(None),
    reverse_items: Optional[str] = Form(None),
    estimator: Optional[str] = Form(None),
    anchor: bool = Form(False),
):
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    bootstrap_n = min(bootstrap_n, 20_000)
    with _run_context(run_id):
        if algorithm not in ("pls", "cb", "wls"):
            raise HTTPException(400, f"Invalid algorithm '{algorithm}'. Use 'pls', 'cb', or 'wls'.")

        # F2: GLS/ADF/ULS_SF were already implemented in engine.py but had no
        # way to be selected over this endpoint (in-process callers only).
        _valid_estimators = {"ML", "FIML", "WLS", "GLS", "ADF", "ULS_SF"}
        if estimator is not None:
            if estimator not in _valid_estimators:
                raise HTTPException(
                    400,
                    f"Invalid estimator '{estimator}'. Use one of: "
                    f"{sorted(_valid_estimators)}."
                )
            if estimator in ("GLS", "ADF", "ULS_SF") and algorithm == "pls":
                raise HTTPException(
                    400,
                    f"estimator='{estimator}' requires algorithm='cb' (these "
                    "are CB-SEM estimators; PLS-SEM is component-based and "
                    "has no equivalent)."
                )

        raw = await _read_upload(file)
        ext = _upload_ext(file.filename)
        log("step", f"Parsing uploaded file: {file.filename}")
        try:
            if ext == "csv":
                df = parse_csv_robust(raw)
            elif ext in ("xlsx", "xls"):
                df = parse_excel(raw)
            elif ext == "sav":
                df = parse_spss(raw)
            else:
                raise HTTPException(400, f"Unsupported file type: {ext}")
        except HTTPException:
            raise
        except Exception as e:
            logger.error("File parse error in /run: %s", e, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))
            log("info", "Missing data: mean imputation applied")
        elif missing == "FIML":
            # A1: pass raw df (with NaNs) straight through; semopy's native
            # obj='FIML' path groups rows by observed-variable pattern
            # (Arbuckle 1996). PLS guard is inside fit_model.
            n_incomplete = int(df.isna().any(axis=1).sum())
            log("info",
                f"Missing data: FIML — {n_incomplete} incomplete row(s) retained "
                f"(total {len(df)} rows passed to engine)")
        else:
            df = df.dropna()
            log("warn",
                f"Unknown missing-data method '{missing}'; defaulted to listwise "
                f"→ {len(df)} complete rows")

        # FIML (selected via `missing`) takes priority over an explicit
        # `estimator`: the data-loading branch above already decided whether
        # raw NaNs were kept based on missing=="FIML", and GLS/ADF/ULS_SF all
        # expect complete data, so they can't coherently apply at the same time.
        _effective_estimator = "FIML" if missing == "FIML" else estimator

        df = auto_reverse_score(df, model, log_fn=log, reverse_items=reverse_items)
        model = _expand_covariances(model)   # TC-52: expand 'y2 ~~ y4 + y6' → individual pairs
        # Run blocking computation in thread executor so SSE stream stays live
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: fit_model(df, model, algorithm=algorithm,
                                   bootstrap_n=bootstrap_n, log_fn=log,
                                   estimator=_effective_estimator,
                                   missing_data_method=missing)
            )
        except ValueError as e:
            log("error", f"Model fit failed: {e}")
            raise HTTPException(422, str(e))
        except Exception as e:
            log("error", "Unexpected engine error — see server logs for details")
            logger.error("Unexpected engine error in /run: %s", e, exc_info=True)
            raise HTTPException(500, "Model fitting failed. Check server logs.")

        # Fingerprint
        try:
            fp, audit = _compute_fingerprint(run_id, model, df, algorithm, result)
            result.run_id = run_id
            result.fingerprint = fp
            with _run_store_lock:
                if run_id in _run_store:
                    _run_store[run_id]["fingerprint"] = fp
                    _run_store[run_id]["audit"] = audit
            log("ok", f"Fingerprint: {fp[:16]}…{fp[-8:]}")

            # Optional, opt-in only: anchor the fingerprint to public
            # OpenTimestamps calendar servers (free, no wallet). Skipped
            # entirely unless the caller explicitly requested it — this
            # keeps NAVAL-SEM fully usable offline by default. Any failure
            # here (no internet, calendars unreachable/timed out) is
            # logged as a warning and never affects the analysis result.
            if anchor:
                if not opentimestamps_available():
                    log("warn", "Bitcoin timestamping requested but the opentimestamps "
                                 "library is not usable on this server — skipping.")
                    anchor_status = {"status": "unavailable",
                                      "detail": "opentimestamps library not usable."}
                else:
                    log("step", "Anchoring fingerprint to public OpenTimestamps calendars "
                                 "(Bitcoin) — this may take a few seconds and requires internet…")
                    anchor_status = await asyncio.get_running_loop().run_in_executor(
                        None, stamp_fingerprint, fp
                    )
                    if anchor_status.get("status") == "pending":
                        log("ok", "Submitted for Bitcoin timestamping (pending confirmation, "
                                   "usually a few hours). Download the .ots proof from "
                                   "/fingerprint/{run_id}/proof and re-check later via "
                                   "/fingerprint/{run_id}/upgrade.")
                    else:
                        log("warn", f"Anchoring not completed: {anchor_status.get('detail', anchor_status.get('status'))}")
                with _run_store_lock:
                    if run_id in _run_store:
                        _run_store[run_id]["anchor"] = anchor_status
                result.anchor_status = anchor_status.get("status")
        except Exception as e:
            log("warn", f"Fingerprint computation failed: {e}")

        return result


@app.post("/bootstrap", response_model=BootstrapResult)
async def bootstrap_only(
    file: UploadFile = File(...),
    model: str = Form(...),
    bootstrap_n: int = Form(500),
    algorithm: str = Form("pls"),
    reverse_items: Optional[str] = Form(None),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    bootstrap_n = min(bootstrap_n, 20_000)
    if algorithm not in ("pls", "cb", "wls"):
        raise HTTPException(400, f"Invalid algorithm '{algorithm}'. Use 'pls', 'cb', or 'wls'.")
    content = await _read_upload(file)
    try:
        df = _parse_upload(content, file.filename)
        df = df.dropna()
    except HTTPException:
        raise
    except Exception as e:
        logger.error("File parse error in /bootstrap: %s", e, exc_info=True)
        raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")
    df = auto_reverse_score(df, model, reverse_items=reverse_items)   # TC-67: parity with /run — must reverse-score before fitting
    model = _expand_covariances(model)   # TC-52: expand multi-target ~~ before engine sees the model
    try:
        result = run_bootstrap(df, model, n=bootstrap_n, algorithm=algorithm)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        logger.error("Unexpected error in /bootstrap: %s", e, exc_info=True)
        raise HTTPException(500, "Bootstrap analysis failed. Check server logs.")

    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    await _attach_provenance(
        result, run_id, "/bootstrap",
        params={"model_syntax": model, "bootstrap_n": bootstrap_n, "algorithm": algorithm},
        df=df,
        results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
        anchor=anchor,
    )
    return result


@app.post("/bayesian-sem", response_model=BayesianSemResponse)
async def bayesian_sem(payload: dict):
    """
    Bayesian estimation of a CB-SEM measurement + structural model (A8-A11).

    Body: {data, model_syntax, priors: Optional[dict], n_chains, n_samples,
    n_warmup, run_id: Optional[str]}.

    ``data`` is JSON-embedded tabular data (list of row-objects, or a
    dict of column -> list — both are accepted, same as pd.DataFrame()'s
    own constructor) rather than a file upload. No existing endpoint in
    this codebase embeds tabular data directly in a JSON body (every other
    long-running endpoint takes a multipart file upload), so this is a new
    convention for this one route rather than an established pattern.

    Sampling 2000+ draws across 4 chains is slow enough that the frontend
    needs progress feedback rather than a silent multi-second hang — this
    reuses the existing run_id / log_fn / GET /logs/{run_id} SSE pattern
    used by /run, /mga, /hoc, etc., rather than inventing a new mechanism.
    """
    run_id = payload.get("run_id") or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)

    with _run_context(run_id):
        raw_data = payload.get("data")
        model_syntax = payload.get("model_syntax", "")
        priors = payload.get("priors")
        # Same conservative caps as /bootstrap's bootstrap_n = min(n, 20_000)
        # — MCMC is far more expensive per draw than a bootstrap resample,
        # so the ceilings here are tighter.
        n_chains  = max(1, min(int(payload.get("n_chains", 4)), 8))
        n_samples = max(100, min(int(payload.get("n_samples", 2000)), 10_000))
        n_warmup  = max(100, min(int(payload.get("n_warmup", 1000)), 10_000))
        rng_seed  = int(payload.get("rng_seed", 42))

        if not raw_data:
            raise HTTPException(400, "Missing 'data' in request body.")
        if not model_syntax:
            raise HTTPException(400, "Missing 'model_syntax' in request body.")

        try:
            df = pd.DataFrame(raw_data)
        except Exception as e:
            raise HTTPException(422, f"Could not parse 'data' into a table: {e}")
        if df.empty:
            raise HTTPException(422, "'data' produced an empty table.")

        log("step", f"Parsing lavaan syntax for Bayesian SEM (run_id={run_id})")
        try:
            parsed = parse_lavaan(model_syntax)
        except ValueError as e:
            log("error", f"Model syntax error: {e}")
            raise HTTPException(422, f"Invalid model syntax: {e}")

        try:
            result, density = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: fit_bayesian_sem_with_density(
                    df, parsed, priors=priors,
                    n_chains=n_chains, n_samples=n_samples, n_warmup=n_warmup,
                    rng_seed=rng_seed, log_fn=log,
                )
            )
        except ValueError as e:
            log("error", f"Bayesian SEM fit failed: {e}")
            raise HTTPException(422, str(e))
        except Exception as e:
            log("error", "Unexpected engine error — see server logs for details")
            logger.error("Unexpected engine error in /bayesian-sem: %s", e, exc_info=True)
            raise HTTPException(500, "Bayesian SEM fitting failed. Check server logs.")

        response = BayesianSemResponse(result=result, posterior_density=density)
        anchor = bool(payload.get("anchor", False))
        await _attach_provenance(
            response, run_id, "/bayesian-sem",
            params={
                "model_syntax": model_syntax, "n_chains": n_chains,
                "n_samples": n_samples, "n_warmup": n_warmup, "rng_seed": rng_seed,
            },
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"})
            if hasattr(result, "model_dump") else {"summary": str(result)},
            anchor=anchor,
            log=log,
        )
        return response


@app.post("/htmt", response_model=HTMTResult)
async def htmt(
    file: UploadFile = File(...),
    model: str = Form(...),
    reverse_items: Optional[str] = Form(None),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    content = await _read_upload(file)
    try:
        df = _parse_upload(content, file.filename)
        df = df.dropna()
    except HTTPException:
        raise
    except Exception as e:
        logger.error("File parse error in /htmt: %s", e, exc_info=True)
        raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")
    df = auto_reverse_score(df, model, reverse_items=reverse_items)
    try:
        result = compute_htmt(df, model)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        logger.error("Unexpected error in /htmt: %s", e, exc_info=True)
        raise HTTPException(500, "HTMT computation failed. Check server logs.")

    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    await _attach_provenance(
        result, run_id, "/htmt",
        params={"model_syntax": model},
        df=df,
        results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
        anchor=anchor,
    )
    return result


@app.post("/validate-syntax")
async def validate_syntax(payload: dict):
    model = payload.get("model", "")
    try:
        parsed = parse_lavaan(model)
        # TC-64: a non-empty string that contains no SEM operators (=~, ~, ~~)
        # parses without raising but produces empty dicts — treat as invalid.
        if not parsed.get("measurement") and not parsed.get("structural"):
            return {
                "valid": False,
                "error": "No SEM operators (=~, ~) found in model syntax.",
            }
        return {"valid": True, "parsed": parsed}
    except ValueError as e:
        # Expected: user submitted syntactically incomplete/invalid lavaan syntax.
        # Log at WARNING — this is routine input validation, not a server fault.
        logger.warning("Model syntax validation failed: %s", e)
        return {
            "valid": False,
            "error": "Invalid model syntax: " + e.args[0] if e.args else "Invalid model syntax.",          
        }
    except Exception as e:
        # Unexpected: a real server-side failure (programming error, OOM, etc.)
        logger.exception("Unexpected error in validate_syntax")
        return {
            "valid": False,
            "error": "Model validation failed.",
        }


@app.post("/export")
async def export_code(payload: dict):
    """
    Export the model as runnable code.

    Body:
      {
        "model":     "<lavaan syntax>",
        "algorithm": "pls" | "cb" | "wls",
        "format":    "r" | "python" | "lav"
      }

    Returns a plain-text file download.
    """
    model = payload.get("model", "")
    algorithm = payload.get("algorithm", "pls")
    fmt = payload.get("format", "r")

    if not model.strip():
        raise HTTPException(400, "No model syntax provided.")

    try:
        code = export_as_code(model, algorithm=algorithm, format=fmt)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        logger.error("Unexpected error in /export: %s", e, exc_info=True)
        raise HTTPException(500, "Code export failed. Check server logs.")

    ext_map = {"r": "R", "python": "py", "lav": "lav"}
    ext = ext_map.get(fmt, "txt")

    return PlainTextResponse(
        content=code,
        media_type="text/plain",
        headers={"Content-Disposition": f'attachment; filename="naval_sem_model.{ext}"'},
    )


@app.post("/export/pdf")
async def export_pdf(payload: dict):
    """
    Generate a ReportLab PDF report from the frontend analysis snapshot.

    Body (all keys optional except snap):
      snap         — frozen snapshot  {runId, ts, algo, bsN, miss, fname, cmb,
                                       syntax, analysisType, n_obs, n_params}
      results      — full ModelResult dict
      mga          — MGAResult dict
      htmt         — HTMTResult dict
      predictive   — PredictResult dict
      diagram_png  — base64-encoded PNG of the path diagram
      analyst      — {name, email, org}
      note         — analyst note string

    Returns a binary PDF file download.
    Requires:  pip install reportlab

    Top-level try/except: every code path below this point used to have its
    own defensive try/except, but the response-construction tail (run_id
    validation, filename formatting, StreamingResponse) had none — any
    exception there escaped FastAPI entirely and surfaced to the client as
    Starlette's generic, detail-free "Internal Server Error" plain-text
    page (no JSON, no traceback, undiagnosable from the client side). This
    outer guard ensures *every* failure mode returns an HTTPException with
    real diagnostic detail instead.
    """
    try:
        try:
            from app.export_pdf import generate_pdf
        except Exception:
            # Catches ImportError *and* anything export_pdf.py's module-level
            # code might raise on import (font/constant setup, etc.) — a bare
            # `except ImportError` here means any other exception type escapes
            # this function entirely and becomes FastAPI's generic, detail-free
            # 500 page, which is undiagnosable from the client side.
            try:
                import importlib.util, pathlib
                spec = importlib.util.spec_from_file_location(
                    "export_pdf",
                    pathlib.Path(__file__).parent / "export_pdf.py",
                )
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                generate_pdf = mod.generate_pdf
            except Exception as ie:
                logger.error("export_pdf import failed: %s", ie, exc_info=True)
                raise HTTPException(
                    500,
                    f"export_pdf module failed to load: {ie!r}. "
                    "Check server logs for the full traceback; if reportlab "
                    "is missing, install it with: pip install reportlab"
                ) from ie

        try:
            pdf_bytes = await asyncio.get_running_loop().run_in_executor(
                None, lambda: generate_pdf(payload)
            )
        except Exception as e:
            # exc_info=True can itself raise on some Windows console code pages
            # if the formatted message contains non-ASCII characters — never let
            # a logging failure mask the real error with an unhandled exception.
            try:
                logger.error("PDF generation error: %r", e, exc_info=True)
            except Exception:
                logger.error("PDF generation error (unprintable): %s", type(e).__name__)
            # Build the HTTPException detail defensively too — str(e) can
            # itself contain non-ASCII content that the same Windows console
            # encoding issue would choke on when uvicorn's access logger
            # later tries to print the response; ASCII-escape it so the
            # error is always at least visible, even if not pretty.
            try:
                detail = f"PDF generation failed: {e!r}"
            except Exception:
                detail = f"PDF generation failed: {type(e).__name__} (unprintable message)"
            raise HTTPException(500, detail.encode("ascii", "backslashreplace").decode("ascii"))

        snap     = payload.get("snap") or {}
        run_id   = (snap.get("runId") or "report")[:36]
        try:
            _validate_run_id(run_id)
        except HTTPException:
            run_id = "report"
        safe_fname = _re.sub(r'[^a-zA-Z0-9\-]', '', run_id)[:8]
        ts_stamp = datetime.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        filename = f"naval_sem_report_{safe_fname}_{ts_stamp}.pdf"

        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except HTTPException:
        raise
    except Exception as exc:
        # Final safety net: anything that reaches here would otherwise have
        # escaped as Starlette's generic "Internal Server Error" plain-text
        # page with zero diagnostic value. Always return real detail instead.
        try:
            logger.error("Unhandled /export/pdf failure: %r", exc, exc_info=True)
        except Exception:
            logger.error("Unhandled /export/pdf failure (unprintable): %s", type(exc).__name__)
        try:
            detail = f"/export/pdf failed unexpectedly: {type(exc).__name__}: {exc!r}"
        except Exception:
            detail = f"/export/pdf failed unexpectedly: {type(exc).__name__} (unprintable message)"
        raise HTTPException(500, detail.encode("ascii", "backslashreplace").decode("ascii"))


# ── v1.0: APA 7th Edition Word export ────────────────────────────────────────

@app.post("/export/docx")
async def export_docx_route(
    file: UploadFile = File(...),
    # Optional on purpose. An fsQCA run has no lavaan syntax -- it is
    # set-theoretic, not SEM -- so requiring it here meant the .docx button
    # could only ever refuse on those runs, while PDF and PNG exported the same
    # report happily. With no model we now return a document that says why,
    # rather than an error the user has to interpret.
    model: str = Form(""),
    analysis_type: str = Form(""),
    algorithm: str = Form("pls"),
    bootstrap_n: int = Form(1000),
    missing: str = Form("listwise"),
    reverse_items: Optional[str] = Form(None),
    anchor: bool = Form(False),
):
    """
    Generate an APA 7th-edition Word (.docx) report for a PLS/CB/WLS model.

    Form fields
    -----------
    file         : CSV, XLSX, or SAV data file.
    model        : lavaan-style model syntax (=~ / ~ / ~~).
    algorithm    : ``pls`` (default) | ``cb`` | ``wls``.
    bootstrap_n  : Bootstrap replications for path CIs (default 1 000).

    Returns
    -------
    Streaming .docx download (naval_sem_report.docx).

    Produces four APA-formatted tables:
      1. Measurement model (loadings, AVE, CR, α)
      2. Discriminant validity (HTMT + √AVE diagonal)
      3. Structural model (β, t, p, CI, f², R²)
      (Table 4 — Indirect effects — requires a separate /indirect call
       and is not included in this single-step export.)

    Requires: pip install python-docx
    """
    try:
        if algorithm not in ("pls", "cb", "wls"):
            raise HTTPException(
                400,
                f"Invalid algorithm '{algorithm}'. Use 'pls', 'cb', or 'wls'.",
            )

        bootstrap_n = min(bootstrap_n, 20_000)

        # ── Parse upload ─────────────────────────────────────────────────
        raw = await _read_upload(file)
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /export/docx: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file.")

        # ── No structural model: explain, do not refuse ──────────────────
        # Everything below this point fits a SEM and writes APA 7 tables about
        # it. Without model syntax there is nothing to fit, so return a real
        # .docx stating what was run, why these tables do not apply, and how to
        # get them -- instead of a 422 the front end turned into
        # "Run an analysis first."
        if not model.strip():
            # Local import to match the one further down this function: that
            # later `from fastapi.responses import StreamingResponse` makes the
            # name a local for the WHOLE function scope, so using the
            # module-level one up here raises UnboundLocalError.
            from fastapi.responses import StreamingResponse
            from app.export_docx import generate_unavailable_docx
            logger.info("export/docx: no model syntax; returning explanatory document")
            buf = generate_unavailable_docx(
                analysis_type=analysis_type or "Non-SEM analysis",
                data_file=file.filename or "",
                n_obs=int(len(df)),
            )
            return StreamingResponse(
                buf,
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={"Content-Disposition":
                         'attachment; filename="naval_sem_report_unavailable.docx"'},
            )

        # ── Missing data + reverse scoring (parity with /run) ────────────
        if missing == "listwise":
            df = df.dropna()
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))
        df = auto_reverse_score(df, model, reverse_items=reverse_items)

        # ── Fit model ────────────────────────────────────────────────────
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: fit_model(
                    df, model,
                    algorithm=algorithm,
                    bootstrap_n=bootstrap_n,
                ),
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        except Exception as exc:
            logger.error("Model fit error in /export/docx: %s", exc, exc_info=True)
            raise HTTPException(500, "Model fitting failed. Check server logs.")

        # ── Fingerprint (+ optional Bitcoin timestamp) ─────────────────────
        # This export re-fits the model independently of any prior /run call
        # (bootstrap_n/reverse_items here may differ from the interactive
        # session), so we compute a fresh fingerprint over *this exact* fit
        # rather than reusing one from elsewhere — the hash embedded in the
        # document must match what's actually in the document.
        fingerprint = None
        anchor_status = None
        try:
            export_run_id = str(uuid.uuid4())
            fingerprint, _audit = _compute_fingerprint(export_run_id, model, df, algorithm, result)
            result.fingerprint = fingerprint
            if anchor:
                if not opentimestamps_available():
                    logger.warning("DOCX export: Bitcoin timestamping requested but unavailable.")
                    anchor_status = "unavailable"
                else:
                    anchor_result = await asyncio.get_running_loop().run_in_executor(
                        None, stamp_fingerprint, fingerprint
                    )
                    anchor_status = anchor_result.get("status")
            result.anchor_status = anchor_status
        except Exception as exc:
            logger.warning("DOCX export: fingerprint computation failed: %s", exc)

        # ── Generate DOCX ────────────────────────────────────────────────
        try:
            from app.export_docx import generate_docx
        except Exception:
            try:
                import importlib.util, pathlib
                spec = importlib.util.spec_from_file_location(
                    "export_docx",
                    pathlib.Path(__file__).parent / "export_docx.py",
                )
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                generate_docx = mod.generate_docx
            except Exception as ie:
                logger.error("export_docx import failed: %s", ie, exc_info=True)
                raise HTTPException(
                    500,
                    f"export_docx module failed to load: {ie!r}. "
                    "Ensure python-docx is installed: pip install python-docx",
                ) from ie

        # HTMT is not part of the fit result, so compute it here (same data as the fit).
        htmt_res = None
        try:
            htmt_res = await asyncio.get_running_loop().run_in_executor(
                None, lambda: compute_htmt(df, model)
            )
        except Exception as exc:
            logger.warning("DOCX export: HTMT unavailable: %s", exc)

        try:
            buf = await asyncio.get_running_loop().run_in_executor(
                None, lambda: generate_docx(result, htmt_result=htmt_res, bootstrap_n=bootstrap_n)
            )
        except Exception as exc:
            try:
                logger.error("DOCX generation error: %r", exc, exc_info=True)
            except Exception:
                logger.error("DOCX generation error (unprintable): %s", type(exc).__name__)
            try:
                detail = f"DOCX generation failed: {exc!r}"
            except Exception:
                detail = f"DOCX generation failed: {type(exc).__name__} (unprintable)"
            raise HTTPException(
                500,
                detail.encode("ascii", "backslashreplace").decode("ascii"),
            )

        from fastapi.responses import StreamingResponse
        return StreamingResponse(
            buf,
            media_type=(
                "application/vnd.openxmlformats-officedocument"
                ".wordprocessingml.document"
            ),
            headers={
                "Content-Disposition": 'attachment; filename="naval_sem_report.docx"'
            },
        )

    except HTTPException:
        raise
    except Exception as exc:
        try:
            logger.error("Unhandled /export/docx failure: %r", exc, exc_info=True)
        except Exception:
            logger.error("Unhandled /export/docx failure (unprintable): %s",
                         type(exc).__name__)
        try:
            detail = f"/export/docx failed unexpectedly: {type(exc).__name__}: {exc!r}"
        except Exception:
            detail = (
                f"/export/docx failed unexpectedly: "
                f"{type(exc).__name__} (unprintable message)"
            )
        raise HTTPException(
            500,
            detail.encode("ascii", "backslashreplace").decode("ascii"),
        )


# ── v0.6: Multi-Group Analysis ─────────────────────────────────────────────────

def _parse_upload(content: bytes, filename: Optional[str]) -> pd.DataFrame:
    """Shared helper: parse uploaded file bytes to DataFrame."""
    ext = _upload_ext(filename)
    if ext == "csv":
        return parse_csv_robust(content)
    elif ext in ("xlsx", "xls"):
        return parse_excel(content)
    elif ext == "sav":
        return parse_spss(content)
    raise HTTPException(400, f"Unsupported file type: .{ext}")


@app.post("/mga", response_model=MGAResult)
async def multi_group_analysis(
    file: UploadFile = File(...),
    model: str = Form(...),
    group_col: str = Form(...),
    algorithm: str = Form("pls"),
    bootstrap_n: int = Form(500),
    n_permutations: int = Form(500),
    run_micom: bool = Form(True),
    mga_method: str = Form("bootstrap"),
    missing: str = Form("listwise"),
    run_id: str = Form(None),
    reverse_items: Optional[str] = Form(None),
    anchor: bool = Form(False),
):
    """
    Multi-Group Analysis (MGA) with optional MICOM measurement invariance test.

    Form fields
    -----------
    file          : CSV, XLSX, or SAV dataset.
    model         : lavaan-style model syntax (same model applied to all groups).
    group_col     : Column used to split the dataset into groups.
                    Values are stringified.  Max 10 distinct groups.
    algorithm     : ``pls`` (default) | ``cb`` | ``wls``.
    bootstrap_n   : Bootstrap resamples for per-pair path-difference CIs (default 500).
    n_permutations: Permutation samples for MICOM steps 2 and 3 (default 500).
    run_micom     : Whether to run MICOM before MGA (2-group PLS only, default True).
    mga_method    : ``bootstrap`` (default) | ``henseler`` | ``parametric``. Selects
                    which method's significance call is used for the primary
                    ``significant`` flag; all three p-values are always reported.
    missing       : ``listwise`` (default) | ``mean``.
    run_id        : Optional SSE tracking ID — logs available at /logs/{run_id}.

    Returns
    -------
    MGAResult — per-group fit, pairwise path-difference CIs, optional MICOM.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    bootstrap_n    = min(bootstrap_n, 20_000)
    n_permutations = min(n_permutations, 20_000)
    with _run_context(run_id):
        if algorithm not in ("pls", "cb", "wls"):
            raise HTTPException(400, f"Invalid algorithm '{algorithm}'. Use 'pls', 'cb', or 'wls'.")
        if mga_method not in ("bootstrap", "henseler", "parametric"):
            raise HTTPException(
                400,
                f"Invalid mga_method '{mga_method}'. Use 'bootstrap', 'henseler', or 'parametric'.",
            )

        raw = await _read_upload(file)
        log("step", f"MGA: parsing uploaded file: {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /mga: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

        if group_col not in df.columns:
            raise HTTPException(
                422,
                f"Group column '{group_col}' not found. "
                f"Available columns: {df.columns.tolist()}",
            )

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))
            log("info", "Missing data: mean imputation applied")

        df = auto_reverse_score(df, model, log_fn=log, reverse_items=reverse_items)

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: run_mga(
                    df, model,
                    group_col=group_col,
                    algorithm=algorithm,
                    bootstrap_n=bootstrap_n,
                    n_permutations=n_permutations,
                    run_micom_test=run_micom,
                    mga_method=mga_method,
                    log_fn=log,
                ),
            )
        except ValueError as exc:
            log("error", f"MGA failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "MGA unexpected error — see server logs for details")
            logger.error("Unexpected error in /mga: %s", exc, exc_info=True)
            raise HTTPException(500, "MGA analysis failed. Check server logs.")

        await _attach_provenance(
            result, run_id, "/mga",
            params={
                "model_syntax": model, "group_col": group_col, "algorithm": algorithm,
                "bootstrap_n": bootstrap_n, "n_permutations": n_permutations,
                "run_micom": run_micom, "mga_method": mga_method, "missing": missing,
            },
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v0.6: Higher-Order Constructs ──────────────────────────────────────────────

@app.post("/hoc", response_model=ModelResult)
async def hoc_analysis(
    file: UploadFile = File(...),
    model: str = Form(...),
    hoc_method: str = Form("repeated_indicator"),
    algorithm: str = Form("pls"),
    bootstrap_n: int = Form(0),
    missing: str = Form("listwise"),
    run_id: str = Form(None),
    reverse_items: Optional[str] = Form(None),
    anchor: bool = Form(False),
):
    """
    Higher-Order Construct (HOC) estimation.

    Automatically detects HOCs from the lavaan syntax: any latent variable
    whose measurement block contains the names of other latent variables is
    treated as a HOC.

    Form fields
    -----------
    file          : CSV, XLSX, or SAV dataset.
    model         : lavaan-style model syntax including HOC definitions.
                    Example::

                        HOC  =~ FOC1 + FOC2
                        FOC1 =~ x1 + x2 + x3
                        FOC2 =~ x4 + x5 + x6
                        Y    ~  HOC

    hoc_method    : ``repeated_indicator`` (default) | ``two_stage``.
    algorithm     : ``pls`` (default) | ``cb`` | ``wls``.
                    Note: ``two_stage`` always uses PLS for Stage 1 regardless
                    of this setting.
    bootstrap_n   : Bootstrap resamples (default 0 = no bootstrap).
    missing       : ``listwise`` (default) | ``mean``.
    run_id        : Optional SSE tracking ID.

    Returns
    -------
    ModelResult with ``hoc_type`` set to the method used.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    bootstrap_n = min(bootstrap_n, 20_000)
    with _run_context(run_id):
        if algorithm not in ("pls", "cb", "wls"):
            raise HTTPException(400, f"Invalid algorithm '{algorithm}'. Use 'pls', 'cb', or 'wls'.")

        raw = await _read_upload(file)
        log("step", f"HOC: parsing uploaded file: {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /hoc: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))
            log("info", "Missing data: mean imputation applied")

        df = auto_reverse_score(df, model, log_fn=log, reverse_items=reverse_items)

        # TC-68: reject models that contain no higher-order constructs before hitting the engine.
        # A HOC is any latent variable whose measurement block lists other latent variables as indicators.
        try:
            _parsed = parse_lavaan(model)
            _latent = set(_parsed.get("latent_vars", []))
            _measurement = _parsed.get("measurement", {})
            _has_hoc = any(
                any(ind in _latent for ind in indicators)
                for indicators in _measurement.values()
            )
        except Exception:
            _has_hoc = True  # if we can't parse, let the engine decide
        if not _has_hoc:
            raise HTTPException(
                422,
                "No higher-order constructs detected in model syntax. "
                "Use /run for standard (first-order) models.",
            )

        if hoc_method not in ("repeated_indicator", "two_stage"):
            raise HTTPException(
                400,
                f"Unknown hoc_method '{hoc_method}'. "
                "Use 'repeated_indicator' or 'two_stage'.",
            )

        try:
            fn = (
                fit_hoc_repeated_indicator
                if hoc_method == "repeated_indicator"
                else fit_hoc_two_stage
            )
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: fn(
                    df, model,
                    algorithm=algorithm,
                    bootstrap_n=bootstrap_n,
                    log_fn=log,
                ),
            )
        except ValueError as exc:
            log("error", f"HOC failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "HOC unexpected error — see server logs for details")
            logger.error("Unexpected error in /hoc: %s", exc, exc_info=True)
            raise HTTPException(500, "HOC analysis failed. Check server logs.")

        await _attach_provenance(
            result, run_id, "/hoc",
            params={"model_syntax": model, "hoc_method": hoc_method, "algorithm": algorithm,
                    "bootstrap_n": bootstrap_n, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v0.7: Moderation ──────────────────────────────────────────────────────────

@app.post("/moderation", response_model=ModerationResult)
async def moderation_analysis(
    file:        UploadFile = File(...),
    model:       str        = Form(...),
    algorithm:   str        = Form("pls"),
    bootstrap_n: int        = Form(500),
    missing:     str        = Form("listwise"),
    run_id:      str        = Form(None),
    reverse_items: Optional[str] = Form(None),
    anchor: bool = Form(False),
):
    """
    Moderation analysis via the product-of-composites approach.

    Detects ``X*M`` interaction terms in the lavaan structural syntax.

    Form fields
    -----------
    file        : CSV, XLSX, or SAV dataset.
    model       : lavaan syntax with at least one ``X*M`` interaction term.
                  Example::

                      Y  ~  X + M + X*M
                      X  =~ x1 + x2 + x3
                      M  =~ m1 + m2 + m3
                      Y  =~ y1 + y2 + y3

    algorithm   : ``pls`` (default) | ``cb`` | ``wls``.
    bootstrap_n : Bootstrap resamples for simple-slope CIs (default 500).
    missing     : ``listwise`` (default) | ``mean``.
    run_id      : Optional SSE tracking ID.

    Returns
    -------
    ModerationResult — interaction β with CI, Δ R², f², simple slopes at
    −1 SD / mean / +1 SD of the moderator.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    bootstrap_n = min(bootstrap_n, 20_000)
    with _run_context(run_id):
        if algorithm not in ("pls", "cb", "wls"):
            raise HTTPException(400, f"Invalid algorithm '{algorithm}'. Use 'pls', 'cb', or 'wls'.")

        raw = await _read_upload(file)
        log("step", f"Moderation: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /moderation: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        df = auto_reverse_score(df, model, log_fn=log, reverse_items=reverse_items)

        # TC-40: manifest-variable models have no =~ lines — run_moderation() calls the
        # PLS engine which requires at least one latent variable → guaranteed crash.
        # Detect this up front and route to the OLS fallback instead.
        try:
            _mod_parsed = parse_lavaan(model)
            _is_manifest_only = not _mod_parsed.get("measurement")
        except Exception:
            _is_manifest_only = False

        if _is_manifest_only:
            log("info", "Manifest-variable moderation model (no =~) — using OLS fallback.")
            try:
                _manifest_result = _manifest_moderation(df, model, bootstrap_n=bootstrap_n, log_fn=log)
            except Exception as exc:
                logger.error("OLS manifest moderation failed: %s", exc, exc_info=True)
                raise HTTPException(422, f"Manifest moderation failed: {exc}")
            from app.schemas import ModerationResult, ModerationTerm, FitIndices, PathParameter
            terms  = [ModerationTerm(**t)   for t in _manifest_result["moderation_terms"]]
            params = [PathParameter(**p)    for p in _manifest_result["parameters"]]
            manifest_result = ModerationResult(
                algorithm=_manifest_result["algorithm"],
                n_obs=_manifest_result["n_obs"],
                bootstrap_n=_manifest_result["bootstrap_n"],
                moderation_terms=terms,
                parameters=params,
                fit=FitIndices(**_manifest_result["fit"]),
                warnings=_manifest_result.get("warnings", []),
            )
            await _attach_provenance(
                manifest_result, run_id, "/moderation",
                params={"model_syntax": model, "algorithm": "ols_manifest", "bootstrap_n": bootstrap_n, "missing": missing},
                df=df,
                results_summary=manifest_result.model_dump(exclude={"fingerprint", "anchor_status"}),
                anchor=anchor,
                log=log,
            )
            return manifest_result

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: run_moderation(
                    df, model,
                    algorithm=algorithm,
                    bootstrap_n=bootstrap_n,
                    log_fn=log,
                ),
            )
        except ValueError as exc:
            log("error", f"Moderation failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "Moderation unexpected error — see server logs for details")
            logger.error("Unexpected error in /moderation: %s", exc, exc_info=True)
            raise HTTPException(500, "Moderation analysis failed. Check server logs.")

        await _attach_provenance(
            result, run_id, "/moderation",
            params={"model_syntax": model, "algorithm": algorithm, "bootstrap_n": bootstrap_n, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v0.7: IPMA ────────────────────────────────────────────────────────────────

@app.post("/ipma", response_model=IPMAResult)
async def ipma_analysis(
    file:      UploadFile    = File(...),
    model:     str           = Form(...),
    target_lv: str           = Form(...),
    algorithm: str           = Form("pls"),
    scale_min: float         = Form(None),
    scale_max: float         = Form(None),
    missing:   str           = Form("listwise"),
    run_id:    str           = Form(None),
    reverse_items: Optional[str] = Form(None),
    anchor: bool = Form(False),
):
    """
    Importance-Performance Map Analysis (IPMA).

    Ringle & Sarstedt (2016) / Hair et al. (2022).

    Form fields
    -----------
    file       : CSV, XLSX, or SAV dataset.
    model      : lavaan syntax.
    target_lv  : The dependent LV for which importance is computed
                 (e.g. ``"Loyalty"``).
    algorithm  : ``pls`` (default) | ``cb`` | ``wls``.
    scale_min  : Theoretical scale minimum (e.g. ``1`` for Likert 1-5).
                 If omitted, the observed minimum composite score is used.
    scale_max  : Theoretical scale maximum (e.g. ``5`` for Likert 1-5).
    missing    : ``listwise`` (default) | ``mean``.
    run_id     : Optional SSE tracking ID.

    Returns
    -------
    IPMAResult — importance (total effect) and performance (0–100 rescaled
    composite mean) for each predictor of ``target_lv``, sorted by importance.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    with _run_context(run_id):
        if algorithm not in ("pls", "cb", "wls"):
            raise HTTPException(400, f"Invalid algorithm '{algorithm}'. Use 'pls', 'cb', or 'wls'.")

        raw = await _read_upload(file)
        log("step", f"IPMA: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /ipma: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        df = auto_reverse_score(df, model, log_fn=log, reverse_items=reverse_items)

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: compute_ipma(
                    df, model,
                    target_lv=target_lv,
                    algorithm=algorithm,
                    scale_min=scale_min,
                    scale_max=scale_max,
                    log_fn=log,
                ),
            )
        except ValueError as exc:
            log("error", f"IPMA failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "IPMA unexpected error — see server logs for details")
            logger.error("Unexpected error in /ipma: %s", exc, exc_info=True)
            raise HTTPException(500, "IPMA analysis failed. Check server logs.")

        await _attach_provenance(
            result, run_id, "/ipma",
            params={"model_syntax": model, "target_lv": target_lv, "algorithm": algorithm,
                    "scale_min": scale_min, "scale_max": scale_max, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v0.7: NCA ─────────────────────────────────────────────────────────────────

@app.post("/nca", response_model=NCAResult)
async def nca_analysis(
    file:            UploadFile = File(...),
    model:           str        = Form(...),
    n_permutations:  int        = Form(1000),
    missing:         str        = Form("listwise"),
    run_id:          str        = Form(None),
    reverse_items:   Optional[str] = Form(None),
    anchor: bool = Form(False),
):
    """
    Necessary Condition Analysis (NCA).

    Dul (2016, 2020) — CE-FDH and CR-FDH ceiling lines and effect size d.

    Form fields
    -----------
    file           : CSV, XLSX, or SAV dataset.
    model          : lavaan syntax. All structural IV → DV pairs are tested.
    n_permutations : Permutation samples for significance test (default 1000).
    missing        : ``listwise`` (default) | ``mean``.
    run_id         : Optional SSE tracking ID.

    Returns
    -------
    NCAResult — CE-FDH d, CR-FDH d, ceiling line coordinates (for scatter
    plot rendering), and permutation p-values for each IV → DV pair.

    Effect size benchmarks (Dul 2016)
    ----------------------------------
    d < 0.1   negligible
    d < 0.3   small
    d < 0.5   medium
    d ≥ 0.5   large
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    n_permutations = min(n_permutations, 20_000)
    with _run_context(run_id):
        raw = await _read_upload(file)
        log("step", f"NCA: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /nca: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        df = auto_reverse_score(df, model, log_fn=log, reverse_items=reverse_items)

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: compute_nca(
                    df, model,
                    n_permutations=n_permutations,
                    log_fn=log,
                ),
            )
        except ValueError as exc:
            log("error", f"NCA failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "NCA unexpected error — see server logs for details")
            logger.error("Unexpected error in /nca: %s", exc, exc_info=True)
            raise HTTPException(500, "NCA analysis failed. Check server logs.")

        await _attach_provenance(
            result, run_id, "/nca",
            params={"model_syntax": model, "n_permutations": n_permutations, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v0.9: NCA-ESSE ────────────────────────────────────────────────────────────

@app.post("/nca-esse", response_model=NCAESSEResult)
async def nca_esse_analysis(
    file:              UploadFile = File(...),
    model:             str        = Form(...),
    n_permutations:    int        = Form(200),
    n_benchmark_reps:  int        = Form(200),
    seed:              int        = Form(42),
    missing:           str        = Form("listwise"),
    run_id:            str        = Form(None),
    reverse_items:     Optional[str] = Form(None),
    anchor: bool = Form(False),
):
    """
    NCA Effect Size Sensitivity Extension (NCA-ESSE).

    Becker, Richter, Ringle & Sarstedt (2026) — J. Bus. Res. 206, 115920.

    Sweeps an ECDF threshold p from 0–5 % in 0.5 pt steps, recomputing the
    CE-FDH ceiling at each step after discarding the most extreme ceiling-
    violating observations. The empirical sensitivity curve is compared
    against a joint-uniform benchmark (no necessity by construction) to
    identify the largest threshold where relaxing the ceiling still reflects
    genuine signal rather than chance. A permutation test (shuffled Y) is
    applied at every threshold.

    Form fields
    -----------
    file              : CSV, XLSX, or SAV dataset.
    model             : lavaan syntax. All structural IV → DV pairs are tested.
    n_permutations    : Permutation samples per threshold per pair (default 200).
    n_benchmark_reps  : Joint-uniform benchmark replications per pair (default 200).
    seed              : RNG seed for reproducibility (default 42).
    missing           : ``listwise`` (default) | ``mean``.
    run_id            : Optional SSE tracking ID.

    Returns
    -------
    NCAESSEResult — per-pair sensitivity curves, benchmark curves,
    recommended threshold and effect size, ceiling line coordinates,
    and permutation p-values at every threshold step.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    n_permutations    = min(n_permutations, 5_000)
    n_benchmark_reps  = min(n_benchmark_reps, 5_000)
    with _run_context(run_id):
        raw = await _read_upload(file)
        log("step", f"NCA-ESSE: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /nca-esse: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        df = auto_reverse_score(df, model, log_fn=log, reverse_items=reverse_items)

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: compute_nca_esse(
                    df, model,
                    n_permutations=n_permutations,
                    n_benchmark_reps=n_benchmark_reps,
                    seed=seed,
                    log_fn=log,
                ),
            )
        except ValueError as exc:
            log("error", f"NCA-ESSE failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "NCA-ESSE unexpected error — see server logs for details")
            logger.error("Unexpected error in /nca-esse: %s", exc, exc_info=True)
            raise HTTPException(500, "NCA-ESSE analysis failed. Check server logs.")

        await _attach_provenance(
            result, run_id, "/nca-esse",
            params={"model_syntax": model, "n_permutations": n_permutations,
                    "n_benchmark_reps": n_benchmark_reps, "seed": seed, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v1.0: fsQCA (fuzzy-set Qualitative Comparative Analysis) ──────────────────

@app.post("/fsqca", response_model=FsQCAResult)
async def run_fsqca_endpoint(
    file:              UploadFile = File(...),
    outcome:           str        = Form(...),
    conditions:        str        = Form(...),   # comma-separated column names
    freq_threshold:    int        = Form(1),
    consist_threshold: float      = Form(0.75),
    missing:           str        = Form("listwise"),
    run_id:            str        = Form(None),
    anchor: bool = Form(False),
):
    """
    Fuzzy-set Qualitative Comparative Analysis (fsQCA).

    Form fields
    -----------
    file              : CSV, XLSX, or SAV dataset.
                        Columns should already be calibrated to fuzzy membership
                        scores in (0, 1).  Values outside this range trigger
                        automatic indirect (percentile-based) calibration.
    outcome           : Column name of the outcome fuzzy set.
    conditions        : Comma-separated column names of the condition fuzzy sets.
    freq_threshold    : Minimum cases per truth-table row for the row to count
                        as non-remainder (default 1).
    consist_threshold : Minimum PRI consistency score for a truth-table row to be
                        coded outcome=1 (default 0.75).
    missing           : ``listwise`` (default) | ``mean``.

    Returns
    -------
    FsQCAResult — necessity analysis, truth table, three minimized solutions
    (complex / parsimonious / intermediate), and XY bubble-chart data.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await _read_upload(file)
        log("step", f"fsQCA: parsing uploaded file: {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /fsqca: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file.")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))
            log("info", "Missing data: mean imputation applied")

        cond_list = [c.strip() for c in conditions.split(",") if c.strip()]
        if not cond_list:
            raise HTTPException(400, "At least one condition column must be provided.")

        log("step", f"fsQCA: outcome={outcome}, conditions={cond_list}")

        from app.fsqca import run_fsqca
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: run_fsqca(
                    df,
                    outcome,
                    cond_list,
                    calibration_params={},
                    freq_threshold=freq_threshold,
                    consist_threshold=consist_threshold,
                    log_fn=log,
                ),
            )
        except ValueError as exc:
            log("error", f"fsQCA failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "fsQCA unexpected error — see server logs for details")
            logger.error("Unexpected error in /fsqca: %s", exc, exc_info=True)
            raise HTTPException(500, "fsQCA analysis failed. Check server logs.")

        log("ok", "fsQCA complete")
        await _attach_provenance(
            result, run_id, "/fsqca",
            params={"outcome": outcome, "conditions": cond_list, "freq_threshold": freq_threshold,
                    "consist_threshold": consist_threshold, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v0.8: Robustness Checks ───────────────────────────────────────────────────

@app.post("/robustness", response_model=RobustnessChecks)
async def run_robustness(
    model:        str   = Form(...),
    data:         UploadFile = File(...),
    algorithm:    str   = Form("pls"),
    checks:       str   = Form("nonlinear,copula"),
    endogenous:   str   = Form(""),          # comma-sep vars for copula
    bootstrap_n:  int   = Form(500),
    seed:         int   = Form(42),
    scale_min:    float = Form(None),
    scale_max:    float = Form(None),
    run_id:       str   = Form(""),
    anchor: bool = Form(False),
):
    if algorithm not in ("pls", "cb", "wls"):
        raise HTTPException(400, f"Invalid algorithm '{algorithm}'.")
    run_id = run_id or str(uuid.uuid4())
    _init_run(run_id)
    log_fn = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await data.read()
        df = _parse_upload(raw, data.filename)
        model = _expand_covariances(model)
        checks_set = {c.strip() for c in checks.split(",") if c.strip()}
        endogenous_list = [v.strip() for v in endogenous.split(",") if v.strip()]

        result = RobustnessChecks()
        loop = asyncio.get_running_loop()

        if "nonlinear" in checks_set:
            from app.engine import compute_nonlinear_effects
            result.nonlinear = await loop.run_in_executor(None, lambda: compute_nonlinear_effects(
                df, model, algorithm=algorithm, bootstrap_n=bootstrap_n, seed=seed, log_fn=log_fn))

        if "copula" in checks_set and endogenous_list:
            from app.engine import compute_gaussian_copula
            try:
                result.copula = await loop.run_in_executor(None, lambda: compute_gaussian_copula(
                    df, model, endogenous_list, algorithm=algorithm, bootstrap_n=bootstrap_n, seed=seed, log_fn=log_fn))
            except ValueError as _cop_exc:
                result.copula = None
                result.copula_warning = str(_cop_exc)
                log_fn("warn", f"Gaussian Copula failed: {_cop_exc}")
            except Exception as _cop_exc:
                logger.error("Unexpected error in copula check: %s", _cop_exc, exc_info=True)
                log_fn("warn", f"Gaussian Copula check failed unexpectedly: {_cop_exc}")
                result.copula = None
        elif "copula" in checks_set and not endogenous_list:
            log_fn("warn", "Copula check requested but no endogenous variables specified — skipped. Pass endogenous=VAR1,VAR2.")

        await _attach_provenance(
            result, run_id, "/robustness",
            params={"model_syntax": model, "algorithm": algorithm, "checks": sorted(checks_set),
                    "endogenous": endogenous_list, "bootstrap_n": bootstrap_n, "seed": seed},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log_fn,
        )
        return result


# ── v0.8: FIMIX-PLS ───────────────────────────────────────────────────────────

@app.post("/fimix", response_model=FIMIXResult)
async def run_fimix_endpoint(
    model:       str  = Form(...),
    data:        UploadFile = File(...),
    k_max:       int  = Form(5),
    n_starts:    int  = Form(10),
    bootstrap_n: int  = Form(0),
    seed:        int  = Form(42),
    run_id:      str  = Form(""),
    anchor: bool = Form(False),
):
    run_id = run_id or str(uuid.uuid4())
    _init_run(run_id)
    log_fn = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await data.read()
        df = _parse_upload(raw, data.filename)
        from app.fimix import run_fimix
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, lambda: run_fimix(
            df, model, k_max=k_max, n_starts=n_starts, seed=seed, log_fn=log_fn))
        await _attach_provenance(
            result, run_id, "/fimix",
            params={"model_syntax": model, "k_max": k_max, "n_starts": n_starts, "seed": seed},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log_fn,
        )
        return result


# ── v0.8: PLS-POS ─────────────────────────────────────────────────────────────

@app.post("/plspos", response_model=PLSPOSResult)
async def run_plspos_endpoint(
    model:              str  = Form(...),
    data:               UploadFile = File(...),
    k:                  int  = Form(...),
    n_starts:           int  = Form(10),
    seed:               int  = Form(42),
    fimix_result_json:  str  = Form(""),   # optional: JSON string of a prior FIMIXResult
    run_id:             str  = Form(""),
    anchor: bool = Form(False),
):
    run_id = run_id or str(uuid.uuid4())
    _init_run(run_id)
    if k < 2:
        raise HTTPException(status_code=422, detail=f"k must be ≥ 2 for PLS-POS (got k={k}). Use FIMIX to determine an appropriate number of segments.")
    log_fn = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await data.read()
        df = _parse_upload(raw, data.filename)

        # Deserialise the prior FIMIX result when provided so run_plspos()
        # can (a) warm-start from FIMIX segment memberships and (b) populate
        # the fimix_comparison table in PLSPOSResult.
        fimix_result = None
        if fimix_result_json.strip():
            try:
                fimix_result = FIMIXResult.model_validate_json(fimix_result_json)
            except Exception as exc:
                raise HTTPException(400, f"Invalid fimix_result_json: {exc}")

        from app.plspos import run_plspos
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(None, lambda: run_plspos(
                df, model, k=k, fimix_result=fimix_result,
                n_starts=n_starts, seed=seed, log_fn=log_fn))
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        except Exception as exc:
            logger.error("Unexpected error in /plspos: %s", exc, exc_info=True)
            raise HTTPException(500, "PLS-POS analysis failed. Check server logs.")

        await _attach_provenance(
            result, run_id, "/plspos",
            params={"model_syntax": model, "k": k, "n_starts": n_starts, "seed": seed},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log_fn,
        )
        return result

# ── v1.1: General Latent Class / Finite Mixture engine (A12–A15) ──────────────

@app.post("/lca", response_model=LCAResult)
async def run_lca_endpoint(
    file:                  UploadFile = File(...),
    indicator_cols:        str        = Form(...),        # comma-separated column names
    k_min:                 int        = Form(2),
    k_max:                 int        = Form(6),
    mode:                  str        = Form("segmentation"),   # segmentation | mixture_regression | mixture_factor
    dv_col:                str        = Form(""),          # required for mixture_regression
    known_class_col:       str        = Form(""),          # optional semi-supervised label column
    equality_constraints:  str        = Form(""),          # comma-separated parameter names
    n_starts:              int        = Form(10),
    seed:                  int        = Form(42),
    missing:               str        = Form("listwise"),
    run_id:                str        = Form(""),
    anchor: bool = Form(False),
):
    """
    General-purpose latent class / finite mixture segmentation.

    Form fields
    -----------
    file                  : CSV, XLSX, or SAV dataset.
    indicator_cols        : Comma-separated column names defining class
                            membership (IV columns, when mode="mixture_regression").
    k_min, k_max          : Inclusive range of class counts to test (default 2..6).
    mode                  : "segmentation" (class-specific means/variances) |
                            "mixture_regression" (class-specific weighted OLS,
                            dv_col ~ indicator_cols) | "mixture_factor"
                            (class-specific single-factor loadings).
    dv_col                : Dependent variable column — required for mixture_regression.
    known_class_col       : Optional column of known class labels (0..K-1) for
                            semi-supervised seeding; null rows are classified by EM.
    equality_constraints  : Comma-separated parameter names to estimate as
                            equal across all classes (e.g. "x1,sigma2").
    n_starts, seed        : EM random-restart controls.
    missing               : ``listwise`` (default) | ``mean``.
    run_id                : Optional SSE tracking ID — logs available at /logs/{run_id}.

    Returns
    -------
    LCAResult — fit table (AIC/BIC/CAIC/entropy) per K, recommended K chosen
    via the same entropy-gated CAIC rule as FIMIX-PLS, per-case posterior
    membership, and per-class (or constraint-pooled) parameters.
    """
    run_id = run_id or str(uuid.uuid4())
    _init_run(run_id)
    log_fn = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await _read_upload(file)
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /lca: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file.")

        if missing == "listwise":
            df = df.dropna()
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        cols = [c.strip() for c in indicator_cols.split(",") if c.strip()]
        if not cols:
            raise HTTPException(400, "At least one indicator column must be provided.")
        constraints = [c.strip() for c in equality_constraints.split(",") if c.strip()] or None

        from app.engine_lca import run_lca
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(None, lambda: run_lca(
                df, cols,
                k_range=(k_min, k_max),
                mode=mode,
                dv_col=dv_col or None,
                known_class_col=known_class_col or None,
                equality_constraints=constraints,
                n_starts=n_starts,
                seed=seed,
                log_fn=log_fn,
            ))
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        except Exception as exc:
            logger.error("Unexpected error in /lca: %s", exc, exc_info=True)
            raise HTTPException(500, "LCA analysis failed. Check server logs.")

        await _attach_provenance(
            result, run_id, "/lca",
            params={"indicator_cols": cols, "k_min": k_min, "k_max": k_max, "mode": mode,
                    "dv_col": dv_col, "known_class_col": known_class_col,
                    "equality_constraints": constraints, "n_starts": n_starts, "seed": seed, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log_fn,
        )
        return result


@app.post("/mod-mediation", response_model=ModMediationResult)
async def mod_mediation_analysis(
    file:        UploadFile = File(...),
    model:       str        = Form(...),
    algorithm:   str        = Form("pls"),
    bootstrap_n: int        = Form(500),
    missing:     str        = Form("listwise"),
    run_id:      str        = Form(None),
    reverse_items: Optional[str] = Form(None),
    anchor: bool = Form(False),
):
    """
    Moderated Mediation / Conditional Process Analysis.

    Edwards & Lambert (2007); Hayes (2018, Chapters 11–14).

    Detect interaction terms (``X*W``) in the structural syntax and compute:
      - Path coefficients a, b, c', and the interaction β.
      - Index of Moderated Mediation (IMM) with bootstrap 95 % CI.
      - Conditional indirect effects at W = −1 SD, mean (0), +1 SD.

    Supported Hayes PROCESS patterns
    ---------------------------------
    a-path moderation (Process Model 7):
        M ~ X + W + X*W
        Y ~ X + M

    b-path moderation (Process Model 14):
        M ~ X
        Y ~ X + M + W + M*W

    Both paths (Process Model 58/59): combine both interaction terms.

    Form fields
    -----------
    file        : CSV, XLSX, or SAV dataset.
    model       : lavaan syntax with at least one ``X*W`` interaction term.
    algorithm   : ``pls`` (default) | ``cb`` | ``wls``.
    bootstrap_n : Bootstrap resamples for IMM and conditional IE CIs (default 500).
    missing     : ``listwise`` (default) | ``mean``.
    run_id      : Optional SSE tracking ID.

    Returns
    -------
    ModMediationResult — one ModMediationPath entry per detected X→M→Y chain.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    bootstrap_n = min(bootstrap_n, 20_000)
    with _run_context(run_id):
        if algorithm not in ("pls", "cb", "wls"):
            raise HTTPException(400, f"Invalid algorithm '{algorithm}'. Use 'pls', 'cb', or 'wls'.")

        raw = await _read_upload(file)
        log("step", f"ModMediation: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /mod-mediation: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file. Ensure it is a valid CSV, XLSX, or SAV.")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        df = auto_reverse_score(df, model, log_fn=log, reverse_items=reverse_items)

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: run_mod_mediation(
                    df, model,
                    algorithm=algorithm,
                    bootstrap_n=bootstrap_n,
                    log_fn=log,
                ),
            )
        except ValueError as exc:
            log("error", f"ModMediation failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "ModMediation unexpected error — see server logs for details")
            logger.error("Unexpected error in /mod-mediation: %s", exc, exc_info=True)
            raise HTTPException(500, "Moderated mediation analysis failed. Check server logs.")

        await _attach_provenance(
            result, run_id, "/mod-mediation",
            params={"model_syntax": model, "algorithm": algorithm, "bootstrap_n": bootstrap_n, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v0.9: Nomological Validity ─────────────────────────────────────────────────

@app.post("/nomological", response_model=NomologicalBatchResult)
async def run_nomological(
    file: UploadFile = File(...),
    model_syntax: str = Form(...),
    missing: str = Form("listwise"),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await _read_upload(file)
        log("step", f"Nomological: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /nomological: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file.")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        try:
            entries = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: compute_nomological_validity(df, model_syntax),
            )
        except ValueError as exc:
            log("error", f"Nomological failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "Nomological unexpected error — see server logs")
            logger.error("Unexpected error in /nomological: %s", exc, exc_info=True)
            raise HTTPException(500, "Nomological validity analysis failed.")

        log("ok", f"Nomological complete — {len(entries)} construct(s)")
        batch = NomologicalBatchResult(entries=entries)
        await _attach_provenance(
            batch, run_id, "/nomological",
            params={"model_syntax": model_syntax, "missing": missing},
            df=df,
            results_summary=batch.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return batch


# ── v0.9: Measurement Invariance ───────────────────────────────────────────────

@app.post("/invariance", response_model=MeasurementInvarianceResult)
async def run_invariance(
    file: UploadFile = File(...),
    model_syntax: str = Form(...),
    group_col: str = Form(...),
    missing: str = Form("listwise"),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    """
    Full measurement invariance sequence: configural → metric → scalar.

    Parameters
    ----------
    file         : CSV upload containing all variables + the group column.
    model_syntax : lavaan-style model syntax (=~ / ~ / ~~).
    group_col    : Column name whose values define groups (≥ 2 distinct values).
    missing      : ``listwise`` (default) | ``mean``.
    run_id       : Optional SSE tracking ID — logs available at /logs/{run_id}.

    Returns
    -------
    MeasurementInvarianceResult — per-level CFI / RMSEA / SRMR / ΔCFI / ΔRMSEA,
    partial invariance items (if scalar partially holds), and a plain-English
    conclusion: "Full scalar" / "Partial scalar" / "Metric only" / "Configural only".
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await _read_upload(file)
        log("step", f"Invariance: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /invariance: %s", exc, exc_info=True)
            raise HTTPException(422, f"Could not parse uploaded file: {exc}")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: compute_measurement_invariance(df, model_syntax, group_col),
            )
        except ValueError as exc:
            log("error", f"Invariance failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "Invariance unexpected error — see server logs")
            logger.error("Unexpected error in /invariance: %s", exc, exc_info=True)
            raise HTTPException(500, "Measurement invariance analysis failed. Check server logs.")

        log("ok", f"Invariance complete — conclusion: {result.conclusion}")
        await _attach_provenance(
            result, run_id, "/invariance",
            params={"model_syntax": model_syntax, "group_col": group_col, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v1.1 (S2): Confirmatory Tetrad Analysis (CTA-PLS) ──────────────────────────

@app.post("/cta", response_model=CTAResult)
async def run_cta(
    file: UploadFile = File(...),
    model_syntax: str = Form(...),
    reflective_lvs: str = Form(...),
    bootstrap_n: int = Form(500),
    missing: str = Form("listwise"),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    """
    Confirmatory Tetrad Analysis (CTA-PLS; Bollen & Ting 2000, Gudergan et
    al. 2008) — tests whether each named reflective LV block is correctly
    specified as reflective by checking whether its non-redundant vanishing
    tetrads bootstrap-CI-exclude zero.

    Form fields
    -----------
    file           : CSV upload containing all indicator columns.
    model_syntax   : lavaan-style model syntax (=~ / ~ / ~~); only the
                     measurement (=~) blocks are used.
    reflective_lvs : Comma-separated list of LV names (from model_syntax)
                     to test. LVs with < 4 indicators are skipped.
    bootstrap_n    : Bootstrap resamples per tetrad (default 500).
    missing        : ``listwise`` (default) | ``mean``.
    run_id         : Optional SSE tracking ID — logs available at /logs/{run_id}.

    Returns
    -------
    CTAResult — per-LV: n_tetrads_tested, n_significant, verdict
    ("supports reflective" | "consider formative respecification"), and the
    individual tetrad CIs.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    bootstrap_n = min(bootstrap_n, 5_000)
    with _run_context(run_id):
        raw = await _read_upload(file)
        log("step", f"CTA: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /cta: %s", exc, exc_info=True)
            raise HTTPException(422, f"Could not parse uploaded file: {exc}")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        try:
            parsed = parse_lavaan(model_syntax)
        except Exception as exc:
            raise HTTPException(422, f"Could not parse model_syntax: {exc}")
        measurement = parsed.get("measurement", {})

        lv_list = [s.strip() for s in reflective_lvs.split(",") if s.strip()]
        if not lv_list:
            raise HTTPException(400, "reflective_lvs must contain at least one LV name.")
        unknown = [lv for lv in lv_list if lv not in measurement]
        if unknown:
            raise HTTPException(
                400,
                f"reflective_lvs contains name(s) not found in model_syntax's =~ blocks: {unknown}",
            )

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: compute_cta(df, measurement, lv_list, bootstrap_n=bootstrap_n, log_fn=log),
            )
        except ValueError as exc:
            log("error", f"CTA failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "CTA unexpected error — see server logs")
            logger.error("Unexpected error in /cta: %s", exc, exc_info=True)
            raise HTTPException(500, "CTA analysis failed. Check server logs.")

        log("ok", f"CTA complete — {len(result.lv_results)} LV block(s) tested")
        await _attach_provenance(
            result, run_id, "/cta",
            params={"model_syntax": model_syntax, "reflective_lvs": lv_list, "bootstrap_n": bootstrap_n, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v1.1 (A16): Multi-group CB-SEM with equality constraints ──────────────────

@app.post("/multigroup-cbsem", response_model=MultigroupCBSEMResult)
async def run_multigroup_cbsem(
    file: UploadFile = File(...),
    model_syntax: str = Form(...),
    group_col: str = Form(...),
    equality_constraints: str = Form(""),
    missing: str = Form("listwise"),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    """
    Multi-group CB-SEM likelihood-ratio test (A16).

    Fits a "free" model (every parameter estimated separately per group) and
    a "constrained" model (parameters named in `equality_constraints` forced
    equal across groups), then runs a chi-square difference (LR) test
    between them.

    Form fields
    -----------
    file                  : CSV upload containing all variables + group_col.
    model_syntax          : lavaan-style CB-SEM syntax (=~ / ~ / ~~).
    group_col             : Column name whose values define groups (>= 2).
    equality_constraints  : Comma-separated lavaan-style relation strings to
                             force equal across groups, e.g.
                             "Satisfaction~Trust, Trust=~trust_1". Leave
                             blank to compare the free model against itself
                             (LR test will show no difference).
    missing               : ``listwise`` (default) | ``mean``.
    run_id                : Optional SSE tracking ID — logs at /logs/{run_id}.

    Returns
    -------
    MultigroupCBSEMResult — free/constrained fit summaries, the LR chi-square
    difference test, and a plain-English conclusion on whether the equality
    constraint(s) are rejected.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await _read_upload(file)
        log("step", f"Multi-group CB-SEM: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /multigroup-cbsem: %s", exc, exc_info=True)
            raise HTTPException(422, f"Could not parse uploaded file: {exc}")

        if missing == "listwise":
            df = df.dropna()
            log("info", f"Missing data: listwise deletion → {len(df)} complete rows")
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        try:
            parsed = parse_lavaan(model_syntax)
        except Exception as exc:
            raise HTTPException(422, f"Could not parse model_syntax: {exc}")

        constraints_list = [s.strip() for s in equality_constraints.split(",") if s.strip()]

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: fit_multigroup_cbsem(df, parsed, group_col, constraints_list, log_fn=log),
            )
        except ValueError as exc:
            log("error", f"Multi-group CB-SEM failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "Multi-group CB-SEM unexpected error — see server logs")
            logger.error("Unexpected error in /multigroup-cbsem: %s", exc, exc_info=True)
            raise HTTPException(500, "Multi-group CB-SEM analysis failed. Check server logs.")

        log("ok", f"Multi-group CB-SEM complete — rejected={result.constrained_rejected}")
        await _attach_provenance(
            result, run_id, "/multigroup-cbsem",
            params={"model_syntax": model_syntax, "group_col": group_col,
                    "equality_constraints": constraints_list, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v0.9: EFA (Exploratory Factor Analysis) ────────────────────────────────────

@app.post("/efa", response_model=ScaleDevelopmentResult)
async def run_efa(
    file: UploadFile = File(...),
    n_factors: Optional[int] = Form(None),
    rotation: str = Form("varimax"),
    missing: str = Form("listwise"),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    """
    Exploratory Factor Analysis with KMO, Bartlett's test, and varimax/oblimin rotation.

    Form fields
    -----------
    file      : CSV file — rows = respondents, columns = items (numeric).
    n_factors : Number of factors to extract; if omitted, Kaiser criterion (λ > 1) is used.
    rotation  : Rotation method passed to sklearn FactorAnalysis (default ``varimax``).
    missing   : ``listwise`` (default) | ``mean``.
    run_id    : Optional SSE tracking ID — logs available at /logs/{run_id}.

    Returns
    -------
    ScaleDevelopmentResult — KMO, Bartlett χ², eigenvalues, variance explained,
    factor loadings, cross-loadings, and warnings.
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await _read_upload(file)
        log("step", f"EFA: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /efa: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file.")

        if missing == "listwise":
            df = df.dropna()
        elif missing == "mean":
            df = df.fillna(df.mean(numeric_only=True))

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: compute_efa(df, n_factors=n_factors, rotation=rotation, log_fn=log),
            )
        except ValueError as exc:
            log("error", f"EFA failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "EFA unexpected error — see server logs")
            logger.error("Unexpected error in /efa: %s", exc, exc_info=True)
            raise HTTPException(500, "EFA analysis failed. Check server logs.")

        log("ok", f"EFA complete — {result.n_factors} factor(s), KMO={result.kmo}")
        await _attach_provenance(
            result, run_id, "/efa",
            params={"n_factors": n_factors, "rotation": rotation, "missing": missing},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result


# ── v0.9: CVI (Content Validity Index) ────────────────────────────────────────

@app.post("/cvi", response_model=CVIResult)
async def run_cvi(
    file: UploadFile = File(...),
    n_experts: int = Form(...),
    run_id: str = Form(None),
    anchor: bool = Form(False),
):
    """
    Content Validity Index from an expert ratings matrix.

    Form fields
    -----------
    file      : CSV file — rows = experts, columns = items, values = 1–4 Likert ratings.
    n_experts : Number of experts (rows) used for I-CVI proportion denominators.
    run_id    : Optional SSE tracking ID — logs available at /logs/{run_id}.

    Returns
    -------
    CVIResult — I-CVI per item, S-CVI/Ave, S-CVI/UA, modified kappa (κ*),
    and an interpretation (Excellent / Acceptable / Poor).
    """
    run_id = run_id or str(uuid.uuid4())
    _validate_run_id(run_id)
    _init_run(run_id)
    log = _make_log_fn(run_id)
    with _run_context(run_id):
        raw = await _read_upload(file)
        log("step", f"CVI: parsing {file.filename}")
        try:
            df = _parse_upload(raw, file.filename)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("File parse error in /cvi: %s", exc, exc_info=True)
            raise HTTPException(422, "Could not parse the uploaded file.")

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: compute_cvi(df, n_experts=n_experts),
            )
        except ValueError as exc:
            log("error", f"CVI failed: {exc}")
            raise HTTPException(422, str(exc))
        except Exception as exc:
            log("error", "CVI unexpected error — see server logs")
            logger.error("Unexpected error in /cvi: %s", exc, exc_info=True)
            raise HTTPException(500, "CVI analysis failed. Check server logs.")

        log("ok", f"CVI complete — {result.n_items} item(s), interpretation: {result.interpretation}")
        await _attach_provenance(
            result, run_id, "/cvi",
            params={"n_experts": n_experts},
            df=df,
            results_summary=result.model_dump(exclude={"fingerprint", "anchor_status"}),
            anchor=anchor,
            log=log,
        )
        return result



# ── A3: POST /impute ──────────────────────────────────────────────────────────

@app.post("/impute", response_model=ImputeResponse)
async def impute_data(
    file:        UploadFile = File(...),
    method:      str        = Form("regression"),
    target_cols: str        = Form(...),    # comma-separated column names
    m:           int        = Form(1),      # number of imputed datasets (bayesian only)
    seed:        int        = Form(42),
):
    """
    POST /impute — v1.1

    Impute missing values using one of three methods:

    ``regression``
        Single deterministic imputation via OLS regression on complete cases.
        Equivalent to single imputation; variance is artificially deflated.

    ``stochastic``
        OLS predictions plus residual noise N(0, MSE).  Preserves variance
        without requiring a Bayesian prior.

    ``bayesian``
        Multiple imputation via Normal-Inverse-Gamma posterior draws.
        Returns ``m`` imputed datasets; combine estimates using Rubin's rules.

    Parameters
    ----------
    file        : CSV / XLSX / SAV upload
    method      : "regression" | "stochastic" | "bayesian"
    target_cols : comma-separated list of columns to impute
    m           : number of imputed datasets (default 1; meaningful for bayesian)
    seed        : random seed for reproducibility

    Returns
    -------
    ImputeResponse
        ``result``            — ImputationResult diagnostics
        ``imputed_datasets``  — list of m datasets as records
    """
    from app.engine_missing import (
        regression_impute,
        stochastic_regression_impute,
        bayesian_impute,
    )
    import numpy as _np

    if method not in ("regression", "stochastic", "bayesian"):
        raise HTTPException(
            400,
            f"Unknown imputation method '{method}'. "
            "Use 'regression', 'stochastic', or 'bayesian'."
        )
    if m < 1 or m > 100:
        raise HTTPException(400, "m must be between 1 and 100.")

    # ── Parse file ────────────────────────────────────────────────────────────
    content = await _read_upload(file)
    try:
        df = _parse_upload(content, file.filename)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("File parse error in /impute: %s", exc, exc_info=True)
        raise HTTPException(422, "Could not parse the uploaded file.")

    # ── Resolve target columns ────────────────────────────────────────────────
    targets = [c.strip() for c in target_cols.split(",") if c.strip()]
    if not targets:
        raise HTTPException(400, "target_cols must contain at least one column name.")
    missing_targets = [c for c in targets if c not in df.columns]
    if missing_targets:
        raise HTTPException(
            422,
            f"target_cols not found in uploaded data: {missing_targets}. "
            f"Available columns: {df.columns.tolist()}"
        )

    # ── Predictor columns = everything that is not a target ───────────────────
    # We impute each target independently using all other columns as predictors.
    rng = _np.random.default_rng(seed)
    n_total_imputed = 0
    per_variable: dict = {}

    # For multiple imputation we run all draws in one pass; collect (col → list[Series])
    draw_series: dict[str, list] = {t: [] for t in targets}

    try:
        for target in targets:
            n_missing_target = int(df[target].isna().sum())
            pct_missing = round(100.0 * n_missing_target / len(df), 2) if len(df) else 0.0

            predictor_cols = [c for c in df.columns if c != target
                              and pd.api.types.is_numeric_dtype(df[c])]
            if not predictor_cols:
                raise HTTPException(
                    422,
                    f"No numeric predictor columns available to impute '{target}'."
                )

            per_variable[target] = {
                "pct_missing": pct_missing,
                "n_missing": n_missing_target,
                "method": method,
            }
            n_total_imputed += n_missing_target

            if method == "regression":
                for _ in range(m):
                    draw_series[target].append(
                        regression_impute(df, target, predictor_cols)
                    )
            elif method == "stochastic":
                for _ in range(m):
                    draw_series[target].append(
                        stochastic_regression_impute(df, target, predictor_cols, rng)
                    )
            else:  # bayesian
                draws = bayesian_impute(df, target, predictor_cols, rng, n_draws=m)
                draw_series[target].extend(draws)

    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    except Exception as exc:
        logger.error("Unexpected error in /impute: %s", exc, exc_info=True)
        raise HTTPException(500, f"Imputation failed: {exc}")

    # ── Assemble m imputed datasets ───────────────────────────────────────────
    imputed_datasets: list[list[dict]] = []
    for draw_idx in range(m):
        df_imputed = df.copy()
        for target in targets:
            df_imputed[target] = draw_series[target][draw_idx]
        imputed_datasets.append(
            df_imputed.where(df_imputed.notna(), other=None).to_dict(orient="records")
        )

    # ── Rubin's between-imputation variance for m > 1 ─────────────────────────
    # B_j = (1/(m−1)) Σ_d (ē_{dj} − ē_j)²  where ē_{dj} = mean of imputed values
    # in draw d for column j (only over rows that were missing in the original).
    between_var: dict[str, float] | None = None
    if m > 1:
        between_var = {}
        for target in targets:
            missing_mask = df[target].isna()
            if not missing_mask.any():
                between_var[target] = 0.0
                continue
            # mean of imputed cells per draw
            draw_means = [
                float(draw_series[target][d][missing_mask].mean())
                for d in range(m)
            ]
            grand_mean = sum(draw_means) / m
            bv = sum((dm - grand_mean) ** 2 for dm in draw_means) / (m - 1)
            between_var[target] = round(bv, 8)

    result = ImputationResult(
        method=method,
        n_imputed=n_total_imputed,
        m=m,
        per_variable=per_variable,
        between_imputation_variance=between_var,
    )
    return ImputeResponse(result=result, imputed_datasets=imputed_datasets)


# ── Static files — MUST be registered last ────────────────────────────────────
# Starlette evaluates routes in insertion order. Mounting StaticFiles at "/"
# before any API route would shadow every endpoint. Mounting here ensures all
# @app.get / @app.post routes are resolved first; only unmatched paths fall
# through to the static file handler.
#
# html=True means StaticFiles will serve index.html for bare directory requests
# (e.g. GET /), so the explicit @app.get("/") route is no longer needed.
if Path(_STATIC_DIR).exists():
    app.mount("/", StaticFiles(directory=_STATIC_DIR, html=True), name="static")
else:
    @app.get("/", include_in_schema=False)
    def root_missing():
        return JSONResponse(
            {"error": "Static files not found. Check server configuration."},
            status_code=500,
        )
