"""Write a fixture in the BCM Data Exports folder layout.

    <root>/<export>/data/BILLING_PERIOD=YYYY-MM/<export>-00001.snappy.parquet
    <root>/<export>/metadata/BILLING_PERIOD=YYYY-MM/<export>-Manifest.json
    <root>/<export>/expectations/BILLING_PERIOD=YYYY-MM.json   (fixture only)

A restatement overwrites the same billing period, as AWS does. The manifest carries an
``executionId`` that changes per version, which is what ingestion keys on. Its fields are the
ones AWS documents (Data Exports, "Data Exports manifest file reference", read 1 Jan 2027):
``executionId``, ``exportArn``, ``columns``, ``dataFiles``, ``additionalOutputFiles`` and
``additionalInfo`` with the ``rowCount``. One difference: ``dataFiles`` lists keys relative to
the export prefix, as a folder source reads them, where AWS lists full ``s3://`` URIs (ingestion
reads both).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from cur_fixture.generator import Fixture

# The data page version is stated, not left to pyarrow: 27.0 changed its default from "1.0" to
# "2.0". "1.0" is what this fixture wrote before that and parquet-java's default writer version
# (DEFAULT_WRITER_VERSION = PARQUET_1_0). AWS does not say which its exports use, so a test in
# apps/api loads the same bill written both ways (CUR-ROBUST).
DATA_PAGE_VERSION = "1.0"


def write_export(
    fixture: Fixture,
    root: Path,
    export_name: str = "cloudoptics-cur2",
    **parquet_options: Any,
) -> Path:
    """``parquet_options``: passed to ``pyarrow.parquet.write_table`` over the defaults
    (snappy, ``DATA_PAGE_VERSION`` data pages), for example ``data_page_version="2.0"``."""
    period = f"BILLING_PERIOD={fixture.period.label}"
    data_dir = root / export_name / "data" / period
    meta_dir = root / export_name / "metadata" / period
    exp_dir = root / export_name / "expectations"
    for d in (data_dir, meta_dir, exp_dir):
        d.mkdir(parents=True, exist_ok=True)

    data_file = data_dir / f"{export_name}-00001.snappy.parquet"
    options: dict[str, Any] = {
        "compression": "snappy",
        "data_page_version": DATA_PAGE_VERSION,
        **parquet_options,
    }
    pq.write_table(fixture.table, data_file, **options)

    manifest = {
        "executionId": f"{fixture.period.label}-v{fixture.version}",
        # The documentation's example account (111122223333) and a made-up export id.
        "exportArn": f"arn:aws:bcm-data-exports:us-east-1:111122223333:export/{export_name}",
        "columns": [{"name": f.name, "type": str(f.type)} for f in fixture.table.schema],
        # A key as the bucket has it: "/" on every OS (str() gives "\" on Windows).
        "dataFiles": [data_file.relative_to(root).as_posix()],
        "additionalOutputFiles": [],
        "additionalInfo": {"rowCount": fixture.table.num_rows},
    }
    manifest_path = meta_dir / f"{export_name}-Manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2))
    (exp_dir / f"{period}.json").write_text(json.dumps(fixture.expectations, indent=2))
    return manifest_path
