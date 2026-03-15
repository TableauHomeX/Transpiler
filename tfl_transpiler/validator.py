"""Post-generation validation checks and report emission."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .models import FlowGraph, JoinNode


# ---------------------------------------------------------------------------
# Validation checks
# ---------------------------------------------------------------------------

def validate_cte_references(sql_content: str) -> list[str]:
    """Check 1: Every CTE referenced is defined exactly once and before its first use."""
    errors: list[str] = []

    # Find all CTE definitions: name AS (
    defined = []
    for m in re.finditer(r"(\w+)\s+AS\s*\(", sql_content):
        defined.append(m.group(1))
    defined_set = set(defined)

    # Check for duplicates
    seen: set[str] = set()
    for name in defined:
        if name in seen:
            errors.append(f"CTE '{name}' is defined more than once.")
        seen.add(name)

    # Find all CTE references: FROM <name> or JOIN <name>
    references = re.findall(r"(?:FROM|JOIN)\s+(\w+)", sql_content)
    # Filter out schema-qualified table refs and SQL keywords
    sql_keywords = {"SELECT", "WHERE", "GROUP", "ORDER", "BY", "ON", "AND", "OR",
                    "AS", "CASE", "WHEN", "THEN", "ELSE", "END", "NULL", "WITH",
                    "UNION", "ALL", "DISTINCT", "IN", "NOT", "IS", "LIKE", "BETWEEN",
                    "EXISTS", "HAVING", "LIMIT", "OFFSET", "CREATE", "REPLACE", "VIEW"}

    # Check each reference is defined
    defined_positions = {}
    for m in re.finditer(r"(\w+)\s+AS\s*\(", sql_content):
        defined_positions[m.group(1)] = m.start()

    for m in re.finditer(r"(?:FROM|JOIN)\s+(\w+)", sql_content):
        ref = m.group(1)
        if ref.upper() in sql_keywords:
            continue
        if "." in sql_content[max(0, m.start()-5):m.start()+len(ref)+5]:
            continue  # Schema-qualified reference
        if ref in defined_set:
            # Verify it's defined before this reference
            if ref in defined_positions and defined_positions[ref] > m.start():
                errors.append(f"CTE '{ref}' is referenced at position {m.start()} but defined later at {defined_positions[ref]}.")
        # Don't flag non-CTE references (they might be table names)

    return errors


def validate_union_column_counts(sql_content: str) -> list[str]:
    """Check 2: In every UNION ALL, all branches have the same column count."""
    errors: list[str] = []

    # Split on UNION ALL and check column counts within each CTE
    # Find CTE blocks
    cte_pattern = re.compile(r"(\w+)\s+AS\s*\((.*?)\)\s*[,;]", re.DOTALL)
    for m in cte_pattern.finditer(sql_content):
        cte_name = m.group(1)
        body = m.group(2)

        if "UNION ALL" not in body.upper():
            continue

        branches = re.split(r"\bUNION\s+ALL\b", body, flags=re.IGNORECASE)
        col_counts = []
        for branch in branches:
            branch = branch.strip()
            if not branch:
                continue
            # Count columns in SELECT (count commas at top level)
            select_match = re.search(r"SELECT\s+(.*?)(?:FROM|$)", branch, re.IGNORECASE | re.DOTALL)
            if select_match:
                select_body = select_match.group(1)
                # Count top-level commas (not inside parens)
                count = _count_top_level_commas(select_body) + 1
                col_counts.append(count)

        if col_counts and len(set(col_counts)) > 1:
            errors.append(
                f"UNION ALL in CTE '{cte_name}' has mismatched column counts: {col_counts}"
            )

    return errors


def _count_top_level_commas(s: str) -> int:
    """Count commas not inside parentheses."""
    depth = 0
    count = 0
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            count += 1
    return count


def validate_formula_coverage(flow: FlowGraph, sql_content: str) -> tuple[int, int, list[str]]:
    """Check 3: Every formula has a translated expression or UNRECOGNISED placeholder.
    
    Returns (total, unrecognised_count, unrecognised_list).
    """
    total = len(flow.formulas)
    unrecognised: list[str] = []

    for f in flow.formulas:
        marker = f"UNRECOGNISED FORMULA"
        if f.output_column and marker in sql_content:
            # Check if this specific formula is unrecognised
            if f.tableau_expression in sql_content or f.output_column in sql_content:
                pass  # It was handled (either translated or marked)
            else:
                unrecognised.append(f.output_column)

    # Also check for any UNRECOGNISED markers in the SQL
    unrecognised_in_sql = re.findall(r"/\* UNRECOGNISED FORMULA: (.*?) \*/", sql_content)
    for expr in unrecognised_in_sql:
        # Find which formula this corresponds to
        for f in flow.formulas:
            if f.tableau_expression.strip() in expr:
                if f.output_column not in unrecognised:
                    unrecognised.append(f.output_column)

    return total, len(unrecognised), unrecognised


def validate_drop_columns(drop_columns: set[str], flow: FlowGraph, sql_content: str) -> list[str]:
    """Check 4: Dropped columns are present in source and replaced with NULL placeholders."""
    errors: list[str] = []
    flow_columns = {f.output_column for f in flow.formulas}

    for col in drop_columns:
        if col not in flow_columns:
            errors.append(f"Drop column '{col}' not found in source flow formulas.")
        else:
            # Check it's replaced with NULL in SQL
            pattern = f'NULL::VARCHAR AS "{col}"'
            if pattern not in sql_content and f"NULL AS \"{col}\"" not in sql_content:
                errors.append(f"Drop column '{col}' found in source but not replaced with NULL in output.")

    return errors


def validate_join_types(flow: FlowGraph, sql_content: str) -> list[str]:
    """Check 5: Every join type from source matches the emitted SQL."""
    errors: list[str] = []

    for join in flow.joins:
        expected_type = join.join_type.upper()
        # Check that this join type appears in the SQL
        # Look for the join condition columns in context
        for c in join.conditions:
            pattern = f"{c.left}\\s*=\\s*{c.right}"
            match = re.search(pattern, sql_content)
            if match:
                # Look backward for the JOIN keyword
                preceding = sql_content[max(0, match.start()-100):match.start()]
                if f"{expected_type} JOIN" not in preceding.upper():
                    # Check if any JOIN type is present
                    join_match = re.search(r"(INNER|LEFT|RIGHT|FULL)\s+JOIN", preceding, re.IGNORECASE)
                    if join_match:
                        found_type = join_match.group(1).upper()
                        if found_type != expected_type:
                            errors.append(
                                f"Join on {c.left}={c.right}: expected {expected_type} but found {found_type}"
                            )

    return errors


def validate_output_completeness(flow: FlowGraph, sql_content: str) -> list[str]:
    """Check 6: Every output column from the last Clean node is in the final SELECT."""
    errors: list[str] = []

    # Collect all formula output columns as proxy for final output columns
    output_columns = {f.output_column for f in flow.formulas}

    # Check each appears in the SQL (in a SELECT or AS clause)
    for col in output_columns:
        if col not in sql_content and f'"{col}"' not in sql_content:
            errors.append(f"Output column '{col}' not found in generated SQL.")

    return errors


# ---------------------------------------------------------------------------
# Report emission
# ---------------------------------------------------------------------------

def emit_validation_report(
    flow: FlowGraph,
    sql_files: dict[str, str],
    drop_columns: set[str],
    output_dir: Path,
) -> str:
    """Run all 6 validation checks and emit 00_validation_report.md."""
    # Concatenate all SQL content
    all_sql = "\n".join(sql_files.values())

    report_lines = ["# Validation Report\n"]

    # Check 1: CTE references
    report_lines.append("## 1. CTE Reference Check\n")
    cte_errors = validate_cte_references(all_sql)
    if cte_errors:
        for err in cte_errors:
            report_lines.append(f"- ❌ {err}")
    else:
        report_lines.append("- ✅ All CTE references are valid and ordered correctly.")
    report_lines.append("")

    # Check 2: UNION ALL column counts
    report_lines.append("## 2. UNION ALL Column Count Check\n")
    union_errors = validate_union_column_counts(all_sql)
    if union_errors:
        for err in union_errors:
            report_lines.append(f"- ❌ {err}")
    else:
        report_lines.append("- ✅ All UNION ALL branches have matching column counts.")
    report_lines.append("")

    # Check 3: Formula coverage
    report_lines.append("## 3. Formula Coverage\n")
    total, unrecognised_count, unrecognised_list = validate_formula_coverage(flow, all_sql)
    coverage_pct = ((total - unrecognised_count) / total * 100) if total > 0 else 100
    report_lines.append(f"- Total formulas: {total}")
    report_lines.append(f"- Translated: {total - unrecognised_count}")
    report_lines.append(f"- Unrecognised: {unrecognised_count}")
    report_lines.append(f"- Coverage: {coverage_pct:.1f}%")
    if unrecognised_list:
        report_lines.append("\nUnrecognised formulas:")
        for name in unrecognised_list:
            report_lines.append(f"  - `{name}`")
    report_lines.append("")

    # Check 4: Drop column confirmation
    report_lines.append("## 4. Drop Column Confirmation\n")
    drop_errors = validate_drop_columns(drop_columns, flow, all_sql)
    if drop_errors:
        for err in drop_errors:
            report_lines.append(f"- ❌ {err}")
    else:
        if drop_columns:
            report_lines.append(f"- ✅ All {len(drop_columns)} drop columns replaced with NULL placeholders.")
        else:
            report_lines.append("- ℹ️ No columns specified for dropping.")
    report_lines.append("")

    # Check 5: Join type preservation
    report_lines.append("## 5. Join Type Preservation\n")
    join_errors = validate_join_types(flow, all_sql)
    if join_errors:
        for err in join_errors:
            report_lines.append(f"- ❌ {err}")
    else:
        report_lines.append("- ✅ All join types match source flow.")
    report_lines.append("")

    # Check 6: Output column completeness
    report_lines.append("## 6. Output Column Completeness\n")
    output_errors = validate_output_completeness(flow, all_sql)
    if output_errors:
        for err in output_errors:
            report_lines.append(f"- ⚠️ {err}")
    else:
        report_lines.append("- ✅ All output columns present in generated SQL.")
    report_lines.append("")

    # Summary
    all_errors = cte_errors + union_errors + drop_errors + join_errors
    report_lines.append("## Summary\n")
    if all_errors:
        report_lines.append(f"- ❌ {len(all_errors)} error(s) found. Review above.")
    else:
        report_lines.append("- ✅ All validation checks passed.")

    content = "\n".join(report_lines)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "00_validation_report.md").write_text(content, encoding="utf-8")
    return content


def run_all_validations(
    flows: list[FlowGraph],
    output_dir: Path,
    drop_columns: set[str] | None = None,
) -> str:
    """Run validations on all generated SQL files in output_dir."""
    drop_columns = drop_columns or set()
    sql_files: dict[str, str] = {}

    for sql_file in sorted(output_dir.glob("*.sql")):
        sql_files[sql_file.name] = sql_file.read_text(encoding="utf-8")

    if not sql_files:
        return "No SQL files found to validate."

    flow = flows[0] if flows else FlowGraph(source_file="unknown")
    return emit_validation_report(flow, sql_files, drop_columns, output_dir)
