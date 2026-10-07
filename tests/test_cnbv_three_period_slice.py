"""Offline synthetic tests for the PR20 three-period source slice."""

from __future__ import annotations

import dataclasses
import inspect
import io
import struct
import zipfile
import zlib
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from itertools import product

import pytest

from mx_bank_monitor.config.models import SourceFormat
from mx_bank_monitor.ingestion import cnbv_historical_series as historical
from mx_bank_monitor.ingestion import cnbv_three_period_slice as three_period
from mx_bank_monitor.ingestion.cnbv_historical_series import (
    HistoricalSeriesRow,
    SourceNumber,
    SourcePeriod,
)
from mx_bank_monitor.ingestion.cnbv_portfolio import (
    CONCEPT_CATALOG_HEADER,
    INSTITUTION_CATALOG_HEADER,
)
from mx_bank_monitor.ingestion.cnbv_three_period_slice import (
    REQUIRED_SALDO_CODES,
    THREE_PERIOD_SELECTION,
    SourceSelection,
    ThreePeriodSlice,
    parse_three_period_slice,
)
from mx_bank_monitor.ingestion.discovery import (
    ArtifactContentError,
    ArtifactMemberIntegrityError,
    CatalogJoinError,
    CsvTextStructure,
    DiscoveredArtifact,
    DiscoveredRelease,
    DiscoveryError,
    HttpObservation,
    ObservedRelease,
    SourceContractError,
    SourceRowIdentityAmbiguousError,
    SourceRowInvalidError,
    SourceSliceError,
    SourceSliceIncompleteError,
    ValidatedArtifact,
    ZipMemberStructure,
)

MEMBER = "sh_datos_40.csv"
OBSERVED_AT = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)
FORMATS = {
    "concept_catalog": SourceFormat.CSV,
    "historical_series_data": SourceFormat.ZIP,
    "institution_catalog": SourceFormat.CSV,
}
INSTITUTIONS = ("040012", "040072", "040127", "040058")
CONCEPTS = ("40100185", "40100085", "40100013")
PERIODS = ("202604", "202605", "202606")
SALDOS = ("130", "133")
OTHER_CONCEPT = "40100999"
UNUSED_CONCEPT = "40200015"
OTHER_INSTITUTIONS = ("5", "59", "040999")
UNUSED_INSTITUTION = "040777"

type Row = tuple[str, str, str, str, str]


def _row(
    *,
    line_number: int = 2,
    entidad: str = "040012",
    idconcepto: str = "40100185",
    periodo: str = "202604",
    saldo: str = "130",
    valor: str | None = "1.5",
) -> HistoricalSeriesRow:
    return HistoricalSeriesRow(
        line_number=line_number,
        sector="40",
        idconcepto=idconcepto,
        entidad=entidad,
        periodo=SourcePeriod.parse(periodo),
        saldo=saldo,
        valor=None if valor is None else SourceNumber.parse(valor),
    )


def _targets() -> list[Row]:
    return [
        (concept, institution, period, saldo, f"{index + 1}.25")
        for index, (institution, concept, period, saldo) in enumerate(
            product(INSTITUTIONS, CONCEPTS, PERIODS, SALDOS)
        )
    ]


HEAD_DISTRACTORS: tuple[Row, ...] = (
    ("40100185", "5", "202604", "130", "9.5"),
    ("40100185", "59", "202605", "133", "8.5"),
)
MIDDLE_DISTRACTOR: Row = (OTHER_CONCEPT, "040012", "202604", "130", "7.5")
TAIL_DISTRACTORS: tuple[Row, ...] = (
    ("40100185", "040012", "202607", "130", '""'),
    ("40100185", "040072", "202603", "133", "1.5e-05"),
    ("40100085", "040999", "202606", "130", "62516525208.00001"),
    ("40100013", "040127", "201912", "130", '""'),
)
DISTRACTOR_COUNT = len(HEAD_DISTRACTORS) + 1 + len(TAIL_DISTRACTORS)


def _with_distractors(targets: list[Row]) -> list[Row]:
    middle = len(targets) // 2
    return [
        *HEAD_DISTRACTORS,
        *targets[:middle],
        MIDDLE_DISTRACTOR,
        *targets[middle:],
        *TAIL_DISTRACTORS,
    ]


def _historical_line(row: Row) -> str:
    idconcepto, entidad, periodo, saldo, valor = row
    return f'40,{idconcepto},"{entidad}","{periodo}",{saldo},{valor}'


def _historical_bytes(rows: list[Row]) -> bytes:
    header = '"sector","idconcepto","entidad","periodo","saldo","valor"'
    lines = (header, *(_historical_line(row) for row in rows))
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


def _concept_bytes(codes: tuple[str, ...]) -> bytes:
    lines = [CONCEPT_CATALOG_HEADER]
    lines.extend(
        f'40,1,{code},"Concepto {index}, crédito  ",2,3,{index}'
        for index, code in enumerate(codes)
    )
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def _institution_bytes(codes: tuple[str, ...]) -> bytes:
    lines = [INSTITUTION_CATALOG_HEADER]
    lines.extend(
        f'40,"{code}","Institución {index}, S.A.  ",7,"Grupo Ávila  ",{index}'
        for index, code in enumerate(codes)
    )
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


ALL_CONCEPTS = (*CONCEPTS, OTHER_CONCEPT, UNUSED_CONCEPT)
ALL_INSTITUTIONS = (*INSTITUTIONS, *OTHER_INSTITUTIONS, UNUSED_INSTITUTION)


def _zip(payload: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MEMBER, payload)
    return buffer.getvalue()


def _patch_crcs(payload: bytes, crc: int) -> bytes:
    eocd = payload.rfind(b"PK\x05\x06")
    central = struct.unpack_from("<I", payload, eocd + 16)[0]
    local = struct.unpack_from("<I", payload, central + 42)[0]
    raw = bytearray(payload)
    struct.pack_into("<I", raw, local + 14, crc)
    struct.pack_into("<I", raw, central + 16, crc)
    return bytes(raw)


def _artifact(
    role: str,
    content: bytes,
    *,
    artifact_format: SourceFormat | None = None,
    filename: str | None = None,
    uncompressed: int | None = None,
) -> ValidatedArtifact:
    resolved_format = FORMATS[role] if artifact_format is None else artifact_format
    if resolved_format is SourceFormat.ZIP:
        structure: ZipMemberStructure | CsvTextStructure = ZipMemberStructure(
            member_name=MEMBER,
            member_uncompressed_size=len(content) if uncompressed is None else uncompressed,
            header_sha256="d" * 64,
        )
    else:
        structure = CsvTextStructure(
            header_sha256="e" * 64, has_bom=False, line_terminator="crlf"
        )
    url = "https://portafolioinfdoctos.cnbv.gob.mx/Documentacion/minfo/" + role
    return ValidatedArtifact(
        artifact_role=role,
        artifact_format=resolved_format,
        filename=filename or f"{role}.bin",
        catalog_mime_type="application/octet-stream",
        sha256=sha256(content).hexdigest(),
        byte_length=len(content),
        content=content,
        http=HttpObservation(
            requested_url=url,
            final_url=url,
            redirect_chain=(),
            status_code=200,
            content_type="application/octet-stream",
            content_length=len(content),
            content_encoding=None,
            etag=None,
            last_modified=None,
            content_disposition=None,
            observed_at=OBSERVED_AT,
        ),
        structure=structure,
    )


def _discovered(formats: dict[str, SourceFormat]) -> DiscoveredRelease:
    return DiscoveredRelease(
        source_code="cnbv_portfolio",
        source_definition_version=1,
        release_family_key="serie_historica_banca_multiple_40",
        identity_scheme="cnbv_portfolio.observed_artifact_set.v1",
        artifacts=tuple(
            DiscoveredArtifact(
                artifact_role=role,
                artifact_format=formats[role],
                original_url="https://portafolioinfdoctos.cnbv.gob.mx/Documentacion/minfo/"
                + role,
            )
            for role in sorted(formats)
        ),
    )


def _release(
    rows: list[Row] | None = None,
    *,
    concepts: tuple[str, ...] = ALL_CONCEPTS,
    institutions: tuple[str, ...] = ALL_INSTITUTIONS,
    concept_content: bytes | None = None,
    archive: bytes | None = None,
    roles: tuple[str, ...] | None = None,
    formats: dict[str, SourceFormat] | None = None,
    filenames: dict[str, str] | None = None,
) -> ObservedRelease:
    payload = _historical_bytes(_with_distractors(_targets()) if rows is None else rows)
    contents = {
        "concept_catalog": _concept_bytes(concepts) if concept_content is None else concept_content,
        "institution_catalog": _institution_bytes(institutions),
        "historical_series_data": _zip(payload) if archive is None else archive,
    }
    resolved = dict(FORMATS if formats is None else formats)
    selected = tuple(contents) if roles is None else roles
    resolved = {role: resolved[role] for role in selected}
    artifacts = [
        _artifact(
            role,
            contents[role],
            artifact_format=resolved[role],
            filename=(filenames or {}).get(role),
            uncompressed=len(payload) if role == "historical_series_data" else None,
        )
        for role in selected
    ]
    return ObservedRelease.from_validated_artifacts(_discovered(resolved), artifacts)


def _incomplete(release: ObservedRelease) -> SourceSliceIncompleteError:
    result = None
    with pytest.raises(SourceSliceIncompleteError) as raised:
        result = parse_three_period_slice(release)
    assert result is None
    error = raised.value
    assert type(error) is SourceSliceIncompleteError
    assert error.code == "source_slice_incomplete"
    assert not isinstance(error, ArtifactContentError)
    return error


def _conceptual(row: HistoricalSeriesRow) -> tuple[str, str, str, str]:
    return (row.sector, row.idconcepto, row.entidad, row.periodo.raw)


# Selection and generic selector


def test_reviewed_selection_is_the_exact_adr_source_selection() -> None:
    assert THREE_PERIOD_SELECTION.sector == "40"
    assert THREE_PERIOD_SELECTION.institutions == INSTITUTIONS
    assert THREE_PERIOD_SELECTION.concepts == CONCEPTS
    assert THREE_PERIOD_SELECTION.periods == PERIODS
    assert frozenset({"130", "133"}) == REQUIRED_SALDO_CODES
    keys = THREE_PERIOD_SELECTION.conceptual_keys()
    assert len(keys) == 36
    assert len(set(keys)) == 36
    assert set(keys) == {
        ("40", concept, institution, period)
        for institution, concept, period in product(INSTITUTIONS, CONCEPTS, PERIODS)
    }
    assert len(keys) * len(REQUIRED_SALDO_CODES) == 72
    with pytest.raises(dataclasses.FrozenInstanceError):
        THREE_PERIOD_SELECTION.sector = "41"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("overrides", "selected"),
    [
        ({}, True),
        ({"saldo": "133"}, True),
        ({"entidad": "040013"}, False),
        ({"entidad": "40012"}, False),
        ({"entidad": "5"}, False),
        ({"idconcepto": "40100186"}, False),
        ({"periodo": "202607"}, False),
        ({"periodo": "202603"}, False),
        ({"entidad": "040013", "idconcepto": "40100186"}, False),
        ({"idconcepto": "40100186", "periodo": "202607"}, False),
        ({"entidad": "040058", "idconcepto": "40100013", "periodo": "202606"}, True),
    ],
)
def test_selector_matches_exact_source_codes(
    overrides: dict[str, str], selected: bool
) -> None:
    assert THREE_PERIOD_SELECTION.selects(_row(**overrides)) is selected  # type: ignore[arg-type]


def test_selector_never_reads_saldo_valor_or_line_number() -> None:
    class Probe:
        sector = "40"
        entidad = "040012"
        idconcepto = "40100185"
        periodo = SourcePeriod.parse("202604")

        @property
        def saldo(self) -> str:
            raise AssertionError("saldo was read")

        @property
        def valor(self) -> object:
            raise AssertionError("valor was read")

        @property
        def line_number(self) -> int:
            raise AssertionError("line_number was read")

    assert THREE_PERIOD_SELECTION.selects(Probe())  # type: ignore[arg-type]
    assert THREE_PERIOD_SELECTION.selects(_row(valor=None))
    assert THREE_PERIOD_SELECTION.selects(_row(valor="-3.5", line_number=99))


def test_generic_selector_accepts_other_explicit_codes() -> None:
    selection = SourceSelection(
        sector="40", institutions=("5",), concepts=(OTHER_CONCEPT,), periods=("200012",)
    )

    assert selection.selects(_row(entidad="5", idconcepto=OTHER_CONCEPT, periodo="200012"))
    assert not selection.selects(_row())
    assert selection.conceptual_keys() == (("40", OTHER_CONCEPT, "5", "200012"),)


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"institutions": ()}, TypeError),
        ({"institutions": ["040012"]}, TypeError),
        ({"concepts": frozenset({"40100185"})}, TypeError),
        ({"institutions": ("040012", "040012")}, ValueError),
        ({"institutions": ("0400120",)}, ValueError),
        ({"institutions": ("04001a",)}, ValueError),
        ({"institutions": (" 040012",)}, ValueError),
        ({"concepts": ("4010018",)}, ValueError),
        ({"concepts": ("401001855",)}, ValueError),
        ({"concepts": ("\uff140100185",)}, ValueError),
        ({"periods": ("202613",)}, ValueError),
        ({"periods": (202604,)}, ValueError),
        ({"sector": ""}, ValueError),
        ({"sector": 40}, ValueError),
    ],
)
def test_selection_rejects_inexact_source_codes(
    overrides: dict[str, object], error: type[Exception]
) -> None:
    values: dict[str, object] = {
        "sector": "40",
        "institutions": ("040012",),
        "concepts": ("40100185",),
        "periods": ("202604",),
    }
    values.update(overrides)
    with pytest.raises(error):
        SourceSelection(**values)  # type: ignore[arg-type]


# Scratch and identity


def test_slice_scratch_retains_only_selected_unique_identities() -> None:
    scratch = three_period._SliceScratch(THREE_PERIOD_SELECTION)
    line = 2
    for repeat in range(3):
        for institution, concept, period, saldo in product(
            INSTITUTIONS, CONCEPTS, PERIODS, SALDOS
        ):
            scratch.observe(
                _row(
                    line_number=line,
                    entidad=institution,
                    idconcepto=concept,
                    periodo=period,
                    saldo=saldo,
                    valor=f"{repeat}.5",
                )
            )
            line += 1
    for index in range(500):
        scratch.observe(_row(line_number=line + index, entidad="040999"))

    assert len(scratch._rows) == 72
    with pytest.raises(SourceRowIdentityAmbiguousError) as raised:
        scratch.rows()
    assert "line 74 repeats the source row identity of line 2" in raised.value.safe_summary


def test_saldo_variants_are_distinct_identities() -> None:
    scratch = three_period._SliceScratch(THREE_PERIOD_SELECTION)
    first = _row(line_number=2, saldo="130", valor="1.5")
    second = _row(line_number=3, saldo="133", valor="1.5")
    scratch.observe(first)
    scratch.observe(second)

    assert scratch.rows() == (first, second)
    assert first.source_identity != second.source_identity
    assert _conceptual(first) == _conceptual(second)


@pytest.mark.parametrize("valor", ["1.25", "999.5"])
def test_repeated_selected_identity_is_ambiguous_regardless_of_valor(valor: str) -> None:
    targets = _targets()
    concept, institution, period, saldo, _ = targets[5]
    rows = [*targets, (concept, institution, period, saldo, valor)]
    result = None
    with pytest.raises(SourceRowIdentityAmbiguousError) as raised:
        result = parse_three_period_slice(_release(rows))

    assert result is None
    error = raised.value
    assert type(error) is SourceRowIdentityAmbiguousError
    assert error.code == "source_row_identity_ambiguous"
    assert isinstance(error, ArtifactContentError)
    assert not isinstance(error, (SourceSliceError, CatalogJoinError))
    assert error.safe_summary == (
        "Historical series line 74 repeats the source row identity of line 7."
    )
    assert valor not in error.safe_summary
    assert "6.25" not in error.safe_summary


def test_repeated_non_target_identity_is_outside_the_slice() -> None:
    rows = [*_with_distractors(_targets()), MIDDLE_DISTRACTOR, MIDDLE_DISTRACTOR]
    result = parse_three_period_slice(_release(rows))

    assert len(result.rows) == 72


def test_repeated_identity_wins_over_incompleteness() -> None:
    targets = _targets()
    rows = [*targets[2:], targets[3]]
    with pytest.raises(SourceRowIdentityAmbiguousError):
        parse_three_period_slice(_release(rows))


def test_repeated_identity_waits_for_late_zip_integrity() -> None:
    targets = _targets()
    payload = _historical_bytes([*targets, targets[0]])
    archive = _patch_crcs(_zip(payload), (zlib.crc32(payload) + 1) & 0xFFFFFFFF)
    with pytest.raises(ArtifactMemberIntegrityError):
        parse_three_period_slice(_release([*targets, targets[0]], archive=archive))


def test_repeated_identity_waits_for_whole_source_closure() -> None:
    targets = _targets()
    rows = [targets[0], *targets, ("40100998", "040012", "202604", "130", "1.5")]
    with pytest.raises(CatalogJoinError):
        parse_three_period_slice(_release(rows))


# Complete slice


def test_complete_slice_is_exactly_72_source_rows() -> None:
    release = _release(filenames={
        "concept_catalog": "cat_instituciones_40.csv",
        "institution_catalog": "cat_conceptos_40.csv",
    })
    result = parse_three_period_slice(release)

    assert type(result) is ThreePeriodSlice
    assert len(result.rows) == 72
    assert all(type(row) is HistoricalSeriesRow for row in result.rows)
    assert len({row.source_identity for row in result.rows}) == 72
    saldo_by_key: dict[tuple[str, str, str, str], set[str]] = {}
    for row in result.rows:
        saldo_by_key.setdefault(_conceptual(row), set()).add(row.saldo)
    assert set(saldo_by_key) == set(THREE_PERIOD_SELECTION.conceptual_keys())
    assert all(saldos == {"130", "133"} for saldos in saldo_by_key.values())
    assert all(row.valor is not None for row in result.rows)
    assert all(type(row.valor.value) is Decimal for row in result.rows if row.valor)

    member_periods = [row[2] for row in _with_distractors(_targets())]
    assert type(result.source_period_min) is SourcePeriod
    assert type(result.source_period_max) is SourcePeriod
    assert result.source_period_min.raw == min(member_periods) == "201912"
    assert result.source_period_max.raw == max(member_periods) == "202607"

    assert result.release_identity_hash == release.release_identity_hash
    assert result.identity_scheme == "cnbv_portfolio.observed_artifact_set.v1"
    assert result.artifact_sha256_by_role == tuple(
        (artifact.artifact_role, artifact.sha256) for artifact in release.artifacts
    )
    assert result.historical_scan.data_row_count == 72 + DISTRACTOR_COUNT
    assert result.historical_scan.stream_result.member_name == MEMBER

    assert [row.catalog_key for row in result.concept_catalog_rows] == [
        ("40", code) for code in CONCEPTS
    ]
    assert [row.catalog_key for row in result.institution_catalog_rows] == [
        ("40", code) for code in INSTITUTIONS
    ]
    assert result.concept_catalog_rows[0].descripcion == "Concepto 0, crédito  "
    assert result.institution_catalog_rows[0].nombre_entidad == "Institución 0, S.A.  "
    assert result.institution_catalog_rows[0].entidad == "040012"

    assert {item.name for item in dataclasses.fields(result)} == {
        "release_identity_hash",
        "identity_scheme",
        "artifact_sha256_by_role",
        "historical_scan",
        "concept_catalog_rows",
        "institution_catalog_rows",
        "rows",
        "source_period_min",
        "source_period_max",
    }
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.rows = ()  # type: ignore[misc]


def test_rows_keep_source_encounter_order() -> None:
    targets = list(reversed(_targets()))
    result = parse_three_period_slice(_release(_with_distractors(targets)))

    line_numbers = [row.line_number for row in result.rows]
    assert line_numbers == sorted(line_numbers)
    assert [
        (row.idconcepto, row.entidad, row.periodo.raw, row.saldo) for row in result.rows
    ] == [row[:4] for row in targets]
    assert result.rows[0].entidad == "040058"
    assert result.rows[0].periodo.raw == "202606"


EARLIEST_DISTRACTOR = TAIL_DISTRACTORS[3]
LATEST_DISTRACTOR = TAIL_DISTRACTORS[0]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (_targets(), ("202604", "202606")),
        ([*_targets(), (OTHER_CONCEPT, "5", "201912", "133", '""')], ("201912", "202606")),
        ([("40100185", "59", "202607", "130", "2.5"), *_targets()], ("202604", "202607")),
        (
            [row for row in _with_distractors(_targets()) if row != EARLIEST_DISTRACTOR],
            ("202603", "202607"),
        ),
        (
            [row for row in _with_distractors(_targets()) if row != LATEST_DISTRACTOR],
            ("201912", "202606"),
        ),
    ],
)
def test_period_range_covers_every_member_row(
    rows: list[Row], expected: tuple[str, str]
) -> None:
    result = parse_three_period_slice(_release(rows))

    assert (result.source_period_min.raw, result.source_period_max.raw) == expected
    assert [row.source_identity for row in result.rows] == [
        ("40", concept, institution, period, saldo)
        for concept, institution, period, saldo, _ in _targets()
    ]


def test_empty_member_is_incomplete() -> None:
    error = _incomplete(_release([]))

    assert error.safe_summary == "The three-period slice is incomplete (missing_combination)."


def test_public_operation_takes_only_one_observed_release() -> None:
    assert list(inspect.signature(parse_three_period_slice).parameters) == ["release"]
    assert not inspect.isgeneratorfunction(parse_three_period_slice)
    with pytest.raises(TypeError, match="ObservedRelease"):
        parse_three_period_slice("release")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="observe must be callable"):
        historical._historical_catalog_closure(_release(), None)  # type: ignore[arg-type]


# Incomplete slice


def test_missing_conceptual_combination_is_incomplete() -> None:
    targets = _targets()
    missing = targets[10][:3]
    rows = [row for row in targets if row[:3] != missing]
    error = _incomplete(_release(_with_distractors(rows)))

    assert error.safe_summary == "The three-period slice is incomplete (missing_combination)."


@pytest.mark.parametrize("saldo", SALDOS)
def test_missing_required_saldo_is_incomplete(saldo: str) -> None:
    targets = _targets()
    removed = next(row for row in targets if row[3] == saldo and row[1] == "040127")
    rows = [row for row in targets if row != removed]
    error = _incomplete(_release(_with_distractors(rows)))

    assert error.safe_summary == "The three-period slice is incomplete (missing_saldo)."


@pytest.mark.parametrize("saldo", SALDOS)
def test_blank_target_valor_is_incomplete_not_zero(saldo: str) -> None:
    targets = _targets()
    index = next(
        position
        for position, row in enumerate(targets)
        if row[3] == saldo and row[0] == CONCEPTS[2]
    )
    concept, institution, period, code, _ = targets[index]
    targets[index] = (concept, institution, period, code, '""')
    error = _incomplete(_release(targets))

    assert not isinstance(error, SourceRowInvalidError)
    assert error.safe_summary == (
        f"Historical series line {index + 2} field valor is blank in the three-period slice."
    )


def test_globally_absent_target_period_is_incomplete() -> None:
    rows = [row for row in _targets() if row[2] != "202606"]
    error = _incomplete(_release(_with_distractors(rows)))

    assert "missing_combination" in error.safe_summary


def test_target_concept_absent_from_catalog_is_incomplete() -> None:
    absent = CONCEPTS[2]
    rows = [row for row in _with_distractors(_targets()) if row[0] != absent]
    concepts = tuple(code for code in ALL_CONCEPTS if code != absent)
    error = _incomplete(_release(rows, concepts=concepts))

    assert not isinstance(error, CatalogJoinError)
    assert error.safe_summary == (
        "The three-period slice is incomplete (missing_catalog_concept)."
    )


def test_target_institution_absent_from_catalog_is_incomplete() -> None:
    absent = INSTITUTIONS[1]
    rows = [row for row in _with_distractors(_targets()) if row[1] != absent]
    institutions = tuple(code for code in ALL_INSTITUTIONS if code != absent)
    error = _incomplete(_release(rows, institutions=institutions))

    assert not isinstance(error, CatalogJoinError)
    assert error.safe_summary == (
        "The three-period slice is incomplete (missing_catalog_institution)."
    )


def test_referenced_target_absent_from_catalog_is_a_join_failure() -> None:
    concepts = tuple(code for code in ALL_CONCEPTS if code != CONCEPTS[0])
    with pytest.raises(CatalogJoinError):
        parse_three_period_slice(_release(concepts=concepts))


# Whole-source closure and failure precedence


@pytest.mark.parametrize(
    "bad_row",
    [
        ("40100998", "040999", "202001", "130", "1.5"),
        (OTHER_CONCEPT, "040998", "202001", "133", "1.5"),
    ],
)
def test_non_target_join_failure_fails_a_perfect_slice(bad_row: Row) -> None:
    result = None
    with pytest.raises(CatalogJoinError) as raised:
        result = parse_three_period_slice(
            _release([*_with_distractors(_targets()), bad_row])
        )

    assert result is None
    assert f"line {72 + DISTRACTOR_COUNT + 2}" in raised.value.safe_summary


def test_valid_distractors_do_not_change_the_slice() -> None:
    plain = parse_three_period_slice(_release(_targets()))
    distracted = parse_three_period_slice(_release())

    assert [row.source_identity for row in plain.rows] == [
        row.source_identity for row in distracted.rows
    ]
    assert distracted.historical_scan.data_row_count == 72 + DISTRACTOR_COUNT
    assert plain.historical_scan.data_row_count == 72


def test_late_crc_failure_returns_no_slice() -> None:
    rows = _with_distractors(_targets())
    payload = _historical_bytes(rows)
    archive = _patch_crcs(_zip(payload), (zlib.crc32(payload) + 1) & 0xFFFFFFFF)
    result = None
    with pytest.raises(ArtifactMemberIntegrityError) as raised:
        result = parse_three_period_slice(_release(rows, archive=archive))

    assert result is None
    assert raised.value.code == "artifact_member_integrity_failed"


def test_duplicate_catalog_key_fails_before_the_slice() -> None:
    lines = [CONCEPT_CATALOG_HEADER]
    lines.extend(f'40,1,{code},"Concepto",2,3,1' for code in (*ALL_CONCEPTS, CONCEPTS[1]))
    content = ("\r\n".join(lines) + "\r\n").encode("utf-8")
    with pytest.raises(CatalogJoinError, match="Concept catalog"):
        parse_three_period_slice(_release(concept_content=content))


@pytest.mark.parametrize("drop_target", [False, True])
def test_historical_syntax_failure_precedes_slice_checks(drop_target: bool) -> None:
    targets = _targets()[1:] if drop_target else _targets()
    rows = [*targets, ("40100185", "040012", "202604", "999", "1.5")]
    result = None
    with pytest.raises(SourceRowInvalidError) as raised:
        result = parse_three_period_slice(_release(rows))

    assert result is None
    assert not isinstance(raised.value, SourceSliceError)


@pytest.mark.parametrize(
    "missing", ["concept_catalog", "institution_catalog", "historical_series_data"]
)
def test_missing_release_role_fails_closed(missing: str) -> None:
    roles = tuple(role for role in FORMATS if role != missing)
    with pytest.raises(SourceContractError, match=missing):
        parse_three_period_slice(_release(roles=roles))


def test_wrong_historical_format_fails_closed() -> None:
    formats = {**FORMATS, "historical_series_data": SourceFormat.CSV}
    with pytest.raises(SourceContractError, match="historical_series_data"):
        parse_three_period_slice(_release(formats=formats))


def test_duplicate_release_role_cannot_reach_the_slice() -> None:
    concept = _artifact("concept_catalog", _concept_bytes(ALL_CONCEPTS))
    with pytest.raises(SourceContractError, match="duplicate role"):
        ObservedRelease.from_validated_artifacts(
            _discovered({"concept_catalog": SourceFormat.CSV}), [concept, concept]
        )


# Result invariants


def test_result_cannot_be_constructed_incomplete_or_inconsistent() -> None:
    result = parse_three_period_slice(_release())

    with pytest.raises(SourceSliceIncompleteError):
        dataclasses.replace(result, rows=result.rows[:-1])
    with pytest.raises(SourceRowIdentityAmbiguousError):
        dataclasses.replace(result, rows=(*result.rows, result.rows[0]))
    with pytest.raises(ValueError, match="selection"):
        dataclasses.replace(result, rows=(*result.rows, _row(entidad="040999")))
    with pytest.raises(TypeError):
        dataclasses.replace(result, rows=list(result.rows))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="concept_catalog_rows"):
        dataclasses.replace(
            result, concept_catalog_rows=tuple(reversed(result.concept_catalog_rows))
        )
    with pytest.raises(TypeError, match="institution_catalog_rows"):
        dataclasses.replace(result, institution_catalog_rows=result.concept_catalog_rows)
    with pytest.raises(ValueError, match="release_identity_hash"):
        dataclasses.replace(result, release_identity_hash="A" * 64)
    with pytest.raises(ValueError, match="identity_scheme"):
        dataclasses.replace(result, identity_scheme="")
    with pytest.raises(ValueError, match="artifact_sha256_by_role"):
        dataclasses.replace(
            result, artifact_sha256_by_role=tuple(reversed(result.artifact_sha256_by_role))
        )
    with pytest.raises(ValueError, match="artifact_sha256_by_role"):
        dataclasses.replace(result, artifact_sha256_by_role=result.artifact_sha256_by_role[1:])
    with pytest.raises(ValueError, match="artifact_sha256_by_role"):
        dataclasses.replace(
            result,
            artifact_sha256_by_role=(
                ("concept_catalog", "f" * 63),
                *result.artifact_sha256_by_role[1:],
            ),
        )
    with pytest.raises(TypeError, match="historical_scan"):
        dataclasses.replace(result, historical_scan=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="historical scan"):
        dataclasses.replace(
            result,
            historical_scan=dataclasses.replace(result.historical_scan, data_row_count=71),
        )
    with pytest.raises(TypeError, match="source_period_min"):
        dataclasses.replace(result, source_period_min="201912")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="source_period_max"):
        dataclasses.replace(result, source_period_max=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="must not follow"):
        dataclasses.replace(result, source_period_min=SourcePeriod.parse("202608"))
    for bounds in (
        {"source_period_min": SourcePeriod.parse("202605")},
        {"source_period_max": SourcePeriod.parse("202605")},
    ):
        with pytest.raises(ValueError, match="must bound rows"):
            dataclasses.replace(result, **bounds)  # type: ignore[arg-type]
    narrowest = dataclasses.replace(
        result,
        source_period_min=SourcePeriod.parse("202604"),
        source_period_max=SourcePeriod.parse("202606"),
    )
    assert narrowest.rows == result.rows


def test_error_taxonomy_for_the_slice() -> None:
    assert SourceRowIdentityAmbiguousError.code == "source_row_identity_ambiguous"
    assert SourceRowIdentityAmbiguousError.__bases__ == (ArtifactContentError,)
    assert SourceSliceError.code == "source_slice_invalid"
    assert SourceSliceError.__bases__ == (DiscoveryError,)
    assert SourceSliceIncompleteError.code == "source_slice_incomplete"
    assert SourceSliceIncompleteError.__bases__ == (SourceSliceError,)
    assert not issubclass(SourceSliceError, ArtifactContentError)
