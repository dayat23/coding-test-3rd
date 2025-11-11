"""
Document processing service using pdfplumber

TODO: Implement the document processing pipeline
- Extract tables from PDF using pdfplumber
- Classify tables (capital calls, distributions, adjustments)
- Extract and chunk text for vector storage
- Handle errors and edge cases
"""
import pathlib
from datetime import datetime

import pandas as pd
import json
import logging
import pdfplumber
import asyncio
import uuid

from typing import Dict, List, Any
from app.core.config import settings
from app.services.table_parser import TableParser
from app.services.vector_store import VectorStore
from app.services.chunker import chunk_text
from typing import Any, Tuple
from sqlalchemy.orm import Session
from sqlalchemy import text
from pathlib import Path
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)

class DocumentProcessor:
    """Process PDF documents and extract structured data"""

    def __init__(self, db: Session = None):
        self.db = db or SessionLocal()
        self.table_parser = TableParser()
        self.vector_store = VectorStore()

    async def process_document(self, file_path: str, document_id: int, fund_id: int) -> Dict[str, Any]:
        """
        Process a PDF document:
         - parse PDF (text + tables)
         - chunk text for vector storage
         - save parsed JSON as a fallback
         - try to ingest chunks into RAGEngine (if available)
        Returns processing summary dict.
        """
        stats: Dict[str, Any] = {
            "status": "ok",
            "document_id": document_id,
            "pages_processed": 0,
            "tables_extracted": 0,
            "tables_by_type": {"capital_calls": 0, "distributions": 0, "adjustments": 0, "unknown": 0},
            "chunks_stored": 0,
            "errors": []
        }

        pdf_path = Path(file_path)
        if not pdf_path.exists():
            msg = f"PDF not found: {file_path}"
            logger.error(msg)
            return {"status": "failed", "error": [msg]}

        with pdfplumber.open(file_path) as pdf:
            stats["pages_processed"] = len(pdf.pages)
            for page_index, page in enumerate(pdf.pages, start=1):
                # Extract tables
                try:
                    tables = page.extract_tables() or []
                except Exception as e:
                    tables = []
                    stats["errors"].append(f"page {page_index}: table extraction error: {e}")

                for t in tables:
                    if not t or len(t) == 0:
                        continue
                    # Convert to DataFrame; use first non-empty row as header if possible
                    header_row = None
                    header_idx = None
                    for idx_row, row in enumerate(t):
                        if any(cell is not None and str(cell).strip() for cell in row):
                            header_row = row
                            header_idx = idx_row
                            break
                    try:
                        if header_row is not None and header_idx is not None:
                            df = pd.DataFrame(
                                t[header_idx + 1 :],
                                columns=[str(c).strip() if c is not None else "" for c in header_row],
                            )
                        else:
                            df = pd.DataFrame(t)
                    except Exception:
                        df = pd.DataFrame(t)

                    try:
                        table_type, conf = self.table_parser.classify_with_confidence(df)
                    except Exception:
                        table_type, conf = ("unknown", 0.0)
                    stats["tables_extracted"] += 1
                    stats["tables_by_type"][table_type] = stats["tables_by_type"].get(table_type, 0) + 1

        # run blocking parse in a thread to avoid blocking event loop
        try:
            parsed = await asyncio.get_running_loop().run_in_executor(None, parse_pdf, str(pdf_path))
        except Exception as e:
            logger.exception("Failed to parse PDF %s: %s", pdf_path, e)
            return {"status": "failed", "error": [str(e)]}

        # prepare text pieces for chunking (preserve page markers)
        text_content: List[Dict[str, Any]] = []

        # parse_pdf returns 'text' (whole text) and 'tables' list; add full text and table summaries
        full_text = parsed.get("text", "")
        if full_text:
            text_content.append({"id": str(uuid.uuid4()), "text": full_text, "meta": {"source": "full_text"}})

        for t in parsed.get("tables", []):
            # include table as a small textual blob to be chunked/ingested
            tbl_text = " | ".join(t.get("headers", [])) + "\n"
            # sample up to the first 5 rows as text
            rows = t.get("rows", [])[:5]
            for r in rows:
                # flatten row values
                vals = [str(v) for v in r.values()]
                tbl_text += " | ".join(vals) + "\n"
            text_content.append({"id": str(uuid.uuid4()), "text": tbl_text, "meta": {"source": "table", "classification": t.get("classification")}})

        # chunk texts
        chunks = chunk_text(text_content)

        if stats.get("tables_by_type").get("capital_calls") > 0:
            try:
                insert_sql = text("""
                    INSERT INTO capital_calls (fund_id, call_date, call_type, amount, description, created_at)
                    VALUES (:fund_id, :call_date, :call_type, :amount, :description, :created_at)
                """)

                for t in parsed.get("tables", []):
                    if t.get("classification") == "capital_calls":
                        for r in t.get("rows", []):
                            self.db.execute(insert_sql, {
                                "fund_id": fund_id,
                                "call_date": r.get("Date"),
                                "call_type": r.get("Call Number"),
                                "amount": r.get("Amount"),
                                "description": r.get("Description"),
                                "created_at": datetime.now()
                            })
                            self.db.commit()
            except Exception as e:
                logger.exception("Failed to insert capital call: %s", e)

        if stats.get("tables_by_type").get("distributions") > 0:
            try:
                insert_sql = text("""
                    INSERT INTO distributions (fund_id, distribution_date, distribution_type, is_recallable, amount, description, created_at)
                    VALUES (:fund_id, :distribution_date, :distribution_type, :is_recallable, :amount, :description, :created_at)
                """)

                for t in parsed.get("tables", []):
                    if t.get("classification") == "distributions":
                        for r in t.get("rows", []):
                            self.db.execute(insert_sql, {
                                "fund_id": fund_id,
                                "distribution_date": r.get("Date"),
                                "distribution_type": r.get("Type"),
                                "is_recallable": str_to_bool(r.get("Recallable")),
                                "amount": r.get("Amount"),
                                "description": r.get("Description"),
                                "created_at": datetime.now()
                            })
                            self.db.commit()
            except Exception as e:
                logger.exception("Failed to insert distributions: %s", e)

        if stats.get("tables_by_type").get("adjustments") > 0:
            try:
                insert_sql = text("""
                    INSERT INTO adjustments (fund_id, adjustment_date, adjustment_type, amount, description, created_at)
                    VALUES (:fund_id, :adjustment_date, :adjustment_type, :amount, :description, :created_at)
                """)

                for t in parsed.get("tables", []):
                    if t.get("classification") == "adjustments":
                        for r in t.get("rows", []):
                            self.db.execute(insert_sql, {
                                "fund_id": fund_id,
                                "adjustment_date": r.get("Date"),
                                "adjustment_type": r.get("Type"),
                                "amount": r.get("Amount"),
                                "description": r.get("Description"),
                                "created_at": datetime.now()
                            })
                            self.db.commit()
            except Exception as e:
                logger.exception("Failed to insert adjustments: %s", e)

        # persist parsed JSON to upload dir as fallback
        uploads_dir = Path(settings.BASE_DIR / "uploads" or "/app/uploads")
        uploads_dir.mkdir(parents=True, exist_ok=True)
        out_path = uploads_dir / f"parsed-{document_id or pdf_path.stem}.json"
        try:
            with open(out_path, "w", encoding="utf-8") as fh:
                json.dump({"parsed": parsed, "chunks": chunks}, fh, default=str, ensure_ascii=False, indent=2)
        except Exception:
            logger.exception("Failed to write parsed JSON to %s", out_path)

        # # try ingesting into RAG engine if available
        # ingestion_count = 0
        # try:
        #     from app.services.rag_engine import RAGEngine  # optional
        #     rag = RAGEngine()
        #     # ingest each chunk's text with metadata
        #     for i, c in enumerate(chunks):
        #         doc_id = f"{document_id or pdf_path.stem}"
        #         rag.ingest_document(doc_id, c["text"], metadata={"document_id": document_id, "fund_id": fund_id, **c.get("meta", {})})
        #         ingestion_count += 1
        # except Exception:
        #     # non-fatal: RAG ingestion optional
        #     logger.debug("RAG ingestion skipped or failed (optional).")

        ingestion_count = 0
        for idx, chunk in enumerate(chunks):
            meta = {"document_id": document_id, "fund_id": fund_id, **chunk.get("meta", {})}
            try:
                await self.vector_store.add_document(chunk["text"], meta)
                ingestion_count += 1
            except Exception as e:
                print(f"Error storing chunk {idx}: {e}")
                stats["status"] = "failed"
                stats["errors"].append(f"chunk {idx}: storage error: {e}")

        stats.update({
            "chunks_stored": ingestion_count,
        })

        return stats


def _clean_amount(val: Any) -> Any:
    if val is None:
        return None
    s = str(val).strip()
    if s == "":
        return None
    # remove currency symbols, commas, parentheses -> negative
    neg = False
    if "(" in s and ")" in s:
        neg = True
    s = s.replace("$", "").replace(",", "").replace("—", "").strip()
    s = s.replace("(", "").replace(")", "")
    try:
        f = float(s)
        return -f if neg else f
    except Exception:
        return s


def _detect_amount_date_columns(df: pd.DataFrame) -> Tuple[List[str], List[str]]:
    amount_cols = []
    date_cols = []
    for col in df.columns:
        name = str(col).lower()
        if any(k in name for k in ("amount", "amt", "value", "$", "total")):
            amount_cols.append(col)
        if "date" in name or "period" in name or "as of" in name:
            date_cols.append(col)
    # heuristic: also scan values
    if not amount_cols:
        for col in df.columns:
            sample = df[col].astype(str).str.replace(r"[^\d\.\-\(\),$]", "", regex=True)
            # if most rows contain digits/currency-like pattern
            if sample.str.contains(r"\d").sum() > max(1, len(sample) // 3):
                amount_cols.append(col)
    if not date_cols:
        for col in df.columns:
            parsed = pd.to_datetime(df[col], errors="coerce")
            if parsed.notna().sum() > max(1, len(df) // 3):
                date_cols.append(col)
    return amount_cols, date_cols


def _normalize_table(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    # strip headers and cells
    df.columns = [str(c).strip() for c in df.columns]
    df = df.applymap(lambda v: v.strip() if isinstance(v, str) else v)
    # detect amount/date and normalize
    amount_cols, date_cols = _detect_amount_date_columns(df)
    for c in amount_cols:
        df[c] = df[c].apply(_clean_amount)
    for c in date_cols:
        df[c] = pd.to_datetime(df[c], errors="coerce").dt.date
    return df


def parse_pdf(path: str) -> Dict[str, Any]:
    pdf_path = pathlib.Path(path)
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")

    text_parts: List[str] = []
    tables: List[Dict[str, Any]] = []

    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            for page in pdf.pages:
                page_text = page.extract_text() or ""
                if page_text.strip():
                    text_parts.append(page_text)

                raw_tables = page.extract_tables() or []
                for raw in raw_tables:
                    if not raw or len(raw) < 2:
                        continue
                    headers = [str(h).strip() for h in raw[0]]
                    try:
                        df = pd.DataFrame(raw[1:], columns=headers)
                    except Exception:
                        df = pd.DataFrame(raw[1:])
                    # drop empty columns
                    df = df.loc[:, ~(df.columns.astype(str).str.strip() == "")]
                    try:
                        norm = _normalize_table(df)
                    except Exception as e:
                        logger.exception("Failed to normalize table: %s", e)
                        norm = df.fillna("")

                    rows = norm.fillna("").to_dict(orient="records")
                    classification, confidence = TableParser.classify_with_confidence(norm)

                    tables.append(
                        {
                            "page": getattr(page, "page_number", None),
                            "headers": list(norm.columns.astype(str)),
                            "rows": rows,
                            "classification": classification,
                            "classification_confidence": confidence,
                        }
                    )
    except Exception as e:
        logger.exception("Error parsing PDF %s: %s", pdf_path, e)
        raise

    return {"text": "\n\n".join(text_parts), "tables": tables}


def str_to_bool(value: str) -> bool:
    """
    Convert a string to a boolean.
    Accepts common truthy/falsey strings like 'yes', 'no', 'true', 'false', '1', '0'.
    Raises ValueError for unrecognized values.
    """
    if not isinstance(value, str):
        raise TypeError("Input must be a string")

    value_lower = value.strip().lower()

    truthy = {"yes", "true", "1", "y", "t"}
    falsey = {"no", "false", "0", "n", "f"}

    if value_lower in truthy:
        return True
    elif value_lower in falsey:
        return False
    else:
        raise ValueError(f"Cannot convert '{value}' to boolean")
