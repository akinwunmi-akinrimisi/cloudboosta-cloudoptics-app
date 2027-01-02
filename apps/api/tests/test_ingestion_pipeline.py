"""CUR 2.0 -> FOCUS -> daily aggregates, against the synthetic fixture (no database)."""

import io
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from cloudoptics.ingestion.aggregate import DailyAggregator, DailyCost, none_first, tag_hash
from cloudoptics.ingestion.focus import normalise
from cloudoptics.ingestion.pipeline import load_export
from cloudoptics.ingestion.quality import QualityChecks, blocked
from cloudoptics.ingestion.source import (
    ExportTooLargeError,
    LocalExportSource,
    Manifest,
    ManifestError,
    S3ExportSource,
    manifest_keys,
    parse_manifest,
)
from cur_fixture import BillingPeriod, generate, write_export
from cur_fixture.generator import SP_UTILISATION

SEPT = BillingPeriod(2026, 9)


def focus_of(table: pa.Table) -> pa.Table:
    return normalise(table.combine_chunks().to_batches()[0])


def sum_where(table: pa.Table, column: str, where: str, value: str) -> float:
    return pc.sum(table.filter(pc.equal(table[where], value))[column]).as_py() or 0.0


def test_billed_cost_is_the_invoice_total() -> None:
    raw = generate(SEPT).table
    focus = focus_of(raw)
    assert pc.sum(focus["BilledCost"]).as_py() == pytest.approx(
        pc.sum(raw["line_item_unblended_cost"]).as_py()
    )


def test_charge_categories_and_local_zone_region() -> None:
    focus = focus_of(generate(SEPT, restate=True).table)
    by_type = dict(
        zip(focus["x_LineItemType"].to_pylist(), focus["ChargeCategory"].to_pylist(), strict=True)
    )
    assert by_type["SavingsPlanCoveredUsage"] == "Usage"
    assert by_type["SavingsPlanRecurringFee"] == "Purchase"
    assert by_type["Credit"] == "Credit"
    assert by_type["Refund"] == "Credit"
    assert by_type["Tax"] == "Tax"
    lagos = focus.filter(pc.equal(focus["ResourceId"], "i-0lagosedge0000001"))
    assert set(lagos["RegionId"].to_pylist()) == {"af-south-1-los-1"}
    assert set(focus["ServiceCategory"].to_pylist()) >= {"Compute", "Databases", "Networking"}


def test_savings_plan_is_amortised_without_changing_the_total() -> None:
    raw = generate(SEPT).table
    agg = DailyAggregator()
    agg.update(focus_of(raw))
    rows = agg.finish()
    billed = sum(r.billed_cost for r in rows)
    effective = sum(r.effective_cost for r in rows)
    assert effective == pytest.approx(billed, abs=Decimal("0.0001"))

    fee = sum(
        r.effective_cost for r in rows if r.service_code == "ComputeSavingsPlans"
    )  # the unused commitment only
    fee_billed = sum(r.billed_cost for r in rows if r.service_code == "ComputeSavingsPlans")
    assert float(fee) == pytest.approx(float(fee_billed) * (1 - SP_UTILISATION), rel=1e-4)


def test_commitment_columns_take_precedence_when_exported() -> None:
    raw = generate(SEPT).table
    is_fee = pc.equal(raw["line_item_line_item_type"], "SavingsPlanRecurringFee")
    fee = raw["line_item_unblended_cost"]
    total = pc.if_else(is_fee, fee, pa.scalar(None, pa.float64()))
    used = pc.if_else(is_fee, pc.multiply(fee, 0.5), pa.scalar(None, pa.float64()))
    raw = raw.append_column("savings_plan_total_commitment_to_date", total).append_column(
        "savings_plan_used_commitment", used
    )
    focus = focus_of(raw)
    fees = focus.filter(pc.equal(focus["x_LineItemType"], "SavingsPlanRecurringFee"))
    assert pc.sum(fees["EffectiveCost"]).as_py() == pytest.approx(
        pc.sum(fees["BilledCost"]).as_py() * 0.5
    )
    assert set(fees["x_CommitmentKind"].to_pylist()) == {None}


def test_daily_grain_and_tag_sets() -> None:
    agg = DailyAggregator()
    focus = focus_of(generate(SEPT).table)
    for batch in focus.to_batches(max_chunksize=50):  # merging partial batches is exact
        agg.update(pa.Table.from_batches([batch]))
    rows = agg.finish()
    assert {r.usage_date.day for r in rows} == set(range(1, 31))
    assert {r.account_id for r in rows} == {"111111111111", "222222222222", "333333333333"}
    digest, pairs = tag_hash([("user_env", "prod"), ("user_app", "web")])
    assert digest in agg.tag_sets
    assert agg.tag_sets[digest] == pairs == {"user_app": "web", "user_env": "prod"}
    assert agg.accounts["333333333333"] == "demo-dev"

    single = DailyAggregator()
    single.update(focus)
    assert sum(r.effective_cost for r in single.finish()) == sum(r.effective_cost for r in rows)


def quality_of(table: pa.Table, manifest_rows: int | None = None):  # type: ignore[no-untyped-def]
    checks = QualityChecks(SEPT.start.date())
    checks.schema(table.schema)
    batch = table.combine_chunks().to_batches()[0]
    checks.update(batch, normalise(batch))
    return checks.finish(manifest_rows if manifest_rows is not None else table.num_rows)


def test_clean_fixture_passes_quality_checks() -> None:
    checks = quality_of(generate(SEPT).table)
    assert not blocked(checks)
    assert {c.id for c in checks} >= {"schema", "completeness", "nulls", "duplicates"}


def test_a_manifest_without_a_row_count_is_not_called_complete(tmp_path: Path) -> None:
    """Completeness is checked against the manifest's ``additionalInfo.rowCount``. Without one
    it could not be checked: a warning that says so (the data loads), never "ok" (review #277,
    shape 14). The fixture writes AWS's documented shape, so a full delivery is "ok"."""
    manifest_path = write_export(generate(SEPT), tmp_path)
    key = manifest_path.relative_to(tmp_path).as_posix()
    source = LocalExportSource(tmp_path)
    counted = parse_manifest(key, manifest_path.read_text(), bucket=None, prefix="")
    rows = generate(SEPT).table.num_rows
    assert counted.num_rows == rows

    def completeness(manifest: Manifest) -> tuple[str, str]:
        loaded = load_export(source, manifest)
        assert loaded.ok
        [check] = [c for c in loaded.checks if c.id == "completeness"]
        return check.status, check.message

    assert completeness(counted) == ("ok", f"{rows} rows read.")
    assert completeness(replace(counted, num_rows=None)) == (
        "warning",
        f"Read {rows} rows; the manifest gives no row count, so whether rows are missing "
        "could not be checked.",
    )


def _day_totals(rows: list[DailyCost]) -> dict[date, tuple[Decimal, ...]]:
    totals: dict[date, tuple[Decimal, ...]] = {}
    for r in rows:
        add = (r.billed_cost, r.effective_cost, r.net_cost, r.list_cost or 0, r.usage_quantity or 0)
        before = totals.get(r.usage_date, (Decimal(0),) * len(add))
        totals[r.usage_date] = tuple(a + b for a, b in zip(before, add, strict=True))
    return totals


def test_untagged_savings_plan_negations_pass_the_checks_with_the_same_daily_totals() -> None:
    """AWS does not document whether a SavingsPlanNegation line carries the covered resource's
    tags (FIXTURE-TAGS). The bill with untagged negations passes every quality check, as the
    default does, and moves no cost between days: each day's billed, effective, net and list
    cost and usage are the same, and so are the resource rows (a negation has no resource ID).
    Only the tag a negation's cost is filed under changes."""
    shared = generate(SEPT).table
    none = generate(SEPT, negation_tags="none").table
    checks = {shape: quality_of(t) for shape, t in (("shared", shared), ("none", none))}
    assert all(c.status == "ok" for c in checks["none"]), checks["none"]
    assert [(c.id, c.status) for c in checks["none"]] == [
        (c.id, c.status) for c in checks["shared"]
    ]
    agg = {shape: DailyAggregator() for shape in ("shared", "none")}
    agg["shared"].update(focus_of(shared))
    agg["none"].update(focus_of(none))
    assert _day_totals(agg["none"].finish()) == _day_totals(agg["shared"].finish())
    assert len(_day_totals(agg["none"].finish())) == SEPT.days
    assert agg["none"].resource_rows() == agg["shared"].resource_rows()
    # The rows do differ: the negation's cost is filed under no tags.
    assert agg["none"].finish() != agg["shared"].finish()


def test_duplicates_row_count_and_currency_block_the_load() -> None:
    table = generate(SEPT).table
    duplicated = pa.concat_tables([table, table.slice(0, 1)])
    assert [c.id for c in quality_of(duplicated) if c.status == "error"] == ["duplicates"]

    short = [c.id for c in quality_of(table, manifest_rows=table.num_rows + 5)]
    assert "completeness" in short
    assert blocked(quality_of(table, manifest_rows=table.num_rows + 5))

    idx = table.schema.get_field_index("line_item_currency_code")
    zar = table.set_column(idx, "line_item_currency_code", pa.array(["ZAR"] * table.num_rows))
    assert [c.id for c in quality_of(zar) if c.status == "error"] == ["currency"]


def test_unexpected_negative_costs_and_unknown_types_only_warn() -> None:
    table = generate(SEPT).table
    idx = table.schema.get_field_index("line_item_line_item_type")
    types = table["line_item_line_item_type"].to_pylist()
    types[0] = "BrandNewType"
    table = table.set_column(idx, "line_item_line_item_type", pa.array(types))
    cost_idx = table.schema.get_field_index("line_item_unblended_cost")
    costs = table["line_item_unblended_cost"].to_pylist()
    costs[types.index("Usage")] = -5.0
    table = table.set_column(cost_idx, "line_item_unblended_cost", pa.array(costs))
    checks = quality_of(table)
    assert not blocked(checks)
    warned = {c.id for c in checks if c.status == "warning"}
    assert warned == {"line_item_types", "negative_costs"}


def write_fixture(root: Path, restate: bool = False) -> None:
    write_export(generate(SEPT, restate=restate), root / "cloudoptics")


def test_load_export_from_a_folder_writes_focus_parquet(tmp_path: Path) -> None:
    write_fixture(tmp_path / "bucket")
    source = LocalExportSource(tmp_path / "bucket")
    keys = manifest_keys(source.list_keys("cloudoptics/"))
    (key,) = keys.values()
    manifest = parse_manifest(key, source.read_text(key), bucket=None, prefix="cloudoptics")
    assert manifest.export_version == "2026-09-v1"

    loaded = load_export(source, manifest, tmp_path / "norm")
    assert loaded.ok
    assert loaded.row_count == manifest.num_rows
    (part,) = (tmp_path / "norm").rglob("*.parquet")
    assert "billing_period=2026-09/version=2026-09-v1" in part.as_posix()
    written = pq.read_table(part)
    assert written.num_rows == manifest.num_rows
    assert {"BilledCost", "EffectiveCost", "_source_file", "_data_version"} <= set(
        written.column_names
    )


def test_missing_required_column_blocks_without_reading_rows(tmp_path: Path) -> None:
    table = generate(SEPT).table.drop_columns(["line_item_usage_account_id"])
    root = tmp_path / "bucket"
    data = root / "p" / "x" / "data" / "BILLING_PERIOD=2026-09" / "x-00001.snappy.parquet"
    data.parent.mkdir(parents=True)
    pq.write_table(table, data)
    meta = root / "p" / "x" / "metadata" / "BILLING_PERIOD=2026-09" / "x-Manifest.json"
    meta.parent.mkdir(parents=True)
    meta.write_text(
        json.dumps(
            {"executionId": "e1", "dataFiles": [f"s3://b/{data.relative_to(root).as_posix()}"]}
        )
    )
    source = LocalExportSource(root)
    key = meta.relative_to(root).as_posix()  # an S3 key, not a Windows path
    manifest = parse_manifest(key, meta.read_text(), bucket="b", prefix="p")
    loaded = load_export(source, manifest)
    assert not loaded.ok
    assert loaded.rows == []
    assert [c.id for c in loaded.checks if c.status == "error"] == ["schema"]


def test_manifest_parsing() -> None:
    key = "cur/exp/metadata/BILLING_PERIOD=2026-10/exp-Manifest.json"
    body = json.dumps(
        {
            "executionId": "abc",
            "dataFiles": ["s3://bkt/cur/exp/data/BILLING_PERIOD=2026-10/exp-00001.snappy.parquet"],
            "additionalInfo": {"rowCount": 10},
        }
    )
    m = parse_manifest(key, body, bucket="bkt", prefix="cur")
    assert m.billing_period.isoformat() == "2026-10-01"
    assert m.data_keys == ("cur/exp/data/BILLING_PERIOD=2026-10/exp-00001.snappy.parquet",)
    assert m.num_rows == 10
    # The row count is where AWS documents it (``additionalInfo.rowCount``); a top-level
    # ``numRows``, which our own fixture once wrote, is no row count (review #277).
    undocumented = json.dumps({"executionId": "abc", "dataFiles": [], "numRows": 10})
    assert parse_manifest(key, undocumented, bucket="bkt", prefix="cur").num_rows is None
    with pytest.raises(ManifestError, match="outside"):
        parse_manifest(key, body, bucket="other", prefix="cur")
    with pytest.raises(ManifestError):
        parse_manifest(key, "{}", bucket="bkt", prefix="cur")
    with pytest.raises(ManifestError):
        parse_manifest(key, "not json", bucket="bkt", prefix="cur")
    assert manifest_keys(
        [key, "cur/exp/data/BILLING_PERIOD=2026-10/exp-00001.snappy.parquet", "cur/other.json"]
    ) == {m.billing_period: key}


def test_local_source_refuses_paths_outside_its_folder(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        LocalExportSource(tmp_path).read_text("../secret")


def test_local_source_lists_bucket_keys_on_every_os(tmp_path: Path) -> None:
    """The folder lists keys as the bucket does, with "/" whatever the OS. On Windows it gave
    "cur\\exp\\metadata\\...": the prefix and the manifest pattern never matched, so a folder
    export loaded 0 rows there and 19 fixture tests failed on Windows only."""
    key = "cur/exp/metadata/BILLING_PERIOD=2026-10/exp-Manifest.json"
    (tmp_path / key).parent.mkdir(parents=True)
    (tmp_path / key).write_text("{}")
    (tmp_path / "other.json").write_text("{}")
    source = LocalExportSource(tmp_path)
    assert source.list_keys("cur/exp/") == [key]
    assert source.list_keys("") == [key, "other.json"]
    assert manifest_keys(source.list_keys("cur/")) == {date(2026, 10, 1): key}
    assert source.read_text(key) == "{}"


class FakeS3:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects

    def get_paginator(self, name: str):  # type: ignore[no-untyped-def]
        objects = self.objects

        class Paginator:
            def paginate(self, Bucket: str, Prefix: str):  # type: ignore[no-untyped-def]  # noqa: N803
                keys = [k for k in sorted(objects) if k.startswith(Prefix)]
                yield {"Contents": [{"Key": k} for k in keys[:1]]}
                yield {"Contents": [{"Key": k} for k in keys[1:]]}
                yield {}

        return Paginator()

    def get_object(self, Bucket: str, Key: str):  # type: ignore[no-untyped-def]  # noqa: N803
        return {"Body": io.BytesIO(self.objects[Key])}


def test_s3_source_pages_listings_and_hashes_downloads(tmp_path: Path) -> None:
    source = S3ExportSource(FakeS3({"p/a": b"hello", "p/b": b"{}", "q/c": b""}), "bkt")
    assert source.list_keys("p/") == ["p/a", "p/b"]
    assert source.read_text("p/b") == "{}"
    sha, size = source.download("p/a", tmp_path / "a")
    assert size == 5
    assert sha == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    assert (tmp_path / "a").read_bytes() == b"hello"


# --- limits on what a customer's bucket can make the worker read (audit run 1, 13 and 16) ---


def export_folder(root: Path, tables: list[pa.Table], execution: str = "e1") -> Manifest:
    """An export laid out under ``root`` (keys with forward slashes on every OS)."""
    keys = []
    for i, table in enumerate(tables):
        data = root / "p" / "x" / "data" / "BILLING_PERIOD=2026-09" / f"x-{i:05d}.parquet"
        data.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, data)
        keys.append(f"s3://b/{data.relative_to(root).as_posix()}")
    meta = root / "p" / "x" / "metadata" / "BILLING_PERIOD=2026-09" / "x-Manifest.json"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({"executionId": execution, "dataFiles": keys}))
    return parse_manifest(
        meta.relative_to(root).as_posix(), meta.read_text(), bucket="b", prefix="p"
    )


@pytest.fixture
def limits(monkeypatch):  # type: ignore[no-untyped-def]
    """The process settings, with limits a test may lower (restored afterwards)."""
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()

    def set_limit(**values: int) -> None:
        for name, value in values.items():
            monkeypatch.setattr(settings, name, value)

    return set_limit


@pytest.mark.parametrize(
    "version", ["x/../../../tenant=victim/billing_period=2026-01/version=v", "..", ".", "a\b",
                "a b", "x" * 129]
)  # fmt: skip
def test_execution_id_must_be_one_plain_name(version: str) -> None:
    key = "cur/exp/metadata/BILLING_PERIOD=2026-10/exp-Manifest.json"
    body = json.dumps({"executionId": version, "dataFiles": []})
    with pytest.raises(ManifestError, match="plain name"):
        parse_manifest(key, body, bucket="bkt", prefix="cur")


def test_ordinary_execution_ids_are_kept() -> None:
    key = "cur/exp/metadata/BILLING_PERIOD=2026-10/exp-Manifest.json"
    for version in ("2026-09-v1", "a1b2c3d4-0000-4000-8000-0123456789ab", "run.1_x"):
        body = json.dumps({"executionId": version, "dataFiles": []})
        assert parse_manifest(key, body, bucket="bkt", prefix="cur").export_version == version


def test_normalised_output_stays_in_its_folder(tmp_path: Path) -> None:
    manifest = export_folder(tmp_path / "bucket", [generate(SEPT).table])
    # The audit's example: into another tenant's folder next to this one.
    escaping = replace(
        manifest, export_version="x/../../../tenant=victim/billing_period=2026-01/version=v"
    )
    norm = tmp_path / "norm" / "tenant=attacker"
    with pytest.raises(ManifestError, match="outside its folder"):
        load_export(LocalExportSource(tmp_path / "bucket"), escaping, norm)
    assert not (tmp_path / "norm" / "tenant=victim").exists()


def test_rows_files_and_bytes_are_limited(tmp_path: Path, limits) -> None:  # type: ignore[no-untyped-def]
    table = generate(SEPT).table
    source = LocalExportSource(tmp_path / "bucket")
    manifest = export_folder(tmp_path / "bucket", [table, table.slice(0, 10)])
    assert load_export(source, manifest).row_count == table.num_rows + 10

    limits(cur_max_period_rows=table.num_rows)
    with pytest.raises(ExportTooLargeError, match="rows in the period"):
        load_export(source, manifest)
    # A manifest that says so up front is refused before anything is downloaded.
    with pytest.raises(ExportTooLargeError, match="lists"):
        load_export(LocalExportSource(tmp_path / "nothing"), replace(manifest, num_rows=10**9))

    limits(cur_max_period_rows=10**9, cur_max_period_bytes=100)
    with pytest.raises(ExportTooLargeError, match="byte limit for a period"):
        load_export(source, manifest)

    limits(cur_max_data_files=1)
    with pytest.raises(ExportTooLargeError, match="2 data files"):
        export_folder(tmp_path / "other", [table, table])

    limits(cur_max_manifest_bytes=10)
    with pytest.raises(ExportTooLargeError, match="Manifest"):
        source.read_text(manifest.key)


def test_s3_reads_stop_at_the_limit(tmp_path: Path, limits) -> None:  # type: ignore[no-untyped-def]
    source = S3ExportSource(FakeS3({"p/a": b"hello", "p/m": b"{" + b" " * 40 + b"}"}), "bkt")
    with pytest.raises(ExportTooLargeError):
        source.download("p/a", tmp_path / "a", max_bytes=3)
    assert source.download("p/a", tmp_path / "a", max_bytes=5)[1] == 5
    limits(cur_max_manifest_bytes=20)
    with pytest.raises(ExportTooLargeError, match="Manifest"):
        source.read_text("p/m")


def test_duplicates_are_found_across_batches_and_files(tmp_path: Path) -> None:
    table = generate(SEPT).table
    source = LocalExportSource(tmp_path / "bucket")
    manifest = export_folder(tmp_path / "bucket", [table, table.slice(5, 3)])
    loaded = load_export(source, manifest)
    [dup] = [c for c in loaded.checks if c.id == "duplicates"]
    assert (dup.status, dup.message.split()[0]) == ("error", "3")

    checks = QualityChecks(SEPT.start.date())
    focus = focus_of(table)
    raw = table.combine_chunks().to_batches()[0]
    for start in range(0, table.num_rows, 7):  # many small batches, no duplicates
        checks.update(raw.slice(start, 7), focus.slice(start, 7))
    spill = checks._spill
    assert spill is not None
    [dup] = [c for c in checks.finish(None) if c.id == "duplicates"]
    assert dup.status == "ok"
    assert not Path(spill.name).exists()  # the fingerprint files are removed


def test_only_real_account_ids_become_accounts() -> None:
    focus = focus_of(generate(SEPT).table)
    ids = focus["SubAccountId"].to_pylist()
    bad = ["12345", "abcdefghijkl", "1234567890123", "١٢٣٤٥٦٧٨٩٠١٢"]
    for i, value in enumerate(bad):
        ids[i] = value
    idx = focus.schema.get_field_index("SubAccountId")
    agg = DailyAggregator()
    agg.update(focus.set_column(idx, "SubAccountId", pa.array(ids)))
    assert set(agg.accounts) == {"111111111111", "222222222222", "333333333333"}


# --- CUR-ROBUST: a missing key value never stops a load; V1 and V2 data pages -------------


def with_line(table: pa.Table, **changes: object) -> pa.Table:
    """The bill with one more line: a copy of its first Usage line with a resource ID, with
    ``changes``. The copy's ID is its own, so the duplicate check passes."""
    usage = table.filter(
        pc.and_(
            pc.equal(table["line_item_line_item_type"], "Usage"),
            pc.not_equal(table["line_item_resource_id"], ""),
        )
    )
    row = usage.slice(0, 1).to_pylist()[0] | {"identity_line_item_id": "cur-robust-extra"}
    return pa.concat_tables([table, pa.Table.from_pylist([row | changes], schema=table.schema)])


#: A Usage line with no usage type (CUR writes "" for "not applicable"), 1.25 USD for 2 units.
NO_USAGE_TYPE = {
    "line_item_usage_type": "",
    "line_item_unblended_cost": 1.25,
    "line_item_net_unblended_cost": 1.25,
    "pricing_public_on_demand_cost": 1.25,
    "line_item_usage_amount": 2.0,
}


def test_none_first_orders_none_before_every_value() -> None:
    day1, day2 = date(2026, 9, 1), date(2026, 9, 2)
    keys = [("b", day2), (None, day2), ("a", None), ("a", day1), (None, None)]
    with pytest.raises(TypeError):
        sorted(keys)  # the plain key
    assert sorted(keys, key=lambda k: none_first(*k)) == [
        (None, None),
        (None, day2),
        ("a", None),
        ("a", day1),
        ("b", day2),
    ]
    plain = [("b", day2), ("a", day2), ("a", day1)]
    assert sorted(plain, key=lambda k: none_first(*k)) == sorted(plain)  # order kept


def test_cur_robust_a_usage_line_with_no_usage_type_keeps_its_own_rows() -> None:
    """DEP-TRIAGE-2 finding b: the resource has another usage type that day, so the plain sort
    compared None with a str and the whole export failed (TypeError)."""
    bill = generate(SEPT).table
    extra = with_line(bill, **NO_USAGE_TYPE)
    line = extra.slice(extra.num_rows - 1).to_pylist()[0]
    day = line["line_item_usage_start_date"].date()
    before, after = DailyAggregator(), DailyAggregator()
    before.update(focus_of(bill))
    after.update(focus_of(extra))

    rows = after.resource_rows()
    same = [
        r for r in rows if (r.resource_id, r.usage_date) == (line["line_item_resource_id"], day)
    ]
    blank = same[0]
    assert blank.usage_type == ""  # None first, stored as "" (NOT NULL column)
    assert len({r.usage_type for r in same}) == len(same) >= 2  # its own row, not merged
    assert (blank.effective_cost, blank.usage_quantity, blank.list_cost) == (
        Decimal("1.250000"),
        Decimal("2.000000"),
        Decimal("1.250000"),
    )
    assert [r for r in rows if r is not blank] == before.resource_rows()  # nothing else moves

    # The daily totals count it, in its own group (usage type null), nothing dropped.
    def own(r: DailyCost) -> bool:
        return (r.usage_date, r.account_id, r.service_code, r.charge_category, r.usage_type) == (
            day,
            line["line_item_usage_account_id"],
            line["line_item_product_code"],
            "Usage",
            None,
        )

    daily = after.finish()
    assert [(r.billed_cost, r.effective_cost) for r in daily if own(r)] == [
        (Decimal("1.250000"), Decimal("1.250000"))
    ]
    assert not [r for r in before.finish() if own(r)]
    assert [r for r in daily if not own(r)] == before.finish()


def test_cur_robust_daily_rows_sort_with_no_account() -> None:
    """A line with no account: the nulls check blocks such a bill, but the aggregator is shared
    (Azure bills too), so its sort must not fail either."""
    agg = DailyAggregator()
    agg.update(focus_of(with_line(generate(SEPT).table, line_item_usage_account_id=None)))
    rows = agg.finish()
    assert rows[0].usage_date == date(2026, 9, 1)
    assert rows[0].account_id is None
    assert all(r.account_id is not None for r in rows[1:])


def test_cur_robust_split_rows_sort_with_no_date() -> None:
    bill = generate(SEPT, split=True).table
    splits = bill.filter(pc.not_equal(bill["split_line_item_parent_resource_id"], ""))
    row = splits.slice(0, 1).to_pylist()[0] | {
        "identity_line_item_id": "cur-robust-split",
        "line_item_usage_start_date": None,
    }
    agg = DailyAggregator()
    agg.update(focus_of(pa.concat_tables([bill, pa.Table.from_pylist([row], schema=bill.schema)])))
    rows = agg.split_rows()
    assert rows[0].usage_date is None
    assert all(r.usage_date is not None for r in rows[1:])


def test_cur_robust_a_repeated_tag_key_with_no_value_keeps_the_value() -> None:
    tags = [("user_env", "prod"), ("user_env", None), ("user_app", "web")]
    digest, pairs = tag_hash(tags)
    assert pairs == {"user_app": "web", "user_env": "prod"}
    assert digest == tag_hash([("user_app", "web"), ("user_env", "prod")])[0]


#: PageHeader field 1 (``type``) in Thrift's compact protocol: 0x15 (field 1, i32), then the
#: zigzag varint of DATA_PAGE (0) or DATA_PAGE_V2 (3) (parquet-format parquet.thrift).
PAGE_VERSION = {b"\x15\x00": "1.0", b"\x15\x06": "2.0"}


def data_page_versions(path: Path) -> set[str]:
    """The version of every column chunk's first data page, read from the page headers."""
    with pq.ParquetFile(path) as parquet:
        meta = parquet.metadata
    found: set[str] = set()
    with path.open("rb") as raw:
        for g in range(meta.num_row_groups):
            for c in range(meta.num_columns):
                raw.seek(meta.row_group(g).column(c).data_page_offset)
                found.add(PAGE_VERSION.get(raw.read(2), "other"))
    return found


def test_cur_robust_v1_and_v2_data_pages_load_the_same(tmp_path: Path) -> None:
    """AWS does not document the data page version of its exports (dataexports-export-delivery,
    read 1 Jan 2027). pyarrow 26 writes V1 pages by default and 27 writes V2, so CI would load
    only one kind: this bill is written both ways, in several row groups and small pages (V2
    pages start on a row boundary, which the map columns test), and must load the same."""
    fixture = generate(SEPT, split=True, capacity_reservation=True)
    loads = {}
    for version in ("1.0", "2.0"):
        root = tmp_path / version
        write_export(
            fixture,
            root / "cloudoptics",
            data_page_version=version,
            data_page_size=4096,
            row_group_size=300,
        )
        (data,) = root.rglob("*.snappy.parquet")
        assert data_page_versions(data) == {version}
        source = LocalExportSource(root)
        (key,) = manifest_keys(source.list_keys("cloudoptics/")).values()
        manifest = parse_manifest(key, source.read_text(key), bucket=None, prefix="cloudoptics")
        loads[version] = load_export(source, manifest)

    v1, v2 = loads["1.0"], loads["2.0"]
    assert v1.ok
    assert v1.rows and v1.resource_rows and v1.split_rows and v1.tag_sets
    assert (v2.row_count, v2.rows, v2.resource_rows, v2.split_rows) == (
        v1.row_count,
        v1.rows,
        v1.resource_rows,
        v1.split_rows,
    )
    assert (v2.checks, v2.tag_sets, v2.accounts) == (v1.checks, v1.tag_sets, v1.accounts)
