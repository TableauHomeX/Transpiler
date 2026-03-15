"""Dataclasses for the TFL transpiler."""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Node:
    """A single node in the Tableau Prep flow graph."""
    id: str
    name: str
    base_type: str          # input | output | superNode | container | transform
    node_type: str          # .v1.LoadSql | .v2018_2_3.SuperJoin | etc.
    children: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class JoinCondition:
    """A single equality predicate in a JOIN."""
    left: str
    right: str


@dataclass
class JoinNode:
    """Extracted join information from a SuperJoin node."""
    node_id: str
    join_type: str          # inner | left | right | full
    conditions: list[JoinCondition] = field(default_factory=list)
    filter_expression: str | None = None  # maps to AND in ON clause


@dataclass
class UnionBranch:
    """One branch of a SuperUnion node."""
    namespace: str
    mappings: dict[str, str] = field(default_factory=dict)  # source_col -> output_col
    source_table: str = ""   # resolved bare table name, e.g. "TECHNICIANS_INACTIVE"


@dataclass
class FormulaNode:
    """A single calculated field."""
    output_column: str
    tableau_expression: str
    data_type: str = "string"


@dataclass
class AggregateNode:
    """An aggregation step."""
    group_by: list[str] = field(default_factory=list)
    aggregations: list[dict[str, str]] = field(default_factory=list)


@dataclass
class PivotNode:
    """A pivot step."""
    aggregate_column: str
    pivot_column: str
    new_columns: list[str] = field(default_factory=list)
    group_by_columns: list[str] = field(default_factory=list)


@dataclass
class RegionDiff:
    """Cross-region diff results."""
    suspected_bugs: list[dict[str, Any]] = field(default_factory=list)
    intentional_differences: list[dict[str, Any]] = field(default_factory=list)
    shared_logic: list[str] = field(default_factory=list)
    source_table_coverage: dict[str, dict[str, bool]] = field(default_factory=dict)


@dataclass
class ColumnLineage:
    """Tracks which source columns a given output column depends on."""
    output_column: str
    source_columns: list[str] = field(default_factory=list)
    source_tables: list[str] = field(default_factory=list)


@dataclass
class FlowGraph:
    """The complete parsed representation of a .tfl flow."""
    source_file: str
    region: str = ""
    nodes: dict[str, Node] = field(default_factory=dict)
    adj: dict[str, list[str]] = field(default_factory=dict)
    rev_adj: dict[str, list[str]] = field(default_factory=dict)
    joins: list[JoinNode] = field(default_factory=list)
    unions: list[list[UnionBranch]] = field(default_factory=list)
    formulas: list[FormulaNode] = field(default_factory=list)
    aggregates: list[AggregateNode] = field(default_factory=list)
    pivots: list[PivotNode] = field(default_factory=list)
    filters: list[dict[str, str]] = field(default_factory=list)
    topo_order: list[str] = field(default_factory=list)
    output_node_id: str | None = None
    source_tables: list[str] = field(default_factory=list)
    # {table_name: [{name: col, type: tableau_type}, ...]}
    # Populated from the 'fields' array on .v1.LoadSql nodes.
    source_table_fields: dict[str, list[dict]] = field(default_factory=dict)
