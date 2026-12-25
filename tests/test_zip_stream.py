"""Offline tests for the bounded raw-DEFLATE ZIP member stream."""

from __future__ import annotations

import ast
import hashlib
import io
import struct
import zipfile
import zlib
from pathlib import Path

import pytest

from mx_bank_monitor.ingestion import zip_stream as zip_stream_module
from mx_bank_monitor.ingestion.cnbv_portfolio import ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES
from mx_bank_monitor.ingestion.discovery import (
    ArtifactContentError,
    ArtifactDecompressedSizeError,
    ArtifactMemberIntegrityError,
    SourceLayoutDriftError,
)
from mx_bank_monitor.ingestion.zip_stream import (
    _COMPRESSED_FEED_BYTES,
    _DECOMPRESSED_BLOCK_BYTES,
    ZipMemberStreamResult,
    open_zip_member_stream,
)

MEMBER = "sh_datos_40.csv"
_MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "mx_bank_monitor" / "ingestion" / "zip_stream.py"
)


def _locate(payload: bytes) -> tuple[int, int, int]:
    eocd = payload.rfind(b"PK\x05\x06")
    assert eocd >= 0
    directory = struct.unpack_from("<I", payload, eocd + 16)[0]
    local = struct.unpack_from("<I", payload, directory + 42)[0]
    return local, directory, eocd


def _zip(payload: bytes, *, name: str = MEMBER, method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=method) as archive:
        archive.writestr(name, payload)
    data = buffer.getvalue()
    if method == zipfile.ZIP_DEFLATED and name == MEMBER:
        local, central, _eocd = _locate(data)
        assert struct.unpack_from("<H", data, local + 6)[0] == 0
        assert struct.unpack_from("<H", data, central + 8)[0] == 0
    return data


def _patch_u16(
    payload: bytes,
    local_rel: int,
    central_rel: int,
    local_value: int,
    central_value: int,
) -> bytes:
    local, central, _eocd = _locate(payload)
    raw = bytearray(payload)
    struct.pack_into("<H", raw, local + local_rel, local_value)
    struct.pack_into("<H", raw, central + central_rel, central_value)
    return bytes(raw)


def _patch_u32(
    payload: bytes,
    local_rel: int,
    central_rel: int,
    local_value: int,
    central_value: int,
) -> bytes:
    local, central, _eocd = _locate(payload)
    raw = bytearray(payload)
    struct.pack_into("<I", raw, local + local_rel, local_value)
    struct.pack_into("<I", raw, central + central_rel, central_value)
    return bytes(raw)


def _patch_sizes(payload: bytes, size: int) -> bytes:
    return _patch_u32(payload, 22, 24, size, size)


def _patch_crcs(payload: bytes, crc: int) -> bytes:
    return _patch_u32(payload, 14, 16, crc, crc)


def _consume(
    archive: bytes | memoryview,
    *,
    cap: int | None = None,
    member_name: str = MEMBER,
) -> tuple[list[bytes], ZipMemberStreamResult]:
    with open_zip_member_stream(
        archive, member_name=member_name, max_uncompressed_bytes=cap
    ) as stream:
        blocks: list[bytes] = []
        for block in stream:
            assert stream.result is None
            assert 0 < len(block) <= _DECOMPRESSED_BLOCK_BYTES
            blocks.append(block)
        result = stream.result
    assert result is not None
    assert stream.closed
    assert stream._decoder is None
    assert stream._archive is None
    return blocks, result


def _fail(
    archive: bytes | memoryview,
    error: type[Exception],
    *,
    cap: int | None = None,
    member_name: str = MEMBER,
) -> tuple[Exception, list[bytes]]:
    stream = open_zip_member_stream(
        archive, member_name=member_name, max_uncompressed_bytes=cap
    )
    seen: list[bytes] = []
    with pytest.raises(error) as raised, stream:
        for block in stream:
            assert stream.result is None
            assert len(block) <= _DECOMPRESSED_BLOCK_BYTES
            seen.append(block)
    assert stream.result is None
    assert stream.closed
    assert stream._decoder is None
    assert stream._archive is None
    return raised.value, seen


def _truncate_compressed(payload: bytes, *, drop_bytes: int = 1) -> bytes:
    local, central, eocd = _locate(payload)
    name_len, extra_len = struct.unpack_from("<HH", payload, local + 26)
    data_start = local + 30 + name_len + extra_len
    compressed_size = struct.unpack_from("<I", payload, local + 18)[0]
    assert 0 < drop_bytes < compressed_size
    assert central == data_start + compressed_size
    kept = compressed_size - drop_bytes
    raw = bytearray(payload[: data_start + kept] + payload[central:])
    struct.pack_into("<I", raw, local + 18, kept)
    struct.pack_into("<I", raw, central - drop_bytes + 20, kept)
    struct.pack_into("<I", raw, eocd - drop_bytes + 16, central - drop_bytes)
    return bytes(raw)


def _append_compressed_byte(payload: bytes) -> bytes:
    local, central, eocd = _locate(payload)
    name_len, extra_len = struct.unpack_from("<HH", payload, local + 26)
    data_start = local + 30 + name_len + extra_len
    compressed_size = struct.unpack_from("<I", payload, local + 18)[0]
    assert central == data_start + compressed_size
    raw = bytearray(payload[:central] + b"\x00" + payload[central:])
    struct.pack_into("<I", raw, local + 18, compressed_size + 1)
    struct.pack_into("<I", raw, central + 1 + 20, compressed_size + 1)
    struct.pack_into("<I", raw, eocd + 1 + 16, central + 1)
    return bytes(raw)


def _insert_gap(payload: bytes) -> bytes:
    _local, central, eocd = _locate(payload)
    raw = bytearray(payload[:central] + b"GAP!" + payload[central:])
    struct.pack_into("<I", raw, eocd + 4 + 16, central + 4)
    return bytes(raw)


def _incompressible_bytes(min_bytes: int) -> bytes:
    chunks: list[bytes] = []
    state = b"zip-stream-incompressible-seed"
    total = 0
    while total < min_bytes:
        state = hashlib.sha256(state).digest()
        chunks.append(state)
        total += len(state)
    return b"".join(chunks)


class _DecompressorProxy:
    def __init__(self, inner: zlib._Decompress) -> None:
        self._inner = inner

    @property
    def eof(self) -> bool:
        return self._inner.eof

    @property
    def unused_data(self) -> bytes:
        return self._inner.unused_data

    @property
    def unconsumed_tail(self) -> bytes:
        return self._inner.unconsumed_tail

    def decompress(self, data: bytes | memoryview, max_length: int = 0) -> bytes:
        return self._inner.decompress(data, max_length)

    def flush(self) -> bytes:
        return self._inner.flush()


def test_valid_deflated_member_streams_and_checks_size_and_crc() -> None:
    payload = bytes((index * 17 + 3) % 251 for index in range(200_000))
    blocks, result = _consume(_zip(payload))
    body = b"".join(blocks)

    assert body == payload
    assert result.member_name == MEMBER
    assert result.decompressed_size == len(payload)
    assert result.crc32 == zlib.crc32(payload) & 0xFFFFFFFF
    assert result.decompressed_size == len(body)


def test_result_is_set_only_after_the_iterator_is_exhausted() -> None:
    payload = b"abcdefghij" * 20
    stream = open_zip_member_stream(_zip(payload), member_name=MEMBER)
    with stream:
        iterator = iter(stream)
        first = next(iterator)
        assert first
        assert stream.result is None
        rest = list(iterator)
        result = stream.result

    assert result is not None
    assert b"".join([first, *rest]) == payload
    assert result.decompressed_size == len(payload)
    assert result.crc32 == zlib.crc32(payload) & 0xFFFFFFFF


def test_partial_iteration_is_not_integrity_success() -> None:
    stream = open_zip_member_stream(_zip(b"partial-consumption"), member_name=MEMBER)
    with stream:
        for block in stream:
            assert block
            break

    assert stream.result is None
    assert stream.closed
    with pytest.raises(ArtifactMemberIntegrityError) as raised:
        list(stream)

    assert raised.value.code == "artifact_member_integrity_failed"


@pytest.mark.parametrize("flag", [0x0000, 0x0002, 0x0004, 0x0006])
def test_deflate_option_flags_are_accepted(flag: int) -> None:
    payload = b"option-bits"
    archive = _patch_u16(_zip(payload), 6, 8, flag, flag)
    blocks, result = _consume(archive)

    assert b"".join(blocks) == payload
    assert result.decompressed_size == len(payload)


def test_exact_cap_boundary_passes() -> None:
    payload = b"Z" * 64
    blocks, result = _consume(_zip(payload), cap=len(payload))

    assert b"".join(blocks) == payload
    assert result.decompressed_size == len(payload)


def test_one_byte_over_the_cap_fails_before_output() -> None:
    payload = b"Z" * 32
    error, seen = _fail(_zip(payload), ArtifactDecompressedSizeError, cap=len(payload) - 1)

    assert seen == []
    assert error.code == "artifact_decompressed_size_exceeded"  # type: ignore[attr-defined]
    assert "advertised" in error.safe_summary  # type: ignore[attr-defined]


def test_advertised_size_above_the_cap_fails_before_decompression() -> None:
    payload = b"tiny-real-body"
    archive = _patch_sizes(_zip(payload), 40)
    corrupt = bytearray(archive)
    local, _central, _eocd = _locate(bytes(corrupt))
    name_len = struct.unpack_from("<H", corrupt, local + 26)[0]
    corrupt[local + 30 + name_len] ^= 0xFF
    error, seen = _fail(bytes(corrupt), ArtifactDecompressedSizeError, cap=20)

    assert seen == []
    assert type(error) is ArtifactDecompressedSizeError
    assert error.code == "artifact_decompressed_size_exceeded"
    assert "advertised" in error.safe_summary


def test_shared_cap_rejects_an_advertised_size_above_one_gib_without_an_override() -> None:
    archive = _patch_sizes(_zip(b"small"), ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES + 1)
    error, seen = _fail(archive, ArtifactDecompressedSizeError)

    assert seen == []
    assert len(archive) < 10_000
    assert type(error) is ArtifactDecompressedSizeError
    assert error.code == "artifact_decompressed_size_exceeded"


def test_metadata_that_understates_the_size_fails_integrity() -> None:
    payload = b"0123456789" * 8
    archive = _patch_sizes(_zip(payload), 10)
    error, seen = _fail(archive, ArtifactMemberIntegrityError)

    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "does not match the advertised size" in error.safe_summary
    assert b"".join(seen) == payload


def test_understated_metadata_is_not_accepted_the_way_zipextfile_accepts_it() -> None:
    payload = b"hello world" * 20
    lied = 20
    archive = _patch_crcs(
        _patch_sizes(_zip(payload), lied),
        zlib.crc32(payload[:lied]) & 0xFFFFFFFF,
    )
    with zipfile.ZipFile(io.BytesIO(archive)) as archive_file:
        info = archive_file.infolist()[0]
        assert info.file_size == lied
        assert archive_file.read(info) == payload[:lied]

    error, seen = _fail(archive, ArtifactMemberIntegrityError)

    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "does not match the advertised size" in error.safe_summary
    assert b"".join(seen) == payload


def test_metadata_that_overstates_the_size_fails_integrity() -> None:
    payload = b"exact-body"
    archive = _patch_sizes(_zip(payload), len(payload) + 9)
    error, seen = _fail(archive, ArtifactMemberIntegrityError)

    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "does not match the advertised size" in error.safe_summary
    assert b"".join(seen) == payload


def test_metadata_below_the_cap_fails_when_real_output_crosses_it() -> None:
    payload = b"A" * 50
    archive = _patch_sizes(_zip(payload), 10)
    error, seen = _fail(archive, ArtifactDecompressedSizeError, cap=20)

    assert seen == []
    assert type(error) is ArtifactDecompressedSizeError
    assert error.code == "artifact_decompressed_size_exceeded"
    assert "advertised" not in error.safe_summary


def test_crc_mismatch_fails_integrity() -> None:
    payload = b"crc-checked"
    real_crc = zlib.crc32(payload) & 0xFFFFFFFF
    archive = _patch_crcs(_zip(payload), (real_crc + 1) & 0xFFFFFFFF)
    error, seen = _fail(archive, ArtifactMemberIntegrityError)

    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "CRC-32 does not match" in error.safe_summary
    assert b"".join(seen) == payload


def test_truncated_raw_deflate_fails_integrity() -> None:
    archive = _truncate_compressed(_zip(b"truncate-me-please"))
    error, _seen = _fail(archive, ArtifactMemberIntegrityError)

    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "end of the DEFLATE stream" in error.safe_summary


def test_compressed_size_truncation_fails_integrity() -> None:
    payload = b"cut-the-deflate-stream" * 10
    archive = _zip(payload)
    _local, _central, _eocd = _locate(archive)
    compressed_size = struct.unpack_from("<I", archive, _local + 18)[0]
    truncated = _truncate_compressed(archive, drop_bytes=compressed_size // 2)
    error, seen = _fail(truncated, ArtifactMemberIntegrityError)

    assert len(b"".join(seen)) < len(payload)
    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "end of the DEFLATE stream" in error.safe_summary


def test_trailing_compressed_bytes_fail_integrity() -> None:
    error, _seen = _fail(_append_compressed_byte(_zip(b"trailing")), ArtifactMemberIntegrityError)

    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "trailing compressed bytes" in error.safe_summary


def test_local_header_signature_corruption_fails_integrity() -> None:
    archive = bytearray(_zip(b"signature"))
    local, _central, _eocd = _locate(bytes(archive))
    archive[local] ^= 0xFF
    error, seen = _fail(bytes(archive), ArtifactMemberIntegrityError)

    assert seen == []
    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "signature" in error.safe_summary


def test_local_and_central_filenames_must_agree() -> None:
    archive = bytearray(_zip(b"name"))
    local, _central, _eocd = _locate(bytes(archive))
    name_len = struct.unpack_from("<H", archive, local + 26)[0]
    assert archive[local + 30 : local + 30 + name_len] == MEMBER.encode()
    archive[local + 30 + name_len - 1] = ord("x")
    error, seen = _fail(bytes(archive), ArtifactMemberIntegrityError)

    assert seen == []
    assert type(error) is ArtifactMemberIntegrityError
    assert "member names disagree" in error.safe_summary


@pytest.mark.parametrize(
    ("local_value", "central_value", "summary"),
    [
        (0, 8, "compression methods disagree"),
        (8, 0, "compression methods disagree"),
    ],
)
def test_local_and_central_methods_must_agree(
    local_value: int, central_value: int, summary: str
) -> None:
    archive = _patch_u16(_zip(b"method"), 8, 10, local_value, central_value)
    error, seen = _fail(archive, ArtifactMemberIntegrityError)

    assert seen == []
    assert type(error) is ArtifactMemberIntegrityError
    assert summary in error.safe_summary


def test_local_and_central_flags_must_agree() -> None:
    archive = _patch_u16(_zip(b"flags"), 6, 8, 0x0002, 0x0000)
    error, seen = _fail(archive, ArtifactMemberIntegrityError)

    assert seen == []
    assert type(error) is ArtifactMemberIntegrityError
    assert "flags disagree" in error.safe_summary


def test_local_and_central_crcs_must_agree() -> None:
    payload = b"crc-headers"
    real_crc = zlib.crc32(payload) & 0xFFFFFFFF
    archive = _patch_u32(_zip(payload), 14, 16, real_crc, (real_crc + 1) & 0xFFFFFFFF)
    error, seen = _fail(archive, ArtifactMemberIntegrityError)

    assert seen == []
    assert "CRC-32 values disagree" in error.safe_summary


def test_local_and_central_compressed_sizes_must_agree() -> None:
    archive = bytearray(_zip(b"compressed-size"))
    local, central, _eocd = _locate(bytes(archive))
    size = struct.unpack_from("<I", archive, central + 20)[0]
    struct.pack_into("<I", archive, local + 18, size + 1)
    error, seen = _fail(bytes(archive), ArtifactMemberIntegrityError)

    assert seen == []
    assert "compressed sizes disagree" in error.safe_summary


def test_local_and_central_uncompressed_sizes_must_agree() -> None:
    archive = bytearray(_zip(b"uncompressed-size"))
    local, central, _eocd = _locate(bytes(archive))
    size = struct.unpack_from("<I", archive, central + 24)[0]
    struct.pack_into("<I", archive, local + 22, size + 3)
    error, seen = _fail(bytes(archive), ArtifactMemberIntegrityError)

    assert seen == []
    assert "uncompressed sizes disagree" in error.safe_summary


def test_stored_method_is_layout_drift() -> None:
    error, seen = _fail(_zip(b"stored-bytes", method=zipfile.ZIP_STORED), SourceLayoutDriftError)

    assert seen == []
    assert type(error) is SourceLayoutDriftError
    assert error.code == "source_layout_drift"
    assert "not DEFLATE" in error.safe_summary


@pytest.mark.parametrize(
    ("flag", "summary"),
    [
        (0x0001, "encrypted"),
        (0x0008, "data descriptor"),
        (0x0800, "unsupported general-purpose flag"),
        (0x0010, "unsupported general-purpose flag"),
    ],
)
def test_unsupported_flags_are_layout_drift(flag: int, summary: str) -> None:
    archive = _patch_u16(_zip(b"flags"), 6, 8, flag, flag)
    error, seen = _fail(archive, SourceLayoutDriftError)

    assert seen == []
    assert type(error) is SourceLayoutDriftError
    assert error.code == "source_layout_drift"
    assert summary in error.safe_summary


def test_wrong_single_member_name_is_layout_drift() -> None:
    error, seen = _fail(_zip(b"other", name="notes.txt"), SourceLayoutDriftError)

    assert seen == []
    assert type(error) is SourceLayoutDriftError
    assert "expected member" in error.safe_summary


def test_multiple_members_are_layout_drift() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MEMBER, b"one")
        archive.writestr("notes.txt", b"two")
    error, seen = _fail(buffer.getvalue(), SourceLayoutDriftError)

    assert seen == []
    assert type(error) is SourceLayoutDriftError
    assert "exactly one" in error.safe_summary


@pytest.mark.parametrize("kind", ["sentinel", "locator"])
def test_zip64_layout_is_rejected(kind: str) -> None:
    archive = _zip(b"zip64")
    if kind == "sentinel":
        payload = _patch_sizes(archive, 0xFFFFFFFF)
    else:
        eocd = archive.rfind(b"PK\x05\x06")
        locator = struct.pack("<IIQI", 0x07064B50, 0, 0, 1)
        payload = archive[:eocd] + locator + archive[eocd:]
    error, seen = _fail(payload, SourceLayoutDriftError)

    assert seen == []
    assert len(payload) < 10_000
    assert type(error) is SourceLayoutDriftError
    assert error.code == "source_layout_drift"
    assert "ZIP64" in error.safe_summary


def test_gap_before_the_central_directory_fails_integrity() -> None:
    error, seen = _fail(_insert_gap(_zip(b"gap")), ArtifactMemberIntegrityError)

    assert seen == []
    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "does not end at the central directory" in error.safe_summary


def test_compressed_range_past_the_archive_is_rejected_before_decompression() -> None:
    archive = _patch_u32(_zip(b"past-end"), 18, 20, 0x7FFFFFFF, 0x7FFFFFFF)
    error, seen = _fail(archive, ArtifactMemberIntegrityError)

    assert seen == []
    assert type(error) is ArtifactMemberIntegrityError
    assert "outside the archive" in error.safe_summary
    assert "DEFLATE" not in error.safe_summary


def test_invalid_deflate_bytes_fail_integrity() -> None:
    archive = bytearray(_zip(b"not-a-deflate-stream"))
    local, _central, _eocd = _locate(bytes(archive))
    name_len, extra_len = struct.unpack_from("<HH", archive, local + 26)
    data_start = local + 30 + name_len + extra_len
    compressed_size = struct.unpack_from("<I", archive, local + 18)[0]
    for index in range(data_start, data_start + compressed_size):
        archive[index] = 0xFF
    error, seen = _fail(bytes(archive), ArtifactMemberIntegrityError)

    assert seen == []
    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "DEFLATE stream is invalid" in error.safe_summary


def test_compressed_range_overlap_is_rejected_before_decompression() -> None:
    archive = bytearray(_zip(b"overlap-range"))
    local, central, _eocd = _locate(bytes(archive))
    size = struct.unpack_from("<I", archive, local + 18)[0]
    struct.pack_into("<I", archive, local + 18, size + 8)
    struct.pack_into("<I", archive, central + 20, size + 8)
    error, seen = _fail(bytes(archive), ArtifactMemberIntegrityError)

    assert seen == []
    assert type(error) is ArtifactMemberIntegrityError
    assert "does not end at the central directory" in error.safe_summary
    assert "DEFLATE" not in error.safe_summary


def test_cleanup_runs_when_decompression_fails() -> None:
    archive = _truncate_compressed(_zip(b"cleanup-please"))
    stream = open_zip_member_stream(archive, member_name=MEMBER)
    with pytest.raises(ArtifactMemberIntegrityError), stream:
        list(stream)

    assert stream.result is None
    assert stream.closed
    assert stream._decoder is None
    assert stream._archive is None


def test_output_blocks_do_not_exceed_the_frozen_limit() -> None:
    payload = b"A" * (_DECOMPRESSED_BLOCK_BYTES + 64)
    blocks, result = _consume(_zip(payload), cap=len(payload))

    assert [len(block) for block in blocks] == [_DECOMPRESSED_BLOCK_BYTES, 64]
    assert b"".join(blocks) == payload
    assert result.decompressed_size == len(payload)


def test_block_that_would_cross_the_cap_is_not_exposed() -> None:
    marker = b"B" * 32
    payload = b"A" * _DECOMPRESSED_BLOCK_BYTES + marker
    archive = _patch_sizes(_zip(payload), _DECOMPRESSED_BLOCK_BYTES)
    error, seen = _fail(archive, ArtifactDecompressedSizeError, cap=_DECOMPRESSED_BLOCK_BYTES)

    assert b"".join(seen) == b"A" * _DECOMPRESSED_BLOCK_BYTES
    assert marker not in b"".join(seen)
    assert type(error) is ArtifactDecompressedSizeError
    assert "advertised" not in error.safe_summary


def test_successful_exact_stream_consumes_the_compressed_member() -> None:
    payload = b"consume-every-compressed-byte"
    archive = _zip(payload)
    blocks, result = _consume(archive)
    trailing, _seen = _fail(_append_compressed_byte(archive), ArtifactMemberIntegrityError)

    assert b"".join(blocks) == payload
    assert result.decompressed_size == len(payload)
    assert result.crc32 == zlib.crc32(payload) & 0xFFFFFFFF
    assert "trailing compressed bytes" in trailing.safe_summary  # type: ignore[attr-defined]


def test_memory_view_input_is_accepted() -> None:
    payload = b"view"
    archive = _zip(payload)
    blocks, result = _consume(memoryview(archive))

    assert b"".join(blocks) == payload
    assert result.crc32 == zlib.crc32(payload) & 0xFFFFFFFF


def test_cap_override_cannot_exceed_the_shared_constant() -> None:
    archive = _zip(b"cap")
    with pytest.raises(ValueError):
        open_zip_member_stream(
            archive,
            member_name=MEMBER,
            max_uncompressed_bytes=ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES + 1,
        )


def test_phase1_errors_use_the_frozen_parents_and_codes() -> None:
    size = ArtifactDecompressedSizeError()
    integrity = ArtifactMemberIntegrityError()

    assert issubclass(ArtifactDecompressedSizeError, ArtifactContentError)
    assert issubclass(ArtifactMemberIntegrityError, ArtifactContentError)
    assert not issubclass(ArtifactDecompressedSizeError, SourceLayoutDriftError)
    assert not issubclass(ArtifactMemberIntegrityError, SourceLayoutDriftError)
    assert size.code == "artifact_decompressed_size_exceeded"
    assert integrity.code == "artifact_member_integrity_failed"
    assert size.safe_summary
    assert integrity.safe_summary
    assert "\n" not in size.safe_summary
    assert "\n" not in integrity.safe_summary


def test_real_data_descriptor_archive_is_layout_drift() -> None:
    payload = b"real-data-descriptor-payload"
    base = _zip(payload)
    local, central, eocd = _locate(base)
    crc32, comp_size, uncomp_size = struct.unpack_from("<III", base, central + 16)
    assert crc32 != 0
    assert comp_size > 0
    assert uncomp_size == len(payload)
    descriptor = struct.pack("<IIII", 0x08074B50, crc32, comp_size, uncomp_size)
    raw = bytearray(base[:central] + descriptor + base[central:])
    new_central = central + len(descriptor)
    new_eocd = eocd + len(descriptor)
    struct.pack_into("<H", raw, local + 6, 0x0008)
    struct.pack_into("<III", raw, local + 14, 0, 0, 0)
    struct.pack_into("<H", raw, new_central + 8, 0x0008)
    struct.pack_into("<I", raw, new_eocd + 16, new_central)
    archive = bytes(raw)

    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        assert zf.read(MEMBER) == payload

    error, seen = _fail(archive, SourceLayoutDriftError)

    assert seen == []
    assert type(error) is SourceLayoutDriftError
    assert error.code == "source_layout_drift"
    assert "data descriptor" in error.safe_summary


@pytest.mark.parametrize("location", ["local", "central"])
def test_zip64_extra_field_with_normal_sizes_is_layout_drift(location: str) -> None:
    payload = b"normal-sizes-with-zip64-extra"
    base = _zip(payload)
    local, central, eocd = _locate(base)
    extra = struct.pack("<HHQ", 0x0001, 8, len(payload))
    if location == "local":
        name_len, extra_len = struct.unpack_from("<HH", base, local + 26)
        assert extra_len == 0
        insert_at = local + 30 + name_len
        raw = bytearray(base[:insert_at] + extra + base[insert_at:])
        struct.pack_into("<H", raw, local + 28, len(extra))
        struct.pack_into("<I", raw, eocd + len(extra) + 16, central + len(extra))
    else:
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", base, central + 28)
        assert extra_len == 0 and comment_len == 0
        directory_size = struct.unpack_from("<I", base, eocd + 12)[0]
        insert_at = central + 46 + name_len
        raw = bytearray(base[:insert_at] + extra + base[insert_at:])
        struct.pack_into("<H", raw, central + 30, len(extra))
        struct.pack_into("<I", raw, eocd + len(extra) + 12, directory_size + len(extra))

    error, seen = _fail(bytes(raw), SourceLayoutDriftError)

    assert seen == []
    assert type(error) is SourceLayoutDriftError
    assert error.code == "source_layout_drift"
    assert "ZIP64" in error.safe_summary


def test_empty_archive_with_zero_members_is_layout_drift() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED):
        pass
    error, seen = _fail(buffer.getvalue(), SourceLayoutDriftError)

    assert seen == []
    assert type(error) is SourceLayoutDriftError
    assert error.code == "source_layout_drift"
    assert "exactly one" in error.safe_summary


@pytest.mark.parametrize("eocd_rel", [4, 6])
def test_nonzero_eocd_disk_is_layout_drift(eocd_rel: int) -> None:
    archive = bytearray(_zip(b"disk-check"))
    _local, _central, eocd = _locate(bytes(archive))
    struct.pack_into("<H", archive, eocd + eocd_rel, 1)
    error, seen = _fail(bytes(archive), SourceLayoutDriftError)

    assert seen == []
    assert type(error) is SourceLayoutDriftError
    assert error.code == "source_layout_drift"
    assert "exactly one" in error.safe_summary


def test_prefixed_archive_with_shifted_offsets_decompresses() -> None:
    payload = b"prefixed-archive-body" * 5
    base = _zip(payload)
    local, central, eocd = _locate(base)
    prefix = b"ARCHIVE-PREFIX-BYTES!"
    shift = len(prefix)
    raw = bytearray(prefix + base)
    struct.pack_into("<I", raw, shift + central + 42, local + shift)
    struct.pack_into("<I", raw, shift + eocd + 16, central + shift)

    blocks, result = _consume(bytes(raw))

    assert b"".join(blocks) == payload
    assert result.member_name == MEMBER
    assert result.decompressed_size == len(payload)
    assert result.crc32 == zlib.crc32(payload) & 0xFFFFFFFF


def test_large_incompressible_payload_uses_bounded_feeds_and_max_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _incompressible_bytes(_COMPRESSED_FEED_BYTES + 16 * 1024)
    archive = _zip(payload)
    local, _central, _eocd = _locate(archive)
    compressed_size = struct.unpack_from("<I", archive, local + 18)[0]
    assert compressed_size > _COMPRESSED_FEED_BYTES

    real_decompressobj = zlib.decompressobj
    calls: list[tuple[int, int]] = []
    wbits_seen: list[int] = []

    class RecordingDecompressor(_DecompressorProxy):
        def decompress(self, data: bytes | memoryview, max_length: int = 0) -> bytes:
            calls.append((len(data), max_length))
            return super().decompress(data, max_length)

    def make_decompressor(wbits: int = zlib.MAX_WBITS) -> RecordingDecompressor:
        wbits_seen.append(wbits)
        return RecordingDecompressor(real_decompressobj(wbits))

    monkeypatch.setattr(zip_stream_module.zlib, "decompressobj", make_decompressor)
    blocks, result = _consume(archive)

    assert b"".join(blocks) == payload
    assert result.decompressed_size == len(payload)
    assert result.crc32 == zlib.crc32(payload) & 0xFFFFFFFF
    assert wbits_seen == [-15]
    assert len(calls) >= 2
    assert any(feed_len == _COMPRESSED_FEED_BYTES for feed_len, _max_len in calls)
    assert all(0 <= feed_len <= _COMPRESSED_FEED_BYTES for feed_len, _max_len in calls)
    assert all(0 < max_len <= _DECOMPRESSED_BLOCK_BYTES for _feed_len, max_len in calls)


def test_unfed_trailing_compressed_byte_fails_not_fully_consumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(zip_stream_module, "_COMPRESSED_FEED_BYTES", 1)
    archive = _append_compressed_byte(_zip(b"trailing-byte-unfed"))
    error, _seen = _fail(archive, ArtifactMemberIntegrityError)

    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "not fully consumed" in error.safe_summary


def test_flush_returning_bytes_fails_integrity(monkeypatch: pytest.MonkeyPatch) -> None:
    real_decompressobj = zlib.decompressobj

    class RetainedOutputDecompressor(_DecompressorProxy):
        def flush(self) -> bytes:
            super().flush()
            return b"x"

    def make_decompressor(wbits: int = zlib.MAX_WBITS) -> RetainedOutputDecompressor:
        return RetainedOutputDecompressor(real_decompressobj(wbits))

    monkeypatch.setattr(zip_stream_module.zlib, "decompressobj", make_decompressor)
    error, _seen = _fail(_zip(b"flush-output"), ArtifactMemberIntegrityError)

    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "retained output" in error.safe_summary


def test_flush_raising_zlib_error_fails_integrity(monkeypatch: pytest.MonkeyPatch) -> None:
    real_decompressobj = zlib.decompressobj

    class FailingFlushDecompressor(_DecompressorProxy):
        def flush(self) -> bytes:
            raise zlib.error("flush failed")

    def make_decompressor(wbits: int = zlib.MAX_WBITS) -> FailingFlushDecompressor:
        return FailingFlushDecompressor(real_decompressobj(wbits))

    monkeypatch.setattr(zip_stream_module.zlib, "decompressobj", make_decompressor)
    error, _seen = _fail(_zip(b"flush-error"), ArtifactMemberIntegrityError)

    assert type(error) is ArtifactMemberIntegrityError
    assert error.code == "artifact_member_integrity_failed"
    assert "DEFLATE stream is invalid" in error.safe_summary


def test_writable_memoryview_and_bytearray_raise_type_error() -> None:
    mutable = bytearray(_zip(b"mutable"))
    with pytest.raises(TypeError):
        open_zip_member_stream(mutable, member_name=MEMBER)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        open_zip_member_stream(memoryview(mutable), member_name=MEMBER)


@pytest.mark.parametrize("member_name", ["", "a/b", "caf\u00e9.csv"])
def test_invalid_member_name_raises_value_error(member_name: str) -> None:
    archive = _zip(b"name-validation")
    with pytest.raises(ValueError):
        open_zip_member_stream(archive, member_name=member_name)


def test_zip_stream_module_stays_inside_the_phase1_boundary() -> None:
    source = _MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)

    forbidden = {
        "httpx",
        "pandas",
        "mx_bank_monitor.ingestion.http",
        "mx_bank_monitor.ingestion.artifacts",
        "mx_bank_monitor.persistence",
        "mx_bank_monitor.cli",
    }
    assert imported.isdisjoint(forbidden)
    assert "mx_bank_monitor.ingestion.discovery" in imported
    assert "mx_bank_monitor.ingestion.cnbv_portfolio" not in imported
    assert "mx_bank_monitor.ingestion.http" not in imported
    assert ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES is zip_stream_module.ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES
    assert ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES == 1024 * 1024 * 1024
    for absent in (
        "HistoricalSeriesRow",
        "SourcePeriod",
        "SourceNumber",
        "reporting_scope",
        "040012",
        "40100185",
        "sh_datos_40.csv",
    ):
        assert absent not in source
