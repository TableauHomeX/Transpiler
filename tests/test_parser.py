"""Tests for tfl_transpiler.parser."""
import io
import json
import zipfile
import tempfile
import os
import pytest

from tfl_transpiler.parser import (
    read_tfl,
    build_graph,
    extract_joins,
    extract_unions,
    extract_formulas,
    extract_aggregates,
    extract_filters,
    topological_sort,
    find_output_node,
    parse_tfl,
)
from tfl_transpiler.models import Node


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_tfl(flow_json: dict) -> str:
    """Create a temporary .tfl (ZIP with 'flow' JSON) and return its path."""
    tmp = tempfile.NamedTemporaryFile(suffix=".tfl", delete=False)
    with zipfile.ZipFile(tmp, "w") as zf:
        zf.writestr("flow", json.dumps(flow_json))
    tmp.close()
    return tmp.name


MINIMAL_FLOW = {
    "nodes": {
        "n1": {
            "nodeType": ".v1.LoadSql",
            "name": "TECHNICIANS (PRECOG.TECHNICIANS)",
            "id": "n1",
            "baseType": "input",
            "nextNodes": [{"nextNodeId": "n2", "namespace": "Default"}],
        },
        "n2": {
            "nodeType": ".v2018_2_3.SuperJoin",
            "name": "Join 1",
            "id": "n2",
            "baseType": "superNode",
            "joinType": "left",
            "conditions": [
                {"leftExpression": "[ID_TECH]", "rightExpression": "[SOLD_BY_ID]"}
            ],
            "nextNodes": [{"nextNodeId": "n3"}],
        },
        "n3": {
            "nodeType": ".v1.PublishExtract",
            "name": "Output 4",
            "id": "n3",
            "baseType": "output",
        },
    },
    "connections": {},
}


@pytest.fixture
def tfl_path():
    path = _make_tfl(MINIMAL_FLOW)
    yield path
    os.unlink(path)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_read_tfl(tfl_path):
    data = read_tfl(tfl_path)
    assert "nodes" in data
    assert len(data["nodes"]) == 3


def test_build_graph(tfl_path):
    data = read_tfl(tfl_path)
    nodes, adj, rev_adj = build_graph(data)
    assert len(nodes) == 3
    assert "n2" in adj.get("n1", [])
    assert "n1" in rev_adj.get("n2", [])


def test_find_output_node(tfl_path):
    data = read_tfl(tfl_path)
    nodes, _, _ = build_graph(data)
    out = find_output_node(nodes)
    assert out == "n3"


def test_extract_joins():
    node = Node(
        id="n2", name="Join 1", base_type="superNode",
        node_type=".v2018_2_3.SuperJoin",
        raw={
            "joinType": "left",
            "conditions": [
                {"leftExpression": "[ID_TECH]", "rightExpression": "[SOLD_BY_ID]"}
            ],
            "filterExpression": '([STATUS] == "Active")',
        },
    )
    joins = extract_joins(node)
    assert len(joins) == 1
    assert joins[0].join_type == "left"
    assert joins[0].conditions[0].left == "ID_TECH"
    assert joins[0].conditions[0].right == "SOLD_BY_ID"
    assert joins[0].filter_expression is not None


def test_extract_unions():
    node = Node(
        id="u1", name="Union 1", base_type="superNode",
        node_type=".v2018_2_3.SuperUnion",
        raw={
            "unionConfig": {
                "namespaceName": "NS1",
                "fieldMappings": {
                    "[ID_INACTIVE]": "ID_TECH",
                    "[NAME_INACTIVE]": "NAME_TECH",
                },
            }
        },
    )
    unions = extract_unions(node)
    assert len(unions) == 1
    assert len(unions[0]) == 1
    assert unions[0][0].mappings["ID_INACTIVE"] == "ID_TECH"


def test_extract_formulas():
    node = Node(
        id="f1", name="Clean 1", base_type="container",
        node_type=".v1.Container",
        raw={
            "steps": [
                {
                    "name": "Add Payment %",
                    "formula": "if ISNULL([AMT]) then null else [AMT]/[PREV] end",
                    "dataType": "real",
                }
            ]
        },
    )
    formulas = extract_formulas(node)
    assert len(formulas) == 1
    assert formulas[0].output_column == "Payment %"
    assert "ISNULL" in formulas[0].tableau_expression


def test_extract_aggregates():
    node = Node(
        id="a1", name="Aggregate 1", base_type="superNode",
        node_type=".v2018_2_3.SuperAggregate",
        raw={
            "groupBy": [{"columnName": "CUST_ID"}, {"columnName": "LOC_ID"}],
            "aggregations": [{"function": "MAX", "columnName": "ACTIVE"}],
        },
    )
    aggs = extract_aggregates(node)
    assert len(aggs) == 1
    assert aggs[0].group_by == ["CUST_ID", "LOC_ID"]
    assert aggs[0].aggregations[0]["function"] == "MAX"


def test_extract_filters():
    node = Node(
        id="c1", name="Clean 2", base_type="container",
        node_type=".v1.Container",
        raw={"filterExpression": '([STATUS] == "Active")'},
    )
    filters = extract_filters(node)
    assert len(filters) == 1
    assert "STATUS" in filters[0]["expression"]


def test_topological_sort(tfl_path):
    data = read_tfl(tfl_path)
    nodes, adj, rev_adj = build_graph(data)
    order = topological_sort(nodes, adj, rev_adj, "n3")
    assert order.index("n1") < order.index("n2")
    assert order.index("n2") < order.index("n3")


def test_parse_tfl_full(tfl_path):
    fg = parse_tfl(tfl_path, region="Haller")
    assert fg.region == "Haller"
    assert len(fg.nodes) == 3
    assert fg.output_node_id == "n3"
    assert len(fg.topo_order) == 3
