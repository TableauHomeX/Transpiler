"""TFL file reading, node graph construction, and raw extraction."""
from __future__ import annotations

import json
import re
import zipfile
from collections import deque
from pathlib import Path
from typing import Any

from .models import (
    AggregateNode,
    FlowGraph,
    FormulaNode,
    JoinCondition,
    JoinNode,
    Node,
    PivotNode,
    UnionBranch,
)


# ---------------------------------------------------------------------------
# ZIP / JSON reading
# ---------------------------------------------------------------------------

def read_tfl(path: str | Path) -> dict:
    """Open a .tfl ZIP archive and return the parsed JSON from the 'flow' entry."""
    path = Path(path)
    with zipfile.ZipFile(path, "r") as zf:
        with zf.open("flow") as f:
            return json.loads(f.read())


# ---------------------------------------------------------------------------
# Graph construction
# ---------------------------------------------------------------------------

def _collect_next_ids(obj: Any, src_id: str, adj: dict, rev_adj: dict) -> None:
    """Recursively find nextNodeId entries and populate adjacency maps."""
    if isinstance(obj, dict):
        if "nextNodeId" in obj:
            nxt = obj["nextNodeId"]
            adj.setdefault(src_id, []).append(nxt)
            rev_adj.setdefault(nxt, []).append(src_id)
        for v in obj.values():
            _collect_next_ids(v, src_id, adj, rev_adj)
    elif isinstance(obj, list):
        for item in obj:
            _collect_next_ids(item, src_id, adj, rev_adj)


def build_graph(flow_json: dict) -> tuple[dict[str, Node], dict[str, list[str]], dict[str, list[str]]]:
    """Build Node dict + forward/reverse adjacency from the raw flow JSON."""
    raw_nodes = flow_json.get("nodes", {})
    nodes: dict[str, Node] = {}
    adj: dict[str, list[str]] = {}
    rev_adj: dict[str, list[str]] = {}

    for nid, nval in raw_nodes.items():
        node = Node(
            id=nid,
            name=nval.get("name", ""),
            base_type=nval.get("baseType", ""),
            node_type=nval.get("nodeType", ""),
            children=[],
            raw=nval,
        )
        nodes[nid] = node
        _collect_next_ids(nval, nid, adj, rev_adj)

    # Fill children list on each Node
    for nid, nexts in adj.items():
        if nid in nodes:
            nodes[nid].children = nexts

    return nodes, adj, rev_adj


# ---------------------------------------------------------------------------
# Recursive extraction helpers
# ---------------------------------------------------------------------------

def _recurse_find(obj: Any, key: str) -> list[Any]:
    """Recursively collect all values for *key* from nested dicts/lists."""
    results: list[Any] = []
    if isinstance(obj, dict):
        if key in obj:
            results.append(obj)
        for v in obj.values():
            results.extend(_recurse_find(v, key))
    elif isinstance(obj, list):
        for item in obj:
            results.extend(_recurse_find(item, key))
    return results


def _strip_brackets(s: str) -> str:
    """Remove leading '[' and trailing ']' from a Tableau field reference."""
    s = s.strip()
    if s.startswith("[") and s.endswith("]"):
        return s[1:-1]
    return s


# ---------------------------------------------------------------------------
# Node-type specific extraction
# ---------------------------------------------------------------------------

def extract_joins(node: Node) -> list[JoinNode]:
    """Extract JoinNode objects from a SuperJoin node."""
    results: list[JoinNode] = []
    hits = _recurse_find(node.raw, "joinType")
    for hit in hits:
        conditions = []
        for cond in hit.get("conditions", []):
            conditions.append(JoinCondition(
                left=_strip_brackets(cond.get("leftExpression", "")),
                right=_strip_brackets(cond.get("rightExpression", "")),
            ))
        jn = JoinNode(
            node_id=node.id,
            join_type=hit["joinType"],
            conditions=conditions,
            filter_expression=hit.get("filterExpression"),
        )
        results.append(jn)
    return results


def build_namespace_source_map(
    flow_json: dict,
    nodes: dict[str, Node],
    rev_adj: dict[str, list[str]],
) -> dict[str, str]:
    """Build a map from union namespace ID → bare source table name.

    Each namespace ID appears as a `nextNamespace` value on a node's nextNodes
    entry.  We find which node sends into that namespace, then BFS backward
    through rev_adj until we reach a .v1.LoadSql input node.
    """
    # namespace_id -> node_id that points INTO it
    ns_to_sender: dict[str, str] = {}

    def _scan(obj: Any, src_id: str) -> None:
        if isinstance(obj, dict):
            if "nextNamespace" in obj and "nextNodeId" in obj:
                ns = obj["nextNamespace"]
                if "Namespace" in ns:
                    ns_to_sender[ns] = src_id
            for v in obj.values():
                _scan(v, src_id)
        elif isinstance(obj, list):
            for item in obj:
                _scan(item, src_id)

    for nid, nval in flow_json.get("nodes", {}).items():
        _scan(nval, nid)

    def _bfs_to_input(start: str) -> str:
        """Walk rev_adj until a LoadSql input node is found. Return its bare table name."""
        visited: set[str] = set()
        queue = deque([start])
        while queue:
            nid = queue.popleft()
            if nid in visited:
                continue
            visited.add(nid)
            n = nodes.get(nid)
            if n and n.base_type == "input" and n.node_type == ".v1.LoadSql":
                return _extract_table_name(n)
            for parent in rev_adj.get(nid, []):
                queue.append(parent)
        return ""

    result: dict[str, str] = {}
    for ns, sender_id in ns_to_sender.items():
        result[ns] = _bfs_to_input(sender_id)
    return result


def _table_from_column_suffix(col: str, known_tables: set[str]) -> str:
    """Guess table name from column suffix pattern COL_TABLE or COL_TABLE_SUFFIX.
    
    E.g. NAME_TECHNICIANS_INACTIVE -> TECHNICIANS_INACTIVE
         JOB_ID_INVOICES_ITEMS -> INVOICES_ITEMS
    Checks progressively shorter suffixes against known_tables.
    """
    parts = col.split("_")
    # Try suffixes of length 1, 2, 3 (e.g. INACTIVE, TECHNICIANS_INACTIVE)
    for suffix_len in range(len(parts) - 1, 0, -1):
        candidate = "_".join(parts[suffix_len:])
        if candidate in known_tables:
            return candidate
    return ""


def extract_unions(
    node: Node,
    namespace_source_map: dict[str, str] | None = None,
) -> list[list[UnionBranch]]:
    """Extract union branches from a SuperUnion node.

    Real format: actionNode.namespaceFieldMappings is a list of
    {namespaceName, fieldMappings} objects.

    namespace_source_map: optional dict mapping namespace ID → bare table name,
    built by build_namespace_source_map(). When provided, each branch gets its
    source_table resolved.
    """
    action_node = node.raw.get("actionNode", {})
    namespace_mappings = action_node.get("namespaceFieldMappings", [])

    if namespace_source_map is None:
        namespace_source_map = {}

    if namespace_mappings:
        branches: list[UnionBranch] = []
        for mapping in namespace_mappings:
            ns = mapping["namespaceName"]
            fm = mapping.get("fieldMappings", {})
            clean_mappings = {_strip_brackets(k): v for k, v in fm.items()}

            # Resolve source table: prefer BFS result, fall back to column suffix
            source_table = namespace_source_map.get(ns, "")
            if not source_table and clean_mappings:
                # Use first source column suffix to identify table
                first_src_col = next(iter(clean_mappings))
                source_table = _table_from_column_suffix(
                    first_src_col, set(namespace_source_map.values())
                )

            branches.append(UnionBranch(
                namespace=ns,
                mappings=clean_mappings,
                source_table=source_table,
            ))
        return [branches] if branches else []

    # Legacy fallback: recursive search
    hits = _recurse_find(node.raw, "namespaceName")
    if not hits:
        return []
    branches = []
    for hit in hits:
        fm = hit.get("fieldMappings", {})
        mappings = {_strip_brackets(k): v for k, v in fm.items()}
        branches.append(UnionBranch(
            namespace=hit["namespaceName"],
            mappings=mappings,
            source_table=namespace_source_map.get(hit["namespaceName"], ""),
        ))
    return [branches] if branches else []


def extract_formulas(node: Node) -> list[FormulaNode]:
    """Extract FormulaNode objects from container/transform nodes.

    Real format: inside loomContainer.nodes, nodes with
    nodeType=".v1.AddColumn" carry 'columnName' and 'expression'.
    Legacy format: objects with 'formula' + 'name: "Add X"' keys.
    """
    results: list[FormulaNode] = []

    # Real format: loomContainer.nodes contains .v1.AddColumn entries
    loom_nodes = node.raw.get("loomContainer", {}).get("nodes", {})
    for inner in loom_nodes.values():
        if inner.get("nodeType") == ".v1.AddColumn":
            col_name = inner.get("columnName", "")
            expression = inner.get("expression", "")
            if col_name and expression:
                results.append(FormulaNode(
                    output_column=col_name,
                    tableau_expression=expression,
                    data_type=inner.get("dataType", "string"),
                ))

    # Legacy fallback: recursive search for {formula, name} pairs
    if not results:
        for hit in _recurse_find(node.raw, "formula"):
            if "name" not in hit:
                continue
            name = hit["name"]
            if name.startswith("Add "):
                name = name[4:]
            results.append(FormulaNode(
                output_column=name,
                tableau_expression=hit["formula"],
                data_type=hit.get("dataType", "string"),
            ))

    return results


def extract_aggregates(node: Node) -> list[AggregateNode]:
    """Extract AggregateNode objects from SuperAggregate nodes.

    Real format: actionNode.groupByFields and actionNode.aggregateFields,
    each entry is {columnName, function, newColumnName, ...}.
    Legacy format: objects with 'groupBy' + 'aggregations' keys.
    """
    action_node = node.raw.get("actionNode", {})
    group_by_fields = action_node.get("groupByFields", [])
    aggregate_fields = action_node.get("aggregateFields", [])

    if group_by_fields or aggregate_fields:
        group_by = [f.get("columnName", "") for f in group_by_fields]
        aggs = [
            {
                "function": f.get("function", ""),
                "columnName": f.get("newColumnName") or f.get("columnName", ""),
            }
            for f in aggregate_fields
        ]
        return [AggregateNode(group_by=group_by, aggregations=aggs)]

    # Legacy fallback
    results: list[AggregateNode] = []
    for hit in _recurse_find(node.raw, "groupBy"):
        group_by = [g.get("columnName", "") for g in hit.get("groupBy", [])]
        aggs = [
            {"function": a.get("function", ""), "columnName": a.get("columnName", "")}
            for a in hit.get("aggregations", [])
        ]
        results.append(AggregateNode(group_by=group_by, aggregations=aggs))
    return results


def extract_pivots(node: Node) -> list[PivotNode]:
    """Extract PivotNode objects from SuperPivot nodes."""
    results: list[PivotNode] = []
    hits = _recurse_find(node.raw, "pivotColumnName")
    for hit in hits:
        new_cols = [c.get("newColumnName", "") for c in hit.get("newPivotColumns", [])]
        gb = [g.get("columnName", "") for g in hit.get("groupByColumns", [])]
        results.append(PivotNode(
            aggregate_column=hit.get("aggregateColumnName", ""),
            pivot_column=hit.get("pivotColumnName", ""),
            new_columns=new_cols,
            group_by_columns=gb,
        ))
    return results


def extract_filters(node: Node) -> list[dict[str, str]]:
    """Extract standalone filter expressions (not part of joins)."""
    results: list[dict[str, str]] = []
    fe_hits = _recurse_find(node.raw, "filterExpression")
    for hit in fe_hits:
        # Skip if this is part of a join node (has joinType sibling)
        if "joinType" in hit:
            continue
        expr = hit["filterExpression"]
        if expr:
            results.append({"node_id": node.id, "expression": expr})
    return results


# ---------------------------------------------------------------------------
# Source table extraction
# ---------------------------------------------------------------------------

def extract_source_tables(nodes: dict[str, Node]) -> list[str]:
    """Return list of source table names from input nodes."""
    tables: list[str] = []
    for node in nodes.values():
        if node.base_type == "input" and node.node_type == ".v1.LoadSql":
            table_name = _extract_table_name(node)
            if table_name:
                tables.append(table_name)
    return tables


def extract_source_table_fields(nodes: dict[str, Node]) -> dict[str, list[dict]]:
    """Return {table_name: [{name, type}, ...]} for all input nodes.
    
    'type' is the Tableau type string: 'string', 'real', 'integer', 'boolean',
    'date', 'datetime'. Use this for NULL::<TYPE> placeholders in UNION ALL.
    """
    result: dict[str, list[dict]] = {}
    for node in nodes.values():
        if node.base_type == "input" and node.node_type == ".v1.LoadSql":
            table_name = _extract_table_name(node)
            if table_name:
                fields = [
                    {"name": f["name"], "type": f.get("type", "string")}
                    for f in node.raw.get("fields", [])
                ]
                result[table_name] = fields
    return result


def _extract_table_name(node: Node) -> str:
    """Extract bare table name from an input node.
    
    Checks relation.table first (e.g. '[PRECOG].[SCHEMA].[TABLE_NAME]'),
    then falls back to parsing the node display name.
    """
    relation = node.raw.get("relation", {})
    full_ref = relation.get("table", "")
    if full_ref:
        # Strip brackets and take the last segment: [DB].[SCHEMA].[TABLE] → TABLE
        parts = re.findall(r"\[([^\]]+)\]", full_ref)
        if parts:
            return parts[-1]

    # Fall back: parse "TABLE_NAME (SCHEMA.TABLE_NAME) 2" → TABLE_NAME
    name = node.name
    match = re.search(r"\((?:[^.]+\.)?([^) ]+)\)", name)
    if match:
        return match.group(1)

    return name.split("(")[0].strip().split(" ")[0]


# ---------------------------------------------------------------------------
# Topological sort
# ---------------------------------------------------------------------------

def topological_sort(nodes: dict[str, Node], adj: dict[str, list[str]], rev_adj: dict[str, list[str]], output_id: str | None = None) -> list[str]:
    """Topological sort of node IDs. If output_id given, only include ancestors of that node."""
    if output_id:
        # BFS backward from output to find relevant nodes
        relevant: set[str] = set()
        queue = deque([output_id])
        while queue:
            nid = queue.popleft()
            if nid in relevant:
                continue
            relevant.add(nid)
            for parent in rev_adj.get(nid, []):
                queue.append(parent)
    else:
        relevant = set(nodes.keys())

    # Kahn's algorithm
    in_degree: dict[str, int] = {nid: 0 for nid in relevant}
    for nid in relevant:
        for child in adj.get(nid, []):
            if child in relevant:
                in_degree[child] = in_degree.get(child, 0) + 1

    queue = deque(nid for nid, deg in in_degree.items() if deg == 0)
    order: list[str] = []
    while queue:
        nid = queue.popleft()
        order.append(nid)
        for child in adj.get(nid, []):
            if child in relevant:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    queue.append(child)

    return order


# ---------------------------------------------------------------------------
# Find output node
# ---------------------------------------------------------------------------

def find_output_node(nodes: dict[str, Node], preferred_name: str = "Output 4") -> str | None:
    """Find the primary output node ID."""
    # Prefer by name
    for nid, node in nodes.items():
        if node.base_type == "output" and node.name == preferred_name:
            return nid
    # Fall back to any output node
    for nid, node in nodes.items():
        if node.base_type == "output":
            return nid
    return None


# ---------------------------------------------------------------------------
# Full parse pipeline
# ---------------------------------------------------------------------------

def parse_tfl(path: str | Path, region: str = "") -> FlowGraph:
    """Parse a .tfl file into a FlowGraph."""
    path = Path(path)
    flow_json = read_tfl(path)
    nodes, adj, rev_adj = build_graph(flow_json)

    output_id = find_output_node(nodes)
    topo = topological_sort(nodes, adj, rev_adj, output_id)

    # Build namespace → source table map once for the whole flow
    ns_source_map = build_namespace_source_map(flow_json, nodes, rev_adj)

    joins: list[JoinNode] = []
    unions: list[list[UnionBranch]] = []
    formulas: list[FormulaNode] = []
    aggregates: list[AggregateNode] = []
    pivots: list[PivotNode] = []
    filters: list[dict[str, str]] = []

    for node in nodes.values():
        bt = node.base_type
        nt = node.node_type

        if "SuperJoin" in nt:
            joins.extend(extract_joins(node))
        elif "SuperUnion" in nt:
            for branch_list in extract_unions(node, ns_source_map):
                unions.append(branch_list)
        elif "SuperAggregate" in nt:
            aggregates.extend(extract_aggregates(node))
        elif "SuperPivot" in nt:
            pivots.extend(extract_pivots(node))

        if bt in ("container", "transform", "superNode"):
            formulas.extend(extract_formulas(node))
            filters.extend(extract_filters(node))

    source_tables = extract_source_tables(nodes)
    source_table_fields = extract_source_table_fields(nodes)

    # Post-resolution: fix misidentified union branch source tables.
    # When BFS found a join ancestor instead of the real data table, the column
    # suffix of the first mapped source column will point to the correct table.
    known_tables = set(source_table_fields.keys())
    for branch_list in unions:
        for branch in branch_list:
            if branch.mappings:
                first_src = next(iter(branch.mappings))
                col_table = _table_from_column_suffix(first_src, known_tables)
                if col_table and col_table != branch.source_table:
                    branch.source_table = col_table

    return FlowGraph(
        source_file=str(path),
        region=region,
        nodes=nodes,
        adj=adj,
        rev_adj=rev_adj,
        joins=joins,
        unions=unions,
        formulas=formulas,
        aggregates=aggregates,
        pivots=pivots,
        filters=filters,
        topo_order=topo,
        output_node_id=output_id,
        source_tables=source_tables,
        source_table_fields=source_table_fields,
    )
