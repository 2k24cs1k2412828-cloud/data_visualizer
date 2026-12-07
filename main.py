import os
import io
import time
import uuid
import threading
from collections import OrderedDict
import warnings
import anyio
import pandas as pd
import numpy as np
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from typing import Optional, List
from analytics import analyze_dataset
from ai_synthesizer import synthesize_multi_format_files, SUPPORTED_FORMATS, get_api_keys
from auto_preprocessor import clean_and_preprocess_dataset

warnings.filterwarnings("ignore")

# Security hardening: disable interactive documentation (/docs, /redoc, /openapi.json) in production
is_prod = os.getenv("VERCEL_ENV") == "production" or os.getenv("ENVIRONMENT") == "production"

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
async def add_security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response

# Bounded, thread-safe per-user session cache (eliminates cross-user data leaks)
_SESSION_LOCK = threading.Lock()
_SESSION_STORE: OrderedDict = OrderedDict()
MAX_SESSIONS = 250
SESSION_TTL_SEC = 1800  # 30 minutes


def _save_session(df: pd.DataFrame, filename: str, last_analysis: Optional[dict]) -> str:
    """Stores an isolated per-request dataset session with LRU + TTL eviction."""
    sid = uuid.uuid4().hex
    now = time.monotonic()
    with _SESSION_LOCK:
        # Evict expired sessions
        expired = [k for k, v in _SESSION_STORE.items() if now - v["ts"] > SESSION_TTL_SEC]
        for k in expired:
            _SESSION_STORE.pop(k, None)
        # Evict oldest if over capacity
        while len(_SESSION_STORE) >= MAX_SESSIONS:
            _SESSION_STORE.popitem(last=False)
        _SESSION_STORE[sid] = {
            "df": df,
            "filename": filename,
            "last_analysis": last_analysis,
            "ts": now,
        }
    return sid


def _get_session(session_id: Optional[str]) -> Optional[dict]:
    """Safely fetches a dataset session by ID without cross-user contamination."""
    if not session_id:
        return None
    now = time.monotonic()
    with _SESSION_LOCK:
        entry = _SESSION_STORE.get(session_id)
        if not entry:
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
    }


def _process_csv_upload(contents: bytes, filename: str, target_col: Optional[str]) -> dict:
    try:
        df = pd.read_csv(io.BytesIO(contents))
    except Exception:
        try:
            df = pd.read_csv(io.BytesIO(contents), sep=None, engine="python")
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not parse CSV: {str(e)}")

    if df.empty:
        raise HTTPException(status_code=400, detail="The uploaded CSV file is empty.")

    analysis = analyze_dataset(df, target_col=target_col)
    sid = _save_session(df, filename, analysis)
    return {
        "success": True,
        "session_id": sid,
        "filename": filename,
        "data": analysis,
    }


@app.post("/api/upload")
async def upload_csv(file: UploadFile = File(...), target_col: Optional[str] = Form(None)):
    try:
        contents = await file.read()
        if not contents:
            raise HTTPException(status_code=400, detail="Uploaded CSV file is empty.")
        return await run_in_threadpool(_process_csv_upload, contents, file.filename, target_col)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _process_reanalyze(
    target_col: str,
    session_id: Optional[str],
    sample_name: Optional[str],
    csv_bytes: Optional[bytes],
    fallback_filename: Optional[str],
) -> dict:
    sess = _get_session(session_id)
    if sess is not None:
        df = sess["df"]
        fname = sess["filename"]
        sid = session_id
    elif sample_name in ("customer_churn", "housing_prices"):
        df = generate_sample_dataset(sample_name)
        fname = f"sample_{sample_name}.csv"
        sid = _save_session(df, fname, None)
    elif csv_bytes:
        try:
            df = pd.read_csv(io.BytesIO(csv_bytes))
        except Exception:
            df = pd.read_csv(io.BytesIO(csv_bytes), sep=None, engine="python")
        fname = fallback_filename or "dataset.csv"
        sid = _save_session(df, fname, None)
    else:
        raise HTTPException(
            status_code=404,
            detail="Active session not found or expired. Please re-upload or select a dataset."
        )

    analysis = analyze_dataset(df, target_col=target_col)
    with _SESSION_LOCK:
        if sid in _SESSION_STORE:
            _SESSION_STORE[sid]["last_analysis"] = analysis
    return {
        "success": True,
        "session_id": sid,
        "filename": fname,
        "data": analysis,
    }


@app.post("/api/reanalyze")
async def reanalyze(
    target_col: str = Form(...),
    session_id: Optional[str] = Form(None),
    sample_name: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    csv_data: Optional[str] = Form(None),
):
    try:
        csv_bytes = None
        fallback_fname = None
        if file is not None:
            csv_bytes = await file.read()
            fallback_fname = file.filename
        elif csv_data:
            csv_bytes = csv_data.encode("utf-8")
        return await run_in_threadpool(
            _process_reanalyze, target_col, session_id, sample_name, csv_bytes, fallback_fname
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/synthesizer-formats")
def get_synthesizer_formats():
    """Returns available output formats and metadata."""
    return {"formats": SUPPORTED_FORMATS}


def _process_synthesis(files_data: list, prompt: str, target_format: str) -> dict:
    res = synthesize_multi_format_files(
        files_data,
        user_prompt=prompt,
        target_format=target_format,
    )

    df_tabular = res.get("tabular_df")
    if df_tabular is None or df_tabular.empty:
        raise HTTPException(status_code=400, detail="Synthesized dataset contains no records.")

    analysis = None
    sid = None
    try:
        analysis = analyze_dataset(df_tabular)
        sid = _save_session(df_tabular, res["filename"], analysis)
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
    files: List[UploadFile] = File(...),
    prompt: Optional[str] = Form(""),
    target_format: Optional[str] = Form("auto"),
    auto_visualize: Optional[bool] = Form(True)
):
    """
    Intelligent Multi-Format Dataset Synthesizer (Next-Gen).
    Takes N files in ANY format (PDF, DOCX, JSON, Excel, TXT, CSV),
    deeply cleans and structures knowledge units (Instruction -> Response pairs),
    automatically infers or converts into the optimal training format:
    JSONL, ShareGPT/ChatML, Alpaca JSON, RAG Markdown, or Tabular CSV.
    """
    try:
        if not files:
            raise HTTPException(status_code=400, detail="No files uploaded.")

        files_data = []
        for f in files:
            content = await f.read()
            if content:
                files_data.append((content, f.filename))

        if not files_data:
            raise HTTPException(status_code=400, detail="All uploaded files are empty.")

        return await run_in_threadpool(
            _process_synthesis, files_data, prompt or "", target_format or "auto"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Synthesis failed: {str(e)}")


def _process_preprocess(
    content: Optional[bytes],
    fname: Optional[str],
    use_sample: Optional[str],
    target_col: Optional[str],
) -> dict:
    if use_sample:
        df = generate_sample_dataset(use_sample)
        resolved_fname = f"sample_{use_sample}.csv"
    elif content is not None:
        if not content:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        try:
            df = pd.read_csv(io.BytesIO(content))
        except Exception:
            df = pd.read_csv(io.BytesIO(content), sep=None, engine="python")
        resolved_fname = fname or "dataset.csv"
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
    sid = _save_session(cleaned_df, clean_fname, cleaned_analysis)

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
    file: Optional[UploadFile] = File(None),
    target_col: Optional[str] = Form(None),
    use_sample: Optional[str] = Form(None)
):
    """
    Feature 3: Autonomous Data Scientist & Auto-Preprocessing Engine.
    Cleans raw CSV end-to-end, imputes missing values, caps Tukey outliers,
    drops leakage/ID columns, and recommends optimal Machine Learning models.
    """
    try:
        content = None
        fname = None
        if not use_sample and file is not None:
            content = await file.read()
            fname = file.filename
        return await run_in_threadpool(_process_preprocess, content, fname, use_sample, target_col)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Preprocessing failed: {str(e)}")


@app.get("/api/sample/{sample_name}")
def load_sample(sample_name: str):
    if sample_name not in ("customer_churn", "housing_prices"):
        raise HTTPException(status_code=404, detail=f"Unknown sample dataset: {sample_name}")
    df = generate_sample_dataset(sample_name)
    fname = f"sample_{sample_name}.csv"
    target = "Churn" if sample_name == "customer_churn" else "SalePrice"
    analysis = analyze_dataset(df, target_col=target)
    sid = _save_session(df, fname, analysis)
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
