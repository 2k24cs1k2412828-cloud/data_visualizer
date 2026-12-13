import os
import io
import re
import gc
import time
import uuid
import hashlib
import threading
import traceback
from collections import OrderedDict, deque
import warnings
import anyio
import requests
from requests.adapters import HTTPAdapter
import pandas as pd
import numpy as np
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Depends
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from typing import Optional, List
from analytics import analyze_dataset, _normalize_dataframe
from ai_synthesizer import synthesize_multi_format_files, SUPPORTED_FORMATS, get_api_keys
from auto_preprocessor import clean_and_preprocess_dataset

warnings.filterwarnings("ignore")

# Security hardening: disable interactive documentation (/docs, /redoc, /openapi.json) in production
is_prod = (
    os.getenv("VERCEL_ENV") == "production"
    or os.getenv("ENVIRONMENT") == "production"
    or os.getenv("RENDER", "").lower() == "true"
)

app = FastAPI(
    title="QUBRIX Engine",
    docs_url=None if is_prod else "/docs",
    redoc_url=None if is_prod else "/redoc",
    openapi_url=None if is_prod else "/openapi.json"
)

# CORS Security: allow Vercel deployments, Render host, custom domain & local dev
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://datavisualizer-seven.vercel.app",
        "https://data-visualizer-fa0w.onrender.com",
        "http://localhost:8501",
        "http://127.0.0.1:8501",
        "http://localhost:8000"
    ],
    allow_origin_regex=r"^https://([a-zA-Z0-9-]+\.)?(vercel\.app|onrender\.com|mayanksoni\.xyz)$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

# Global Security Headers Middleware
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif request.url.path in ("/", "/index.html", "/app.js", "/firebase-auth.js", "/style.css"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# =========================================================================
# SECURITY: FIREBASE AUTHENTICATION, RATE LIMITING & UPLOAD BOUNDARIES
# =========================================================================
REQUIRE_AUTH = os.getenv("REQUIRE_AUTH", "true").lower() != "false"
FIREBASE_WEB_API_KEY = os.getenv("FIREBASE_WEB_API_KEY", "AIzaSyAuR9XQrPDAil3dsGIpIFHzYxEachk8V8w")

MAX_CSV_UPLOAD_BYTES = 45 * 1024 * 1024       # 45 MB single CSV limit (safe for 512MB containers)
MAX_SYNTH_FILE_BYTES = 15 * 1024 * 1024       # 15 MB per synthesizer source file
MAX_SYNTH_BATCH_BYTES = 30 * 1024 * 1024      # 30 MB total synthesizer batch
MAX_SYNTH_FILES = 10

_AUTH_SESSION = requests.Session()
_AUTH_SESSION.mount("https://", HTTPAdapter(pool_connections=8, pool_maxsize=16))
_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_CACHE: OrderedDict = OrderedDict()
MAX_TOKEN_CACHE = 2000
TOKEN_CACHE_TTL_SEC = 240

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict = {}


def _safe_filename(name: Optional[str], fallback: str = "dataset.csv") -> str:
    """Strips directory traversal and control characters from uploaded filenames."""
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    cleaned = re.sub(r"[^A-Za-z0-9._\-\s()]", "_", base).strip()
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:120]


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _verify_firebase_user(request: Request) -> str:
    """
    Validates Firebase ID Token (Authorization: Bearer <jwt>) via Firebase Identity Toolkit
    with an in-memory bounded SHA-256 verification cache.
    """
    if not REQUIRE_AUTH:
        return "dev-local-user"

    auth_hdr = request.headers.get("authorization") or ""
    if not auth_hdr.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication required. Please sign in to continue.")

    token = auth_hdr[7:].strip()
    if len(token) < 20 or len(token) > 8192:
        raise HTTPException(status_code=401, detail="Invalid authentication token.")

    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.monotonic()

    with _TOKEN_CACHE_LOCK:
        cached = _TOKEN_CACHE.get(token_hash)
        if cached and cached["exp"] > now:
            _TOKEN_CACHE.move_to_end(token_hash)
            return cached["uid"]
        elif cached:
            _TOKEN_CACHE.pop(token_hash, None)

    try:
        resp = _AUTH_SESSION.post(
            f"https://identitytoolkit.googleapis.com/v1/accounts:lookup?key={FIREBASE_WEB_API_KEY}",
            json={"idToken": token},
            timeout=8,
        )
        if resp.status_code != 200:
            raise HTTPException(status_code=401, detail="Session expired or invalid credentials. Please sign in again.")
        users = resp.json().get("users") or []
        if not users or not users[0].get("localId"):
            raise HTTPException(status_code=401, detail="Unrecognized user account.")
        uid = str(users[0]["localId"])
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Authentication service temporarily unavailable.")

    with _TOKEN_CACHE_LOCK:
        while len(_TOKEN_CACHE) >= MAX_TOKEN_CACHE:
            _TOKEN_CACHE.popitem(last=False)
        _TOKEN_CACHE[token_hash] = {"uid": uid, "exp": now + TOKEN_CACHE_TTL_SEC}

    return uid


def _check_rate_limit(bucket: str, identity: str, max_per_min: int, max_per_hour: int) -> None:
    """Thread-safe sliding window rate limiter protecting compute and AI quotas."""
    key = f"{bucket}:{identity}"
    now = time.monotonic()
    with _RATE_LOCK:
        cutoff_hour = now - 3600.0
        # Opportunistically prune expired buckets to avoid unbounded RAM growth under churn
        if len(_RATE_BUCKETS) > 4000:
            stale_keys = [k for k, q in _RATE_BUCKETS.items() if not q or q[-1] < cutoff_hour]
            for sk in stale_keys:
                _RATE_BUCKETS.pop(sk, None)

        dq = _RATE_BUCKETS.get(key)
        if dq is None:
            dq = deque()
            _RATE_BUCKETS[key] = dq
        while dq and dq[0] < cutoff_hour:
            dq.popleft()
        if len(dq) >= max_per_hour:
            raise HTTPException(
                status_code=429,
                detail="Hourly request quota exceeded. Please wait before submitting more jobs.",
                headers={"Retry-After": "120"},
            )
        cutoff_min = now - 60.0
        recent_min = sum(1 for ts in dq if ts >= cutoff_min)
        if recent_min >= max_per_min:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please wait a few seconds before retrying.",
                headers={"Retry-After": "15"},
            )
        dq.append(now)


async def _read_bounded_upload(upload_file: UploadFile, max_bytes: int, label: str = "file") -> bytes:
    """Reads an UploadFile in chunks and aborts immediately with 413 if it exceeds max_bytes."""
    chunks = []
    total = 0
    chunk_size = 512 * 1024
    while True:
        chunk = await upload_file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded {label} exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB)."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _read_csv_safely(raw_bytes: bytes) -> pd.DataFrame:
    """Resilient CSV decoder handling UTF-8-SIG (BOM), UTF-8, Latin-1, and auto-detected delimiters."""
    for kwargs in (
        {"encoding": "utf-8-sig"},
        {"encoding": "utf-8"},
        {"encoding": "latin1"},
        {"sep": None, "engine": "python", "encoding": "utf-8-sig"},
        {"sep": None, "engine": "python", "encoding": "latin1"},
    ):
        try:
            df = pd.read_csv(io.BytesIO(raw_bytes), **kwargs)
            if not df.empty or len(df.columns) > 0:
                return _normalize_dataframe(df)
        except Exception:
            continue
    raise HTTPException(status_code=400, detail="Could not parse CSV. Ensure valid delimited text with a header row.")


# Bounded, thread-safe per-user session cache (eliminates cross-user data leaks & 512MB OOM)
_SESSION_LOCK = threading.Lock()
_SESSION_STORE: OrderedDict = OrderedDict()
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", "40"))
MAX_SESSION_RAM_BYTES = int(os.getenv("MAX_SESSION_RAM_MB", "128")) * 1024 * 1024
SESSION_TTL_SEC = 1800  # 30 minutes


def _total_session_ram_bytes() -> int:
    return sum(v.get("ram_bytes", 0) for v in _SESSION_STORE.values())


def _save_session(df: pd.DataFrame, filename: str, last_analysis: Optional[dict], owner_uid: str) -> Optional[str]:
    """Stores an isolated per-user dataset session with LRU + TTL + RAM budget eviction."""
    ram_bytes = int(df.memory_usage(deep=True).sum())
    if ram_bytes > MAX_SESSION_RAM_BYTES:
        return None  # Client uses stateless fallback if DataFrame alone exceeds cache RAM budget

    sid = uuid.uuid4().hex
    now = time.monotonic()
    with _SESSION_LOCK:
        expired = [k for k, v in _SESSION_STORE.items() if now - v["ts"] > SESSION_TTL_SEC]
        for k in expired:
            _SESSION_STORE.pop(k, None)
        while _SESSION_STORE and (
            len(_SESSION_STORE) >= MAX_SESSIONS
            or (_total_session_ram_bytes() + ram_bytes) > MAX_SESSION_RAM_BYTES
        ):
            _SESSION_STORE.popitem(last=False)
        _SESSION_STORE[sid] = {
            "df": df,
            "filename": filename,
            "last_analysis": last_analysis,
            "owner_uid": owner_uid,
            "ram_bytes": ram_bytes,
            "ts": now,
        }
    return sid


def _get_session(session_id: Optional[str], owner_uid: str) -> Optional[dict]:
    """Safely fetches a dataset session verified against owner_uid."""
    if not session_id:
        return None
    now = time.monotonic()
    with _SESSION_LOCK:
        entry = _SESSION_STORE.get(session_id)
        if not entry:
            return None
        if entry.get("owner_uid") != owner_uid:
            return None
        if now - entry["ts"] > SESSION_TTL_SEC:
            _SESSION_STORE.pop(session_id, None)
            return None
        _SESSION_STORE.move_to_end(session_id)
        entry["ts"] = now
        return entry


@app.on_event("startup")
async def _configure_threadpool():
    # Allow higher concurrent threadpool throughput for blocking analytics & AI workers
    limiter = anyio.to_thread.current_default_thread_limiter()
    limiter.total_tokens = 128

def generate_sample_dataset(dataset_type: str = "customer_churn") -> pd.DataFrame:
    np.random.seed(42)
    n = 350
    if dataset_type == "customer_churn":
        # Realistic customer churn dataset with missingness, duplicates, outliers, datetime
        dates = pd.date_range(start="2024-01-01", periods=n, freq="D")
        ages = np.random.normal(38, 12, n).round()
        ages[ages < 18] = 18
        ages[3] = 115  # intentional outlier
        ages[15] = 108 # intentional outlier

        income = np.random.normal(65000, 22000, n).round(-2)
        income[7] = 450000 # extreme outlier
        
        tenure_months = np.random.randint(1, 72, n)
        monthly_charges = np.random.normal(70, 30, n).round(2)
        monthly_charges[monthly_charges < 20] = 20.0
        
        contract_type = np.random.choice(["Month-to-Month", "One Year", "Two Year"], size=n, p=[0.55, 0.25, 0.20])
        payment_method = np.random.choice(["Electronic Check", "Mailed Check", "Bank Transfer", "Credit Card"], size=n)
        support_calls = np.random.poisson(2, n)
        
        # Target churn logic
        churn_prob = 1 / (1 + np.exp(-(
            (monthly_charges - 60) * 0.04 +
            (support_calls - 2) * 0.5 -
            (tenure_months - 20) * 0.03 +
            (contract_type == "Month-to-Month") * 0.8
        )))
        churn = (np.random.rand(n) < churn_prob).astype(int)
        
        customer_ids = [f"CUST-{1000 + i}" for i in range(n)]
        
        df = pd.DataFrame({
            "CustomerID": customer_ids,
            "SignupDate": dates.strftime('%Y-%m-%d'),
            "Age": ages,
            "Income": income,
            "TenureMonths": tenure_months,
            "MonthlyCharges": monthly_charges,
            "Contract": contract_type,
            "PaymentMethod": payment_method,
            "SupportCalls": support_calls,
            "Churn": churn
        })
        
        # Inject realistic missing values
        df.loc[np.random.choice(n, 18, replace=False), "Income"] = np.nan
        df.loc[np.random.choice(n, 12, replace=False), "Age"] = np.nan
        df.loc[np.random.choice(n, 6, replace=False), "Contract"] = np.nan
        
        # Inject duplicates
        df = pd.concat([df, df.iloc[[10, 25, 50]]], ignore_index=True)
        return df

    elif dataset_type == "housing_prices":
        # Regression dataset
        n = 300
        sqft = np.random.normal(1800, 500, n).round()
        bedrooms = np.random.choice([1, 2, 3, 4, 5], size=n, p=[0.1, 0.3, 0.35, 0.2, 0.05])
        bathrooms = bedrooms + np.random.choice([0, 1], size=n, p=[0.7, 0.3])
        neighborhood = np.random.choice(["Downtown", "Suburbs", "West End", "North Hills"], size=n)
        year_built = np.random.randint(1970, 2024, size=n)
        price = (sqft * 210 + bedrooms * 15000 + (2024 - year_built) * (-500) + np.random.normal(0, 25000, n)).round(-2)
        price[12] = 1200000 # outlier
        df = pd.DataFrame({
            "ListingID": [f"PROP-{2000 + i}" for i in range(n)],
            "SquareFeet": sqft,
            "Bedrooms": bedrooms,
            "Bathrooms": bathrooms,
            "Neighborhood": neighborhood,
            "YearBuilt": year_built,
            "SalePrice": price
        })
        df.loc[np.random.choice(n, 10, replace=False), "SquareFeet"] = np.nan
        return df

@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "NexusEDA Engine",
        "active_sessions": len(_SESSION_STORE),
        "configured_keys": len(get_api_keys()),
        "auth_enforced": REQUIRE_AUTH,
    }


def _process_csv_upload(contents: bytes, filename: str, target_col: Optional[str], owner_uid: str) -> dict:
    df = _read_csv_safely(contents)
    del contents
    gc.collect()

    if df.empty:
        raise HTTPException(status_code=400, detail="The uploaded CSV file contains no rows.")

    safe_name = _safe_filename(filename, "dataset.csv")
    analysis = analyze_dataset(df, target_col=target_col)
    sid = _save_session(df, safe_name, analysis, owner_uid=owner_uid)
    return {
        "success": True,
        "session_id": sid,
        "filename": safe_name,
        "data": analysis,
    }


@app.post("/api/upload")
async def upload_csv(
    request: Request,
    file: UploadFile = File(...),
    target_col: Optional[str] = Form(None),
    user_uid: str = Depends(_verify_firebase_user),
):
    try:
        _check_rate_limit("eda", f"{user_uid}:{_client_ip(request)}", max_per_min=60, max_per_hour=500)
        contents = await _read_bounded_upload(file, MAX_CSV_UPLOAD_BYTES, label="CSV file")
        if not contents:
            raise HTTPException(status_code=400, detail="Uploaded CSV file is empty.")
        return await run_in_threadpool(_process_csv_upload, contents, file.filename, target_col, user_uid)
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Failed to process dataset." if is_prod else str(e))


def _process_reanalyze(
    target_col: str,
    session_id: Optional[str],
    sample_name: Optional[str],
    csv_bytes: Optional[bytes],
    fallback_filename: Optional[str],
    owner_uid: str,
) -> dict:
    sess = _get_session(session_id, owner_uid=owner_uid)
    if sess is not None:
        df = sess["df"]
        fname = sess["filename"]
        sid = session_id
    elif sample_name in ("customer_churn", "housing_prices"):
        df = generate_sample_dataset(sample_name)
        fname = f"sample_{sample_name}.csv"
        sid = _save_session(df, fname, None, owner_uid=owner_uid)
    elif csv_bytes:
        df = _read_csv_safely(csv_bytes)
        fname = _safe_filename(fallback_filename, "dataset.csv")
        sid = _save_session(df, fname, None, owner_uid=owner_uid)
    else:
        raise HTTPException(
            status_code=404,
            detail="Active session not found or expired. Please re-upload or select a dataset."
        )

    if target_col not in df.columns:
        raise HTTPException(status_code=400, detail=f"Target column '{target_col}' does not exist in dataset.")

    analysis = analyze_dataset(df, target_col=target_col)
    with _SESSION_LOCK:
        if sid in _SESSION_STORE and _SESSION_STORE[sid].get("owner_uid") == owner_uid:
            _SESSION_STORE[sid]["last_analysis"] = analysis
    return {
        "success": True,
        "session_id": sid,
        "filename": fname,
        "data": analysis,
    }


@app.post("/api/reanalyze")
async def reanalyze(
    request: Request,
    target_col: str = Form(...),
    session_id: Optional[str] = Form(None),
    sample_name: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    csv_data: Optional[str] = Form(None),
    user_uid: str = Depends(_verify_firebase_user),
):
    try:
        _check_rate_limit("eda", f"{user_uid}:{_client_ip(request)}", max_per_min=60, max_per_hour=500)
        csv_bytes = None
        fallback_fname = None
        if file is not None:
            csv_bytes = await _read_bounded_upload(file, MAX_CSV_UPLOAD_BYTES, label="CSV file")
            fallback_fname = file.filename
        elif csv_data:
            encoded = csv_data.encode("utf-8")
            if len(encoded) > MAX_CSV_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="CSV payload exceeds maximum allowed size.")
            csv_bytes = encoded
        return await run_in_threadpool(
            _process_reanalyze, target_col, session_id, sample_name, csv_bytes, fallback_fname, user_uid
        )
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Reanalysis failed." if is_prod else str(e))


@app.get("/api/synthesizer-formats")
def get_synthesizer_formats():
    """Returns available output formats and metadata."""
    return {"formats": SUPPORTED_FORMATS}


def _process_synthesis(files_data: list, prompt: str, target_format: str, owner_uid: str) -> dict:
    try:
        res = synthesize_multi_format_files(
            files_data,
            user_prompt=prompt,
            target_format=target_format,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    df_tabular = res.get("tabular_df")
    if df_tabular is None or df_tabular.empty:
        raise HTTPException(status_code=400, detail="Synthesized dataset contains no records.")

    analysis = None
    sid = None
    try:
        analysis = analyze_dataset(df_tabular)
        sid = _save_session(df_tabular, res["filename"], analysis, owner_uid=owner_uid)
    except Exception as viz_err:
        print(f"[Visualizer] Secondary analysis note: {viz_err}")

    return {
        "success": True,
        "session_id": sid,
        "filename": res["filename"],
        "format": res["format"],
        "format_name": res["format_name"],
        "is_auto_selected": res.get("is_auto_selected", False),
        "inferred_format": res.get("inferred_format"),
        "file_count": len(files_data),
        "record_count": res["record_count"],
        "content_str": res["content_str"],
        "mime_type": res["mime_type"],
        "records": res.get("records", []),
        "records_preview": res["records_preview"],
        "sources": res.get("sources", []),
        "quality_audit": res.get("quality_audit", {}),
        "available_formats": res["available_formats"],
        "shape": {"rows": int(len(df_tabular)), "columns": int(len(df_tabular.columns))},
        "columns": list(df_tabular.columns),
        "data": analysis,
    }


@app.post("/api/synthesize")
async def synthesize_file(
    request: Request,
    files: List[UploadFile] = File(...),
    prompt: Optional[str] = Form(""),
    target_format: Optional[str] = Form("auto"),
    auto_visualize: Optional[bool] = Form(True),
    user_uid: str = Depends(_verify_firebase_user),
):
    """
    Intelligent Multi-Format Dataset Synthesizer (Next-Gen).
    Takes N files in ANY format (PDF, DOCX, JSON, Excel, TXT, CSV),
    deeply cleans and structures knowledge units (Instruction -> Response pairs),
    automatically infers or converts into the optimal training format:
    JSONL, ShareGPT/ChatML, Alpaca JSON, RAG Markdown, or Tabular CSV.
    """
    try:
        _check_rate_limit("ai", f"{user_uid}:{_client_ip(request)}", max_per_min=12, max_per_hour=80)
        if not files:
            raise HTTPException(status_code=400, detail="No files uploaded.")
        if len(files) > MAX_SYNTH_FILES:
            raise HTTPException(status_code=400, detail=f"Maximum {MAX_SYNTH_FILES} files allowed per batch.")

        allowed_exts = {"pdf", "docx", "json", "xlsx", "xls", "txt", "csv", "tsv", "log", "md"}
        files_data = []
        total_batch_bytes = 0
        for f in files:
            safe_name = _safe_filename(f.filename, "document.txt")
            ext = safe_name.lower().rsplit(".", 1)[-1] if "." in safe_name else ""
            if ext not in allowed_exts:
                raise HTTPException(status_code=400, detail=f"Unsupported file extension '.{ext}' in '{safe_name}'.")
            content = await _read_bounded_upload(f, MAX_SYNTH_FILE_BYTES, label=f"file '{safe_name}'")
            total_batch_bytes += len(content)
            if total_batch_bytes > MAX_SYNTH_BATCH_BYTES:
                raise HTTPException(status_code=413, detail="Total batch upload exceeds 30 MB limit.")
            if content:
                files_data.append((content, safe_name))

        if not files_data:
            raise HTTPException(status_code=400, detail="All uploaded files are empty.")

        clean_prompt = (prompt or "")[:2000]
        return await run_in_threadpool(
            _process_synthesis, files_data, clean_prompt, (target_format or "auto").lower(), user_uid
        )
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Synthesis failed due to an internal processing error." if is_prod else f"Synthesis failed: {str(e)}")


def _process_preprocess(
    content: Optional[bytes],
    fname: Optional[str],
    use_sample: Optional[str],
    target_col: Optional[str],
    owner_uid: str,
) -> dict:
    if use_sample:
        if use_sample not in ("customer_churn", "housing_prices"):
            raise HTTPException(status_code=400, detail=f"Unknown sample dataset: {use_sample}")
        df = generate_sample_dataset(use_sample)
        resolved_fname = f"sample_{use_sample}.csv"
    elif content is not None:
        if not content:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        df = _read_csv_safely(content)
        del content
        gc.collect()
        resolved_fname = _safe_filename(fname, "dataset.csv")
    else:
        raise HTTPException(status_code=400, detail="Please upload a CSV or select a demo dataset.")

    if df.empty:
        raise HTTPException(status_code=400, detail="The dataset contains no records.")

    result = clean_and_preprocess_dataset(df, target_col=target_col)
    cleaned_df = result["cleaned_df"]
    csv_buffer = io.StringIO()
    cleaned_df.to_csv(csv_buffer, index=False)
    clean_csv_string = csv_buffer.getvalue()
    clean_fname = f"model_ready_{os.path.splitext(resolved_fname)[0]}.csv"

    cleaned_analysis = analyze_dataset(cleaned_df, target_col=result["target_col"])
    sid = _save_session(cleaned_df, clean_fname, cleaned_analysis, owner_uid=owner_uid)

    return {
        "success": True,
        "session_id": sid,
        "original_filename": resolved_fname,
        "cleaned_filename": clean_fname,
        "csv_data": clean_csv_string,
        "target_col": result["target_col"],
        "ml_task": result["ml_task"],
        "task_detail": result["task_detail"],
        "audit_before": result["audit_before"],
        "audit_after": result["audit_after"],
        "actions_taken": result["actions_taken"],
        "ml_recommendations": result["ml_recommendations"],
        "eda_data": cleaned_analysis,
    }


@app.post("/api/preprocess")
async def preprocess_dataset_endpoint(
    request: Request,
    file: Optional[UploadFile] = File(None),
    target_col: Optional[str] = Form(None),
    use_sample: Optional[str] = Form(None),
    user_uid: str = Depends(_verify_firebase_user),
):
    """
    Feature 3: Autonomous Data Scientist & Auto-Preprocessing Engine.
    Cleans raw CSV end-to-end, imputes missing values, caps Tukey outliers,
    drops leakage/ID columns, and recommends optimal Machine Learning models.
    """
    try:
        _check_rate_limit("ai", f"{user_uid}:{_client_ip(request)}", max_per_min=15, max_per_hour=120)
        content = None
        fname = None
        if not use_sample and file is not None:
            content = await _read_bounded_upload(file, MAX_CSV_UPLOAD_BYTES, label="CSV file")
            fname = file.filename
        return await run_in_threadpool(_process_preprocess, content, fname, use_sample, target_col, user_uid)
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Preprocessing failed due to an internal error." if is_prod else f"Preprocessing failed: {str(e)}")


@app.get("/api/sample/{sample_name}")
def load_sample(
    sample_name: str,
    request: Request,
    user_uid: str = Depends(_verify_firebase_user),
):
    _check_rate_limit("eda", f"{user_uid}:{_client_ip(request)}", max_per_min=60, max_per_hour=500)
    if sample_name not in ("customer_churn", "housing_prices"):
        raise HTTPException(status_code=404, detail=f"Unknown sample dataset: {sample_name}")
    df = generate_sample_dataset(sample_name)
    fname = f"sample_{sample_name}.csv"
    target = "Churn" if sample_name == "customer_churn" else "SalePrice"
    analysis = analyze_dataset(df, target_col=target)
    sid = _save_session(df, fname, analysis, owner_uid=user_uid)
    return {
        "success": True,
        "session_id": sid,
        "filename": fname,
        "data": analysis,
    }

# Mount static files
frontend_dist = os.path.join(os.path.dirname(__file__), "frontend")
if os.path.exists(frontend_dist):
    app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
