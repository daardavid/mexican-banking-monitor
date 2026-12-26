"""Derive the PR20 parser-compatibility fixture from the retained local snapshot.

This script reads an explicit local evidence directory. It does not contact
CNBV, download artifacts, or treat the fixture ZIP as a published source
archive. It refuses to write fixture bytes unless the frozen artifact hashes
match and ``parse_three_period_slice`` succeeds on the full retained ZIP.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import struct
import sys
import time
import zipfile
import zlib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from mx_bank_monitor.config.loader import load_config_bundle
from mx_bank_monitor.config.models import SourceFormat
from mx_bank_monitor.ingestion.cnbv_historical_series import (
    ConceptCatalog,
    HistoricalSeriesRow,
    InstitutionCatalog,
    _parse_row,
    _RowLayout,
    parse_concept_catalog,
    parse_institution_catalog,
)
from mx_bank_monitor.ingestion.cnbv_portfolio import (
    CONCEPT_CATALOG_HEADER,
    HISTORICAL_SERIES_HEADER,
    INSTITUTION_CATALOG_HEADER,
    CnbvPortfolioAdapter,
)
from mx_bank_monitor.ingestion.cnbv_three_period_slice import (
    REQUIRED_SALDO_CODES,
    THREE_PERIOD_SELECTION,
    ThreePeriodSlice,
    parse_three_period_slice,
)
from mx_bank_monitor.ingestion.discovery import (
    HttpObservation,
    ObservedRelease,
)
from mx_bank_monitor.ingestion.http import DownloadedArtifact
from mx_bank_monitor.ingestion.zip_stream import open_zip_member_stream

EVIDENCE_MISMATCH = "PR20_PHASE5_EVIDENCE_MISMATCH"
CONTRACT_MISMATCH = "PR20_PHASE5_REAL_SOURCE_CONTRACT_MISMATCH"
RELEASE_IDENTITY = "d9d182a99f26b3c37254f345552e43acf5febf85996ffb9ff49d043fef57ae00"
IDENTITY_SCHEME = "cnbv_portfolio.observed_artifact_set.v1"
MEMBER_NAME = "sh_datos_40.csv"
EXPECTED_FILES = {
    "sh_datos_csv_40.zip": (
        68899653,
        "33b0bd2e92b801f796b326d176ca9ddc75118a2024b290d319d3315bea773b5a",
    ),
    "cat_conceptos_40.csv": (
        35886,
        "2d79847658d9cdd0cb9d63f1c56e454cdde487253e3832fc01e3e67a74f4e0f9",
    ),
    "cat_instituciones_40.csv": (
        4548,
        "b80c2cc8d5c4760b589d307c0a581f6418d829e44d5e83e82b4861062bf229a8",
    ),
    "NOTAS_SH_BM.docx": (
        114007,
        "08ec715c861d96ca382e0778c9cef057b58558bcb56453950ac1abfd575a7779",
    ),
}
MEMBER_UNCOMPRESSED_SIZE = 584795606
MEMBER_CRC32 = 0x94AB2E11
DATA_ROW_COUNT = 13964445
SOURCE_PERIOD_MIN = "200012"
SOURCE_PERIOD_MAX = "202607"
TARGET_INSTITUTIONS = frozenset(THREE_PERIOD_SELECTION.institutions)
TARGET_CONCEPTS = frozenset(THREE_PERIOD_SELECTION.concepts)
TARGET_PERIODS = frozenset(THREE_PERIOD_SELECTION.periods)
GROUP_AGGREGATES = frozenset({"59", "60", "61", "62", "63", "64"})
DISTRACTOR_REASONS = (
    "aggregate_entity",
    "group_aggregate",
    "non_target_institution",
    "non_target_concept",
    "out_of_window_period",
    "blank_non_target_valor",
    "scientific_valor",
    "float_artifact_valor",
    "period_min_200012",
    "period_max_202607",
)
MAX_FIXTURE_BYTES = 64 * 1024
OBSERVED_AT = datetime(2026, 10, 4, 18, 36, 20, tzinfo=UTC)
FIXTURE_NAMES = {
    "historical_csv": "sh_datos_40.fixture.csv",
    "historical_zip": "sh_datos_40.fixture.zip",
    "concept_csv": "cat_conceptos_40.fixture.csv",
    "institution_csv": "cat_instituciones_40.fixture.csv",
    "manifest": "manifest.json",
}


class _Stop(SystemExit):
    pass


def _fail(classification: str, message: str) -> None:
    print(classification)
    print(message)
    raise _Stop(2 if classification == EVIDENCE_MISMATCH else 3)


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _peak_working_set_bytes() -> int | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = (
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        )

    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(ProcessMemoryCounters)
    kernel = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(ProcessMemoryCounters),
        wintypes.DWORD,
    )
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    recorded = psapi.GetProcessMemoryInfo(
        kernel.GetCurrentProcess(),
        ctypes.byref(counters),
        counters.cb,
    )
    if not recorded:
        return None
    return int(counters.PeakWorkingSetSize)


def _crlf_lines(payload: bytes, label: str) -> tuple[bytes, ...]:
    if payload.startswith(b"\xef\xbb\xbf") or b"\x00" in payload:
        _fail(CONTRACT_MISMATCH, f"{label} has a BOM or NUL")
    if not payload.endswith(b"\r\n"):
        _fail(CONTRACT_MISMATCH, f"{label} does not end in CRLF")
    stripped = payload.replace(b"\r\n", b"")
    if b"\n" in stripped or b"\r" in stripped:
        _fail(CONTRACT_MISMATCH, f"{label} is not CRLF-only")
    lines = payload.split(b"\r\n")
    if lines[-1] != b"":
        _fail(CONTRACT_MISMATCH, f"{label} split did not keep a final CRLF")
    return tuple(lines[:-1])


def _load_evidence(evidence_dir: Path) -> dict[str, bytes]:
    contents: dict[str, bytes] = {}
    for name, (expected_size, expected_hash) in EXPECTED_FILES.items():
        path = evidence_dir / name
        if not path.is_file():
            _fail(EVIDENCE_MISMATCH, f"missing evidence file {name}")
        actual_size = path.stat().st_size
        actual_hash = _sha256_file(path)
        if actual_size != expected_size or actual_hash != expected_hash:
            _fail(
                EVIDENCE_MISMATCH,
                f"{name} size {actual_size} hash {actual_hash} "
                f"does not match frozen size {expected_size} hash {expected_hash}",
            )
        contents[name] = path.read_bytes()
        if len(contents[name]) != expected_size or _sha256(contents[name]) != expected_hash:
            _fail(EVIDENCE_MISMATCH, f"{name} reread bytes do not match the frozen hash")
    manifest_path = evidence_dir / "manifest.json"
    if not manifest_path.is_file():
        _fail(EVIDENCE_MISMATCH, "missing evidence manifest.json")
    recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
    if recorded.get("release_identity") != RELEASE_IDENTITY:
        _fail(EVIDENCE_MISMATCH, "evidence manifest release identity differs")
    if recorded.get("identity_scheme") != IDENTITY_SCHEME:
        _fail(EVIDENCE_MISMATCH, "evidence manifest identity scheme differs")
    artifacts = recorded.get("artifacts")
    if not isinstance(artifacts, list):
        _fail(EVIDENCE_MISMATCH, "evidence manifest artifacts are not a list")
    by_file = {item.get("file"): item for item in artifacts}
    for name in ("sh_datos_csv_40.zip", "cat_conceptos_40.csv", "cat_instituciones_40.csv"):
        item = by_file.get(name)
        expected_size, expected_hash = EXPECTED_FILES[name]
        if not isinstance(item, dict):
            _fail(EVIDENCE_MISMATCH, f"evidence manifest is missing {name}")
        if item.get("sha256") != expected_hash or item.get("byte_length") != expected_size:
            _fail(
                EVIDENCE_MISMATCH,
                f"evidence manifest identity for {name} differs from frozen bytes",
            )
    notes = recorded.get("methodology_documents")
    if not isinstance(notes, list) or not notes:
        _fail(EVIDENCE_MISMATCH, "evidence manifest is missing methodology document identity")
    note = notes[0]
    expected_size, expected_hash = EXPECTED_FILES["NOTAS_SH_BM.docx"]
    if note.get("sha256") != expected_hash or note.get("byte_length") != expected_size:
        _fail(EVIDENCE_MISMATCH, "evidence manifest methodology hash differs from frozen bytes")
    archive = contents["sh_datos_csv_40.zip"]
    with zipfile.ZipFile(io.BytesIO(archive)) as zip_archive:
        members = zip_archive.infolist()
        if len(members) != 1 or members[0].filename != MEMBER_NAME:
            _fail(EVIDENCE_MISMATCH, "evidence ZIP member identity differs")
        info = members[0]
        if info.file_size != MEMBER_UNCOMPRESSED_SIZE or info.CRC != MEMBER_CRC32:
            _fail(
                EVIDENCE_MISMATCH,
                f"evidence ZIP member size {info.file_size} crc {info.CRC:08x} differs",
            )
    return contents


def _observation(url: str, content: bytes, content_type: str) -> HttpObservation:
    return HttpObservation(
        requested_url=url,
        final_url=url,
        redirect_chain=(),
        status_code=200,
        content_type=content_type,
        content_length=len(content),
        content_encoding=None,
        etag=None,
        last_modified=None,
        content_disposition=None,
        observed_at=OBSERVED_AT,
    )


def _release_from_bytes(
    adapter: CnbvPortfolioAdapter,
    contents_by_role: dict[str, bytes],
) -> ObservedRelease:
    discovered = adapter.discover()
    validated = []
    for artifact in discovered.artifacts:
        content = contents_by_role[artifact.artifact_role]
        content_type = (
            "application/x-zip-compressed"
            if artifact.artifact_format is SourceFormat.ZIP
            else "application/octet-stream"
        )
        downloaded = DownloadedArtifact(
            url=artifact.original_url,
            content=content,
            content_type=content_type,
            observation=_observation(artifact.original_url, content, content_type),
        )
        validated.append(adapter.validate(artifact, downloaded))
    return ObservedRelease.from_validated_artifacts(discovered, validated)


def _raw_valor(row: HistoricalSeriesRow) -> str | None:
    if row.valor is None:
        return None
    return row.valor.raw


def _selected_manifest(
    rows: tuple[HistoricalSeriesRow, ...],
) -> tuple[tuple[str, str, str, str, str, str], ...]:
    encoded: list[tuple[str, str, str, str, str, str]] = []
    for row in rows:
        valor = row.valor
        if valor is None or type(valor.raw) is not str or type(valor.value) is not Decimal:
            _fail(CONTRACT_MISMATCH, "a selected row has no exact Decimal valor")
        encoded.append((*row.source_identity, valor.raw))
    return tuple(encoded)


def _digest(rows: tuple[tuple[str, str, str, str, str, str], ...]) -> str:
    payload = "\n".join("|".join(row) for row in rows).encode("ascii")
    return _sha256(payload)


def _assert_slice(result: ThreePeriodSlice, *, full_member: bool) -> str:
    if type(result) is not ThreePeriodSlice:
        _fail(CONTRACT_MISMATCH, "production parser did not return ThreePeriodSlice")
    if full_member:
        if result.release_identity_hash != RELEASE_IDENTITY:
            _fail(CONTRACT_MISMATCH, "full parse release identity differs")
        if result.identity_scheme != IDENTITY_SCHEME:
            _fail(CONTRACT_MISMATCH, "full parse identity scheme differs")
        scan = result.historical_scan
        if scan.stream_result.member_name != MEMBER_NAME:
            _fail(CONTRACT_MISMATCH, "full parse member name differs")
        if scan.stream_result.decompressed_size != MEMBER_UNCOMPRESSED_SIZE:
            _fail(CONTRACT_MISMATCH, "full parse decompressed size differs")
        if scan.stream_result.crc32 != MEMBER_CRC32:
            _fail(CONTRACT_MISMATCH, "full parse CRC-32 differs")
        if scan.data_row_count != DATA_ROW_COUNT:
            _fail(
                CONTRACT_MISMATCH,
                f"full parse data_row_count {scan.data_row_count} differs from {DATA_ROW_COUNT}",
            )
    if result.source_period_min.raw != SOURCE_PERIOD_MIN:
        _fail(CONTRACT_MISMATCH, f"source_period_min is {result.source_period_min.raw}")
    if result.source_period_max.raw != SOURCE_PERIOD_MAX:
        _fail(CONTRACT_MISMATCH, f"source_period_max is {result.source_period_max.raw}")
    if len(result.rows) != 72:
        _fail(CONTRACT_MISMATCH, f"selected row count is {len(result.rows)}")
    if len(result.concept_catalog_rows) != 3 or len(result.institution_catalog_rows) != 4:
        _fail(CONTRACT_MISMATCH, "selected catalog row counts differ")
    concept_keys = tuple(row.catalog_key[1] for row in result.concept_catalog_rows)
    institution_keys = tuple(row.catalog_key[1] for row in result.institution_catalog_rows)
    if concept_keys != THREE_PERIOD_SELECTION.concepts:
        _fail(CONTRACT_MISMATCH, "selected concept identities differ")
    if institution_keys != THREE_PERIOD_SELECTION.institutions:
        _fail(CONTRACT_MISMATCH, "selected institution identities differ")
    identities = tuple(row.source_identity for row in result.rows)
    if len(identities) != len(set(identities)):
        _fail(CONTRACT_MISMATCH, "selected source identities are not unique")
    line_numbers = tuple(row.line_number for row in result.rows)
    if line_numbers != tuple(sorted(line_numbers)) or len(set(line_numbers)) != len(line_numbers):
        _fail(CONTRACT_MISMATCH, "selected encounter order is not source line order")
    saldo_by_key: dict[tuple[str, str, str, str], set[str]] = {}
    blank = 0
    for row in result.rows:
        if row.valor is None:
            blank += 1
        key = (row.sector, row.idconcepto, row.entidad, row.periodo.raw)
        saldo_by_key.setdefault(key, set()).add(row.saldo)
    if blank != 0:
        _fail(CONTRACT_MISMATCH, f"selected blank valor count is {blank}")
    matrix_complete = len(saldo_by_key) == 36 and all(
        value == set(REQUIRED_SALDO_CODES) for value in saldo_by_key.values()
    )
    if not matrix_complete:
        _fail(CONTRACT_MISMATCH, "saldo matrix is not exactly 130 and 133 for every combination")
    expected_keys = set(THREE_PERIOD_SELECTION.conceptual_keys())
    if set(saldo_by_key) != expected_keys:
        _fail(CONTRACT_MISMATCH, "conceptual combinations differ from the reviewed selection")
    return _digest(_selected_manifest(result.rows))


def _matching_reasons(row: HistoricalSeriesRow) -> tuple[str, ...]:
    raw = _raw_valor(row)
    reasons: list[str] = []
    if row.entidad == "5":
        reasons.append("aggregate_entity")
    if row.entidad in GROUP_AGGREGATES:
        reasons.append("group_aggregate")
    if len(row.entidad) == 6 and row.entidad not in TARGET_INSTITUTIONS:
        reasons.append("non_target_institution")
    if row.idconcepto not in TARGET_CONCEPTS:
        reasons.append("non_target_concept")
    if row.periodo.raw not in TARGET_PERIODS:
        reasons.append("out_of_window_period")
    if raw is None:
        reasons.append("blank_non_target_valor")
    if raw is not None and "e-" in raw:
        reasons.append("scientific_valor")
    if raw is not None and "e-" not in raw and ("00001" in raw or "99999" in raw):
        reasons.append("float_artifact_valor")
    if row.periodo.raw == SOURCE_PERIOD_MIN:
        reasons.append("period_min_200012")
    if row.periodo.raw == SOURCE_PERIOD_MAX:
        reasons.append("period_max_202607")
    return tuple(reasons)


def _line_may_provide(line: bytes, open_reasons: set[str]) -> bool:
    """Cheap superset test. A true result is confirmed by the production row parser."""
    if "period_min_200012" in open_reasons and b'"200012"' in line:
        return True
    if "period_max_202607" in open_reasons and b'"202607"' in line:
        return True
    if "aggregate_entity" in open_reasons and b',"5",' in line:
        return True
    if "group_aggregate" in open_reasons and any(
        marker in line
        for marker in (b',"59",', b',"60",', b',"61",', b',"62",', b',"63",', b',"64",')
    ):
        return True
    if "blank_non_target_valor" in open_reasons and line.endswith(b',""'):
        return True
    if "scientific_valor" in open_reasons and b"e-" in line:
        return True
    if "float_artifact_valor" in open_reasons and (b"00001" in line or b"99999" in line):
        return True
    if "out_of_window_period" in open_reasons and not any(
        marker in line for marker in (b'"202604"', b'"202605"', b'"202606"')
    ):
        return True
    if "non_target_concept" in open_reasons and not any(
        marker in line for marker in (b",40100185,", b",40100085,", b",40100013,")
    ):
        return True
    return "non_target_institution" in open_reasons and not any(
        marker in line
        for marker in (b',"040012",', b',"040072",', b',"040127",', b',"040058",')
    )


def _extract_rows(
    archive: bytes,
    selected: tuple[HistoricalSeriesRow, ...],
) -> tuple[tuple[int, bytes, tuple[str, ...]], ...]:
    selected_by_line = {row.line_number: row for row in selected}
    found_targets: dict[int, bytes] = {}
    chosen: dict[str, int] = {}
    open_reasons = set(DISTRACTOR_REASONS)
    kept: dict[int, tuple[bytes, set[str]]] = {}
    data_rows = 0
    carry = b""
    with open_zip_member_stream(archive, member_name=MEMBER_NAME) as stream:
        line_number = 0
        for block in stream:
            payload = carry + block if carry else block
            parts = payload.split(b"\r\n")
            carry = parts.pop()
            for line in parts:
                line_number += 1
                if line_number == 1:
                    if line != HISTORICAL_SERIES_HEADER.encode("ascii"):
                        _fail(CONTRACT_MISMATCH, "historical header bytes differ")
                    continue
                data_rows += 1
                if line_number in selected_by_line:
                    parsed = _parse_row(line, line_number, _RowLayout.QUOTED)
                    expected = selected_by_line[line_number]
                    same_identity = parsed.source_identity == expected.source_identity
                    same_valor = _raw_valor(parsed) == _raw_valor(expected)
                    if not same_identity or not same_valor:
                        _fail(
                            CONTRACT_MISMATCH,
                            f"line {line_number} does not match the production row",
                        )
                    found_targets[line_number] = line
                    continue
                if not open_reasons or not _line_may_provide(line, open_reasons):
                    continue
                parsed = _parse_row(line, line_number, _RowLayout.QUOTED)
                new_reasons = tuple(
                    reason for reason in _matching_reasons(parsed) if reason not in chosen
                )
                if not new_reasons:
                    continue
                tags = kept[line_number][1] if line_number in kept else set()
                tags.update(new_reasons)
                kept[line_number] = (line, tags)
                for reason in new_reasons:
                    chosen[reason] = line_number
                    open_reasons.discard(reason)
        if stream.result is None:
            _fail(CONTRACT_MISMATCH, "historical extraction stream did not complete")
        if carry:
            _fail(CONTRACT_MISMATCH, "historical extraction left trailing bytes")
    if data_rows != DATA_ROW_COUNT:
        _fail(
            CONTRACT_MISMATCH,
            f"extraction data rows {data_rows} differ from the production count",
        )
    if set(found_targets) != set(selected_by_line):
        _fail(CONTRACT_MISMATCH, "extraction did not find every selected source line")
    missing = tuple(reason for reason in DISTRACTOR_REASONS if reason not in chosen)
    if missing:
        _fail(CONTRACT_MISMATCH, f"missing real distractor reasons: {', '.join(missing)}")
    rows: list[tuple[int, bytes, tuple[str, ...]]] = [
        (line_number, line, ("selected_target",))
        for line_number, line in sorted(found_targets.items())
    ]
    rows.extend(
        (line_number, line, tuple(sorted(tags)))
        for line_number, (line, tags) in sorted(kept.items())
    )
    rows.sort(key=lambda item: item[0])
    return tuple(rows)


def _catalog_subset(
    content: bytes,
    header: str,
    catalog: ConceptCatalog | InstitutionCatalog,
    needed: set[tuple[str, str]],
) -> tuple[bytes, tuple[tuple[int, int, str], ...]]:
    lines = _crlf_lines(content, "catalog")
    if lines[0].decode("utf-8") != header:
        _fail(CONTRACT_MISMATCH, "catalog header differs")
    chosen: list[tuple[int, bytes, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in catalog.rows:
        key = row.catalog_key
        if key not in needed:
            continue
        if row.line_number < 2 or row.line_number > len(lines):
            _fail(CONTRACT_MISMATCH, "catalog line number is outside the source file")
        line = lines[row.line_number - 1]
        code = key[1]
        if code.encode("ascii") not in line:
            _fail(CONTRACT_MISMATCH, f"catalog line {row.line_number} does not contain {code}")
        seen.add(key)
        chosen.append((row.line_number, line, code))
    if seen != needed:
        _fail(CONTRACT_MISMATCH, "catalog subset is missing a fixture key")
    body = bytearray(lines[0] + b"\r\n")
    records: list[tuple[int, int, str]] = []
    for fixture_index, (original, line, code) in enumerate(chosen, start=2):
        body.extend(line + b"\r\n")
        records.append((fixture_index, original, code))
    payload = bytes(body)
    _crlf_lines(payload, "catalog subset")
    return payload, tuple(records)


def _historical_fixture(
    rows: tuple[tuple[int, bytes, tuple[str, ...]], ...],
) -> tuple[bytes, tuple[dict[str, object], ...], set[tuple[str, str]], set[tuple[str, str]]]:
    body = bytearray(HISTORICAL_SERIES_HEADER.encode("ascii") + b"\r\n")
    manifest_rows: list[dict[str, object]] = []
    concept_keys: set[tuple[str, str]] = set()
    institution_keys: set[tuple[str, str]] = set()
    for fixture_line, (original, line, tags) in enumerate(rows, start=2):
        if not line.isascii():
            _fail(CONTRACT_MISMATCH, f"historical line {original} is not ASCII")
        parsed = _parse_row(line, original, _RowLayout.QUOTED)
        body.extend(line + b"\r\n")
        concept_keys.add((parsed.sector, parsed.idconcepto))
        institution_keys.add((parsed.sector, parsed.entidad))
        manifest_rows.append(
            {
                "fixture_line_number": fixture_line,
                "original_source_line_number": original,
                "source_identity": list(parsed.source_identity),
                "raw_valor": _raw_valor(parsed),
                "reason_tags": list(tags),
            }
        )
    payload = bytes(body)
    _crlf_lines(payload, "historical fixture")
    if payload[: len(HISTORICAL_SERIES_HEADER)] != HISTORICAL_SERIES_HEADER.encode("ascii"):
        _fail(CONTRACT_MISMATCH, "historical fixture header differs")
    return payload, tuple(manifest_rows), concept_keys, institution_keys


def _deterministic_zip(payload: bytes) -> bytes:
    name = MEMBER_NAME.encode("ascii")
    compressor = zlib.compressobj(level=9, wbits=-15)
    compressed = compressor.compress(payload) + compressor.flush()
    restored = zlib.decompressobj(wbits=-15)
    if restored.decompress(compressed) + restored.flush() != payload:
        _fail(CONTRACT_MISMATCH, "fixture ZIP deflate round-trip failed")
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    dos_time = 0
    dos_date = (1 << 5) | 1
    local = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50,
        20,
        0,
        8,
        dos_time,
        dos_date,
        crc,
        len(compressed),
        len(payload),
        len(name),
        0,
    )
    central = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        20,
        20,
        0,
        8,
        dos_time,
        dos_date,
        crc,
        len(compressed),
        len(payload),
        len(name),
        0,
        0,
        0,
        0,
        0,
        0,
    )
    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        1,
        1,
        len(central) + len(name),
        len(local) + len(name) + len(compressed),
        0,
    )
    archive = local + name + compressed + central + name + eocd
    with open_zip_member_stream(archive, member_name=MEMBER_NAME) as stream:
        extracted = b"".join(stream)
        result = stream.result
    if result is None or extracted != payload or result.crc32 != crc:
        _fail(CONTRACT_MISMATCH, "fixture ZIP failed production member validation")
    return archive


def _file_record(
    name: str,
    payload: bytes,
    kind: str,
    *,
    source_artifact: bool,
) -> dict[str, object]:
    if len(payload) > MAX_FIXTURE_BYTES:
        _fail(CONTRACT_MISMATCH, f"{name} is {len(payload)} bytes, above the tiny fixture guard")
    return {
        "name": name,
        "sha256": _sha256(payload),
        "byte_length": len(payload),
        "kind": kind,
        "source_artifact": source_artifact,
    }


def _catalog_manifest(
    records: tuple[tuple[int, int, str], ...],
) -> list[dict[str, object]]:
    return [
        {
            "fixture_line_number": fixture_line,
            "original_catalog_line_number": original,
            "catalog_key": ["40", code],
        }
        for fixture_line, original, code in records
    ]


def _write_if_stable(path: Path, payload: bytes) -> None:
    if path.exists() and path.read_bytes() != payload:
        _fail(
            CONTRACT_MISMATCH,
            f"{path.name} already exists with different bytes; refusing to overwrite",
        )
    path.write_bytes(payload)


def derive(evidence_dir: Path, output_dir: Path) -> dict[str, object]:
    _deterministic_zip(b"fixture-zip-self-check\r\n")
    evidence = _load_evidence(evidence_dir)
    root = Path(__file__).resolve().parents[1]
    bundle = load_config_bundle(root / "config")
    source = next(item for item in bundle.sources.sources if item.code == "cnbv_portfolio")
    adapter = CnbvPortfolioAdapter(source)
    release = _release_from_bytes(
        adapter,
        {
            "concept_catalog": evidence["cat_conceptos_40.csv"],
            "institution_catalog": evidence["cat_instituciones_40.csv"],
            "historical_series_data": evidence["sh_datos_csv_40.zip"],
        },
    )
    if release.release_identity_hash != RELEASE_IDENTITY:
        _fail(EVIDENCE_MISMATCH, "constructed release identity does not match the frozen snapshot")
    by_role = {artifact.artifact_role: artifact for artifact in release.artifacts}
    concept_catalog = parse_concept_catalog(by_role["concept_catalog"])
    institution_catalog = parse_institution_catalog(by_role["institution_catalog"])
    if len(concept_catalog.rows) != 641 or len(institution_catalog.rows) != 82:
        _fail(
            CONTRACT_MISMATCH,
            "full catalog counts differ from the frozen observed snapshot",
        )
    print("evidence_verified", flush=True)
    started = time.perf_counter()
    result = parse_three_period_slice(release)
    elapsed = time.perf_counter() - started
    peak_after_parse = _peak_working_set_bytes()
    print(f"full_parse_seconds={elapsed:.3f}", flush=True)
    digest = _assert_slice(result, full_member=True)
    print("extraction_started", flush=True)
    extracted = _extract_rows(evidence["sh_datos_csv_40.zip"], result.rows)
    historical, historical_manifest, concept_keys, institution_keys = _historical_fixture(extracted)
    concept_bytes, concept_records = _catalog_subset(
        evidence["cat_conceptos_40.csv"],
        CONCEPT_CATALOG_HEADER,
        concept_catalog,
        concept_keys,
    )
    institution_bytes, institution_records = _catalog_subset(
        evidence["cat_instituciones_40.csv"],
        INSTITUTION_CATALOG_HEADER,
        institution_catalog,
        institution_keys,
    )
    archive = _deterministic_zip(historical)
    fixture_release = _release_from_bytes(
        adapter,
        {
            "concept_catalog": concept_bytes,
            "institution_catalog": institution_bytes,
            "historical_series_data": archive,
        },
    )
    if fixture_release.release_identity_hash == RELEASE_IDENTITY:
        _fail(CONTRACT_MISMATCH, "fixture release identity collided with the source release")
    fixture_result = parse_three_period_slice(fixture_release)
    _assert_slice(fixture_result, full_member=False)
    if _selected_manifest(fixture_result.rows) != _selected_manifest(result.rows):
        _fail(CONTRACT_MISMATCH, "fixture selected rows do not match the full-source selection")
    if fixture_result.historical_scan.data_row_count != len(extracted):
        _fail(CONTRACT_MISMATCH, "fixture scan count does not match the derived member")
    if fixture_result.historical_scan.stream_result.decompressed_size != len(historical):
        _fail(CONTRACT_MISMATCH, "fixture decompressed size does not match the member bytes")
    target_count = sum(1 for _line, _raw, tags in extracted if "selected_target" in tags)
    if target_count != 72:
        _fail(CONTRACT_MISMATCH, "derived fixture does not contain 72 selected rows")
    files = [
        _file_record(
            FIXTURE_NAMES["historical_csv"],
            historical,
            "real_derived_historical_member",
            source_artifact=False,
        ),
        _file_record(
            FIXTURE_NAMES["historical_zip"],
            archive,
            "synthetic_zip_container",
            source_artifact=False,
        ),
        _file_record(
            FIXTURE_NAMES["concept_csv"],
            concept_bytes,
            "real_derived_concept_catalog_subset",
            source_artifact=False,
        ),
        _file_record(
            FIXTURE_NAMES["institution_csv"],
            institution_bytes,
            "real_derived_institution_catalog_subset",
            source_artifact=False,
        ),
    ]
    manifest = {
        "schema": "cnbv_pr20_parser_compatibility_fixture.v1",
        "purpose": "parser_compatibility_fixture",
        "not_publication_evidence": True,
        "source_release_identity_hash": RELEASE_IDENTITY,
        "source_identity_scheme": IDENTITY_SCHEME,
        "source_historical_zip_sha256": EXPECTED_FILES["sh_datos_csv_40.zip"][1],
        "source_concept_catalog_sha256": EXPECTED_FILES["cat_conceptos_40.csv"][1],
        "source_institution_catalog_sha256": EXPECTED_FILES["cat_instituciones_40.csv"][1],
        "source_historical_member_name": MEMBER_NAME,
        "source_historical_member_uncompressed_size": MEMBER_UNCOMPRESSED_SIZE,
        "source_historical_member_crc32": f"{MEMBER_CRC32:08x}",
        "source_historical_data_row_count": DATA_ROW_COUNT,
        "source_period_min": SOURCE_PERIOD_MIN,
        "source_period_max": SOURCE_PERIOD_MAX,
        "fixture_historical_row_count": len(extracted),
        "fixture_selected_target_row_count": 72,
        "fixture_distractor_count": len(extracted) - 72,
        "fixture_concept_catalog_row_count": len(concept_records),
        "fixture_institution_catalog_row_count": len(institution_records),
        "historical_rows": list(historical_manifest),
        "concept_catalog_rows": _catalog_manifest(concept_records),
        "institution_catalog_rows": _catalog_manifest(institution_records),
        "fixture_files": files,
        "zip_container_is_source_artifact": False,
        "zip_container_note": (
            "The fixture ZIP is a deterministic DEFLATE test container around "
            "real-derived member rows. Its SHA-256 is not the source historical ZIP SHA-256."
        ),
        "selected_identity_raw_sha256": digest,
    }
    rendered = (json.dumps(manifest, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_if_stable(output_dir / FIXTURE_NAMES["historical_csv"], historical)
    _write_if_stable(output_dir / FIXTURE_NAMES["historical_zip"], archive)
    _write_if_stable(output_dir / FIXTURE_NAMES["concept_csv"], concept_bytes)
    _write_if_stable(output_dir / FIXTURE_NAMES["institution_csv"], institution_bytes)
    _write_if_stable(output_dir / FIXTURE_NAMES["manifest"], rendered)
    for record in files:
        written = (output_dir / str(record["name"])).read_bytes()
        if _sha256(written) != record["sha256"] or len(written) != record["byte_length"]:
            _fail(CONTRACT_MISMATCH, f"written {record['name']} does not match its manifest hash")
    summary = {
        "classification": "PR20_PHASE5_REAL_SOURCE_INTEGRATION_PASS",
        "elapsed_seconds": elapsed,
        "peak_working_set_bytes_after_parse": peak_after_parse,
        "data_row_count": result.historical_scan.data_row_count,
        "decompressed_size": result.historical_scan.stream_result.decompressed_size,
        "crc32": f"{result.historical_scan.stream_result.crc32:08x}",
        "source_period_min": result.source_period_min.raw,
        "source_period_max": result.source_period_max.raw,
        "selected_rows": len(result.rows),
        "selected_digest": digest,
        "fixture_rows": len(extracted),
        "distractor_count": len(extracted) - 72,
        "concept_catalog_rows": len(concept_records),
        "institution_catalog_rows": len(institution_records),
        "fixture_release_identity_hash": fixture_release.release_identity_hash,
        "file_sizes": {str(record["name"]): record["byte_length"] for record in files},
        "identities": ["|".join(row.source_identity) for row in result.rows],
        "distractors": [
            {
                "original_source_line_number": item["original_source_line_number"],
                "source_identity": item["source_identity"],
                "reason_tags": item["reason_tags"],
            }
            for item in historical_manifest
            if "selected_target" not in item["reason_tags"]
        ],
    }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    summary = derive(args.evidence_dir, args.output_dir)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    try:
        main()
    except _Stop as stopped:
        exit_code = stopped.code if type(stopped.code) is int else 3
        sys.exit(exit_code)
