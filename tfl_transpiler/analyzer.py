"""Cross-region diff, column dependency analysis, and topological CTE ordering."""
from __future__ import annotations

import re
from collections import defaultdict
from itertools import combinations
from typing import Any

from .models import (
    ColumnLineage,
    FlowGraph,
    FormulaNode,
    JoinNode,
    RegionDiff,
    UnionBranch,
)

# Known company names for suspected-bug detection
KNOWN_COMPANIES = {"New England", "Haller", "Long Island", "New Jersey"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _extract_column_refs(expr: str) -> set[str]:
    """Extract column names from bracket references like [ColName]."""
    return set(re.findall(r"\[([^\]]+)\]", expr))


def _join_key(j: JoinNode) -> str:
    """Create a hashable key for a join based on its condition columns."""
    conds = sorted(f"{c.left}={c.right}" for c in j.conditions)
    return "|".join(conds)


# ---------------------------------------------------------------------------
# Individual diff detectors (public API)
# ---------------------------------------------------------------------------

def detect_formula_diffs(regions: list[tuple[str, FlowGraph]]) -> list[dict]:
    """Return list of {formula_name, region_a, region_b, expr_a, expr_b}."""
    formula_map: dict[str, dict[str, str]] = defaultdict(dict)
    for region_name, graph in regions:
        for f in graph.formulas:
            formula_map[f.output_column][region_name] = f.tableau_expression

    results = []
    for col, region_exprs in formula_map.items():
        names = list(region_exprs.keys())
        for i, j in combinations(range(len(names)), 2):
            a, b = names[i], names[j]
            if region_exprs[a] != region_exprs[b]:
                results.append({
                    "formula_name": col,
                    "region_a": a,
                    "region_b": b,
                    "expr_a": region_exprs[a],
                    "expr_b": region_exprs[b],
                })
    return results


def detect_join_diffs(regions: list[tuple[str, FlowGraph]]) -> list[dict]:
    """Return list of {conditions, region_a, join_type_a, region_b, join_type_b}."""
    join_map: dict[str, dict[str, str]] = defaultdict(dict)
    for region_name, graph in regions:
        for j in graph.joins:
            key = _join_key(j)
            join_map[key][region_name] = j.join_type

    results = []
    for key, region_types in join_map.items():
        names = list(region_types.keys())
        for i, j in combinations(range(len(names)), 2):
            a, b = names[i], names[j]
            if region_types[a] != region_types[b]:
                results.append({
                    "conditions": key,
                    "region_a": a,
                    "join_type_a": region_types[a],
                    "region_b": b,
                    "join_type_b": region_types[b],
                })
    return results


def detect_union_diffs(regions: list[tuple[str, FlowGraph]]) -> list[dict]:
    """Return list of {output_col, region_a, mapping_a, region_b, mapping_b}."""
    # Build per-region mapping: output_col -> source_col across all unions
    region_col_maps: dict[str, dict[str, str]] = {}
    for region_name, graph in regions:
        col_map: dict[str, str] = {}
        for branches in graph.unions:
            for branch in branches:
                for src, out in branch.mappings.items():
                    col_map[out] = src
        region_col_maps[region_name] = col_map

    # Compare output columns across regions
    all_output_cols: set[str] = set()
    for cm in region_col_maps.values():
        all_output_cols.update(cm.keys())

    results = []
    names = list(region_col_maps.keys())
    for col in sorted(all_output_cols):
        for i, j in combinations(range(len(names)), 2):
            a, b = names[i], names[j]
            map_a = region_col_maps[a].get(col)
            map_b = region_col_maps[b].get(col)
            if map_a is not None and map_b is not None and map_a != map_b:
                results.append({
                    "output_col": col,
                    "region_a": a,
                    "mapping_a": map_a,
                    "region_b": b,
                    "mapping_b": map_b,
                })
    return results


def detect_filter_diffs(regions: list[tuple[str, FlowGraph]]) -> list[dict]:
    """Return list of {region_a, filter_a, region_b, filter_b}."""
    # Index filters by position/node_id
    filter_map: dict[str, dict[str, str]] = defaultdict(dict)
    for region_name, graph in regions:
        for f in graph.filters:
            key = f.get("node_id", f.get("expression", ""))
            filter_map[key][region_name] = f.get("expression", "")

    results = []
    for key, region_exprs in filter_map.items():
        names = list(region_exprs.keys())
        for i, j in combinations(range(len(names)), 2):
            a, b = names[i], names[j]
            if region_exprs[a] != region_exprs[b]:
                results.append({
                    "region_a": a,
                    "filter_a": region_exprs[a],
                    "region_b": b,
                    "filter_b": region_exprs[b],
                })
    return results


def detect_table_diffs(regions: list[tuple[str, FlowGraph]]) -> list[dict]:
    """Return list of {table_name, present_in: [regions], absent_in: [regions]}."""
    all_tables: set[str] = set()
    table_regions: dict[str, set[str]] = defaultdict(set)
    all_region_names = [r[0] for r in regions]

    for region_name, graph in regions:
        all_tables.update(graph.source_tables)
        for t in graph.source_tables:
            table_regions[t].add(region_name)

    results = []
    for table in sorted(all_tables):
        present = sorted(table_regions[table])
        absent = sorted(set(all_region_names) - table_regions[table])
        if absent:
            results.append({
                "table_name": table,
                "present_in": present,
                "absent_in": absent,
            })
    return results


def detect_suspected_bugs(regions: list[tuple[str, FlowGraph]]) -> list[dict]:
    """Check for hardcoded company names, swapped delta keys, unstripped INACTIVE suffix."""
    bugs = []
    for region_name, graph in regions:
        # 1. Hardcoded company names in formulas
        for f in graph.formulas:
            for company in KNOWN_COMPANIES:
                # Check if a different region's flow contains this company name
                if _region_matches_company(region_name, company):
                    continue
                # Look for the company name as a quoted string in the expression
                if f'"{company}"' in f.tableau_expression:
                    bugs.append({
                        "type": "hardcoded_company",
                        "region": region_name,
                        "detail": f'Formula "{f.output_column}" contains hardcoded company name "{company}" in region {region_name}',
                        "location": f.output_column,
                    })

        # 2. Swapped PRECOG_DELTA_KEY / VERSION
        for branches in graph.unions:
            for branch in branches:
                for src, tgt in branch.mappings.items():
                    if ("DELTA_KEY" in src and "DELTA_VERSION" in tgt) or \
                       ("DELTA_VERSION" in src and "DELTA_KEY" in tgt):
                        bugs.append({
                            "type": "swapped_delta_keys",
                            "region": region_name,
                            "detail": f"Union mapping swaps delta key/version: {src} -> {tgt}",
                            "location": f"{src} -> {tgt}",
                        })

        # 3. _INACTIVE suffix not stripped
        for branches in graph.unions:
            for branch in branches:
                for src, tgt in branch.mappings.items():
                    if tgt.endswith("_INACTIVE"):
                        bugs.append({
                            "type": "inactive_suffix",
                            "region": region_name,
                            "detail": f"Union mapping target still has _INACTIVE suffix: {src} -> {tgt}",
                            "location": f"{src} -> {tgt}",
                        })

    return bugs


def _region_matches_company(region: str, company: str) -> bool:
    """Check if a region name matches a company name (case-insensitive)."""
    r = region.lower().replace("_", " ")
    c = company.lower()
    return c in r or r in c


# ---------------------------------------------------------------------------
# Cross-region diff (main entry point)
# ---------------------------------------------------------------------------

def run_diff(regions: list[tuple[str, FlowGraph]]) -> RegionDiff:
    """Compare all regions and return a RegionDiff.
    If only one region, return empty RegionDiff."""
    if len(regions) < 2:
        return RegionDiff()

    diff = RegionDiff()

    # Formula diffs
    formula_diffs = detect_formula_diffs(regions)
    for fd in formula_diffs:
        diff.intentional_differences.append({
            "type": "formula",
            "column": fd["formula_name"],
            "by_region": {fd["region_a"]: fd["expr_a"], fd["region_b"]: fd["expr_b"]},
        })

    # Check for shared formulas
    formula_map: dict[str, dict[str, str]] = defaultdict(dict)
    for region_name, graph in regions:
        for f in graph.formulas:
            formula_map[f.output_column][region_name] = f.tableau_expression
    for col, region_exprs in formula_map.items():
        if len(region_exprs) >= 2:
            values = list(region_exprs.values())
            if all(v == values[0] for v in values):
                diff.shared_logic.append(f"Formula '{col}' identical across all regions")

    # Join diffs
    join_diffs = detect_join_diffs(regions)
    for jd in join_diffs:
        diff.intentional_differences.append({
            "type": "join_type",
            "join": jd["conditions"],
            "by_region": {jd["region_a"]: jd["join_type_a"], jd["region_b"]: jd["join_type_b"]},
        })

    # Union diffs
    union_diffs = detect_union_diffs(regions)
    for ud in union_diffs:
        diff.intentional_differences.append({
            "type": "union_mapping",
            "output_col": ud["output_col"],
            "by_region": {ud["region_a"]: ud["mapping_a"], ud["region_b"]: ud["mapping_b"]},
        })

    # Filter diffs
    filter_diffs = detect_filter_diffs(regions)
    for fd in filter_diffs:
        diff.intentional_differences.append({
            "type": "filter",
            "by_region": {fd["region_a"]: fd["filter_a"], fd["region_b"]: fd["filter_b"]},
        })

    # Source table diffs
    table_diffs = detect_table_diffs(regions)
    for td in table_diffs:
        diff.intentional_differences.append({
            "type": "source_table",
            "table": td["table_name"],
            "coverage": {r: True for r in td["present_in"]} | {r: False for r in td["absent_in"]},
        })

    # Source table coverage
    all_tables: set[str] = set()
    for _, graph in regions:
        all_tables.update(graph.source_tables)
    for table in sorted(all_tables):
        diff.source_table_coverage[table] = {
            rn: table in g.source_tables for rn, g in regions
        }

    # Suspected bugs
    diff.suspected_bugs = detect_suspected_bugs(regions)

    return diff


# Keep backward compat alias
def diff_flows(flows: list[FlowGraph]) -> RegionDiff:
    """Legacy API: compare multiple regional flows and return a RegionDiff."""
    regions = [(f.region, f) for f in flows]
    return run_diff(regions)


# ---------------------------------------------------------------------------
# Column dependency analysis
# ---------------------------------------------------------------------------

def column_lineage(graph: FlowGraph) -> list[ColumnLineage]:
    """Trace transitive column dependencies from output back to source tables."""
    needed = _collect_needed_columns(graph)

    # Map columns to source tables using source_table_fields
    col_to_tables: dict[str, list[str]] = defaultdict(list)
    for table, fields in graph.source_table_fields.items():
        for field_info in fields:
            col_name = field_info.get("name", "")
            col_to_tables[col_name].append(table)

    results = []
    for col in sorted(needed):
        source_tables = col_to_tables.get(col, [])
        results.append(ColumnLineage(
            output_column=col,
            source_columns=[col],
            source_tables=source_tables,
        ))
    return results


def needed_columns(graph: FlowGraph) -> dict[str, set[str]]:
    """Return {source_table_name: {col1, col2, ...}} — minimum columns to read."""
    needed = _collect_needed_columns(graph)

    result: dict[str, set[str]] = {}
    for table, fields in graph.source_table_fields.items():
        table_col_names = {f.get("name", "") for f in fields}
        result[table] = needed & table_col_names

    # For tables without field info, include all needed columns
    for table in graph.source_tables:
        if table not in result:
            result[table] = needed.copy()

    return result


def _collect_needed_columns(graph: FlowGraph) -> set[str]:
    """Collect all columns referenced anywhere in the flow."""
    needed: set[str] = set()

    # 1. Join condition columns
    for j in graph.joins:
        for c in j.conditions:
            needed.add(c.left)
            needed.add(c.right)
        if j.filter_expression:
            needed.update(_extract_column_refs(j.filter_expression))

    # 2. Filter expression columns
    for f in graph.filters:
        needed.update(_extract_column_refs(f.get("expression", "")))

    # 3. Formula input columns
    for f in graph.formulas:
        needed.update(_extract_column_refs(f.tableau_expression))
        needed.add(f.output_column)

    # 4. Union mapping columns
    for branches in graph.unions:
        for branch in branches:
            needed.update(branch.mappings.keys())
            needed.update(branch.mappings.values())

    # 5. Aggregate columns
    for agg in graph.aggregates:
        needed.update(agg.group_by)
        for a in agg.aggregations:
            col = a.get("columnName", "")
            if col:
                needed.add(col)

    # 6. Pivot columns
    for piv in graph.pivots:
        needed.add(piv.aggregate_column)
        needed.add(piv.pivot_column)
        needed.update(piv.group_by_columns)

    needed.discard("")
    return needed


# ---------------------------------------------------------------------------
# Topological CTE ordering
# ---------------------------------------------------------------------------

def ancestor_nodes(graph: FlowGraph, output_node_id: str) -> list[str]:
    """Return node IDs that are ancestors of output_node_id, in topo order."""
    if not output_node_id:
        return list(graph.topo_order)

    # BFS backward from output to find all ancestors
    ancestors: set[str] = set()
    queue = [output_node_id]
    while queue:
        node_id = queue.pop(0)
        if node_id in ancestors:
            continue
        ancestors.add(node_id)
        for parent in graph.rev_adj.get(node_id, []):
            if parent not in ancestors:
                queue.append(parent)

    # Return in topo order, filtered to ancestors
    return [n for n in graph.topo_order if n in ancestors]


# ---------------------------------------------------------------------------
# Legacy functions (used by emitter.py)
# ---------------------------------------------------------------------------

def order_ctes(flow: FlowGraph) -> list[str]:
    """Return node IDs in topological order suitable for CTE emission."""
    return flow.topo_order


def cte_name_for_node(node_name: str) -> str:
    """Generate a CTE name from a node name."""
    upper = node_name.upper()
    canonical = {
        "TECHNICIANS": "PROC_TECH",
        "EMPLOYEES": "PROC_EMP",
        "TAG TYPES": "PROC_TAG_TYPES",
        "TAG_TYPES": "PROC_TAG_TYPES",
        "PAYMENTS": "PROC_PAYMENTS_AGG",
        "PRICEBOOK": "PROC_PRICEBOOK_CATS",
        "SERVICES": "PROC_SKU",
        "JOBS": "PROC_JOBS",
        "LINE ITEMS": "PROC_LINE_ITEMS",
        "AGGREGATION": "PROC_AGGREGATION",
    }
    for pattern, cte in canonical.items():
        if pattern in upper:
            return cte
    cleaned = re.sub(r"[^A-Z0-9_]", "_", upper)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return f"PROC_{cleaned}" if cleaned else "PROC_UNKNOWN"


def analyze_column_dependencies(flow: FlowGraph) -> dict[str, ColumnLineage]:
    """For each output column, trace which source columns it depends on."""
    needed = _collect_needed_columns(flow)
    lineage: dict[str, ColumnLineage] = {}
    for col in needed:
        lineage[col] = ColumnLineage(output_column=col, source_columns=[col])
    return lineage


def prune_source_columns(flow: FlowGraph, lineage: dict[str, ColumnLineage]) -> dict[str, list[str]]:
    """Return {table_name: [needed_columns]} for each source table."""
    needed = set(lineage.keys())
    table_columns: dict[str, list[str]] = {}
    for table in flow.source_tables:
        cols = [c for c in needed if table.upper() in c.upper() or "_" + table.upper() in c.upper()]
        if not cols:
            cols = list(needed)
        table_columns[table] = sorted(set(cols))
    return table_columns
