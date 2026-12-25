"""Offline tests for CNBV catalog parsing and historical referential closure."""

from __future__ import annotations

import inspect
import io
import struct
import zipfile
import zlib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from hashlib import sha256
from types import MappingProxyType

import pytest

from mx_bank_monitor.config.models import SourceFormat
from mx_bank_monitor.ingestion import cnbv_historical_series as historical
from mx_bank_monitor.ingestion.cnbv_historical_series import (
    parse_concept_catalog,
    parse_historical_catalog_closure,
    parse_institution_catalog,
)
from mx_bank_monitor.ingestion.cnbv_portfolio import (
    CONCEPT_CATALOG_HEADER,
    HISTORICAL_MEMBER_NAME,
    INSTITUTION_CATALOG_HEADER,
)
from mx_bank_monitor.ingestion.discovery import (
    ArtifactContentError,
    ArtifactMemberIntegrityError,
    CatalogJoinError,
    CsvTextStructure,
    DiscoveredArtifact,
    DiscoveredRelease,
    HttpObservation,
    ObservedRelease,
    SourceContractError,
    SourceLayoutDriftError,
    SourceRowInvalidError,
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
_CONCEPT_GRAMMAR = (
    ('40,1,00000001,Alpha,2,3,4', "quoting"),
    ('40,1,00000001,"Alpha",2,3', "missing_column"),
    ('40,1,00000001,"Alpha",2,3,4,9', "extra_column"),
    ('40,1,00000001,"Alpha",2,3,4,', "trailing_delimiter"),
    ('40,1,00000001,"Alpha,2,3,4', "quoting"),
    ('"40",1,00000001,"Alpha",2,3,4', "quoting"),
    ('40,"1",00000001,"Alpha",2,3,4', "quoting"),
    ('40,1,"00000001","Alpha",2,3,4', "quoting"),
    ('40,1,00000001,"Alpha","2",3,4', "quoting"),
    ('40,1,00000001,"Alpha",2,"3",4', "quoting"),
    ('40,1,00000001,"Alpha",2,3,"4"', "quoting"),
    ('40,1,00000001,"Al"pha",2,3,4', "quoting"),
    ('40,1,00000001,"Al""pha",2,3,4', "quoting"),
)
_INSTITUTION_GRAMMAR = (
    ('40,000123,"Alfa",7,"Grupo",1', "quoting"),
    ('40,"000123","Alfa",7,"Grupo"', "missing_column"),
    ('40,"000123","Alfa",7,"Grupo",1,9', "extra_column"),
    ('40,"000123","Alfa",7,"Grupo",1,', "trailing_delimiter"),
    ('40,"000123","Alfa,7,"Grupo",1', "quoting"),
    ('"40","000123","Alfa",7,"Grupo",1', "quoting"),
    ('40,"000123",Alfa,7,"Grupo",1', "quoting"),
    ('40,"000123","Alfa","7","Grupo",1', "quoting"),
    ('40,"000123","Alfa",7,Grupo,1', "quoting"),
    ('40,"000123","Alfa",7,"Grupo","1"', "quoting"),
    ('40,"000123","Al"fa",7,"Grupo",1', "quoting"),
    ('40,"000123","Al""fa",7,"Grupo",1', "quoting"),
    ('40,"000123","Alfa",7,"Gru"po",1', "quoting"),
    ('40,"000123","Alfa",7,"Gru""po",1', "quoting"),
)


def _concept_line(
    *,
    sector: str = "40",
    idtema: str = "1",
    idconcepto: str = "00000001",
    descripcion: str = "Alpha",
    nivel: str = "2",
    indicador: str = "3",
    orden: str = "4",
) -> str:
    return f'{sector},{idtema},{idconcepto},"{descripcion}",{nivel},{indicador},{orden}'


def _institution_line(
    *,
    sector: str = "40",
    entidad: str = "000123",
    nombre_entidad: str = "Alfa",
    grupo: str = "7",
    nombre_grupo: str = "Grupo",
    orden: str = "1",
) -> str:
    return f'{sector},"{entidad}","{nombre_entidad}",{grupo},"{nombre_grupo}",{orden}'


_UNQUOTED_CORRUPTIONS: tuple[str, ...] = ("a", "\uff11", " ", "-")
_CONCEPT_UNQUOTED_TOKENS: dict[str, str] = {
    "sector": "40",
    "idtema": "1",
    "idconcepto": "00000001",
    "nivel": "2",
    "indicador": "3",
    "orden": "4",
}
_INSTITUTION_UNQUOTED_TOKENS: dict[str, str] = {
    "sector": "40",
    "grupo": "7",
    "orden": "1",
}


def _corrupted_grammar(
    builder: Callable[..., str], tokens: Mapping[str, str]
) -> tuple[tuple[str, str], ...]:
    cases: list[tuple[str, str]] = []
    for column, token in tokens.items():
        for corruption in _UNQUOTED_CORRUPTIONS:
            values = {**tokens, column: token + corruption}
            cases.append((builder(**values), column))
    return tuple(cases)


_CONCEPT_GRAMMAR += _corrupted_grammar(_concept_line, _CONCEPT_UNQUOTED_TOKENS)
_INSTITUTION_GRAMMAR += _corrupted_grammar(
    _institution_line, _INSTITUTION_UNQUOTED_TOKENS
)


def _concept_bytes(*lines: str, header: str = CONCEPT_CATALOG_HEADER) -> bytes:
    return ("\r\n".join((header, *lines)) + "\r\n").encode("utf-8")


def _institution_bytes(*lines: str, header: str = INSTITUTION_CATALOG_HEADER) -> bytes:
    return ("\r\n".join((header, *lines)) + "\r\n").encode("utf-8")


def _valid(role: str) -> bytes:
    if role == "concept_catalog":
        return _concept_bytes(_concept_line())
    return _institution_bytes(_institution_line())


def _historical_row(
    *,
    idconcepto: str = "00000001",
    entidad: str = "000123",
    periodo: str = "200012",
    saldo: str = "130",
    valor: str = "1.0",
) -> str:
    return f'40,{idconcepto},"{entidad}","{periodo}",{saldo},{valor}'


def _historical_bytes(*rows: str) -> bytes:
    header = '"sector","idconcepto","entidad","periodo","saldo","valor"'
    return ("\r\n".join((header, *rows)) + "\r\n").encode("ascii")


def _zip(payload: bytes, member_name: str = MEMBER) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member_name, payload)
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
    filename: str | None = None,
    uncompressed: int | None = None,
    member_name: str = MEMBER,
) -> ValidatedArtifact:
    artifact_format = FORMATS[role]
    if artifact_format is SourceFormat.ZIP:
        structure: ZipMemberStructure | CsvTextStructure = ZipMemberStructure(
            member_name=member_name,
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
        artifact_format=artifact_format,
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


def _parse(role: str, content: bytes, *, filename: str | None = None) -> object:
    artifact = _artifact(role, content, filename=filename)
    if role == "concept_catalog":
        return parse_concept_catalog(artifact)
    return parse_institution_catalog(artifact)


def _invalid(role: str, content: bytes) -> SourceRowInvalidError:
    with pytest.raises(SourceRowInvalidError) as raised:
        _parse(role, content)
    error = raised.value
    assert type(error) is SourceRowInvalidError
    assert error.code == "source_row_invalid"
    assert not isinstance(error, CatalogJoinError)
    return error


def _discovered(roles: tuple[str, ...]) -> DiscoveredRelease:
    return DiscoveredRelease(
        source_code="cnbv_portfolio",
        source_definition_version=1,
        release_family_key="serie_historica_banca_multiple_40",
        identity_scheme="cnbv_portfolio.observed_artifact_set.v1",
        artifacts=tuple(
            DiscoveredArtifact(
                artifact_role=role,
                artifact_format=FORMATS[role],
                original_url="https://portafolioinfdoctos.cnbv.gob.mx/Documentacion/minfo/"
                + role,
            )
            for role in sorted(roles)
        ),
    )


def _observe(
    concept: bytes,
    institution: bytes,
    historical_payload: bytes,
    *,
    archive: bytes | None = None,
    roles: tuple[str, ...] | None = None,
    member_name: str = MEMBER,
) -> ObservedRelease:
    archive_bytes = (
        _zip(historical_payload, member_name=member_name) if archive is None else archive
    )
    contents = {
        "concept_catalog": concept,
        "institution_catalog": institution,
        "historical_series_data": archive_bytes,
    }
    selected = tuple(contents) if roles is None else roles
    artifacts = [
        _artifact(
            role,
            contents[role],
            uncompressed=len(historical_payload) if role == "historical_series_data" else None,
            member_name=member_name,
        )
        for role in selected
    ]
    return ObservedRelease.from_validated_artifacts(_discovered(selected), artifacts)


def _closure_catalogs() -> tuple[bytes, bytes]:
    concept = _concept_bytes(
        _concept_line(idconcepto="00000001", idtema="01", descripcion="Crédito, neto  "),
        _concept_line(idconcepto="00000002", descripcion="Crédito, neto  "),
        _concept_line(idconcepto="00000003", descripcion="Otro"),
        _concept_line(idconcepto="00000004", descripcion="Sin uso"),
    )
    institution = _institution_bytes(
        _institution_line(
            entidad="000123",
            nombre_entidad="Institución Ávila  ",
            nombre_grupo="Grupo, Norte  ",
        ),
        _institution_line(entidad="000124", nombre_entidad="Otra", nombre_grupo="Grupo Otra"),
        _institution_line(entidad="000125", nombre_entidad="Tercera", nombre_grupo="Grupo Tres"),
        _institution_line(entidad="000126", nombre_entidad="Sin uso", nombre_grupo="Grupo Extra"),
    )
    return concept, institution


def _closure_rows() -> tuple[str, str, str]:
    return (
        _historical_row(idconcepto="00000001", entidad="000123", periodo="200012", valor="1.0"),
        _historical_row(
            idconcepto="00000002",
            entidad="000124",
            periodo="200101",
            saldo="133",
            valor='""',
        ),
        _historical_row(idconcepto="00000003", entidad="000125", periodo="200102", valor="2.5"),
    )


def test_catalog_headers_match_the_pr19_constants() -> None:
    assert historical._CONCEPT_HEADER == CONCEPT_CATALOG_HEADER
    assert historical._INSTITUTION_HEADER == INSTITUTION_CATALOG_HEADER


def test_exact_headers_and_verbatim_labels() -> None:
    concept = parse_concept_catalog(
        _artifact(
            "concept_catalog",
            _concept_bytes(
                _concept_line(idtema="01", descripcion="Crédito, neto  "),
                _concept_line(idconcepto="00000002", descripcion="Crédito, neto  "),
            ),
            filename="cat_instituciones_40.csv",
        )
    )
    institution = parse_institution_catalog(
        _artifact(
            "institution_catalog",
            _institution_bytes(
                _institution_line(
                    entidad="000123",
                    nombre_entidad="Institución Ávila  ",
                    grupo="07",
                    nombre_grupo="Grupo, Norte  ",
                )
            ),
            filename="cat_conceptos_40.csv",
        )
    )

    assert [row.line_number for row in concept.rows] == [2, 3]
    assert concept.rows[0].sector == "40"
    assert type(concept.rows[0].sector) is str
    assert concept.rows[0].idtema == "01"
    assert type(concept.rows[0].idtema) is str
    assert concept.rows[0].idconcepto == "00000001"
    assert type(concept.rows[0].idconcepto) is str
    assert concept.rows[0].descripcion == "Crédito, neto  "
    assert concept.rows[0].descripcion.encode() == "Crédito, neto  ".encode()
    assert concept.rows[0].nivel == "2"
    assert concept.rows[0].indicador == "3"
    assert concept.rows[0].orden == "4"
    assert type(concept.rows[0].orden) is str
    assert concept.rows[0].catalog_key == ("40", "00000001")
    assert concept.rows[0].descripcion == concept.rows[1].descripcion
    assert concept.rows[0].catalog_key != concept.rows[1].catalog_key
    assert type(concept.by_key) is MappingProxyType
    with pytest.raises(TypeError):
        concept.by_key[("40", "00000001")] = concept.rows[0]

    row = institution.rows[0]
    assert row.line_number == 2
    assert row.entidad == "000123"
    assert type(row.entidad) is str
    assert ("40", "123") not in institution.by_key
    assert institution.by_key[("40", "000123")] is row
    assert row.nombre_entidad == "Institución Ávila  "
    assert row.nombre_grupo == "Grupo, Norte  "
    assert row.grupo == "07"
    assert type(row.grupo) is str
    assert row.catalog_key == ("40", "000123")
    assert row.nombre_entidad.encode() == "Institución Ávila  ".encode()


def test_wrong_headers_are_layout_drift() -> None:
    concept = _concept_bytes(
        _concept_line(), header=CONCEPT_CATALOG_HEADER.replace("orden", "order")
    )
    institution = _institution_bytes(
        _institution_line(), header=INSTITUTION_CATALOG_HEADER.replace("orden", "order")
    )
    for role, content in (
        ("concept_catalog", concept),
        ("institution_catalog", institution),
    ):
        with pytest.raises(SourceLayoutDriftError) as raised:
            _parse(role, content)
        assert type(raised.value) is SourceLayoutDriftError
        assert not isinstance(raised.value, SourceRowInvalidError)
        assert "order" not in raised.value.safe_summary


@pytest.mark.parametrize("role", ["concept_catalog", "institution_catalog"])
@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda content: b"\xef\xbb\xbf" + content, "bom"),
        (lambda content: b"\x00" + content, "nul"),
        (lambda content: content.replace(b"\r\n", b"\n"), "bare_lf"),
        (lambda content: content.replace(b"\r\n", b"\r"), "bare_cr"),
        (lambda content: content[:-2], "missing_final_crlf"),
        (lambda content: content.replace(b"\r\n", b"\r\n\r\n", 1), "blank_line"),
        (lambda content: content.replace(b"40", b"4\xff", 1), "utf8"),
    ],
)
def test_catalog_physical_grammar_fails(
    role: str, mutate: object, reason: str
) -> None:
    error = _invalid(role, mutate(_valid(role)))  # type: ignore[operator]
    assert reason in error.safe_summary


@pytest.mark.parametrize(("line", "reason"), _CONCEPT_GRAMMAR)
def test_concept_quoting_and_columns(line: str, reason: str) -> None:
    error = _invalid("concept_catalog", _concept_bytes(line))
    assert reason in error.safe_summary


@pytest.mark.parametrize(("line", "reason"), _INSTITUTION_GRAMMAR)
def test_institution_quoting_and_columns(line: str, reason: str) -> None:
    error = _invalid("institution_catalog", _institution_bytes(line))
    assert reason in error.safe_summary


@pytest.mark.parametrize("role", ["concept_catalog", "institution_catalog"])
def test_invalid_utf8_on_a_later_catalog_line_names_that_line(role: str) -> None:
    token = b"Alpha" if role == "concept_catalog" else b"Alfa"
    content = _valid(role).replace(token, token[:2] + b"\xff" + token[2:])
    error = _invalid(role, content)

    assert "line 2" in error.safe_summary
    assert "utf8" in error.safe_summary


@pytest.mark.parametrize("role", ["concept_catalog", "institution_catalog"])
def test_empty_catalog_bytes_are_layout_drift_not_row_invalid(role: str) -> None:
    with pytest.raises(SourceLayoutDriftError) as raised:
        historical._catalog_records(b"", role)

    assert type(raised.value) is SourceLayoutDriftError
    assert not isinstance(raised.value, SourceRowInvalidError)
    assert raised.value.code == "source_layout_drift"


def test_duplicate_catalog_keys_fail_without_a_winner() -> None:
    concept = _concept_bytes(
        _concept_line(idconcepto="00000001", descripcion="Uno"),
        _concept_line(idconcepto="00000001", descripcion="Dos"),
    )
    institution = _institution_bytes(
        _institution_line(entidad="000123", nombre_entidad="Uno"),
        _institution_line(entidad="000123", nombre_entidad="Dos"),
    )
    with pytest.raises(CatalogJoinError) as concept_error:
        parse_concept_catalog(_artifact("concept_catalog", concept))
    with pytest.raises(CatalogJoinError) as institution_error:
        parse_institution_catalog(_artifact("institution_catalog", institution))

    for raised, label in (
        (concept_error.value, "Concept catalog"),
        (institution_error.value, "Institution catalog"),
    ):
        assert type(raised) is CatalogJoinError
        assert raised.code == "source_catalog_join_failed"
        assert isinstance(raised, ArtifactContentError)
        assert not isinstance(raised, SourceRowInvalidError)
        assert "line 3" in raised.safe_summary
        assert label in raised.safe_summary
        assert "00000001" not in raised.safe_summary
        assert "000123" not in raised.safe_summary
        assert "Uno" not in raised.safe_summary
        assert "Dos" not in raised.safe_summary


def test_blank_identity_fails_as_row_syntax() -> None:
    concept = _invalid("concept_catalog", _concept_bytes('40,1,,"Alpha",2,3,4'))
    institution = _invalid(
        "institution_catalog", _institution_bytes('40,"","Alfa",7,"Grupo",1')
    )

    assert "idconcepto" in concept.safe_summary
    assert "entidad" in institution.safe_summary


def test_repeated_labels_are_not_identity() -> None:
    concept = parse_concept_catalog(
        _artifact(
            "concept_catalog",
            _concept_bytes(
                _concept_line(idconcepto="00000001", descripcion="Misma"),
                _concept_line(idconcepto="00000002", descripcion="Misma"),
            ),
        )
    )
    institution = parse_institution_catalog(
        _artifact(
            "institution_catalog",
            _institution_bytes(
                _institution_line(entidad="000123", nombre_entidad="Misma"),
                _institution_line(entidad="000124", nombre_entidad="Misma"),
            ),
        )
    )

    assert len(concept.rows) == 2
    assert len(institution.rows) == 2
    assert concept.rows[0].descripcion == concept.rows[1].descripcion == "Misma"
    assert institution.rows[0].nombre_entidad == institution.rows[1].nombre_entidad


def test_role_mismatch_does_not_infer_a_filename() -> None:
    concept_bytes = _concept_bytes(_concept_line())
    institution_bytes = _institution_bytes(_institution_line())
    with pytest.raises(SourceContractError, match="concept_catalog") as concept_error:
        parse_concept_catalog(
            _artifact(
                "institution_catalog",
                concept_bytes,
                filename="cat_conceptos_40.csv",
            )
        )
    with pytest.raises(SourceContractError, match="institution_catalog") as institution_error:
        parse_institution_catalog(
            _artifact(
                "concept_catalog",
                institution_bytes,
                filename="cat_instituciones_40.csv",
            )
        )

    assert concept_error.value.code == "source_contract_invalid"
    assert institution_error.value.code == "source_contract_invalid"
    assert "cat_conceptos_40.csv" not in concept_error.value.safe_summary
    assert "cat_instituciones_40.csv" not in institution_error.value.safe_summary


@pytest.mark.parametrize(
    "missing",
    ["concept_catalog", "institution_catalog", "historical_series_data"],
)
def test_missing_release_role_fails_closed(missing: str) -> None:
    concept, institution = _closure_catalogs()
    payload = _historical_bytes(*_closure_rows())
    roles = tuple(role for role in FORMATS if role != missing)
    with pytest.raises(SourceContractError, match=missing):
        parse_historical_catalog_closure(
            _observe(concept, institution, payload, roles=roles)
        )


def test_full_historical_closure_checks_every_row() -> None:
    concept, institution = _closure_catalogs()
    rows = _closure_rows()
    payload = _historical_bytes(*rows)
    result = parse_historical_catalog_closure(_observe(concept, institution, payload))

    assert result.historical_scan.data_row_count == 3
    assert result.historical_scan.stream_result.decompressed_size == len(payload)
    assert result.historical_scan.stream_result.member_name == MEMBER
    assert result.matched_concept_key_count == 3
    assert result.matched_institution_key_count == 3
    assert len(result.concept_catalog.rows) == 4
    assert len(result.institution_catalog.rows) == 4
    assert ("40", "00000004") in result.concept_catalog.by_key
    assert ("40", "000126") in result.institution_catalog.by_key
    assert result.concept_catalog.rows[0].descripcion == "Crédito, neto  "
    assert result.institution_catalog.rows[0].nombre_entidad == "Institución Ávila  "
    assert result.institution_catalog.rows[0].entidad == "000123"
    assert not hasattr(result, "rows")
    assert not hasattr(result.historical_scan, "rows")
    assert list(inspect.signature(parse_historical_catalog_closure).parameters) == ["release"]
    assert not inspect.isgeneratorfunction(parse_historical_catalog_closure)


def test_unknown_concept_on_a_late_ordinary_row_fails_closed() -> None:
    concept, institution = _closure_catalogs()
    rows = (
        _closure_rows()[0],
        _closure_rows()[1],
        _historical_row(idconcepto="00000099", entidad="000125", periodo="200102", valor="9.5"),
    )
    result = None
    with pytest.raises(CatalogJoinError) as raised:
        result = parse_historical_catalog_closure(
            _observe(concept, institution, _historical_bytes(*rows))
        )

    assert result is None
    assert "line 4" in raised.value.safe_summary
    assert "concept key" in raised.value.safe_summary
    assert "00000099" not in raised.value.safe_summary
    assert "9.5" not in raised.value.safe_summary


def test_unknown_institution_on_a_late_ordinary_row_fails_closed() -> None:
    concept, institution = _closure_catalogs()
    rows = (
        _closure_rows()[0],
        _closure_rows()[1],
        _historical_row(idconcepto="00000003", entidad="000099", periodo="200102", valor="9.5"),
    )
    result = None
    with pytest.raises(CatalogJoinError) as raised:
        result = parse_historical_catalog_closure(
            _observe(concept, institution, _historical_bytes(*rows))
        )

    assert result is None
    assert "line 4" in raised.value.safe_summary
    assert "institution key" in raised.value.safe_summary
    assert "000099" not in raised.value.safe_summary
    assert "9.5" not in raised.value.safe_summary


def test_duplicate_catalog_key_fails_before_a_historical_result() -> None:
    concept = _concept_bytes(
        _concept_line(idconcepto="00000001"),
        _concept_line(idconcepto="00000001", descripcion="Otro"),
    )
    institution = _institution_bytes(
        _institution_line(entidad="000123"),
        _institution_line(entidad="000123", nombre_entidad="Otra"),
    )
    payload = _historical_bytes(_historical_row())
    concept_result = None
    with pytest.raises(CatalogJoinError, match="Concept catalog") as concept_error:
        concept_result = parse_historical_catalog_closure(
            _observe(
                concept,
                _institution_bytes(_institution_line()),
                payload,
                archive=b"not-a-zip",
            )
        )
    institution_result = None
    with pytest.raises(CatalogJoinError, match="Institution catalog") as institution_error:
        institution_result = parse_historical_catalog_closure(
            _observe(_concept_bytes(_concept_line()), institution, payload, archive=b"not-a-zip")
        )

    assert concept_result is None
    assert institution_result is None
    assert concept_error.value.code == "source_catalog_join_failed"
    assert institution_error.value.code == "source_catalog_join_failed"


def test_blank_catalog_key_returns_no_closure() -> None:
    result = None
    with pytest.raises(SourceRowInvalidError) as raised:
        result = parse_historical_catalog_closure(
            _observe(
                _concept_bytes('40,1,,"Alpha",2,3,4'),
                _institution_bytes(_institution_line()),
                _historical_bytes(_historical_row()),
                archive=b"not-a-zip",
            )
        )

    assert result is None
    assert not isinstance(raised.value, CatalogJoinError)
    assert "idconcepto" in raised.value.safe_summary


def test_late_crc_failure_returns_no_closure() -> None:
    concept, institution = _closure_catalogs()
    payload = _historical_bytes(*_closure_rows())
    archive = _patch_crcs(_zip(payload), (zlib.crc32(payload) + 1) & 0xFFFFFFFF)
    result = None
    with pytest.raises(ArtifactMemberIntegrityError) as raised:
        result = parse_historical_catalog_closure(
            _observe(concept, institution, payload, archive=archive)
        )

    assert result is None
    assert "2.5" not in raised.value.safe_summary
    assert raised.value.code == "artifact_member_integrity_failed"


def test_historical_row_syntax_returns_no_closure() -> None:
    concept, institution = _closure_catalogs()
    payload = _historical_bytes(_historical_row(saldo="999", valor="1.0"))
    result = None
    with pytest.raises(SourceRowInvalidError) as raised:
        result = parse_historical_catalog_closure(_observe(concept, institution, payload))

    assert result is None
    assert "1.0" not in raised.value.safe_summary


def test_historical_member_name_matches_the_frozen_portfolio_constant() -> None:
    assert historical._MEMBER_NAME == HISTORICAL_MEMBER_NAME


@pytest.mark.parametrize("member_name", ["other.csv", "../sh_datos_40.csv"])
def test_historical_member_name_must_be_the_frozen_member(member_name: str) -> None:
    concept, institution = _closure_catalogs()
    payload = _historical_bytes(*_closure_rows())
    result = None
    with pytest.raises(SourceLayoutDriftError) as raised:
        result = parse_historical_catalog_closure(
            _observe(concept, institution, payload, member_name=member_name)
        )

    assert result is None
    assert type(raised.value) is SourceLayoutDriftError
    assert not isinstance(raised.value, SourceRowInvalidError)


def test_closure_scratch_is_bounded_by_catalog_keys() -> None:
    scratch = inspect.getsource(historical._ClosureScratch)
    closure = inspect.getsource(historical.parse_historical_catalog_closure)

    assert "append" not in scratch
    assert "source_identity" not in scratch
    assert "list" not in scratch
    assert "append" not in closure
    assert "on_row" not in closure
