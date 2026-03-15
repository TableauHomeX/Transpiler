"""Tests for UNION ALL branch column alignment."""
import pytest
import re

from tfl_transpiler.emitter import _emit_union_branch


class TestUnionBranchAlignment:
    def test_all_columns_present(self):
        """All branches must have the same output columns in the same order."""
        all_output_columns = ["ID", "NAME", "STATUS", "AMOUNT"]

        branch1 = _emit_union_branch(
            branch_columns=["ID", "NAME", "STATUS", "AMOUNT"],
            source_table="INVOICES",
            schema="S",
            branch_mappings={"ID": "ID", "NAME": "NAME", "STATUS": "STATUS", "AMOUNT": "AMOUNT"},
            all_output_columns=all_output_columns,
        )

        branch2 = _emit_union_branch(
            branch_columns=["ID", "NAME"],
            source_table="RETURNS",
            schema="S",
            branch_mappings={"ID": "ID", "NAME": "NAME"},
            all_output_columns=all_output_columns,
            null_types={"STATUS": "VARCHAR", "AMOUNT": "FLOAT"},
        )

        # Both branches should have 4 columns
        count1 = branch1.count(",") + 1  # approximate
        count2 = branch2.count(",") + 1
        # Count SELECT lines (each column on its own line)
        lines1 = [l.strip() for l in branch1.split("\n") if l.strip() and not l.strip().startswith(("SELECT", "FROM"))]
        lines2 = [l.strip() for l in branch2.split("\n") if l.strip() and not l.strip().startswith(("SELECT", "FROM"))]
        assert len(lines1) == len(lines2), f"Column count mismatch: {len(lines1)} vs {len(lines2)}"

    def test_null_placeholders_typed(self):
        """Missing columns should use NULL::<TYPE> placeholders."""
        result = _emit_union_branch(
            branch_columns=["ID"],
            source_table="RETURNS",
            schema="S",
            branch_mappings={"ID": "ID"},
            all_output_columns=["ID", "AMOUNT", "STATUS"],
            null_types={"AMOUNT": "FLOAT", "STATUS": "VARCHAR"},
        )
        assert "NULL::FLOAT AS AMOUNT" in result
        assert "NULL::VARCHAR AS STATUS" in result

    def test_aliased_columns(self):
        """Columns with non-trivial mappings should be aliased."""
        result = _emit_union_branch(
            branch_columns=["ID_INACTIVE", "NAME_INACTIVE"],
            source_table="TECH_INACTIVE",
            schema="S",
            branch_mappings={"ID_INACTIVE": "ID", "NAME_INACTIVE": "NAME"},
            all_output_columns=["ID", "NAME"],
        )
        assert "ID_INACTIVE AS ID" in result
        assert "NAME_INACTIVE AS NAME" in result

    def test_identity_mappings_no_alias(self):
        """Identity mappings should not produce aliases."""
        result = _emit_union_branch(
            branch_columns=["ID", "NAME"],
            source_table="TECH",
            schema="S",
            branch_mappings={"ID": "ID", "NAME": "NAME"},
            all_output_columns=["ID", "NAME"],
        )
        # Should have plain column names, not "ID AS ID"
        lines = [l.strip().rstrip(",") for l in result.split("\n") if l.strip() and not l.strip().startswith(("SELECT", "FROM"))]
        assert "ID" in lines
        assert "NAME" in lines


class TestMultiBranchColumnCount:
    def test_five_branches_same_count(self):
        """Simulate 5 UNION ALL branches (like PROC_LINE_ITEMS) and verify column counts match."""
        all_cols = [f"COL_{i}" for i in range(10)]
        null_types = {c: "VARCHAR" for c in all_cols}

        branches = []
        for i in range(5):
            # Each branch has a subset of columns
            available = all_cols[:5 + i]  # varying number of real columns
            mappings = {c: c for c in available}
            sql = _emit_union_branch(
                branch_columns=available,
                source_table=f"TABLE_{i}",
                schema="S",
                branch_mappings=mappings,
                all_output_columns=all_cols,
                null_types=null_types,
            )
            branches.append(sql)

        # Count columns in each branch (lines between SELECT and FROM)
        counts = []
        for sql in branches:
            lines = [l for l in sql.split("\n") if l.strip() and not l.strip().startswith(("SELECT", "FROM"))]
            counts.append(len(lines))

        assert len(set(counts)) == 1, f"Mismatched column counts across branches: {counts}"
