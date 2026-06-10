from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd
import streamlit as st

from config import DNA_PREVIEW_HEIGHT
from dna_codec import gc_content, homopolymer_stats
from fragments import clean_dna, choose_auto_strand_design, prepare_dna_strands, strand_rows_to_csv
from ui_helpers import fmt_bytes

from text_sparse_semantic_dna_streamlit import (
    UTF8RawTextCodec,
    WholeZlibTextCodec,
    DenseFixedVocabTokenTextCodec,
    SparseSemanticTokenTextCodec,
    add_substitution_errors,
    dna_substitution_table,
    raw_utf8_dna_bases,
    simple_tokenize,
    text_similarity,
)


FBR_DEFAULT = "ACACGACGCTCTTCCGATCT"
RBR_DEFAULT = "AGATCGGAAGAGCACACGTCT"
SUPPORTED_TEXT_UPLOADS = ["txt", "md", "csv", "json", "log", "docx", "pdf"]

METHOD_ORDER = ["A_RAW_UTF8", "B_ZLIB", "C_DENSE_TOKEN", "D_SPARSE_SEMANTIC"]
METHOD_LABELS = {
    "A_RAW_UTF8": "A. No compression — raw UTF-8",
    "B_ZLIB": "B. Compression — whole zlib",
    "C_DENSE_TOKEN": "C. Compression — dense fixed-vocab token",
    "D_SPARSE_SEMANTIC": "D. Compression — sparse semantic token",
}
METHOD_SHORT = {
    "A_RAW_UTF8": "Raw UTF-8",
    "B_ZLIB": "zlib",
    "C_DENSE_TOKEN": "Dense token",
    "D_SPARSE_SEMANTIC": "Sparse semantic",
}


def _metric_pct(value: float) -> str:
    return f"{value:.1f}%"


def _preview_seq(seq: str, n: int = 700) -> str:
    seq = clean_dna(seq)
    return seq[:n] + ("..." if len(seq) > n else "")


def _safe_widget_key(prefix: str, label: str, file_name: str, extra: str = "") -> str:
    raw = f"{prefix}|{label}|{file_name}|{extra}"
    digest = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:12]
    clean_name = re.sub(r"[^A-Za-z0-9_]+", "_", str(file_name or "download"))[:40]
    return f"{prefix}_{clean_name}_{digest}"


def _download_text(label: str, text: str, file_name: str, key: str | None = None) -> None:
    st.download_button(
        label,
        str(text or "").encode("utf-8"),
        file_name=file_name,
        mime="text/plain",
        use_container_width=True,
        key=key or _safe_widget_key("download_text", label, file_name),
    )


def _download_json(label: str, obj: Any, file_name: str, key: str | None = None) -> None:
    st.download_button(
        label,
        json.dumps(obj, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
        file_name=file_name,
        mime="application/json",
        use_container_width=True,
        key=key or _safe_widget_key("download_json", label, file_name),
    )


def _df_csv_bytes(df: pd.DataFrame) -> bytes:
    safe = df.copy()
    for col in safe.columns:
        safe[col] = safe[col].map(lambda x: json.dumps(x, ensure_ascii=False) if isinstance(x, (dict, list, tuple)) else x)
    return safe.to_csv(index=False).encode("utf-8-sig")


def _download_df(label: str, df: pd.DataFrame, file_name: str, key: str | None = None) -> None:
    st.download_button(
        label,
        _df_csv_bytes(df),
        file_name=file_name,
        mime="text/csv",
        use_container_width=True,
        key=key or _safe_widget_key("download_df", label, file_name),
    )


def _strand_summary(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    keep = [
        "No.", "Type", "Text method", "Strand index", "Index length", "Payload length",
        "Filler length", "Total length", "GC content", "Longest homopolymer",
    ]
    return pd.DataFrame([{k: row.get(k, "—") for k in keep if k in row} for row in rows])


def _decode_text_bytes(raw: bytes) -> str:
    if not raw:
        return ""
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_docx_text(raw: bytes) -> str:
    paragraphs: List[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("This DOCX file does not contain word/document.xml.")
        xml = zf.read("word/document.xml")

    root = ET.fromstring(xml)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    for p in root.findall(".//w:p", ns):
        parts: List[str] = []
        for node in p.iter():
            tag = node.tag.split("}")[-1]
            if tag == "t" and node.text:
                parts.append(node.text)
            elif tag == "tab":
                parts.append("\t")
            elif tag == "br":
                parts.append("\n")
        line = "".join(parts).strip()
        if line:
            paragraphs.append(line)
    return "\n\n".join(paragraphs).strip()


def _extract_pdf_text(raw: bytes) -> str:
    errors: List[str] = []
    try:
        from pypdf import PdfReader  # type: ignore
        reader = PdfReader(io.BytesIO(raw))
        text = "\n\n".join((page.extract_text() or "") for page in reader.pages).strip()
        if text:
            return text
    except Exception as exc:
        errors.append(f"pypdf: {exc}")

    try:
        import pdfplumber  # type: ignore
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            text = "\n\n".join((page.extract_text() or "") for page in pdf.pages).strip()
        if text:
            return text
    except Exception as exc:
        errors.append(f"pdfplumber: {exc}")

    raise ValueError("Could not extract text from this PDF. Install pypdf or pdfplumber, or use a selectable-text PDF.")


def _normalise_json_text(text: str) -> str:
    try:
        obj = json.loads(text)
        return json.dumps(obj, ensure_ascii=False, indent=2)
    except Exception:
        return text


def _extract_text_from_upload(name: str, raw: bytes) -> Tuple[str, Dict[str, Any]]:
    suffix = Path(name or "uploaded.txt").suffix.lower().lstrip(".")
    meta: Dict[str, Any] = {
        "file_name": name or "uploaded file",
        "file_size": len(raw or b""),
        "file_type": suffix or "unknown",
        "extraction": "plain text",
    }

    if suffix == "docx":
        text = _extract_docx_text(raw)
        meta["extraction"] = "DOCX text"
    elif suffix == "pdf":
        text = _extract_pdf_text(raw)
        meta["extraction"] = "PDF text"
    elif suffix == "json":
        text = _normalise_json_text(_decode_text_bytes(raw))
        meta["extraction"] = "JSON text"
    else:
        text = _decode_text_bytes(raw)
        meta["extraction"] = f"{suffix.upper() or 'plain'} text"

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{4,}", "\n\n\n", text).strip()
    meta["characters"] = len(text)
    meta["words"] = len(text.split())
    meta["utf8_size"] = len(text.encode("utf-8"))
    return text, meta


def _uploaded_signature(name: str, raw: bytes) -> str:
    h = hashlib.sha256(raw or b"").hexdigest()[:16]
    return f"{name}|{len(raw or b'')}|{h}"


def _clear_text_downstream() -> None:
    for key in [
        "text_method_df", "text_method_packages", "text_selected_method_key", "text_selected_package",
        "text_dna", "text_strand_rows", "text_noisy_dna", "text_decoded_text", "text_decode_error",
        "text_validation", "text_changed_positions", "text_clean_decoded_text", "text_word_validation_df",
        "text_decode_ran",
    ]:
        st.session_state.pop(key, None)


def _sync_uploaded_file_to_text_area(uploaded: Any) -> None:
    if uploaded is None:
        return

    raw = uploaded.getvalue()
    sig = _uploaded_signature(uploaded.name, raw)
    if st.session_state.get("text_last_upload_sig") == sig:
        return

    try:
        extracted_text, meta = _extract_text_from_upload(uploaded.name, raw)
    except Exception as exc:
        st.session_state["text_upload_error"] = str(exc)
        st.session_state["text_last_upload_sig"] = sig
        return

    st.session_state["text_input_area"] = extracted_text
    st.session_state["text_input_value"] = extracted_text
    st.session_state["text_upload_meta"] = meta
    st.session_state["text_upload_error"] = ""
    st.session_state["text_last_upload_sig"] = sig
    _clear_text_downstream()
    st.rerun()


def _current_input_text() -> str:
    return st.session_state.get("text_input_area", st.session_state.get("text_input_value", "")) or ""


def _word_tokens_for_validation(value: str) -> List[str]:
    """Word-level validation tokens. Punctuation is ignored; words/numbers/CJK chunks are compared."""
    return [
        tok.lower()
        for tok in re.findall(r"[A-Za-zÀ-ỹ0-9]+(?:[-'][A-Za-zÀ-ỹ0-9]+)?|[\u4e00-\u9fff]+", str(value or ""), flags=re.UNICODE)
    ]


def _word_level_validation(original: str, decoded: str) -> Tuple[Dict[str, Any], pd.DataFrame]:
    """
    Align original and decoded text at word level using Levenshtein dynamic programming.

    Returns metrics close to ASR/NLP word-error-rate style evaluation:
      - word accuracy = exact word matches / original words
      - WER = (substitutions + deletions + insertions) / original words
    """
    orig = _word_tokens_for_validation(original)
    dec = _word_tokens_for_validation(decoded)
    n, m = len(orig), len(dec)

    dp = [[0] * (m + 1) for _ in range(n + 1)]
    back = [[""] * (m + 1) for _ in range(n + 1)]

    for i in range(1, n + 1):
        dp[i][0] = i
        back[i][0] = "delete"
    for j in range(1, m + 1):
        dp[0][j] = j
        back[0][j] = "insert"

    for i in range(1, n + 1):
        for j in range(1, m + 1):
            if orig[i - 1] == dec[j - 1]:
                best = (dp[i - 1][j - 1], "match")
            else:
                best = (dp[i - 1][j - 1] + 1, "substitute")

            delete = (dp[i - 1][j] + 1, "delete")
            insert = (dp[i][j - 1] + 1, "insert")
            best = min([best, delete, insert], key=lambda x: x[0])
            dp[i][j], back[i][j] = best

    rows = []
    i, j = n, m
    while i > 0 or j > 0:
        op = back[i][j]
        if op in {"match", "substitute"}:
            rows.append({
                "Original position": i,
                "Decoded position": j,
                "Original word": orig[i - 1],
                "Decoded word": dec[j - 1],
                "Status": "Match" if op == "match" else "Substitution",
            })
            i -= 1
            j -= 1
        elif op == "delete":
            rows.append({
                "Original position": i,
                "Decoded position": "",
                "Original word": orig[i - 1],
                "Decoded word": "",
                "Status": "Deletion",
            })
            i -= 1
        else:
            rows.append({
                "Original position": "",
                "Decoded position": j,
                "Original word": "",
                "Decoded word": dec[j - 1],
                "Status": "Insertion",
            })
            j -= 1

    rows.reverse()
    df = pd.DataFrame(rows)

    if df.empty:
        matches = substitutions = deletions = insertions = 0
    else:
        counts = df["Status"].value_counts().to_dict()
        matches = int(counts.get("Match", 0))
        substitutions = int(counts.get("Substitution", 0))
        deletions = int(counts.get("Deletion", 0))
        insertions = int(counts.get("Insertion", 0))

    denom = max(n, 1)
    wer = (substitutions + deletions + insertions) / denom
    stats = {
        "original_words": n,
        "decoded_words": m,
        "exact_word_matches": matches,
        "word_substitutions": substitutions,
        "word_deletions": deletions,
        "word_insertions": insertions,
        "word_accuracy": matches / denom,
        "word_error_rate": wer,
        "word_error_percent": wer * 100.0,
    }
    return stats, df


def _make_codec(method_key: str, text: str, dense_vocab_size: int, sparse_valid_vocab_size: int, sparse_code_bits: int, zlib_level: int):
    if method_key == "A_RAW_UTF8":
        return UTF8RawTextCodec()
    if method_key == "B_ZLIB":
        return WholeZlibTextCodec(level=int(zlib_level))
    if method_key == "C_DENSE_TOKEN":
        return DenseFixedVocabTokenTextCodec.from_text(text, vocab_size=int(dense_vocab_size))
    if method_key == "D_SPARSE_SEMANTIC":
        return SparseSemanticTokenTextCodec.from_text(
            text,
            valid_vocab_size=int(sparse_valid_vocab_size),
            code_bits=int(sparse_code_bits),
        )
    raise ValueError(f"Unknown method: {method_key}")


def _codec_from_package(package: Dict[str, Any]):
    key = package.get("method_key")
    settings = package.get("settings", {}) or {}
    meta = package.get("meta", {}) or {}
    if key == "A_RAW_UTF8":
        return UTF8RawTextCodec()
    if key == "B_ZLIB":
        return WholeZlibTextCodec(level=int(settings.get("zlib_level", 9)))
    if key == "C_DENSE_TOKEN":
        vocab = meta.get("vocab", [])
        vocab_size = int(meta.get("vocab_size", settings.get("dense_vocab_size", 8192)))
        return DenseFixedVocabTokenTextCodec(vocab, vocab_size=vocab_size)
    if key == "D_SPARSE_SEMANTIC":
        return SparseSemanticTokenTextCodec.from_meta(meta)
    raise ValueError(f"Unknown selected method: {key}")


def _run_four_text_methods(text: str, dense_vocab_size: int, sparse_valid_vocab_size: int, sparse_code_bits: int, zlib_level: int) -> Tuple[pd.DataFrame, Dict[str, Dict[str, Any]]]:
    raw_nt = max(raw_utf8_dna_bases(text), 1)
    rows: List[Dict[str, Any]] = []
    packages: Dict[str, Dict[str, Any]] = {}

    for key in METHOD_ORDER:
        codec = _make_codec(key, text, dense_vocab_size, sparse_valid_vocab_size, sparse_code_bits, zlib_level)
        enc = codec.encode(text)
        clean_dec = codec.decode(enc.dna, enc.meta)
        dna = clean_dna(enc.dna)
        dna_len = len(dna)
        reduction = (1.0 - dna_len / raw_nt) * 100.0
        ratio = raw_nt / max(dna_len, 1)
        hp = homopolymer_stats(dna)

        row = {
            "Method": METHOD_LABELS[key],
            "Category": "No compression" if key == "A_RAW_UTF8" else "Compression",
            "DNA length (nt)": dna_len,
            "Compression ratio vs raw UTF-8 DNA": f"{ratio:.2f}×",
            "Size reduction vs raw UTF-8 DNA": f"{reduction:.1f}%",
            "GC content": f"{gc_content(dna):.3f}",
            "Longest HP": hp.get("longest", 0),
            "Clean decode OK": "Yes" if clean_dec.decode_ok else "No",
            "Clean similarity": f"{text_similarity(text, clean_dec.text):.4f}",
        }
        rows.append(row)

        packages[key] = {
            "method_key": key,
            "method_label": METHOD_LABELS[key],
            "method_short": METHOD_SHORT[key],
            "codec_name": enc.method,
            "dna": dna,
            "meta": enc.meta,
            "text_utf8_bytes": len(text.encode("utf-8")),
            "raw_utf8_dna_bases": raw_nt,
            "dna_bases": dna_len,
            "size_reduction_percent": reduction,
            "compression_ratio_vs_utf8_dna": ratio,
            "clean_decoded_text": clean_dec.text,
            "clean_decode_ok": clean_dec.decode_ok,
            "clean_similarity": text_similarity(text, clean_dec.text),
            "settings": {
                "dense_vocab_size": int(dense_vocab_size),
                "sparse_valid_vocab_size": int(sparse_valid_vocab_size),
                "sparse_code_bits": int(sparse_code_bits),
                "zlib_level": int(zlib_level),
            },
        }

    return pd.DataFrame(rows), packages



def _run_selected_text_method(
    method_key: str,
    text: str,
    dense_vocab_size: int,
    sparse_valid_vocab_size: int,
    sparse_code_bits: int,
    zlib_level: int,
) -> Tuple[pd.DataFrame, Dict[str, Dict[str, Any]]]:
    """Run only the user-selected text compression/encoding method."""
    raw_nt = max(raw_utf8_dna_bases(text), 1)
    codec = _make_codec(method_key, text, dense_vocab_size, sparse_valid_vocab_size, sparse_code_bits, zlib_level)
    enc = codec.encode(text)
    clean_dec = codec.decode(enc.dna, enc.meta)
    dna = clean_dna(enc.dna)
    dna_len = len(dna)
    reduction = (1.0 - dna_len / raw_nt) * 100.0
    ratio = raw_nt / max(dna_len, 1)
    hp = homopolymer_stats(dna)

    row = {
        "Method": METHOD_LABELS[method_key],
        "Category": "No compression" if method_key == "A_RAW_UTF8" else "Compression",
        "DNA length (nt)": dna_len,
        "Compression ratio vs raw UTF-8 DNA": f"{ratio:.2f}×",
        "Size reduction vs raw UTF-8 DNA": f"{reduction:.1f}%",
        "GC content": f"{gc_content(dna):.3f}",
        "Longest HP": hp.get("longest", 0),
        "Clean decode OK": "Yes" if clean_dec.decode_ok else "No",
        "Clean similarity": f"{text_similarity(text, clean_dec.text):.4f}",
    }
    package = {
        "method_key": method_key,
        "method_label": METHOD_LABELS[method_key],
        "method_short": METHOD_SHORT[method_key],
        "codec_name": enc.method,
        "dna": dna,
        "meta": enc.meta,
        "text_utf8_bytes": len(text.encode("utf-8")),
        "raw_utf8_dna_bases": raw_nt,
        "dna_bases": dna_len,
        "size_reduction_percent": reduction,
        "compression_ratio_vs_utf8_dna": ratio,
        "clean_decoded_text": clean_dec.text,
        "clean_decode_ok": clean_dec.decode_ok,
        "clean_similarity": text_similarity(text, clean_dec.text),
        "settings": {
            "dense_vocab_size": int(dense_vocab_size),
            "sparse_valid_vocab_size": int(sparse_valid_vocab_size),
            "sparse_code_bits": int(sparse_code_bits),
            "zlib_level": int(zlib_level),
        },
    }
    return pd.DataFrame([row]), {method_key: package}


def _select_package(method_key: str) -> None:
    packages = st.session_state.get("text_method_packages", {}) or {}
    pkg = packages.get(method_key)
    if not pkg:
        return
    st.session_state["text_selected_method_key"] = method_key
    st.session_state["text_selected_package"] = pkg
    st.session_state["text_dna"] = pkg.get("dna", "")
    st.session_state["text_clean_decoded_text"] = pkg.get("clean_decoded_text", "")
    for key in ["text_strand_rows", "text_noisy_dna", "text_decoded_text", "text_decode_error", "text_validation", "text_changed_positions", "text_word_validation_df", "text_decode_ran"]:
        st.session_state.pop(key, None)


def render_text_dna_storage_panel() -> None:
    with st.container(border=True):
        st.markdown("### 1. Input Text")
        col_input, col_file = st.columns([1.35, 0.65], gap="large")

        with col_file:
            uploaded = st.file_uploader("Upload document", type=SUPPORTED_TEXT_UPLOADS, key="text_upload_file")
            _sync_uploaded_file_to_text_area(uploaded)

            upload_meta = st.session_state.get("text_upload_meta", {}) or {}
            upload_error = st.session_state.get("text_upload_error", "")
            if upload_error:
                st.error(upload_error)
            elif upload_meta:
                st.success("Text extracted")
                st.caption(
                    f"{upload_meta.get('file_name', 'file')} · "
                    f"{fmt_bytes(int(upload_meta.get('file_size', 0)))} · "
                    f"{upload_meta.get('extraction', 'text')}"
                )

            if st.button("Clear text", key="clear_text_input", use_container_width=True):
                for key in ["text_input_area", "text_input_value", "text_upload_meta", "text_upload_error", "text_last_upload_sig"]:
                    st.session_state.pop(key, None)
                _clear_text_downstream()
                st.rerun()

        with col_input:
            text_value = st.text_area(
                "Text input",
                value=st.session_state.get("text_input_area", ""),
                height=240,
                key="text_input_area",
                placeholder="Paste text here, or upload TXT/MD/CSV/JSON/LOG/DOCX/PDF.",
            )
            st.session_state["text_input_value"] = text_value

        input_text = _current_input_text()
        input_bytes = input_text.encode("utf-8")
        lines = 0 if not input_text else input_text.count("\n") + 1
        toks = simple_tokenize(input_text)
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Input size", fmt_bytes(len(input_bytes)))
        m2.metric("Characters", f"{len(input_text):,}")
        m3.metric("Words", f"{len(input_text.split()):,}")
        m4.metric("Tokens", f"{len(toks):,}")
        st.caption(f"Lines: {lines:,} · Raw UTF-8 DNA baseline: {raw_utf8_dna_bases(input_text):,} nt")

    with st.container(border=True):
        st.markdown("### 2. Text Compression Methods")

        method_key = st.selectbox(
            "Choose one text method",
            options=METHOD_ORDER,
            format_func=lambda k: METHOD_LABELS.get(k, k),
            key="text_single_method_select",
        )

        st.caption(
            "Choose one method, then run it. Advanced parameters are hidden unless needed."
        )

        with st.expander("Initial / advanced settings", expanded=False):
            s1, s2, s3, s4 = st.columns(4)
            dense_vocab_size = s1.selectbox("Dense vocab", [2048, 4096, 8192], index=2, key="text_dense_vocab")
            sparse_valid_vocab_size = s2.selectbox("Sparse vocab", [1024, 2048, 4096], index=2, key="text_sparse_vocab")
            sparse_code_bits = s3.selectbox("Sparse code bits", [12, 13, 14], index=1, key="text_sparse_bits")
            zlib_level = s4.selectbox("zlib level", [1, 6, 9], index=2, key="text_zlib_level")

        if st.button("Run selected text method", key="run_selected_text_method", use_container_width=True):
            input_text = _current_input_text()
            if not input_text.encode("utf-8"):
                st.warning("Please paste text or upload a document first.")
            else:
                _clear_text_downstream()
                df, packages = _run_selected_text_method(
                    method_key,
                    input_text,
                    dense_vocab_size=int(dense_vocab_size),
                    sparse_valid_vocab_size=int(sparse_valid_vocab_size),
                    sparse_code_bits=int(sparse_code_bits),
                    zlib_level=int(zlib_level),
                )
                st.session_state["text_method_df"] = df
                st.session_state["text_method_packages"] = packages
                _select_package(method_key)
                st.rerun()

        df = st.session_state.get("text_method_df")
        packages = st.session_state.get("text_method_packages", {}) or {}
        if isinstance(df, pd.DataFrame) and not df.empty:
            st.dataframe(df, use_container_width=True, hide_index=True)
            _download_df("Download selected-method table", df, "text_selected_method_table.csv", key="download_text_selected_method_table")

            current = st.session_state.get("text_selected_method_key")
            if current in packages:
                st.success(f"Selected for DNA design: {METHOD_LABELS.get(current, current)}")

    with st.container(border=True):
        st.markdown("### 3. DNA Encoding Output")
        package = st.session_state.get("text_selected_package")
        dna = st.session_state.get("text_dna", "")
        if not isinstance(package, dict) or not dna:
            st.info("Run one selected text method first.")
        else:
            hp = homopolymer_stats(dna)
            x1, x2, x3, x4 = st.columns(4)
            x1.metric("Selected method", package.get("method_short", "—"))
            x2.metric("DNA length", f"{len(dna):,} nt")
            x3.metric("Reduction vs raw UTF-8 DNA", _metric_pct(float(package.get("size_reduction_percent", 0.0))))
            x4.metric("Longest HP", hp.get("longest", 0))
            y1, y2, y3 = st.columns(3)
            y1.metric("GC content", f"{gc_content(dna):.3f}")
            y2.metric("Clean similarity", f"{float(package.get('clean_similarity', 0.0)):.4f}")
            y3.metric("Codec", package.get("codec_name", "—"))
            st.text_area("DNA preview", _preview_seq(dna), height=DNA_PREVIEW_HEIGHT, key="text_dna_preview")
            _download_text("Download selected DNA", dna, "text_selected_method_dna.txt", key="download_step3_selected_dna")
            _download_json("Download selected method metadata", {k: v for k, v in package.items() if k != "dna"}, "text_selected_method_meta.json", key="download_step3_method_meta")

    with st.container(border=True):
        st.markdown("### 4. DNA Strand Design")
        dna = st.session_state.get("text_dna", "")
        package = st.session_state.get("text_selected_package", {}) or {}
        if not dna:
            st.info("Select a text method first.")
        else:
            d1, d2, d3 = st.columns(3)
            target_len = d1.number_input("Total strand length", min_value=80, max_value=250, value=125, step=1, key="text_total_len")
            index_len = d2.number_input("SI length", min_value=0, max_value=24, value=8, step=1, key="text_index_len")
            d3.metric("Text method", package.get("method_short", "—"))
            fbr = st.text_input("FBR", value=FBR_DEFAULT, key="text_fbr")
            rbr = st.text_input("RBR", value=RBR_DEFAULT, key="text_rbr")

            if st.button("Run Strand Design", key="run_text_strand_design", use_container_width=True):
                cfg = choose_auto_strand_design(
                    len(dna), len(clean_dna(fbr)), len(clean_dna(rbr)), int(index_len),
                    min_total_len=int(target_len), max_total_len=int(target_len),
                )
                rows = prepare_dna_strands(
                    dna,
                    fbr=clean_dna(fbr),
                    rbr=clean_dna(rbr),
                    index_len=int(index_len),
                    target_total_len=int(cfg["target_total_len"]),
                    add_filler=True,
                )
                for row in rows:
                    row["Type"] = "Prepared strand"
                    row["Text method"] = package.get("method_short", "—")
                st.session_state["text_strand_rows"] = rows

            rows = st.session_state.get("text_strand_rows", [])
            if rows:
                total_nt = sum(len(clean_dna(row.get("Full strand", ""))) for row in rows)
                z1, z2, z3 = st.columns(3)
                z1.metric("Prepared strands", len(rows))
                z2.metric("Total strand length", f"{total_nt:,} nt")
                z3.metric("Payload capacity", rows[0].get("Payload capacity", "—"))
                st.dataframe(_strand_summary(rows), use_container_width=True, hide_index=True)
                st.download_button(
                    "Download prepared strands",
                    strand_rows_to_csv(rows),
                    file_name="text_prepared_strands.csv",
                    mime="text/csv",
                    use_container_width=True,
                    key="download_step4_prepared_strands",
                )

    with st.container(border=True):
        st.markdown("### 5. Text Reconstruction")
        package = st.session_state.get("text_selected_package")
        dna = st.session_state.get("text_dna", "")
        if not isinstance(package, dict) or not dna:
            st.info("Select a text method first.")
        else:
            r1, r2 = st.columns(2)
            error_rate = float(r1.number_input("Substitution error rate", min_value=0.0, max_value=0.20, value=0.0, step=0.001, format="%.4f", key="text_sub_rate"))
            seed = int(r2.number_input("Random seed", min_value=1, max_value=999999, value=7, step=1, key="text_sub_seed"))

            if st.button("Decode selected method", key="run_text_method_decode", use_container_width=True):
                try:
                    codec = _codec_from_package(package)
                    if error_rate > 0:
                        noisy_dna, n_subs, changed_positions = add_substitution_errors(dna, error_rate=error_rate, seed=seed)
                    else:
                        noisy_dna, n_subs, changed_positions = dna, 0, []
                    dec = codec.decode(noisy_dna, package.get("meta", {}))
                    original = _current_input_text()
                    char_sim = text_similarity(original, dec.text)
                    word_stats, word_df = _word_level_validation(original, dec.text)

                    st.session_state["text_noisy_dna"] = noisy_dna
                    st.session_state["text_changed_positions"] = changed_positions
                    st.session_state["text_decoded_text"] = dec.text
                    st.session_state["text_word_validation_df"] = word_df
                    st.session_state["text_decode_error"] = ""
                    st.session_state["text_decode_ran"] = True
                    st.session_state["text_validation"] = {
                        "decode_ok": bool(dec.decode_ok),
                        "similarity": float(char_sim),
                        "exact_match": dec.text == original,
                        "substituted_bases": int(n_subs),
                        "actual_substitution_rate": n_subs / max(len(dna), 1),
                        **word_stats,
                    }
                except Exception as exc:
                    st.session_state["text_decode_error"] = str(exc)
                    st.session_state["text_decoded_text"] = ""
                    st.session_state["text_decode_ran"] = True

            if st.session_state.get("text_decode_error"):
                st.error(st.session_state["text_decode_error"])
            elif st.session_state.get("text_decode_ran"):
                st.success("Reconstruction finished. Check Step 6 for side-by-side validation.")
                validation = st.session_state.get("text_validation", {}) or {}
                r1, r2, r3, r4 = st.columns(4)
                r1.metric("Decode OK", "Yes" if validation.get("decode_ok") else "No")
                r2.metric("Word accuracy", f"{float(validation.get('word_accuracy', 0.0)):.4f}")
                r3.metric("Word error rate", f"{float(validation.get('word_error_rate', 0.0)):.4f}")
                r4.metric("Substituted bases", validation.get("substituted_bases", 0))

    with st.container(border=True):
        st.markdown("### 6. Validation & Downloads")
        package = st.session_state.get("text_selected_package")
        dna = st.session_state.get("text_dna", "")
        decoded_text = st.session_state.get("text_decoded_text", "")
        validation = st.session_state.get("text_validation", {}) or {}
        word_df = st.session_state.get("text_word_validation_df")
        if not isinstance(package, dict) or not dna:
            st.info("Run the previous steps first.")
        else:
            q1, q2, q3, q4 = st.columns(4)
            q1.metric("Chosen method", package.get("method_short", "—"))
            q2.metric("Original UTF-8", fmt_bytes(int(package.get("text_utf8_bytes", 0))))
            q3.metric("DNA length", f"{len(dna):,} nt")
            q4.metric("Reduction", _metric_pct(float(package.get("size_reduction_percent", 0.0))))

            if decoded_text or st.session_state.get("text_decode_ran"):
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Character similarity", f"{float(validation.get('similarity', 0.0)):.4f}")
                m2.metric("Word accuracy", f"{float(validation.get('word_accuracy', 0.0)):.4f}")
                m3.metric("Word error rate", f"{float(validation.get('word_error_rate', 0.0)):.4f}")
                m4.metric("Exact match", "Yes" if validation.get("exact_match") else "No")

                n1, n2, n3, n4 = st.columns(4)
                n1.metric("Exact word matches", f"{int(validation.get('exact_word_matches', 0)):,}")
                n2.metric("Substitutions", f"{int(validation.get('word_substitutions', 0)):,}")
                n3.metric("Deletions", f"{int(validation.get('word_deletions', 0)):,}")
                n4.metric("Insertions", f"{int(validation.get('word_insertions', 0)):,}")

                left, right = st.columns(2, gap="large")
                with left:
                    st.markdown("#### Original input text")
                    st.text_area("Original input text", _current_input_text(), height=320, key="validation_original_text", label_visibility="collapsed")
                with right:
                    st.markdown("#### Decoded text")
                    st.text_area("Decoded text", decoded_text, height=320, key="validation_decoded_text", label_visibility="collapsed")

                if isinstance(word_df, pd.DataFrame) and not word_df.empty:
                    status_filter = st.multiselect(
                        "Show word comparison rows",
                        options=["Match", "Substitution", "Deletion", "Insertion"],
                        default=["Substitution", "Deletion", "Insertion"],
                        key="word_validation_status_filter",
                    )
                    show_df = word_df[word_df["Status"].isin(status_filter)] if status_filter else word_df
                    st.dataframe(show_df.head(1000), use_container_width=True, hide_index=True)
                    _download_df("Download word-level validation CSV", word_df, "text_word_level_validation.csv", key="download_step6_word_validation")

                changed_positions = st.session_state.get("text_changed_positions", []) or []
                if changed_positions:
                    with st.expander("DNA substitution table", expanded=False):
                        sub_df = dna_substitution_table(dna, st.session_state.get("text_noisy_dna", ""), changed_positions)
                        st.dataframe(sub_df, use_container_width=True, hide_index=True)
                        _download_df("Download DNA substitution table", sub_df, "text_dna_substitutions.csv", key="download_step6_substitution_table")
            else:
                st.info("Run Step 5 to generate decoded text and word-level validation.")

            _download_text("Download original extracted text", _current_input_text(), "text_original_extracted.txt", key="download_step6_original_text")
            _download_text("Download selected DNA", dna, "text_selected_dna.txt", key="download_step6_selected_dna")
            if decoded_text:
                _download_text("Download decoded text", decoded_text, "text_decoded.txt", key="download_step6_decoded_text")
            _download_json("Download full selected package metadata", {k: v for k, v in package.items() if k != "dna"}, "text_method_package_meta.json", key="download_step6_full_meta")
