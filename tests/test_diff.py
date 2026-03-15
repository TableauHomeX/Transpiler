"""Tests for tfl_transpiler.analyzer — cross-region diff, lineage, topo."""
import pytest
from tfl_transpiler.analyzer import (
    run_diff,
    diff_flows,
    detect_formula_diffs,
    detect_join_diffs,
    detect_union_diffs,
    detect_filter_diffs,
    detect_table_diffs,
    detect_suspected_bugs,
    column_lineage,
    needed_columns,
    ancestor_nodes,
)
from tfl_transpiler.models import (
    FlowGraph,
    FormulaNode,
    UnionBranch,
    JoinNode,
    JoinCondition,
    AggregateNode,
    ColumnLineage,
)


def _make_flow(region: str, formulas=None, unions=None, joins=None,
               filters=None, source_tables=None, source_table_fields=None,
               topo_order=None, adj=None, rev_adj=None, output_node_id=None):
    return FlowGraph(
        source_file=f"{region}.tfl",
        region=region,
        formulas=formulas or [],
        unions=unions or [],
        joins=joins or [],
        filters=filters or [],
        source_tables=source_tables or [],
        source_table_fields=source_table_fields or {},
        topo_order=topo_order or [],
        adj=adj or {},
        rev_adj=rev_adj or {},
        output_node_id=output_node_id,
    )


# ---------------------------------------------------------------------------
# 1. Single region → empty diff
# ---------------------------------------------------------------------------
class TestNoSingleRegionDiff:
    def test_no_diff_single_region(self):
        f1 = _make_flow("Haller", formulas=[FormulaNode("Col", "expr1")])
        diff = run_diff([("Haller", f1)])
        assert diff.suspected_bugs == []
        assert diff.intentional_differences == []
        assert diff.shared_logic == []


# ---------------------------------------------------------------------------
# 2. Formula diff detected
# ---------------------------------------------------------------------------
class TestFormulaDiff:
    def test_formula_diff_detected(self):
        f1 = _make_flow("Haller", formulas=[FormulaNode("Col", "expr1")])
        f2 = _make_flow("NE", formulas=[FormulaNode("Col", "expr2")])
        diff = run_diff([("Haller", f1), ("NE", f2)])
        assert any(d["type"] == "formula" for d in diff.intentional_differences)

    def test_identical_formulas_shared(self):
        f1 = _make_flow("Haller", formulas=[FormulaNode("Col", "expr1")])
        f2 = _make_flow("NE", formulas=[FormulaNode("Col", "expr1")])
        diff = run_diff([("Haller", f1), ("NE", f2)])
        assert any("identical" in s for s in diff.shared_logic)

    def test_detect_formula_diffs_api(self):
        f1 = _make_flow("Haller", formulas=[FormulaNode("Col", "expr1")])
        f2 = _make_flow("NE", formulas=[FormulaNode("Col", "expr2")])
        diffs = detect_formula_diffs([("Haller", f1), ("NE", f2)])
        assert len(diffs) == 1
        assert diffs[0]["formula_name"] == "Col"
        assert diffs[0]["region_a"] == "Haller"
        assert diffs[0]["expr_a"] == "expr1"


# ---------------------------------------------------------------------------
# 3. Hardcoded company name
# ---------------------------------------------------------------------------
class TestHardcodedCompanyName:
    def test_hardcoded_company_name(self):
        f1 = _make_flow("Haller", formulas=[
            FormulaNode("Region", 'if [X] == "New England" then 1 else 0 end')
        ])
        f2 = _make_flow("NE", formulas=[
            FormulaNode("Region", 'if [X] == "New England" then 1 else 0 end')
        ])
        bugs = detect_suspected_bugs([("Haller", f1), ("NE", f2)])
        assert any(b["type"] == "hardcoded_company" for b in bugs)
        bug_regions = [b["region"] for b in bugs if b["type"] == "hardcoded_company"]
        assert "Haller" in bug_regions
        # NE matches "New England" so should NOT be flagged
        assert "NE" not in bug_regions


# ---------------------------------------------------------------------------
# 4. Swapped delta keys
# ---------------------------------------------------------------------------
class TestSwappedDeltaKeys:
    def test_swapped_delta_keys(self):
        branch = UnionBranch("NS1", {
            "PRECOG_DELTA_KEY_EMPLOYEES": "PRECOG_DELTA_VERSION_TECHNICIANS"
        })
        f1 = _make_flow("NE", unions=[[branch]])
        bugs = detect_suspected_bugs([("NE", f1)])
        assert any(b["type"] == "swapped_delta_keys" for b in bugs)
        bug = next(b for b in bugs if b["type"] == "swapped_delta_keys")
        assert bug["region"] == "NE"
        assert "location" in bug
        assert "detail" in bug


# ---------------------------------------------------------------------------
# 5. INACTIVE suffix not stripped
# ---------------------------------------------------------------------------
class TestInactiveSuffix:
    def test_inactive_suffix_not_stripped(self):
        branch = UnionBranch("NS1", {"STATUS_INACTIVE": "STATUS_INACTIVE"})
        f1 = _make_flow("NE", unions=[[branch]])
        bugs = detect_suspected_bugs([("NE", f1)])
        assert any(b["type"] == "inactive_suffix" for b in bugs)


# ---------------------------------------------------------------------------
# 6. Join type diff
# ---------------------------------------------------------------------------
class TestJoinTypeDiff:
    def test_join_type_diff(self):
        j1 = JoinNode("j1", "left", [JoinCondition("A", "B")])
        j2 = JoinNode("j1", "inner", [JoinCondition("A", "B")])
        f1 = _make_flow("Haller", joins=[j1])
        f2 = _make_flow("NE", joins=[j2])
        diff = run_diff([("Haller", f1), ("NE", f2)])
        assert any(d["type"] == "join_type" for d in diff.intentional_differences)

    def test_detect_join_diffs_api(self):
        j1 = JoinNode("j1", "left", [JoinCondition("A", "B")])
        j2 = JoinNode("j1", "inner", [JoinCondition("A", "B")])
        diffs = detect_join_diffs([
            ("Haller", _make_flow("Haller", joins=[j1])),
            ("NE", _make_flow("NE", joins=[j2])),
        ])
        assert len(diffs) == 1
        assert diffs[0]["join_type_a"] == "left"
        assert diffs[0]["join_type_b"] == "inner"


# ---------------------------------------------------------------------------
# 7. Source table diff
# ---------------------------------------------------------------------------
class TestSourceTableDiff:
    def test_source_table_diff(self):
        f1 = _make_flow("Haller", source_tables=["TECH", "JOBS"])
        f2 = _make_flow("NE", source_tables=["TECH"])
        diff = run_diff([("Haller", f1), ("NE", f2)])
        assert any(d["type"] == "source_table" for d in diff.intentional_differences)

    def test_detect_table_diffs_api(self):
        diffs = detect_table_diffs([
            ("Haller", _make_flow("Haller", source_tables=["TECH", "JOBS"])),
            ("NE", _make_flow("NE", source_tables=["TECH"])),
        ])
        assert len(diffs) == 1
        assert diffs[0]["table_name"] == "JOBS"
        assert "Haller" in diffs[0]["present_in"]
        assert "NE" in diffs[0]["absent_in"]


# ---------------------------------------------------------------------------
# 8. Column lineage — join key
# ---------------------------------------------------------------------------
class TestColumnLineageJoinKey:
    def test_column_lineage_join_key(self):
        graph = _make_flow(
            "Haller",
            joins=[JoinNode("j1", "inner", [JoinCondition("EMP_ID", "TECH_ID")])],
            source_table_fields={
                "EMPLOYEES": [{"name": "EMP_ID", "type": "integer"}],
                "TECHNICIANS": [{"name": "TECH_ID", "type": "integer"}],
            },
            source_tables=["EMPLOYEES", "TECHNICIANS"],
        )
        nc = needed_columns(graph)
        assert "EMP_ID" in nc["EMPLOYEES"]
        assert "TECH_ID" in nc["TECHNICIANS"]


# ---------------------------------------------------------------------------
# 9. Column lineage — formula input
# ---------------------------------------------------------------------------
class TestColumnLineageFormulaInput:
    def test_column_lineage_formula_input(self):
        graph = _make_flow(
            "Haller",
            formulas=[FormulaNode("Result", 'IF [STATUS] == "active" THEN [AMOUNT] ELSE 0 END')],
            source_table_fields={
                "ORDERS": [
                    {"name": "STATUS", "type": "string"},
                    {"name": "AMOUNT", "type": "real"},
                    {"name": "UNUSED_COL", "type": "string"},
                ],
            },
            source_tables=["ORDERS"],
        )
        nc = needed_columns(graph)
        assert "STATUS" in nc["ORDERS"]
        assert "AMOUNT" in nc["ORDERS"]
        # UNUSED_COL is not referenced anywhere
        assert "UNUSED_COL" not in nc["ORDERS"]


# ---------------------------------------------------------------------------
# 10. Ancestor nodes prunes unreachable
# ---------------------------------------------------------------------------
class TestAncestorNodesPrunesUnreachable:
    def test_ancestor_nodes_prunes_unreachable(self):
        # Graph: A -> B -> C (output), D -> E (dead end)
        graph = _make_flow(
            "Haller",
            topo_order=["A", "D", "B", "E", "C"],
            adj={"A": ["B"], "B": ["C"], "D": ["E"]},
            rev_adj={"B": ["A"], "C": ["B"], "E": ["D"]},
            output_node_id="C",
        )
        result = ancestor_nodes(graph, "C")
        assert "A" in result
        assert "B" in result
        assert "C" in result
        assert "D" not in result
        assert "E" not in result
        # Should be in topo order
        assert result.index("A") < result.index("B")
        assert result.index("B") < result.index("C")


# ---------------------------------------------------------------------------
# Legacy API backward compat
# ---------------------------------------------------------------------------
class TestLegacyAPI:
    def test_diff_flows_still_works(self):
        f1 = _make_flow("Haller", formulas=[FormulaNode("Col", "expr1")])
        f2 = _make_flow("NE", formulas=[FormulaNode("Col", "expr2")])
        diff = diff_flows([f1, f2])
        assert any(d["type"] == "formula" for d in diff.intentional_differences)
