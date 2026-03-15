"""CLI entry point for the TFL → Snowflake SQL Transpiler."""
from __future__ import annotations

import sys
from pathlib import Path

import click

from .analyzer import run_diff
from .emitter import emit_all, emit_diff_report
from .models import RegionDiff
from .parser import parse_tfl
from .validator import run_all_validations


@click.command()
@click.argument("flows", nargs=-1, required=True, type=click.Path(exists=True))
@click.option(
    "--target-schema",
    default="S",
    show_default=True,
    help="Schema prefix to use in place of S.",
)
@click.option(
    "--regions",
    default=None,
    help="Comma-separated region names matching the flow files in order. Default: auto-detect from filename.",
)
@click.option(
    "--output-dir",
    default="./output",
    show_default=True,
    type=click.Path(),
    help="Directory to write generated SQL files.",
)
@click.option(
    "--dialect",
    default="snowflake",
    show_default=True,
    help="Target SQL dialect.",
)
@click.option(
    "--drop-columns",
    default=None,
    help='Comma-separated column names to replace with NULL placeholders.',
)
@click.option(
    "--no-confirm",
    is_flag=True,
    default=False,
    help="Skip confirmation prompt after diff report.",
)
def main(
    flows: tuple[str, ...],
    target_schema: str,
    regions: str | None,
    output_dir: str,
    dialect: str,
    drop_columns: str | None,
    no_confirm: bool,
) -> None:
    """TFL → Snowflake SQL Transpiler.

    Reads one or more .tfl files and emits production-ready Snowflake SQL.
    Multiple files are treated as regional variants and cross-region diff
    is run automatically.
    """
    output_path = Path(output_dir)

    # 1. Parse region names
    if regions:
        region_list = [r.strip() for r in regions.split(",")]
    else:
        region_list = [_detect_region(f) for f in flows]

    if len(region_list) != len(flows):
        click.echo(
            f"Error: {len(region_list)} regions provided but {len(flows)} flow files given.",
            err=True,
        )
        sys.exit(1)

    # Parse drop columns
    drop_set: set[str] = set()
    if drop_columns:
        drop_set = {c.strip() for c in drop_columns.split(",")}

    click.echo(f"Parsing {len(flows)} flow file(s)...")

    # 1. Parse each .tfl → FlowGraph
    parsed_flows = []
    for flow_path, region in zip(flows, region_list):
        click.echo(f"  >> {Path(flow_path).name} (region: {region})")
        fg = parse_tfl(flow_path, region=region)
        parsed_flows.append(fg)

    click.echo(f"\nParsed {sum(len(f.nodes) for f in parsed_flows)} total nodes.")
    click.echo(f"Found {sum(len(f.formulas) for f in parsed_flows)} formulas.")
    click.echo(f"Found {sum(len(f.joins) for f in parsed_flows)} joins.")

    # 2. Run cross-region diff → RegionDiff
    region_pairs = [(r, g) for r, g in zip(region_list, parsed_flows)]
    diff = run_diff(region_pairs) if len(parsed_flows) > 1 else RegionDiff()

    # 3. Print/write 00_diff_report.md
    if len(parsed_flows) > 1:
        click.echo("\nRunning cross-region diff...")
        diff_content = emit_diff_report(diff, region_list)
        output_path.mkdir(parents=True, exist_ok=True)
        (output_path / "00_diff_report.md").write_text(diff_content, encoding="utf-8")
        click.echo(f"  Diff report written to {output_path / '00_diff_report.md'}")

        # 4. If suspected bugs and not --no-confirm: prompt
        if diff.suspected_bugs:
            click.echo(f"\n[WARNING] {len(diff.suspected_bugs)} suspected bug(s) found!")
            for bug in diff.suspected_bugs:
                click.echo(f"  - [{bug['type']}] {bug.get('region', '?')}: {bug.get('formula', bug.get('source_col', '?'))}")

            if not no_confirm:
                if not click.confirm("\nSuspected bugs found. Continue with SQL generation?"):
                    click.echo("Aborted.")
                    sys.exit(0)

    # 5. Column lineage / pruning (handled inside emit_all)

    # 6. Emit 01–05 SQL files
    click.echo("\nGenerating SQL files...")
    source_filenames = [str(f) for f in flows]
    emit_all(
        regions=region_pairs,
        diff=diff,
        output_dir=str(output_path),
        target_schema=target_schema,
        drop_columns=drop_set,
        source_filenames=source_filenames,
    )

    for i in range(1, 6):
        fname = f"0{i}_{'lookup_ctes' if i==1 else 'jobs_cte' if i==2 else 'line_items_cte' if i==3 else 'aggregation_cte' if i==4 else 'final_select'}.sql"
        click.echo(f"  [ok] {fname}")

    # 7. Run validator → write 00_validation_report.md
    click.echo("\nRunning validation checks...")
    report = run_all_validations(parsed_flows, output_path, drop_set)
    click.echo(f"  Validation report written to {output_path / '00_validation_report.md'}")

    # 8. Print summary
    from .formula import coverage_report
    all_formulas = [(f.output_column, f.tableau_expression) for fg in parsed_flows for f in fg.formulas]
    if all_formulas:
        cov = coverage_report(all_formulas)
        click.echo(f"\nFormula coverage: {cov['coverage_pct']}% ({cov['translated']}/{cov['total']})")

    click.echo("\nDone!")


def _detect_region(flow_path: str) -> str:
    """Auto-detect region from filename."""
    name = Path(flow_path).stem.upper()
    region_map = {
        "_HA_": "Haller",
        "_HA.": "Haller",
        "_HA ": "Haller",
        "HALLER": "Haller",
        "_NE_": "New England",
        "_NE.": "New England",
        "_NE ": "New England",
        "_UNI_": "Long Island",
        "_UNI.": "Long Island",
        "_WE_": "New Jersey",
        "_WE.": "New Jersey",
    }
    for pattern, region in region_map.items():
        if pattern in name or name.startswith(pattern.strip("_. ")):
            return region
    return Path(flow_path).stem


if __name__ == "__main__":
    main()
