"""Load one export version: download, normalise, check and aggregate (synchronous; the
service runs it in a worker thread)."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from cloudoptics.ingestion.aggregate import (
    DailyAggregator,
    DailyCost,
    ResourceDailyCost,
    SplitDailyCost,
)
from cloudoptics.ingestion.focus import (
    MAPPING_VERSION,
    OPTIONAL_COLUMNS,
    REQUIRED_COLUMNS,
    normalise,
)
from cloudoptics.ingestion.quality import Check, QualityChecks, blocked
from cloudoptics.ingestion.source import (
    ExportSource,
    ExportTooLargeError,
    Manifest,
    ManifestError,
)
from cloudoptics.platform.settings import get_settings

BATCH_ROWS = 200_000


@dataclass(frozen=True)
class LoadedFile:
    key: str
    sha256: str
    size_bytes: int
    row_count: int


@dataclass
class LoadedExport:
    manifest: Manifest
    files: list[LoadedFile]
    checks: list[Check]
    rows: list[DailyCost] = field(default_factory=list)
    resource_rows: list[ResourceDailyCost] = field(default_factory=list)
    split_rows: list[SplitDailyCost] = field(default_factory=list)
    tag_sets: dict[bytes, dict[str, str]] = field(default_factory=dict)
    accounts: dict[str, str | None] = field(default_factory=dict)
    mapping_version: str = MAPPING_VERSION

    @property
    def ok(self) -> bool:
        return not blocked(self.checks)

    @property
    def row_count(self) -> int:
        return sum(f.row_count for f in self.files)


def load_export(
    source: ExportSource,
    manifest: Manifest,
    normalised_dir: Path | None = None,
    provider: str = "aws",
) -> LoadedExport:
    """Read every data file of ``manifest``. Blocking checks leave ``rows`` empty.

    The provider's currency rule applies (AWS: USD only; ADR-018).
    Raises ``ExportTooLargeError`` when the period is past the bytes or rows limit."""
    limits = get_settings()
    max_rows = limits.cur_max_period_rows
    if manifest.num_rows is not None and manifest.num_rows > max_rows:
        raise ExportTooLargeError(
            f"{manifest.key} lists {manifest.num_rows:,} rows; the limit is {max_rows:,}"
        )
    bytes_left = limits.cur_max_period_bytes
    from cloudoptics.providers import get as get_provider

    quality = QualityChecks(
        manifest.billing_period, accepted_currencies=get_provider(provider).billing_currencies
    )
    aggregator = DailyAggregator()
    files: list[LoadedFile] = []
    writer: pq.ParquetWriter | None = None
    out_path: Path | None = None
    if normalised_dir is not None:
        out_dir = (
            normalised_dir
            / f"billing_period={manifest.billing_period:%Y-%m}"
            / f"version={manifest.export_version}"
        )
        # parse_manifest keeps the version to one plain name; this holds whatever it is.
        if not out_dir.resolve().is_relative_to(normalised_dir.resolve()):
            raise ManifestError(f"{manifest.key}: the version would be written outside its folder")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / "part-00000.parquet"

    rows = 0
    try:
        with tempfile.TemporaryDirectory(prefix="cur-") as tmp:
            for index, key in enumerate(manifest.data_keys):
                local = Path(tmp) / f"{index:05d}.parquet"
                try:
                    sha256, size = source.download(key, local, max_bytes=bytes_left)
                except ExportTooLargeError as exc:
                    raise ExportTooLargeError(
                        f"{manifest.key}: the data files are larger than the "
                        f"{limits.cur_max_period_bytes:,}-byte limit for a period"
                    ) from exc
                bytes_left -= size
                # Closed before the file is removed (Windows will not remove an open file).
                with pq.ParquetFile(local) as parquet:
                    schema = parquet.schema_arrow
                    quality.schema(schema)
                    wanted = [
                        c
                        for c in REQUIRED_COLUMNS + OPTIONAL_COLUMNS
                        if schema.get_field_index(c) >= 0
                    ]
                    count = 0
                    if all(schema.get_field_index(c) >= 0 for c in REQUIRED_COLUMNS):
                        for batch in parquet.iter_batches(batch_size=BATCH_ROWS, columns=wanted):
                            rows += batch.num_rows
                            if rows > max_rows:
                                raise ExportTooLargeError(
                                    f"{manifest.key}: more than {max_rows:,} rows in the period"
                                )
                            focus = normalise(batch)
                            quality.update(batch, focus)
                            aggregator.update(focus)
                            if out_path is not None:
                                lineage = _with_lineage(focus, key, manifest)
                                writer = writer or pq.ParquetWriter(
                                    out_path, lineage.schema, compression="zstd"
                                )
                                writer.write_table(lineage)
                            count += batch.num_rows
                    else:
                        count = parquet.metadata.num_rows
                files.append(LoadedFile(key, sha256, size, count))
                local.unlink()  # one file on disk at a time
    except BaseException:
        quality.close()
        raise
    finally:
        if writer is not None:
            writer.close()

    checks = quality.finish(manifest.num_rows)
    loaded = LoadedExport(manifest, files, checks)
    if loaded.ok:
        loaded.rows = aggregator.finish()
        loaded.resource_rows = aggregator.resource_rows()
        loaded.split_rows = aggregator.split_rows()
        loaded.tag_sets = aggregator.tag_sets
        loaded.accounts = aggregator.accounts
    return loaded


def _with_lineage(focus: pa.Table, key: str, manifest: Manifest) -> pa.Table:
    """Lineage columns (docs/09 §2.2.1) live only in the Parquet output."""
    n = focus.num_rows
    return focus.append_column("_source_file", pa.array([key] * n, pa.string())).append_column(
        "_data_version", pa.array([manifest.export_version] * n, pa.string())
    )
