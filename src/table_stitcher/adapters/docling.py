"""
Docling adapter for table-stitcher.

Reads tables from a DoclingDocument and writes merged results back.
"""

import copy
import logging
import re
from typing import Any, Optional

import pandas as pd
from docling_core.types.doc import (
    DoclingDocument,
    TableCell,
    TableData,
)

from ..merger import (
    first_row_has_number,
    is_numeric_like_colnames,
    jaccard,
    normalize_col_name,
    tokenize,
)
from ..models import (
    LogicalTable,
    MultiPageConfig,
    TableMeta,
)

log = logging.getLogger(__name__)


# -------------------------------------------------------------------
# Cell-shape heuristics (used for both headerless detection and
# structural header-orphan detection — shared so the two checks stay
# consistent).
# -------------------------------------------------------------------

# Patterns a cell matches when it looks like data rather than a header.
_DATA_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"^\d+$",
        r"^\d+\.\d+$",
        r"^\d{1,2}/\d{1,2}",
        r"^\d{1,2}-\d{1,2}",
        r"^https?://",
        r"^[A-Z]+-\d+$",
        r"^\$[\d,]+",
        r"^[\d,]+\s*%$",
        r"^Row\s*\d+",
        r"^\d+\.\d+\.\d+",
        r"^[\d,]+\.\d+$",  # financial: "13,085.03"
        r"^[\d,]+$",  # grouped integer: "1,234,567"
        r"^\d+\.?\d*\s*\([\d,\s.]+\)",  # stat with range: "280 (176, 404)"
        r"^\d+\.?\d*\s*[xX×]\s*10",  # scientific: "7.0 x 10-7"
        r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}",  # ISO date: "2009-03-10"
        r"^[A-Z]{1,4}\d{3,}$",  # letter-digit identifier: "R200", "AB1234"
    ]
]

_AUTO_COLNAME_RE = re.compile(r"^(column|unnamed)[_:]?\s*\d+$", re.IGNORECASE)

# A cell is "header-shaped" when it's short, alphabetic-ish, and contains
# no data patterns. Used as the structural signal for orphan detection —
# no domain vocabulary involved.
_MAX_HEADER_CELL_LEN = 30


def _looks_like_data(cell: str) -> bool:
    s = str(cell).strip()
    if not s:
        return False
    return any(p.search(s) for p in _DATA_PATTERNS)


def _data_subshape(cell: str) -> Optional[str]:
    """
    Subcategory within "data-shaped". None if the cell isn't data-shaped.
    Lets us tell whether row 1 and the body share the same flavour of data —
    used to recover headers like ``[2020, 2021, 2022, 2023]`` whose cells
    individually match a data pattern but whose row uniformly contrasts
    with the body's shape.
    """
    s = str(cell).strip()
    if not s or not _looks_like_data(s):
        return None
    if re.match(r"^https?://", s, re.IGNORECASE):
        return "url"
    if s.startswith("$"):
        return "currency"
    if s.endswith("%"):
        return "percent"
    if re.match(r"^(\d{1,2}|\d{4})[/-]\d{1,2}", s):
        return "date_like"
    if re.match(r"^\d+$", s):
        return "bare_int"
    if re.match(r"^[\d,]+$", s):
        return "grouped_int"
    if re.match(r"^\d+\.\d+$", s) or re.match(r"^[\d,]+\.\d+$", s):
        return "float"
    return "other_data"


def _first_row_is_header_by_contrast(rows: list[list[str]]) -> bool:
    """
    True when row 1 is uniformly one data subshape but the body rows are
    consistently a different subshape — meaning row 1 is a column-axis label
    (years, ordinals) rather than data, even though its cells individually
    match data patterns.

    Universal structural rule: a header row is structurally distinct from
    the body. We only assert it when the contrast is unambiguous — row 1
    has one shape, body has a different one — to avoid promoting genuine
    data rows (e.g. lottery numbers, IDs) where row 1 and body share shape.
    """
    if len(rows) < 2:
        return False

    r1_cells = [str(c).strip() for c in rows[0] if str(c).strip()]
    if len(r1_cells) < 2:
        return False

    r1_shapes = {_data_subshape(c) for c in r1_cells}
    if None in r1_shapes or len(r1_shapes) != 1:
        return False
    r1_shape = next(iter(r1_shapes))

    body_shapes: list[Optional[str]] = []
    for row in rows[1:3]:
        for c in row:
            s = str(c).strip()
            if s:
                body_shapes.append(_data_subshape(s))
    if not body_shapes:
        return False

    different = sum(1 for s in body_shapes if s != r1_shape)
    return different / len(body_shapes) >= 0.6


def _shape_signature(cell: str) -> str:
    """
    Character-class signature of a cell: letters -> ``a``, digits -> ``9``,
    whitespace -> a single space, anything else kept verbatim; runs collapse.
    ``R200`` -> ``a9``, ``2009-03-10`` -> ``9-9-9``, ``Subject Number`` -> ``a a``.
    Case-folded so OCR case drift does not split a class.
    """
    out: list[str] = []
    for ch in str(cell).strip():
        if ch.isdigit():
            cls = "9"
        elif ch.isalpha():
            cls = "a"
        elif ch.isspace():
            cls = " "
        else:
            cls = ch
        if not out or out[-1] != cls:
            out.append(cls)
    return "".join(out)


def _signature_is_distinctive(sig: str) -> bool:
    """A signature carrying a digit or punctuation class, not just words."""
    return any(c not in ("a", " ") for c in sig)


def _column_majority_signature(cells: list[str]) -> Optional[str]:
    """Signature shared by more than half of the non-empty cells, else None."""
    sigs = [_shape_signature(c) for c in cells if str(c).strip()]
    if not sigs:
        return None
    best = max(set(sigs), key=sigs.count)
    return best if sigs.count(best) * 2 > len(sigs) else None


def _first_row_is_data_by_shape(rows: list[list[str]]) -> bool:
    """
    True when row 1 has the same cell shape as the body in every column it
    fills, and at least one of those shapes is distinctive (carries digits
    or punctuation). A header is structurally distinct from its body, so a
    row that mirrors the body column-for-column — identifier over
    identifiers, ISO date over ISO dates — is a data row whose header was
    lost to the page break, even though none of its cells matches a data
    pattern on its own.

    Pure-word tables (``Name | Status`` over ``Smith | Active``) have no
    distinctive column, so no claim is made and the row stays a header.
    """
    if len(rows) < 2:
        return False
    first = rows[0]
    body = rows[1:]
    compared = 0
    distinctive = False
    for j, cell in enumerate(first):
        s = str(cell).strip()
        if not s:
            continue
        col_sig = _column_majority_signature([r[j] for r in body if j < len(r)])
        if col_sig is None:
            continue
        sig = _shape_signature(s)
        if sig != col_sig:
            return False
        compared += 1
        distinctive = distinctive or _signature_is_distinctive(sig)
    return compared > 0 and distinctive


def _is_header_shaped_cell(cell: str) -> bool:
    """True if cell is plausibly a header cell — short, not data, not auto-label."""
    s = str(cell).strip()
    if not s:
        return True  # empty cells coexist with header cells
    if len(s) > _MAX_HEADER_CELL_LEN:
        return False
    if _AUTO_COLNAME_RE.match(s):
        return False
    if _looks_like_data(s):
        return False
    return True


def _detect_header_orphan(df: pd.DataFrame, is_headerless: bool, max_orphan_rows: int) -> bool:
    """
    Structural rule: a fragment is a header orphan when it's small,
    its first row was treated as a header (not promoted from data), and
    any data rows present look header-shaped too (no data patterns, short).

    Column names themselves are only screened for data patterns and
    auto-label form — NOT for length, because legitimate headers can be
    phrase-long (e.g. "Average annual revenue per customer"). Data rows,
    however, must be short AND non-data to qualify as header-shaped.

    No vocabulary is consulted — universal across domains and languages.
    """
    if is_headerless:
        return False
    if df.shape[0] > max_orphan_rows:
        return False

    cols = [str(c) for c in df.columns]
    # At least one meaningful column — not all empty / all auto-labels.
    meaningful = [c for c in cols if c.strip() and not _AUTO_COLNAME_RE.match(c)]
    if not meaningful:
        return False

    # Columns must not contain data patterns (numbers, currency, ranges)
    # — UNLESS the columns form a uniform data subshape (e.g. all years,
    # all ordinals), which indicates a column-axis header rather than data.
    if any(_looks_like_data(c) for c in cols):
        non_empty_cols = [c for c in cols if c.strip()]
        col_shapes = {_data_subshape(c) for c in non_empty_cols}
        if None in col_shapes or len(col_shapes) != 1 or len(non_empty_cols) < 2:
            return False

    # Data rows (if any) must be header-shaped: short, non-data, non-auto.
    # A long or data-shaped value in a data row means this fragment carries
    # real data, not just orphaned header content.
    for _, row in df.iterrows():
        if not all(_is_header_shaped_cell(v) for v in row.tolist()):
            return False

    return True


# -------------------------------------------------------------------
# Docling-specific helpers (bbox / provenance)
# -------------------------------------------------------------------


def _extract_y_bounds_from_prov(prov_list: list[Any]) -> Optional[tuple[float, float, str]]:
    """
    Extract vertical bounds from Docling provenance data.

    Returns: (y_min, y_max, coord_origin) or None if not available.
    """
    for p in prov_list:
        bbox = getattr(p, "bbox", None)
        if bbox is None:
            continue

        t = getattr(bbox, "t", None)
        b = getattr(bbox, "b", None)

        if t is not None and b is not None:
            coord_origin = getattr(bbox, "coord_origin", None)
            origin_str = str(coord_origin) if coord_origin else "BOTTOMLEFT"
            return (float(b), float(t), origin_str)

    return None


def _first_page_no(prov: Any) -> Optional[int]:
    """Resolved page number of the first prov entry carrying one, else None."""
    if prov is None:
        return None
    entries = prov if isinstance(prov, list) else [prov]
    for p in entries:
        page_no = getattr(p, "page_no", None)
        if page_no is not None:
            return page_no
    return None


def _resolve_page_height(prov_list: list[Any], doc: Any, fallback: float = 842.0) -> float:
    """
    Look up the actual page height for the first prov entry from the document.
    Falls back to A4 (842pt) only when the document does not expose a size.
    """
    pages = getattr(doc, "pages", None)
    if not pages:
        return fallback
    for p in prov_list:
        page_no = getattr(p, "page_no", None)
        if page_no is None:
            continue
        page_item = pages.get(page_no) if hasattr(pages, "get") else None
        size = getattr(page_item, "size", None) if page_item else None
        height = getattr(size, "height", None) if size else None
        if height:
            return float(height)
    return fallback


def _compute_vertical_positions(
    prov_list: list[Any],
    page_height: float = 842.0,
) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """
    Compute normalized vertical positions (0-1 scale, top=0, bottom=1).

    Caller should pass the actual page height for the page in question;
    the default of 842.0 (A4) is only a safety net for missing metadata.
    """
    bounds = _extract_y_bounds_from_prov(prov_list)
    if bounds is None:
        return None, None, None

    y_bottom, y_top, origin_str = bounds

    if "BOTTOMLEFT" in origin_str.upper():
        if y_top > page_height:
            page_height = max(y_top * 1.1, page_height)
        vert_top = 1.0 - (y_top / page_height)
        vert_bottom = 1.0 - (y_bottom / page_height)
    else:
        vert_top = y_top / page_height
        vert_bottom = y_bottom / page_height

    vert_top = max(0.0, min(1.0, vert_top))
    vert_bottom = max(0.0, min(1.0, vert_bottom))
    vert_center = (vert_top + vert_bottom) / 2.0

    return vert_center, vert_top, vert_bottom


# -------------------------------------------------------------------
# Grid-to-DataFrame conversion (Docling-specific)
# -------------------------------------------------------------------


def _grid_to_dataframe(table: Any, doc: Any) -> pd.DataFrame:
    """
    Convert Docling table grid to DataFrame with intelligent header detection.
    """
    if not hasattr(table, "data") or not table.data or not hasattr(table.data, "grid"):
        return table.export_to_dataframe(doc=doc)

    grid = table.data.grid
    if not grid:
        return pd.DataFrame()

    all_rows = []
    for row in grid:
        row_data = [getattr(cell, "text", str(cell)) if cell else "" for cell in row]
        all_rows.append(row_data)

    if not all_rows:
        return pd.DataFrame()

    real_content_rows = [r for r in all_rows if any(c.strip() for c in r)]

    if not real_content_rows:
        return pd.DataFrame(columns=[f"Column_{i}" for i in range(len(all_rows[0]))])

    first_row = real_content_rows[0]
    num_cols = len(first_row)

    # Determine if first row is header or data — uses module-level
    # _looks_like_data and _is_header_shaped_cell to stay consistent with
    # structural orphan detection below.
    has_data_values = any(_looks_like_data(c) for c in first_row)
    # A uniformly data-shaped row 1 contradicted by a different-shaped body
    # is a column-axis header (years, ordinals), not data.
    if has_data_values and _first_row_is_header_by_contrast(real_content_rows):
        has_data_values = False
    # The converse: no cell matches a data pattern, but row 1 mirrors the
    # body's cell shapes column-for-column (identifiers, ISO dates) — it is
    # a continuation data row, not a header.
    data_by_shape = not has_data_values and _first_row_is_data_by_shape(real_content_rows)
    has_url = any("http" in str(c).lower() for c in first_row)

    non_empty_vals = [str(c).strip().upper() for c in first_row if str(c).strip()]
    if len(non_empty_vals) >= 3:
        unique_vals = set(non_empty_vals)
        repetition_ratio = len(unique_vals) / len(non_empty_vals)
        has_repeated_values = repetition_ratio < 0.5
        placeholder_vals = {"DATA", "N/A", "NA", "NULL", "-", "0", "TBD", "NONE", "YES", "NO"}
        has_placeholders = len(unique_vals & placeholder_vals) > 0
    else:
        has_repeated_values = False
        has_placeholders = False

    # Real headers are typically short (≤30 chars); a majority of long cells
    # in the "header" row usually means we're looking at a data row whose
    # true header was eaten by the parser on this page.
    non_empty_cells = [str(c).strip() for c in first_row if str(c).strip()]
    long_cells = sum(1 for c in non_empty_cells if len(c) > 30)
    has_long_cells = bool(non_empty_cells) and long_cells / len(non_empty_cells) >= 0.5

    non_empty_count = sum(1 for v in first_row if v and v.strip())
    is_sparse = (non_empty_count < num_cols / 2) and (not first_row[0].strip())

    is_headerless = False

    if (
        has_data_values
        or data_by_shape
        or has_url
        or is_sparse
        or has_repeated_values
        or has_placeholders
        or has_long_cells
    ):
        is_headerless = True
        header = [f"Column_{i}" for i in range(num_cols)]

        if is_sparse and len(real_content_rows) > 1:
            pre_header_rows = [first_row]
            data_rows = real_content_rows[1:]
        else:
            pre_header_rows = []
            data_rows = real_content_rows
    else:
        is_headerless = False
        pre_header_rows = []
        header = first_row
        data_rows = real_content_rows[1:]

    clean_header = []
    for h in header:
        h_str = str(h).strip()
        if "." in h_str:
            parts = h_str.split(".")
            if len(parts) == 2 and parts[0] == parts[1]:
                h_str = parts[0]
        clean_header.append(h_str if h_str else f"Column_{len(clean_header)}")

    if data_rows:
        normalized_rows = []
        for row in data_rows:
            row_copy = list(row)
            while len(row_copy) < len(clean_header):
                row_copy.append("")
            normalized_rows.append(row_copy[: len(clean_header)])
        df = pd.DataFrame(normalized_rows, columns=clean_header)
    else:
        df = pd.DataFrame(columns=clean_header)

    df.attrs["pre_header_rows"] = pre_header_rows
    df.attrs["is_headerless"] = is_headerless
    first_content_grid_row = next(
        (
            row
            for row in grid
            if row and any(str(getattr(cell, "text", "") or "").strip() for cell in row if cell)
        ),
        [],
    )
    # An upstream header flag on a row we classified as data (every cell
    # data-shaped, or the row mirrors the body's shapes) must not be
    # re-emitted at injection.
    df.attrs["demoted_numeric_header"] = bool(
        is_headerless
        and non_empty_cells
        and (data_by_shape or all(_looks_like_data(cell) for cell in non_empty_cells))
        and any(getattr(cell, "column_header", False) for cell in first_content_grid_row if cell)
    )
    return df


# -------------------------------------------------------------------
# DataFrame → Docling TableData conversion
# -------------------------------------------------------------------


def _extract_original_header_rows(
    original_data: Optional[TableData],
) -> tuple[list[list[TableCell]], list[TableCell]]:
    """
    Extract header rows from the anchor table's original grid.

    Returns (header_grid_rows, flat_header_cells).
    If the original data has multi-row headers with rowspan/colspan,
    they are preserved exactly as-is.
    """
    if not original_data or not original_data.grid:
        return [], []

    header_rows: list[list[TableCell]] = []
    header_cells: list[TableCell] = []

    for row in original_data.grid:
        if row and any(getattr(c, "column_header", False) for c in row if c):
            header_rows.append(row)
            header_cells.extend(c for c in row if c)
        else:
            break  # first non-header row = end of header

    return header_rows, header_cells


def _index_member_rows(
    member_data: list[Optional[TableData]],
) -> dict[tuple, list[tuple[int, list[TableCell]]]]:
    """
    Index every member fragment's original grid rows by their expanded
    text-vector, for col_span reconstruction during injection.

    Docling repeats a spanning cell's text across each column it covers, so the
    text-vector of an original grid row equals the DataFrame row that
    ``_grid_to_dataframe`` produced for it (for any row the merger left
    untouched). Keying on that vector lets ``_dataframe_to_docling_data``
    recover the original col_span structure instead of flattening every cell to
    1x1 — which duplicates a spanning cell into every column it covered on a
    multi-page merge.

    All rows are indexed, including header rows: a satellite fragment's repeated
    header (e.g. a ``col_span=6`` banner) arrives in the merged DataFrame as a
    body row, and must match its original spanning cell rather than duplicate
    across the value columns. (The anchor's own header rows are reconstructed
    separately and never looked up here.) Values are buckets because a row can
    legitimately repeat; identical text-vectors imply identical span structure,
    but NOT identical geometry — re-emitted cells carry their source bbox, so
    occurrences are not interchangeable. Buckets are filled in fragment (page)
    order and popped FIFO, which aligns the k-th DataFrame occurrence with the
    k-th source occurrence because the merged DataFrame preserves fragment
    concatenation order.

    Bucket entries are ``(fragment_idx, row)`` pairs so the re-emitted row's
    page association can be recorded (``fragment_idx`` indexes ``member_data``).
    """
    index: dict[tuple, list[tuple[int, list[TableCell]]]] = {}
    for frag_idx, data in enumerate(member_data):
        if not data or not data.grid:
            continue
        for row in data.grid:
            if not row:
                continue
            key = tuple((getattr(c, "text", "") or "") if c else "" for c in row)
            index.setdefault(key, []).append((frag_idx, row))
    return index


def _reemit_body_row(
    orig_row: list[TableCell], table_row_idx: int, has_row_headers: bool
) -> tuple[list[TableCell], list[TableCell]]:
    """
    Re-emit an original grid body row at a new row offset, preserving col_span
    and the source cell's bbox (page-local coordinates; see the merged table's
    prov for page association).

    Returns ``(grid_row, distinct_cells)`` where ``grid_row`` repeats each
    spanning cell across the columns it covers (Docling grid convention) and
    ``distinct_cells`` lists each origin cell once (for ``table_cells``).

    row_span is intentionally clamped to 1: the merged DataFrame represents one
    logical row per grid row, so a multi-row body span cannot be expressed
    without desynchronizing the rebuilt grid. (Body row_spans are rare; col_span
    is the case that corrupts multi-page merges.)
    """
    grid_row: list[Optional[TableCell]] = []
    distinct: list[TableCell] = []
    for c_idx, cell in enumerate(orig_row):
        if cell is None:
            grid_row.append(None)
            continue
        start_col = getattr(cell, "start_col_offset_idx", c_idx)
        if start_col == c_idx:
            col_span = getattr(cell, "col_span", 1) or 1
            new_cell = TableCell(
                text=getattr(cell, "text", "") or "",
                bbox=getattr(cell, "bbox", None),
                row_span=1,
                col_span=col_span,
                column_header=False,
                row_header=(c_idx == 0 and has_row_headers)
                or bool(getattr(cell, "row_header", False)),
                start_row_offset_idx=table_row_idx,
                end_row_offset_idx=table_row_idx + 1,
                start_col_offset_idx=c_idx,
                end_col_offset_idx=c_idx + col_span,
            )
            distinct.append(new_cell)
            grid_row.append(new_cell)
        else:
            # Continuation column of a span originating to the left: repeat the
            # same cell object, which was already appended at ``start_col``.
            grid_row.append(grid_row[start_col] if start_col < len(grid_row) else None)
    return grid_row, distinct


# Jaccard threshold for recognizing a body row as a reprinted continuation
# header. Combined with Docling's column_header flag — both must hold — so it
# stays conservative. Matches the merger's header_sim_strict default; the
# punctuation-agnostic tokenizer makes it tolerant of per-cell OCR drift such
# as "(S$)" vs "($$)".
_REPEATED_HEADER_SIM = 0.6


_VALUE_TOKEN_RE = re.compile(r"[^\W_]+")


def _row_token_set(cells: list[TableCell]) -> set:
    """Union of tokenized cell text for a grid row (duplicate span cells fold in)."""
    toks: set = set()
    for c in cells:
        if c:
            toks |= tokenize(getattr(c, "text", "") or "")
    return toks


def _row_value_tokens(cells: list[TableCell]) -> set:
    """
    Digit-bearing tokens of a grid row (``4087``, ``11/15/2023`` -> ``11``,
    ``15``, ``2023``; ``1G1PC5SB3E7444398``). ``tokenize`` drops digits, which
    is right for header vocabulary but blind to the values that tell one
    record from the next.
    """
    vals: set = set()
    for c in cells:
        if c:
            text = str(getattr(c, "text", "") or "").lower()
            vals |= {t for t in _VALUE_TOKEN_RE.findall(text) if any(ch.isdigit() for ch in t)}
    return vals


def _header_signature(cells: list[TableCell]) -> tuple[set, set]:
    """``(word_tokens, value_tokens)`` of a header-block row."""
    return _row_token_set(cells), _row_value_tokens(cells)


def _is_reprinted_header(orig_row: list[TableCell], header_sigs: list[tuple[set, set]]) -> bool:
    """True if ``orig_row`` is a reprinted continuation header to drop from the body.

    Docling reprints the column header at the top of each continuation page; on
    a multi-row header those rows survive the merge as bogus data rows. They are
    dropped only when ALL signals agree: Docling flagged the row
    ``column_header``, its word tokens are a fuzzy match for one of the
    reconstructed header-block rows, AND it introduces no value token (a
    digit-bearing token) that the matched header row lacks. The flag alone is
    unreliable — Docling over-flags rowspan/continuation *data* rows as
    headers. The word match alone is blind to digits, so block-style records
    that repeat their labels on every record (``Stock No 4087`` / ``Stock No
    4088``) look identical to it. A reprinted header reprints its values too;
    a row whose values differ from the header row's is a record.
    """
    if not any(getattr(c, "column_header", False) for c in orig_row if c):
        return False
    toks = _row_token_set(orig_row)
    if not toks:
        return False
    vals = _row_value_tokens(orig_row)
    return any(
        jaccard(toks, words) >= _REPEATED_HEADER_SIM and vals <= values
        for words, values in header_sigs
    )


def _dataframe_to_docling_data(
    df: pd.DataFrame,
    original_data: Optional[TableData] = None,
    member_data: Optional[list[Optional[TableData]]] = None,
    member_pages: Optional[list[Optional[int]]] = None,
    row_pages_out: Optional[dict[int, int]] = None,
    demoted_numeric_header: bool = False,
) -> TableData:
    """
    Converts a pandas DataFrame back into Docling's TableData structure.

    When ``original_data`` is provided and contains multi-row header rows
    (cells with ``column_header=True``, rowspan, colspan), those header rows
    are preserved exactly.  Only the data rows are rebuilt from the DataFrame.
    This prevents the lossy roundtrip that would flatten complex headers into
    simple 1x1 cells.

    When ``member_data`` (the original ``TableData`` of every fragment in the
    logical table) is provided, body rows the merger left untouched are
    re-emitted from their original grid cells, preserving col_span. Rows the
    merger transformed (stitched continuations, folded overflow) fall back to a
    flat 1x1 rebuild from the DataFrame.

    When ``row_pages_out`` is provided (with ``member_pages`` aligned
    index-for-index with ``member_data``), it is filled with the page
    association for rows that carry geometry: grid row index -> resolved
    page_no. Header rows reused from the anchor map to the anchor's page
    (``member_pages[0]``); re-emitted body rows map to their source fragment's
    page; flat-rebuilt rows get no entry (see ``LogicalTable.row_pages``).
    """
    if df.empty and not demoted_numeric_header:
        cols = list(df.columns) if len(df.columns) > 0 else ["Column_0"]
        header_cells = []
        for j, col_name in enumerate(cols):
            cell = TableCell(
                text=str(col_name) if col_name is not None else "",
                row_span=1,
                col_span=1,
                column_header=True,
                row_header=False,
                start_row_offset_idx=0,
                end_row_offset_idx=1,
                start_col_offset_idx=j,
                end_col_offset_idx=j + 1,
            )
            header_cells.append(cell)
        return TableData(
            num_rows=1,
            num_cols=len(cols),
            table_cells=header_cells,
            grid=[header_cells],
        )

    # --- Try to reuse original header rows (preserves rowspan/colspan) ---
    # When extraction classified the anchor as headerless, an upstream reader
    # merely misflagged its first data row as a header. Do not preserve that
    # flag or synthesize generic DataFrame-column headers during injection.
    if demoted_numeric_header:
        orig_header_rows, orig_header_cells = [], []
    else:
        orig_header_rows, orig_header_cells = _extract_original_header_rows(original_data)

    num_cols = len(df.columns)

    if demoted_numeric_header:
        num_header_rows = 0
        grid = []
        table_cells = []
    elif orig_header_rows:
        # Use original header rows as-is
        num_header_rows = len(orig_header_rows)
        grid: list[list[TableCell]] = list(orig_header_rows)
        table_cells: list[TableCell] = list(orig_header_cells)
        # Reused header cells keep the anchor's geometry, so they map to the
        # anchor's page (member_pages[0] — the anchor is always members[0]).
        if row_pages_out is not None and member_pages:
            anchor_page = member_pages[0]
            if anchor_page is not None:
                for h_idx in range(num_header_rows):
                    row_pages_out[h_idx] = anchor_page
    else:
        # Fall back to building flat 1x1 header from DataFrame columns
        num_header_rows = 1
        grid = []
        table_cells = []

        header_row_cells = []
        for j, col_name in enumerate(df.columns):
            cell = TableCell(
                text=str(col_name) if col_name is not None else "",
                row_span=1,
                col_span=1,
                column_header=True,
                row_header=False,
                start_row_offset_idx=0,
                end_row_offset_idx=1,
                start_col_offset_idx=j,
                end_col_offset_idx=j + 1,
            )
            header_row_cells.append(cell)
            table_cells.append(cell)

        grid.append(header_row_cells)

    # --- Detect row_header styling from original data ---
    has_row_headers = False
    if original_data and original_data.grid:
        for row in original_data.grid[num_header_rows:]:
            if row and len(row) > 0 and row[0]:
                if getattr(row[0], "row_header", False):
                    has_row_headers = True
                    break

    # --- Build data rows from merged DataFrame ---
    # Index member fragments' original body rows so spanning cells survive the
    # round-trip (see _index_member_rows).
    body_index = _index_member_rows(member_data) if member_data else {}
    # Tokenized signatures of the reconstructed header block, for dropping
    # reprinted continuation headers (see _is_reprinted_header).
    header_sigs = [sig for sig in (_header_signature(h) for h in orig_header_rows) if sig[0]]

    emitted = 0
    for _, row in df.iterrows():
        table_row_idx = num_header_rows + emitted
        row_vals = ["" if (pd.isna(v) or v is None) else str(v) for v in row]

        # Re-emit untouched rows from their original grid cells (preserves
        # col_span); only matches when widths align, so coincidentally-equal
        # adjacent values are never fused.
        bucket = body_index.get(tuple(row_vals))
        if bucket:
            frag_idx, orig_row = bucket.pop(0)
            if header_sigs and _is_reprinted_header(orig_row, header_sigs):
                # Reprinted header from a continuation page — already present as
                # the header block; drop it instead of duplicating into the body.
                log.debug("Dropped reprinted continuation header row from merged body.")
                continue
            grid_row, distinct = _reemit_body_row(orig_row, table_row_idx, has_row_headers)
            grid.append(grid_row)
            table_cells.extend(distinct)
            if row_pages_out is not None and member_pages:
                page = member_pages[frag_idx] if frag_idx < len(member_pages) else None
                if page is not None:
                    row_pages_out[table_row_idx] = page
            emitted += 1
            continue

        grid_row: list[TableCell] = []
        for j, text_val in enumerate(row_vals):
            row_header = j == 0 and has_row_headers

            cell = TableCell(
                text=text_val,
                row_span=1,
                col_span=1,
                column_header=False,
                row_header=row_header,
                start_row_offset_idx=table_row_idx,
                end_row_offset_idx=table_row_idx + 1,
                start_col_offset_idx=j,
                end_col_offset_idx=j + 1,
            )
            grid_row.append(cell)
            table_cells.append(cell)

        grid.append(grid_row)
        emitted += 1

    num_total_rows = num_header_rows + emitted

    return TableData(num_rows=num_total_rows, num_cols=num_cols, table_cells=table_cells, grid=grid)


# -------------------------------------------------------------------
# Reference pointer helper
# -------------------------------------------------------------------


def _get_ref_pointer(ref_obj: Any) -> str:
    """Safely extract the string pointer (e.g., '#/tables/1') from a Ref object."""
    if hasattr(ref_obj, "ref"):
        return ref_obj.ref

    if hasattr(ref_obj, "model_dump"):
        data = ref_obj.model_dump(by_alias=True)
        return data.get("$ref", "")

    if isinstance(ref_obj, dict):
        return ref_obj.get("$ref", "")

    return ""


# -------------------------------------------------------------------
# DoclingAdapter
# -------------------------------------------------------------------


# -------------------------------------------------------------------
# Intervening-content detection (reading-order furniture filtering)
#
# Philosophy: a table split across a page break has nothing but page
# furniture (running headers/footers, page numbers) between its fragments.
# If *substantive* body content — a heading, paragraph, list item, or real
# figure — sits between two fragments in reading order, they are separate
# tables that merely share a column schema. These helpers classify the body
# nodes between consecutive tables so the merger can refuse such merges.
# -------------------------------------------------------------------

# Only a structural section boundary reliably means "these are separate
# tables." Plain prose, list items, captions, footnotes and figures all turn
# up *between* fragments of genuine continuations on real-world PDFs (cell text
# extracted as body nodes, interleaved multi-column reading order, repeated
# legends), so blocking on them regresses legitimate merges. A new heading
# between two tables, by contrast, is a clean separator.
_BLOCKING_LABELS = {"section_header", "title"}

_CONTINUATION_RE = re.compile(r"\bcont(?:inued|inuation|'?d|\.)?\b", re.IGNORECASE)


def _label_str(item: Any) -> str:
    """Normalize a docling item label (enum or str) to a lowercase string."""
    lab = getattr(item, "label", None)
    return str(getattr(lab, "value", lab) or "").lower()


def _norm_text(item: Any) -> str:
    """Whitespace-collapsed lowercase text of an item."""
    return " ".join(str(getattr(item, "text", "") or "").split()).lower()


def _flatten_body_refs(doc: Any) -> list[str]:
    """Return body reference pointers in reading order (DFS through groups)."""
    seq: list[str] = []
    groups = getattr(doc, "groups", []) or []
    seen_groups: set[int] = set()

    def walk(node: Any) -> None:
        children = getattr(node, "children", None) or []
        for child in children:
            ref = _get_ref_pointer(child)
            if not ref:
                continue
            if ref.startswith("#/groups/"):
                try:
                    gi = int(ref.split("/")[-1])
                except ValueError:
                    continue
                # Guard against malformed self-referential group cycles.
                if gi in seen_groups or not (0 <= gi < len(groups)):
                    continue
                seen_groups.add(gi)
                walk(groups[gi])
            else:
                seq.append(ref)

    body = getattr(doc, "body", None)
    if body is not None:
        walk(body)
    return seq


def _resolve_ref(doc: Any, ref: str) -> Optional[Any]:
    """Resolve a ``#/kind/N`` pointer to its item, or None."""
    try:
        _, kind, n_str = ref.split("/")
        n = int(n_str)
    except (ValueError, AttributeError):
        return None
    coll = {
        "texts": getattr(doc, "texts", None),
        "tables": getattr(doc, "tables", None),
        "pictures": getattr(doc, "pictures", None),
    }.get(kind)
    if not coll or n >= len(coll):
        return None
    return coll[n]


_NUMBER_RE = re.compile(r"\d+")
# A number standing alone at the start or end of a heading: where a page number prints.
_EDGE_NUMBER_RE = re.compile(r"^\d+(?=\s)|(?<=\s)\d+$")


def _same_numbers(text: str, page: Any, other: str, other_page: Any) -> bool:
    """
    True when two headings state the same numbers, page numbers set aside.

    ``tokenize`` drops digits, so ``Q3 FY25 results`` and ``Q4 FY25 results``
    share every token; their numbers are what tells them apart. A number that
    stands alone at either end and equals the page it prints on is a page
    number: it differs on every page of one running header.
    """

    def without_page(t: str, p: Any) -> str:
        return _EDGE_NUMBER_RE.sub(lambda m: "" if m.group() == str(p) else m.group(), t)

    return _NUMBER_RE.findall(text) == _NUMBER_RE.findall(other) or _NUMBER_RE.findall(
        without_page(text, page)
    ) == _NUMBER_RE.findall(without_page(other, other_page))


def _detect_running_furniture(doc: Any, cfg: MultiPageConfig) -> set[str]:
    """
    Identify headings that are actually running headers, not section boundaries.

    Only headings (``_BLOCKING_LABELS``) can block a merge, so only headings
    need to be exempted. A heading is a running header when near-identical text
    appears on a *different* page — e.g. a repeated ``Summary of benefits``
    banner above every page of a multi-page table, or a journal name that one
    page labels ``page_header`` and another mislabels ``section_header`` (the
    parser inconsistency this protects against).

    Similarity uses symmetric Jaccard with a high threshold (near-duplicate).
    A real, unique heading such as ``38e - Trip postponement`` has no
    near-duplicate on another page, so it correctly stays a blocker — unlike a
    looser containment metric, which a short subset string (a TOC entry, say)
    would spuriously satisfy.

    The numbers must agree too (``_same_numbers``): ``Q3 FY25 results`` and
    ``Q4 FY25 results`` head two tables, they are not one running header.
    """
    texts = getattr(doc, "texts", []) or []
    # (ref, tokens, page, label) for every text node — the comparison pool.
    nodes: list[tuple[str, set, Any, str, str]] = []
    for i, item in enumerate(texts):
        prov = getattr(item, "prov", None) or []
        page = getattr(prov[0], "page_no", None) if prov else None
        text = _norm_text(item)
        nodes.append((f"#/texts/{i}", tokenize(text), page, _label_str(item), text))

    furniture: set[str] = set()
    for ref, toks, page, label, text in nodes:
        if label not in _BLOCKING_LABELS or not toks or page is None:
            continue
        for ref2, toks2, page2, _, text2 in nodes:
            if ref2 == ref or page2 is None or page2 == page or not toks2:
                continue
            if jaccard(toks, toks2) >= 0.8 and _same_numbers(text, page, text2, page2):
                furniture.add(ref)
                break
    return furniture


def _ref_is_blocking(doc: Any, ref: str, furniture: set[str], cfg: MultiPageConfig) -> bool:
    """Whether a body node between two tables marks a real table boundary.

    Only a non-furniture section heading qualifies (see ``_BLOCKING_LABELS``).
    Figures, list items and plain paragraphs are deliberately ignored: on real
    PDFs they routinely appear between fragments of a single continued table.
    """
    if ref in furniture or not ref.startswith("#/texts/"):
        return False
    item = _resolve_ref(doc, ref)
    if item is None:
        return False
    if _label_str(item) not in _BLOCKING_LABELS:
        return False
    text = str(getattr(item, "text", "") or "")
    if not text.strip():
        return False
    # A "(continued)" heading marks a continuation, not a new table.
    if _CONTINUATION_RE.search(text):
        return False
    return True


def _compute_content_before(doc: Any, cfg: MultiPageConfig) -> dict[int, bool]:
    """
    For each table (keyed by docling index), whether substantive body content
    separates it from the previous table in reading order. Tables absent from
    the body reading order (orphans) are omitted, disabling the guard for them.
    """
    seq = _flatten_body_refs(doc)
    if not seq:
        return {}
    furniture = _detect_running_furniture(doc, cfg)

    result: dict[int, bool] = {}
    prev_table_seen = False
    blocking_seen = False
    for ref in seq:
        if ref.startswith("#/tables/"):
            try:
                t_idx = int(ref.split("/")[-1])
            except ValueError:
                continue
            result[t_idx] = prev_table_seen and blocking_seen
            prev_table_seen = True
            blocking_seen = False
        elif not blocking_seen and _ref_is_blocking(doc, ref, furniture, cfg):
            blocking_seen = True
    return result


class DoclingAdapter:
    """
    Table-stitcher adapter for Docling (docling-core).

    Reads tables from a ``DoclingDocument`` and writes merged results back.
    """

    def extract(self, doc: DoclingDocument, cfg: MultiPageConfig) -> list[TableMeta]:
        """Extract metadata from all tables in a DoclingDocument."""
        tables_meta: list[TableMeta] = []
        total = len(doc.tables)
        skipped = 0

        # Reading-order map: which tables have substantive body content before
        # them (used by the merger's intervening-content guard). Computed once.
        content_before_map: dict[int, bool] = {}
        if cfg.block_on_intervening_content:
            try:
                content_before_map = _compute_content_before(doc, cfg)
            except Exception as e:  # never let the guard break extraction
                log.warning(f"Intervening-content detection failed: {e}")

        for idx, table in enumerate(doc.tables):
            try:
                df = _grid_to_dataframe(table, doc)
            except Exception as e:
                log.warning(
                    f"Skipping table {idx}/{total}: extraction failed ({e}). "
                    "Original table will be preserved unchanged."
                )
                skipped += 1
                continue

            continuation_content = []
            pre_header_rows = df.attrs.get("pre_header_rows", [])
            is_headerless = df.attrs.get("is_headerless", False)
            demoted_numeric_header = df.attrs.get("demoted_numeric_header", False)

            if pre_header_rows:
                for row in pre_header_rows:
                    non_empty = [(i, v) for i, v in enumerate(row) if v and v.strip()]
                    for col_idx, val in non_empty:
                        continuation_content.append({"col_idx": col_idx, "value": val})

            prov = getattr(table, "prov", None) or []
            pages = sorted({p.page_no for p in prov}) if prov else []
            start_page = pages[0] if pages else None

            header_tokens: set[str] = set()
            for col in df.columns:
                header_tokens |= tokenize(normalize_col_name(col))

            first_row_tokens: set[str] = set()
            if df.shape[0] > 0:
                row_text = " ".join(str(x) for x in df.iloc[0].tolist())
                first_row_tokens = tokenize(row_text)

            vert_center, vert_top, vert_bottom = None, None, None
            if cfg.use_layout_hint and prov:
                page_height = _resolve_page_height(prov, doc)
                vert_center, vert_top, vert_bottom = _compute_vertical_positions(
                    prov, page_height=page_height
                )

            raw_columns = [str(c) for c in df.columns]
            numeric_like_cols = is_numeric_like_colnames(raw_columns)

            is_header_orphan = _detect_header_orphan(df, is_headerless, cfg.max_orphan_rows)

            is_data_orphan = (
                df.shape[0] > 0
                and df.shape[0] <= cfg.max_data_orphan_rows
                and first_row_has_number(df)
            )

            tables_meta.append(
                TableMeta(
                    idx=idx,
                    df=df,
                    start_page=start_page,
                    pages=pages,
                    width=df.shape[1],
                    header_tokens=header_tokens,
                    first_row_tokens=first_row_tokens,
                    raw_columns=raw_columns,
                    vert_center=vert_center,
                    vert_top=vert_top,
                    vert_bottom=vert_bottom,
                    is_header_orphan=is_header_orphan,
                    is_data_orphan=is_data_orphan,
                    numeric_like_cols=numeric_like_cols,
                    row_count=df.shape[0],
                    continuation_content=continuation_content,
                    is_headerless=is_headerless,
                    content_before=content_before_map.get(idx),
                    demoted_numeric_header=demoted_numeric_header,
                )
            )

        if skipped:
            log.warning(
                f"Extracted {len(tables_meta)}/{total} tables "
                f"({skipped} skipped — originals preserved)"
            )

        return tables_meta

    def inject(self, doc: DoclingDocument, logical_tables: list[LogicalTable]) -> DoclingDocument:
        """
        Modify the DoclingDocument in-place with merged table data.

        Only modifies tables that were actually merged (multiple fragments).
        Single-page tables retain their original Docling structure.
        If injection fails, fields modified by this adapter are restored before
        the exception is re-raised so callers using ``raise_on_error=False`` do
        not receive a half-stitched document.
        """
        log.info("Starting DoclingDocument injection...")

        refs_to_remove: set[str] = set()
        table_snapshots = {
            idx: {
                "data": getattr(table, "data", None),
                "prov": copy.copy(getattr(table, "prov", None)),
            }
            for idx, table in enumerate(doc.tables)
        }
        body_children_snapshot = (
            list(doc.body.children)
            if getattr(doc, "body", None) is not None and hasattr(doc.body, "children")
            else None
        )
        group_children_snapshots = {
            idx: list(group.children)
            for idx, group in enumerate(getattr(doc, "groups", []) or [])
            if hasattr(group, "children")
        }

        def restore_snapshots():
            for idx, snap in table_snapshots.items():
                if idx >= len(doc.tables):
                    continue
                doc.tables[idx].data = snap["data"]
                doc.tables[idx].prov = copy.copy(snap["prov"])

            if body_children_snapshot is not None:
                doc.body.children = list(body_children_snapshot)

            for idx, children in group_children_snapshots.items():
                groups = getattr(doc, "groups", []) or []
                if idx < len(groups) and hasattr(groups[idx], "children"):
                    groups[idx].children = list(children)

        try:
            for lt in logical_tables:
                if not lt.members:
                    continue

                if len(lt.members) == 1:
                    log.debug(
                        f"Skipping single-table {lt.members[0]} - preserving original structure"
                    )
                    continue

                anchor_idx = lt.members[0]
                anchor_table = doc.tables[anchor_idx]

                log.info(
                    f"Injecting Logical Table {lt.logical_index} into Anchor Table {anchor_idx} "
                    f"(merged from {len(lt.members)} fragments)"
                )

                original_data = getattr(anchor_table, "data", None)

                # Original TableData of every fragment, captured in
                # table_snapshots before any mutation, so injection can recover
                # each untouched body row's col_span (see
                # _index_member_body_rows).
                member_data = [
                    table_snapshots[m]["data"] for m in lt.members if m in table_snapshots
                ]
                # Page per fragment, same filter as member_data so indices stay
                # aligned. Feeds LogicalTable.row_pages: resolved page_no rather
                # than a prov index, so the map survives downstream prov
                # manipulation by consumers.
                member_pages = [
                    _first_page_no(table_snapshots[m]["prov"])
                    for m in lt.members
                    if m in table_snapshots
                ]

                row_pages: dict[int, int] = {}
                anchor_table.data = _dataframe_to_docling_data(
                    lt.df,
                    original_data=original_data,
                    member_data=member_data,
                    member_pages=member_pages,
                    row_pages_out=row_pages,
                    demoted_numeric_header=lt.demoted_numeric_header,
                )
                lt.row_pages = row_pages

                for satellite_idx in lt.members[1:]:
                    satellite_table = doc.tables[satellite_idx]

                    if satellite_table.prov:
                        if anchor_table.prov is None:
                            anchor_table.prov = []

                        if isinstance(satellite_table.prov, list):
                            if isinstance(anchor_table.prov, list):
                                anchor_table.prov.extend(satellite_table.prov)
                            else:
                                anchor_table.prov = [anchor_table.prov] + satellite_table.prov
                        else:
                            if isinstance(anchor_table.prov, list):
                                anchor_table.prov.append(satellite_table.prov)
                            else:
                                anchor_table.prov = [anchor_table.prov, satellite_table.prov]

                    refs_to_remove.add(satellite_table.self_ref)

                    # Clear the satellite in place so downstream code iterating
                    # doc.tables directly doesn't see stale fragment content.
                    # We don't pop the entry because self_refs are position-based
                    # (`#/tables/N` = list index N) — removing an element would
                    # shift every subsequent self_ref and body reference. The
                    # satellite becomes an empty shell, still present but
                    # without data or prov.
                    satellite_table.data = TableData(
                        num_rows=0, num_cols=0, table_cells=[], grid=[]
                    )
                    satellite_table.prov = []

            # Prune satellite references from body hierarchy
            removed_count = 0

            def traverse_and_prune(group_node: Any):
                nonlocal removed_count
                if not hasattr(group_node, "children"):
                    return

                new_children = []
                for child_ref in group_node.children:
                    ptr = _get_ref_pointer(child_ref)

                    if not ptr:
                        new_children.append(child_ref)
                        continue

                    if ptr in refs_to_remove:
                        removed_count += 1
                        continue

                    new_children.append(child_ref)

                    if ptr.startswith("#/groups/"):
                        try:
                            group_idx = int(ptr.split("/")[-1])
                            if group_idx < len(doc.groups):
                                traverse_and_prune(doc.groups[group_idx])
                        except (ValueError, IndexError):
                            pass

                group_node.children = new_children

            if doc.body:
                traverse_and_prune(doc.body)
        except Exception:
            restore_snapshots()
            raise

        log.info(f"Injection complete. Pruned {removed_count} satellite table references.")
        return doc
