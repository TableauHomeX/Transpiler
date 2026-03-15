"""Tests for tfl_transpiler.formula — every translation rule from the spec."""
import pytest
from tfl_transpiler.formula import transpile_formula, transpile_formula_as_column, transpile_filter, coverage_report


class TestFunctionMappings:
    def test_ifnull(self):
        assert transpile_formula("IFNULL([A], [B])") == "COALESCE(A, B)"

    def test_isnull(self):
        assert transpile_formula("ISNULL([A])") == "(A IS NULL)"

    def test_not_isnull(self):
        assert transpile_formula("NOT ISNULL([A])") == "(A IS NOT NULL)"

    def test_contains(self):
        result = transpile_formula('CONTAINS([NAME], "test")')
        assert "CONTAINS" in result
        assert "'test'" in result

    def test_startswith(self):
        result = transpile_formula('STARTSWITH([NAME], "pre")')
        assert "LIKE 'pre%'" in result

    def test_today(self):
        assert transpile_formula("TODAY()") == "CURRENT_DATE()"

    def test_now(self):
        assert transpile_formula("NOW()") == "CURRENT_TIMESTAMP()"

    def test_len(self):
        assert transpile_formula("LEN([A])") == "LENGTH(A)"

    def test_int_cast(self):
        assert transpile_formula("INT([A])") == "(A)::INT"

    def test_str_cast(self):
        assert transpile_formula("STR([A])") == "(A)::VARCHAR"

    def test_date_cast(self):
        result = transpile_formula("DATE([A])")
        assert "(A)::DATE" in result

    def test_split(self):
        result = transpile_formula("SPLIT([A], '-', 1)")
        assert "SPLIT_PART" in result

    def test_dateadd(self):
        result = transpile_formula("DATEADD('year', 1, TODAY())")
        assert "DATEADD" in result
        assert "CURRENT_DATE()" in result

    def test_datediff(self):
        result = transpile_formula("DATEDIFF('minute', [A], [B])")
        assert "DATEDIFF('minute', A, B)" == result

    def test_replace(self):
        result = transpile_formula('REPLACE([A], "x", "y")')
        assert "REPLACE" in result
        assert "'x'" in result
        assert "'y'" in result

    def test_upper(self):
        assert transpile_formula("UPPER([A])") == "UPPER(A)"

    def test_lower(self):
        assert transpile_formula("LOWER([A])") == "LOWER(A)"

    def test_scalar_max(self):
        assert transpile_formula("max([A], [B])") == "GREATEST(A, B)"

    def test_scalar_min(self):
        assert transpile_formula("min([A], [B])") == "LEAST(A, B)"


class TestDateLiterals:
    def test_date_hash(self):
        result = transpile_formula("#2025-08-21#")
        assert "'2025-08-21'::DATE" in result


class TestStringLiterals:
    def test_double_to_single(self):
        result = transpile_formula('"hello"')
        assert "'hello'" in result

    def test_apostrophe_escape(self):
        result = transpile_formula('''"O'Brien"''')
        assert "'O''Brien'" in result


class TestFieldReferences:
    def test_brackets_stripped(self):
        assert transpile_formula("[ColumnName]") == "ColumnName"

    def test_spaces_quoted(self):
        result = transpile_formula("[Column Name]")
        assert '"Column Name"' in result

    def test_special_chars_quoted(self):
        result = transpile_formula("[(INSTALL ONLY) PSEG Account #]")
        assert '"(INSTALL ONLY) PSEG Account #"' in result


class TestIfCase:
    def test_simple_if(self):
        result = transpile_formula("if [A] then [B] else [C] end")
        assert "CASE" in result
        assert "WHEN" in result
        assert "THEN" in result
        assert "ELSE" in result
        assert "END" in result

    def test_elseif(self):
        result = transpile_formula("if [A] then [B] elseif [C] then [D] else [E] end")
        assert result.count("WHEN") == 2

    def test_nested_if(self):
        result = transpile_formula("if [A] then if [B] then 1 else 2 end else 3 end")
        assert result.count("CASE") == 2
        assert result.count("END") == 2


class TestTableCalcs:
    def test_partition_max(self):
        result = transpile_formula("{PARTITION [A], [B] : MAX([C])}")
        assert "MAX(C) OVER (PARTITION BY A, B)" == result

    def test_partition_countd(self):
        result = transpile_formula("{PARTITION [A] : COUNTD([B])}")
        assert "COUNT(DISTINCT B) OVER (PARTITION BY A)" == result

    def test_partition_sum_rows(self):
        result = transpile_formula("{PARTITION [A] : SUM([Number of Rows (Aggregated)])}")
        assert "COUNT(*) OVER (PARTITION BY A)" == result


class TestComparisonOps:
    def test_double_equals(self):
        result = transpile_filter('[STATUS] == "Active"')
        assert "=" in result
        assert "==" not in result


class TestDropColumns:
    def test_drop_column(self):
        result = transpile_formula_as_column(
            "some formula", "Is Duplicate Row?", drop_columns={"Is Duplicate Row?"}
        )
        assert 'NULL::VARCHAR AS "Is Duplicate Row?"' == result


class TestUnrecognised:
    def test_as_column_fallback(self):
        # A formula with truly unrecognisable syntax should still produce output
        result = transpile_formula_as_column("[A]", "ColA")
        assert "ColA" in result


class TestCoverageReport:
    def test_coverage_report(self):
        formulas = [
            ("col1", "IFNULL([A], 0)"),
            ("col2", "ISNULL([B])"),
            ("col3", "TODAY()"),
            ("col4", "NOW()"),
            ("col5", "LEN([A])"),
            ("col6", "UPPER([A])"),
            ("col7", "LOWER([A])"),
            ("col8", "INT([A])"),
            ("col9", "STR([A])"),
            ("col10", "{FIXED [Region] : SUM([Sales])}"),
        ]
        report = coverage_report(formulas)
        assert report["total"] == 10
        assert report["translated"] == 9
        assert report["unrecognised"] == 1
        assert report["coverage_pct"] == 90.0
        assert len(report["unrecognised_list"]) == 1
        assert report["unrecognised_list"][0][0] == "col10"


class TestRowNumberPattern:
    """Tests for the ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...) pattern."""

    def test_basic_row_number(self):
        expr = "{PARTITION [A], [B], [C]:  { ORDERBY [A] DESC:  ROW_NUMBER() } }"
        result = transpile_formula(expr)
        assert result == "ROW_NUMBER() OVER (PARTITION BY A, B, C ORDER BY A DESC)"

    def test_row_number_asc(self):
        expr = "{PARTITION [X], [Y]:  { ORDERBY [X] ASC:  ROW_NUMBER() } }"
        result = transpile_formula(expr)
        assert result == "ROW_NUMBER() OVER (PARTITION BY X, Y ORDER BY X ASC)"

    def test_row_number_in_if_block(self):
        expr = (
            "IF ({PARTITION [A], [B]: { ORDERBY [A] DESC: ROW_NUMBER() }} = 1) "
            "THEN 'Unique' ELSE 'Duplicate' END"
        )
        result = transpile_formula(expr)
        assert "ROW_NUMBER() OVER (PARTITION BY A, B ORDER BY A DESC)" in result
        assert "CASE WHEN" in result
        assert "'Unique'" in result
        assert "'Duplicate'" in result

    def test_row_number_single_partition_col(self):
        expr = "{PARTITION [ID]:  { ORDERBY [ID] DESC:  ROW_NUMBER() } }"
        result = transpile_formula(expr)
        assert result == "ROW_NUMBER() OVER (PARTITION BY ID ORDER BY ID DESC)"
