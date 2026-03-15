"""Tableau → Snowflake SQL formula transpiler."""
from __future__ import annotations

import re
from typing import Optional


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _strip_brackets(s: str) -> str:
    """[ColName] → ColName. Quotes names with spaces."""
    s = s.strip()
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1]
        if " " in inner or any(c in inner for c in "()#@!"):
            return f'"{inner}"'
        return inner
    return s


def _tableau_string_to_sql(s: str) -> str:
    """Replace Tableau double-quoted strings with SQL single-quoted strings.
    
    Handles nested quotes carefully by matching balanced double-quote pairs
    that look like string literals (not identifiers).
    """
    result = []
    i = 0
    while i < len(s):
        if s[i] == '"':
            # Find closing quote
            j = i + 1
            while j < len(s) and s[j] != '"':
                j += 1
            if j < len(s):
                inner = s[i+1:j].replace("'", "''")
                result.append(f"'{inner}'")
                i = j + 1
            else:
                result.append(s[i])
                i += 1
        else:
            result.append(s[i])
            i += 1
    return "".join(result)


def _replace_field_refs(s: str) -> str:
    """Replace [FieldName] with bare or double-quoted identifier."""
    def _repl(m: re.Match) -> str:
        inner = m.group(1)
        if " " in inner or any(c in inner for c in "()#@!"):
            return f'"{inner}"'
        return inner
    return re.sub(r"\[([^\]]+)\]", _repl, s)


def _replace_date_literals(s: str) -> str:
    """#2025-08-21# → '2025-08-21'::DATE"""
    return re.sub(r"#(\d{4}-\d{2}-\d{2})#", r"'\1'::DATE", s)


# ---------------------------------------------------------------------------
# Function translations (order matters for some)
# ---------------------------------------------------------------------------

def _translate_not_isnull(s: str) -> str:
    """NOT ISNULL(x) → x IS NOT NULL"""
    pattern = re.compile(r"\bNOT\s+ISNULL\s*\(([^)]+)\)", re.IGNORECASE)
    while pattern.search(s):
        s = pattern.sub(lambda m: f"({_strip_brackets(m.group(1).strip())} IS NOT NULL)", s, count=1)
    return s


def _translate_isnull(s: str) -> str:
    """ISNULL(x) → x IS NULL  (must run AFTER NOT ISNULL)"""
    pattern = re.compile(r"\bISNULL\s*\(([^)]+)\)", re.IGNORECASE)
    while pattern.search(s):
        s = pattern.sub(lambda m: f"({_strip_brackets(m.group(1).strip())} IS NULL)", s, count=1)
    return s


def _translate_ifnull(s: str) -> str:
    """IFNULL(a, b) → COALESCE(a, b)"""
    return re.sub(r"\bIFNULL\s*\(", "COALESCE(", s, flags=re.IGNORECASE)


def _translate_today(s: str) -> str:
    """TODAY() → CURRENT_DATE()"""
    return re.sub(r"\bTODAY\s*\(\s*\)", "CURRENT_DATE()", s, flags=re.IGNORECASE)


def _translate_now(s: str) -> str:
    """NOW() → CURRENT_TIMESTAMP()"""
    return re.sub(r"\bNOW\s*\(\s*\)", "CURRENT_TIMESTAMP()", s, flags=re.IGNORECASE)


def _translate_len(s: str) -> str:
    """LEN(a) → LENGTH(a)"""
    return re.sub(r"\bLEN\s*\(", "LENGTH(", s, flags=re.IGNORECASE)


def _translate_int(s: str) -> str:
    """INT(a) → (a)::INT"""
    pattern = re.compile(r"\bINT\s*\(([^)]+)\)", re.IGNORECASE)
    while pattern.search(s):
        s = pattern.sub(lambda m: f"({m.group(1).strip()})::INT", s, count=1)
    return s


def _translate_str(s: str) -> str:
    """STR(a) → (a)::VARCHAR"""
    pattern = re.compile(r"\bSTR\s*\(([^)]+)\)", re.IGNORECASE)
    while pattern.search(s):
        s = pattern.sub(lambda m: f"({m.group(1).strip()})::VARCHAR", s, count=1)
    return s


def _translate_date_cast(s: str) -> str:
    """DATE(a) → (a)::DATE — but not DATEADD/DATEDIFF/CURRENT_DATE.
    
    The negative lookbehind (no word char before DATE) already prevents matching
    DATEADD/DATEDIFF since those have a word character immediately before DATE.
    """
    pattern = re.compile(r"(?<!\w)DATE\s*\(([^)]+)\)", re.IGNORECASE)
    return pattern.sub(lambda m: f"({m.group(1).strip()})::DATE", s)


def _translate_split(s: str) -> str:
    """SPLIT(a, 'x', n) → SPLIT_PART(a, 'x', n)"""
    return re.sub(r"\bSPLIT\s*\(", "SPLIT_PART(", s, flags=re.IGNORECASE)


def _translate_startswith(s: str) -> str:
    """STARTSWITH(a, 'x') → a LIKE 'x%'"""
    pattern = re.compile(r"\bSTARTSWITH\s*\(\s*([^,]+)\s*,\s*'([^']*)'\s*\)", re.IGNORECASE)
    s = pattern.sub(lambda m: f"{m.group(1).strip()} LIKE '{m.group(2)}%'", s)
    return s


def _translate_scalar_max_min(s: str) -> str:
    """Scalar max(a,b) → GREATEST(a,b), min(a,b) → LEAST(a,b).
    
    Only translate lowercase max/min with exactly 2 args (scalar), not aggregate MAX/MIN.
    """
    s = re.sub(r"\bmax\s*\(([^,]+),\s*([^)]+)\)", r"GREATEST(\1, \2)", s)
    s = re.sub(r"\bmin\s*\(([^,]+),\s*([^)]+)\)", r"LEAST(\1, \2)", s)
    return s


def _translate_if_case(s: str) -> str:
    """Translate Tableau IF/ELSEIF/ELSE/END to CASE WHEN/THEN/ELSE/END.
    
    Handles nested IF blocks by finding innermost (no nested if...end) first.
    """
    converted_blocks = []
    max_iterations = 50
    for _ in range(max_iterations):
        best = _find_innermost_if(s)
        if best is None:
            break
        start, end = best
        block = s[start:end]
        replacement = _convert_single_if_block(block)
        # Store converted block and replace with placeholder to avoid keyword interference
        placeholder = f"\x00BLOCK{len(converted_blocks)}\x00"
        converted_blocks.append(replacement)
        s = s[:start] + placeholder + s[end:]
    # Restore all placeholders (reverse order for nested)
    for i in range(len(converted_blocks) - 1, -1, -1):
        s = s.replace(f"\x00BLOCK{i}\x00", converted_blocks[i])
    return s


def _find_innermost_if(s: str) -> tuple[int, int] | None:
    """Find the innermost if...end block (one with no nested if inside)."""
    # Find all keyword positions
    keywords = list(re.finditer(r"\b(if|end)\b", s, re.IGNORECASE))
    if not keywords:
        return None
    
    # Use a stack to find matching if...end pairs
    stack = []
    for kw in keywords:
        word = kw.group().lower()
        if word == "if":
            stack.append(kw.start())
        elif word == "end" and stack:
            if_start = stack.pop()
            # Check if this block has no nested if inside
            inner = s[if_start + 2:kw.start()]
            if not re.search(r"\bif\b", inner, re.IGNORECASE):
                return (if_start, kw.end())
    return None


def _convert_single_if_block(block: str) -> str:
    """Convert a single (non-nested) if...end block to CASE WHEN...END."""
    # Remove outer if...end
    inner = block.strip()

    # Tokenize into if/elseif/else/then/end parts
    parts = re.split(r"\b(if|elseif|then|else|end)\b", inner, flags=re.IGNORECASE)

    clauses = []
    current_cond = None
    state = "start"

    for part in parts:
        stripped = part.strip()
        if not stripped:
            continue
        lower = stripped.lower()

        if lower in ("if", "elseif"):
            state = "cond"
            current_cond = ""
        elif lower == "then":
            state = "value"
        elif lower == "else":
            state = "else"
        elif lower == "end":
            state = "done"
        else:
            if state == "cond":
                current_cond = stripped
            elif state == "value" and current_cond is not None:
                clauses.append(("WHEN", current_cond, stripped))
                current_cond = None
            elif state == "else":
                clauses.append(("ELSE", None, stripped))
                state = "done"

    result_parts = ["CASE"]
    for kind, cond, val in clauses:
        if kind == "WHEN":
            result_parts.append(f"WHEN {cond} THEN {val}")
        else:
            result_parts.append(f"ELSE {val}")
    result_parts.append("END")
    return " ".join(result_parts)


def _translate_table_calcs(s: str) -> str:
    """Translate {PARTITION [A], [B] : AGG([C])} → AGG(C) OVER (PARTITION BY A, B).
    
    Also handles nested ROW_NUMBER pattern:
    {PARTITION [A], [B] : { ORDERBY [A] DESC : ROW_NUMBER() } }
    → ROW_NUMBER() OVER (PARTITION BY A, B ORDER BY A DESC)
    """
    # Pre-pass: handle nested {PARTITION ... : { ORDERBY ... : ROW_NUMBER() } }
    row_number_pattern = re.compile(
        r"\{PARTITION\s+(.*?)\s*:\s*\{\s*ORDERBY\s+(.*?)\s+(ASC|DESC)\s*:\s*ROW_NUMBER\s*\(\s*\)\s*\}\s*\}",
        re.IGNORECASE,
    )

    def _repl_rownum(m: re.Match) -> str:
        partition_raw = m.group(1)
        order_raw = m.group(2)
        direction = m.group(3).upper()
        parts = [_strip_brackets(p.strip()) for p in partition_raw.split(",")]
        partition_clause = ", ".join(parts)
        order_col = _strip_brackets(order_raw.strip())
        return f"ROW_NUMBER() OVER (PARTITION BY {partition_clause} ORDER BY {order_col} {direction})"

    s = row_number_pattern.sub(_repl_rownum, s)

    # Standard pattern: {PARTITION ... : AGG(...)}
    pattern = re.compile(
        r"\{PARTITION\s+(.*?)\s*:\s*(\w+)\s*\(\s*(.*?)\s*\)\s*\}",
        re.IGNORECASE,
    )

    def _repl(m: re.Match) -> str:
        partition_raw = m.group(1)
        func = m.group(2).upper()
        arg_raw = m.group(3).strip()

        # Parse partition columns
        parts = [_strip_brackets(p.strip()) for p in partition_raw.split(",")]
        partition_clause = ", ".join(parts)

        # Handle special cases
        if "Number of Rows" in arg_raw:
            return f"COUNT(*) OVER (PARTITION BY {partition_clause})"

        arg = _strip_brackets(arg_raw)

        # COUNTD → COUNT(DISTINCT ...)
        if func == "COUNTD":
            return f"COUNT(DISTINCT {arg}) OVER (PARTITION BY {partition_clause})"

        return f"{func}({arg}) OVER (PARTITION BY {partition_clause})"

    return pattern.sub(_repl, s)


def _translate_comparison_ops(s: str) -> str:
    """Translate Tableau == to SQL = and != stays as !=."""
    s = s.replace("==", "=")
    return s


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def transpile_formula(
    tableau_expr: str,
    output_column: str = "",
    drop_columns: Optional[set[str]] = None,
) -> str:
    """Transpile a Tableau formula to Snowflake SQL.
    
    Returns the SQL expression string. If the formula cannot be fully translated,
    returns a comment placeholder.
    """
    if drop_columns and output_column in drop_columns:
        return f"NULL::VARCHAR AS \"{output_column}\""

    expr = tableau_expr.strip()

    # Order matters!
    expr = _translate_table_calcs(expr)
    expr = _translate_not_isnull(expr)
    expr = _translate_isnull(expr)
    expr = _translate_ifnull(expr)
    expr = _translate_today(expr)
    expr = _translate_now(expr)
    expr = _translate_len(expr)
    expr = _translate_split(expr)
    expr = _translate_scalar_max_min(expr)
    expr = _replace_date_literals(expr)
    expr = _tableau_string_to_sql(expr)   # double→single quotes first
    expr = _translate_startswith(expr)    # now string args are single-quoted
    expr = _replace_field_refs(expr)
    expr = _translate_int(expr)
    expr = _translate_str(expr)
    expr = _translate_date_cast(expr)
    expr = _translate_if_case(expr)
    expr = _translate_comparison_ops(expr)

    # Detect unrecognised Tableau syntax that wasn't translated
    # LOD expressions ({FIXED, {INCLUDE, {EXCLUDE}) and other untranslated constructs
    if re.search(r"\{(?:FIXED|INCLUDE|EXCLUDE)\b", expr, re.IGNORECASE):
        col_label = f' AS "{output_column}"' if output_column else ""
        return f"/* UNRECOGNISED FORMULA: {tableau_expr.strip()} */\nNULL{col_label}"

    return expr.strip()


def transpile_formula_as_column(
    tableau_expr: str,
    output_column: str,
    drop_columns: Optional[set[str]] = None,
) -> str:
    """Transpile and wrap as: <expr> AS "column_name"."""
    if drop_columns and output_column in drop_columns:
        return f'NULL::VARCHAR AS "{output_column}"'

    sql_expr = transpile_formula(tableau_expr, output_column, drop_columns)
    if sql_expr.startswith("/*"):
        return sql_expr
    return f'{sql_expr} AS "{output_column}"'


def transpile_filter(tableau_expr: str) -> str:
    """Transpile a Tableau filter expression to a SQL WHERE clause predicate."""
    expr = tableau_expr.strip()
    expr = _translate_not_isnull(expr)
    expr = _translate_isnull(expr)
    expr = _translate_ifnull(expr)
    expr = _translate_today(expr)
    expr = _translate_now(expr)
    expr = _replace_date_literals(expr)
    expr = _tableau_string_to_sql(expr)
    expr = _replace_field_refs(expr)
    expr = _translate_comparison_ops(expr)
    return expr.strip()


def coverage_report(formulas: list[tuple[str, str]]) -> dict:
    """Given [(col_name, tableau_expr), ...], return coverage stats."""
    total = len(formulas)
    unrecognised_list = []
    for col_name, tableau_expr in formulas:
        result = transpile_formula(tableau_expr, col_name)
        if result.startswith("/*"):
            unrecognised_list.append((col_name, tableau_expr))
    translated = total - len(unrecognised_list)
    return {
        "total": total,
        "translated": translated,
        "unrecognised": len(unrecognised_list),
        "coverage_pct": round((translated / total) * 100, 1) if total else 100.0,
        "unrecognised_list": unrecognised_list,
    }
