"""Bounded raw-DEFLATE reader for one ZIP member.

The input is an immutable archive (``bytes`` or a readonly ``memoryview``) plus the
member name that identifies the single expected member. This module does not retrieve
artifacts, parse CSV, or interpret source rows.

Iteration yields decompressed blocks that have already passed the runtime cap check.
A yielded block is not an integrity result. ``ZipMemberStream.result`` is set only
after the iterator is exhausted and every end-of-stream postcondition has passed.
Stopping early, closing the stream, or any exception leaves ``result`` unset. There
is no partial success object.

Unsupported method, flags, ZIP64, and member layout raise ``SourceLayoutDriftError``.
ZIP64 sentinels and ZIP64 extra fields are classified before local/central equality.
Local and central agreement on member name, compression method, and flags is checked
first (raising ``ArtifactMemberIntegrityError`` on disagreement), then the agreed
name, method, and flags are checked for unsupported layout drift, and then local and
central CRC-32 and sizes are compared (raising ``ArtifactMemberIntegrityError`` on
disagreement). The compressed range is then required to end at the central directory.
An advertised size above the cap raises ``ArtifactDecompressedSizeError`` before a
decompressor is created.

The decompressor is ``zlib.decompressobj(-15)``. ``ZipExtFile`` is not used.
``ZipInfo.file_size`` is only the early advertised-size guard. The runtime counter
is authoritative, and a block that would move that counter past the cap is not yielded.
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from typing import Final

from mx_bank_monitor.ingestion.discovery import (
    ArtifactDecompressedSizeError,
    ArtifactMemberIntegrityError,
    SourceLayoutDriftError,
)

ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES: Final = 1024 * 1024 * 1024
_COMPRESSED_FEED_BYTES: Final = 64 * 1024
_DECOMPRESSED_BLOCK_BYTES: Final = 1024 * 1024
_LOCAL_SIGNATURE: Final = 0x04034B50
_CENTRAL_SIGNATURE: Final = 0x02014B50
_EOCD_SIGNATURE: Final = 0x06054B50
_ZIP64_LOCATOR_SIGNATURE: Final = 0x07064B50
_ZIP64_EXTRA_ID: Final = 0x0001
_ZIP64_UINT32: Final = 0xFFFFFFFF
_ZIP64_UINT16: Final = 0xFFFF
_LOCAL_FIXED: Final = 30
_CENTRAL_FIXED: Final = 46
_EOCD_FIXED: Final = 22
_DEFLATE_METHOD: Final = 8
_ENCRYPTED_FLAG: Final = 0x0001
_DEFLATE_OPTION_FLAGS: Final = 0x0006
_DATA_DESCRIPTOR_FLAG: Final = 0x0008
_MAX_ZIP_COMMENT: Final = 65535


@dataclass(frozen=True, slots=True)
class _Header:
    method: int
    flags: int
    crc32: int
    compressed_size: int
    uncompressed_size: int
    name: bytes
    extra: bytes


@dataclass(frozen=True, slots=True)
class _LocalRecord:
    header: _Header
    data_start: int


@dataclass(frozen=True, slots=True)
class _CentralRecord:
    header: _Header
    local_offset: int


@dataclass(frozen=True, slots=True)
class _ResolvedMember:
    member_name: str
    compressed: memoryview
    uncompressed_size: int
    crc32: int


@dataclass(frozen=True, slots=True)
class ZipMemberStreamResult:
    """Integrity success for one fully consumed member.

    Constructed only after every postcondition has passed. Absence of this object
    means the stream did not complete successfully.
    """

    member_name: str
    decompressed_size: int
    crc32: int


def _end(start: int, length: int, limit: int) -> int:
    if start < 0 or length < 0 or limit < 0:
        raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
    end = start + length
    if end < start or end > limit:
        raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
    return end


def _unpack(fmt: str, archive: memoryview, offset: int) -> tuple[int, ...]:
    try:
        values = struct.unpack_from(fmt, archive, offset)
    except struct.error:
        raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.") from None
    return tuple(int(value) for value in values)


def _extra_has_zip64(extra: bytes) -> bool:
    offset = 0
    length = len(extra)
    while offset < length:
        if length - offset < 4:
            raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
        header_id, size = struct.unpack_from("<HH", extra, offset)
        offset += 4
        if size > length - offset:
            raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
        if header_id == _ZIP64_EXTRA_ID:
            return True
        offset += size
    return False


def _reject_zip64_header(header: _Header, local_offset: int | None = None) -> None:
    if (
        header.compressed_size == _ZIP64_UINT32
        or header.uncompressed_size == _ZIP64_UINT32
        or local_offset == _ZIP64_UINT32
        or _extra_has_zip64(header.extra)
    ):
        raise SourceLayoutDriftError("The ZIP archive uses ZIP64.")


def _find_eocd(archive: memoryview) -> int:
    if len(archive) < _EOCD_FIXED:
        raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
    tail_len = min(len(archive), _EOCD_FIXED + _MAX_ZIP_COMMENT)
    start = len(archive) - tail_len
    tail = bytes(archive[start:])
    signature = b"PK\x05\x06"
    position = tail.rfind(signature)
    while position >= 0:
        absolute = start + position
        if absolute + _EOCD_FIXED <= len(archive):
            comment_len = _unpack("<H", archive, absolute + 20)[0]
            if absolute + _EOCD_FIXED + comment_len == len(archive):
                signature_value = _unpack("<I", archive, absolute)[0]
                if signature_value == _EOCD_SIGNATURE:
                    return absolute
        position = tail.rfind(signature, 0, position)
    raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")


def _reject_zip64_locator(archive: memoryview, eocd: int) -> None:
    if eocd < 20:
        return
    if _unpack("<I", archive, eocd - 20)[0] == _ZIP64_LOCATOR_SIGNATURE:
        raise SourceLayoutDriftError("The ZIP archive uses ZIP64.")


def _read_header_name(
    archive: memoryview, offset: int, name_len: int, extra_len: int
) -> tuple[bytes, bytes, int]:
    name_end = _end(offset, name_len, len(archive))
    extra_end = _end(name_end, extra_len, len(archive))
    return bytes(archive[offset:name_end]), bytes(archive[name_end:extra_end]), extra_end


def _read_central(
    archive: memoryview, offset: int, eocd: int, directory_size: int
) -> _CentralRecord:
    if _end(offset, _CENTRAL_FIXED, len(archive)) > eocd:
        raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
    if _unpack("<I", archive, offset)[0] != _CENTRAL_SIGNATURE:
        raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
    (
        _made_by,
        _version,
        flags,
        method,
        _time,
        _date,
        crc32,
        compressed_size,
        uncompressed_size,
        name_len,
        extra_len,
        comment_len,
        disk_start,
        _internal_attr,
        _external_attr,
        local_offset,
    ) = _unpack("<HHHHHHIIIHHHHHII", archive, offset + 4)
    if disk_start == _ZIP64_UINT16:
        raise SourceLayoutDriftError("The ZIP archive uses ZIP64.")
    if disk_start != 0:
        raise SourceLayoutDriftError("The ZIP archive does not contain exactly one member.")
    name, extra, name_and_extra_end = _read_header_name(
        archive, offset + _CENTRAL_FIXED, name_len, extra_len
    )
    record_end = _end(name_and_extra_end, comment_len, len(archive))
    if record_end - offset != directory_size or record_end != eocd:
        raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
    return _CentralRecord(
        header=_Header(
            method=method,
            flags=flags,
            crc32=crc32,
            compressed_size=compressed_size,
            uncompressed_size=uncompressed_size,
            name=name,
            extra=extra,
        ),
        local_offset=local_offset,
    )


def _read_local(archive: memoryview, offset: int, central_offset: int) -> _LocalRecord:
    if offset < 0 or offset >= len(archive) or len(archive) - offset < 4:
        raise ArtifactMemberIntegrityError("The ZIP local header signature is invalid.")
    if _unpack("<I", archive, offset)[0] != _LOCAL_SIGNATURE:
        raise ArtifactMemberIntegrityError("The ZIP local header signature is invalid.")
    if _end(offset, _LOCAL_FIXED, len(archive)) > central_offset:
        raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
    (
        _version,
        flags,
        method,
        _time,
        _date,
        crc32,
        compressed_size,
        uncompressed_size,
        name_len,
        extra_len,
    ) = _unpack("<HHHHHIIIHH", archive, offset + 4)
    name, extra, data_start = _read_header_name(archive, offset + _LOCAL_FIXED, name_len, extra_len)
    if data_start > central_offset:
        raise ArtifactMemberIntegrityError("The ZIP archive framing is incoherent.")
    return _LocalRecord(
        header=_Header(
            method=method,
            flags=flags,
            crc32=crc32,
            compressed_size=compressed_size,
            uncompressed_size=uncompressed_size,
            name=name,
            extra=extra,
        ),
        data_start=data_start,
    )


def _require_layout_agreement(local: _Header, central: _Header) -> None:
    if local.name != central.name:
        raise ArtifactMemberIntegrityError("The ZIP local and central member names disagree.")
    if local.method != central.method:
        raise ArtifactMemberIntegrityError(
            "The ZIP local and central compression methods disagree."
        )
    if local.flags != central.flags:
        raise ArtifactMemberIntegrityError("The ZIP local and central flags disagree.")


def _require_data_agreement(local: _Header, central: _Header) -> None:
    if local.crc32 != central.crc32:
        raise ArtifactMemberIntegrityError("The ZIP local and central CRC-32 values disagree.")
    if local.compressed_size != central.compressed_size:
        raise ArtifactMemberIntegrityError(
            "The ZIP local and central compressed sizes disagree."
        )
    if local.uncompressed_size != central.uncompressed_size:
        raise ArtifactMemberIntegrityError(
            "The ZIP local and central uncompressed sizes disagree."
        )


def _reject_unsupported(header: _Header, expected_name: bytes) -> None:
    if header.name != expected_name:
        raise SourceLayoutDriftError("The ZIP member is not the expected member.")
    if header.method != _DEFLATE_METHOD:
        raise SourceLayoutDriftError("The ZIP compression method is not DEFLATE.")
    disallowed = header.flags & ~_DEFLATE_OPTION_FLAGS
    if disallowed & _ENCRYPTED_FLAG:
        raise SourceLayoutDriftError("The ZIP member is encrypted.")
    if disallowed & _DATA_DESCRIPTOR_FLAG:
        raise SourceLayoutDriftError("The ZIP member uses a data descriptor.")
    if disallowed:
        raise SourceLayoutDriftError("The ZIP member uses an unsupported general-purpose flag.")


def _resolve_member(
    archive: memoryview,
    member_name: str,
    name_bytes: bytes,
    cap: int,
) -> _ResolvedMember:
    eocd = _find_eocd(archive)
    _reject_zip64_locator(archive, eocd)
    disk, cd_disk, entries_here, entries_total, directory_size, directory_offset, _comment = (
        _unpack("<HHHHIIH", archive, eocd + 4)
    )
    if (
        disk == _ZIP64_UINT16
        or cd_disk == _ZIP64_UINT16
        or entries_here == _ZIP64_UINT16
        or entries_total == _ZIP64_UINT16
        or directory_size == _ZIP64_UINT32
        or directory_offset == _ZIP64_UINT32
    ):
        raise SourceLayoutDriftError("The ZIP archive uses ZIP64.")
    if disk != 0 or cd_disk != 0 or entries_here != 1 or entries_total != 1:
        raise SourceLayoutDriftError("The ZIP archive does not contain exactly one member.")
    central = _read_central(archive, directory_offset, eocd, directory_size)
    _reject_zip64_header(central.header, central.local_offset)
    local = _read_local(archive, central.local_offset, directory_offset)
    _reject_zip64_header(local.header)
    _require_layout_agreement(local.header, central.header)
    _reject_unsupported(central.header, name_bytes)
    _require_data_agreement(local.header, central.header)
    data_start = local.data_start
    data_end = data_start + central.header.compressed_size
    if data_start > len(archive) or data_end < data_start or data_end > len(archive):
        raise ArtifactMemberIntegrityError(
            "The ZIP compressed member range is outside the archive."
        )
    if data_end != directory_offset:
        raise ArtifactMemberIntegrityError(
            "The ZIP compressed member range does not end at the central directory."
        )
    if central.header.uncompressed_size > cap:
        raise ArtifactDecompressedSizeError(
            "The ZIP member advertised decompressed size exceeds the limit."
        )
    return _ResolvedMember(
        member_name=member_name,
        compressed=archive[data_start:data_end],
        uncompressed_size=central.header.uncompressed_size,
        crc32=central.header.crc32 & _ZIP64_UINT32,
    )


def _member_name_bytes(member_name: str) -> bytes:
    if type(member_name) is not str or member_name == "":
        raise ValueError("member_name must be a non-empty ASCII member name")
    if "/" in member_name or "\\" in member_name or member_name in {".", ".."}:
        raise ValueError("member_name must be a single archive member name")
    try:
        return member_name.encode("ascii")
    except UnicodeError:
        raise ValueError("member_name must be ASCII") from None


def _archive_view(archive: bytes | memoryview) -> memoryview:
    if type(archive) is bytes:
        return memoryview(archive)
    if (
        type(archive) is memoryview
        and archive.ndim == 1
        and archive.format == "B"
        and archive.readonly
        and archive.c_contiguous
    ):
        return archive
    raise TypeError("archive must be bytes or a readonly one-dimensional memoryview of bytes")


def _effective_cap(max_uncompressed_bytes: int | None) -> int:
    if max_uncompressed_bytes is None:
        return ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES
    if (
        type(max_uncompressed_bytes) is not int
        or max_uncompressed_bytes < 0
        or max_uncompressed_bytes > ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES
    ):
        raise ValueError(
            "max_uncompressed_bytes must be an integer from 0 through "
            "ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES"
        )
    return max_uncompressed_bytes


class ZipMemberStream:
    """Single-use reader for one bounded raw-DEFLATE member.

    Use it as a context manager. Exhausting the iterator is the only way to obtain
    ``result``. Blocks yielded before that point are unvalidated output: the caller
    must discard them when ``result`` stays ``None``.
    """

    __slots__ = (
        "_archive",
        "_cap",
        "_closed",
        "_count",
        "_crc",
        "_decoder",
        "_fed",
        "_generator",
        "_member_name",
        "_member_name_bytes",
        "_result",
    )

    def __init__(
        self,
        archive: memoryview,
        member_name: str,
        member_name_bytes: bytes,
        cap: int,
    ) -> None:
        self._archive: memoryview | None = archive
        self._member_name = member_name
        self._member_name_bytes = member_name_bytes
        self._cap = cap
        self._result: ZipMemberStreamResult | None = None
        self._closed = False
        self._generator: Generator[bytes, None, None] | None = None
        self._decoder: zlib._Decompress | None = None
        self._count = 0
        self._crc = 0
        self._fed = 0

    def __enter__(self) -> ZipMemberStream:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def __iter__(self) -> Iterator[bytes]:
        if self._closed or self._generator is not None:
            raise ArtifactMemberIntegrityError("The ZIP member stream is closed.")
        generator = self._generate()
        self._generator = generator
        return generator

    @property
    def result(self) -> ZipMemberStreamResult | None:
        """Completed integrity result, or ``None`` when the stream has not succeeded."""
        return self._result

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Release the decompressor and archive view. Idempotent."""
        if self._closed and self._generator is None:
            return
        generator = self._generator
        self._generator = None
        if generator is not None:
            generator.close()
        self._release()

    def _release(self) -> None:
        self._decoder = None
        self._archive = None
        self._closed = True

    def _generate(self) -> Generator[bytes, None, None]:
        try:
            archive = self._archive
            if archive is None:
                raise ArtifactMemberIntegrityError("The ZIP member stream is closed.")
            resolved = _resolve_member(
                archive, self._member_name, self._member_name_bytes, self._cap
            )
            decoder = zlib.decompressobj(-15)
            self._decoder = decoder
            yield from self._inflate(decoder, resolved.compressed)
            self._assert_postconditions(decoder, resolved)
            self._result = ZipMemberStreamResult(
                member_name=resolved.member_name,
                decompressed_size=self._count,
                crc32=self._crc,
            )
        except BaseException:
            self._result = None
            raise
        finally:
            self._generator = None
            self._release()

    def _inflate(self, decoder: zlib._Decompress, compressed: memoryview) -> Iterator[bytes]:
        length = len(compressed)
        position = 0
        while position < length:
            chunk_end = min(position + _COMPRESSED_FEED_BYTES, length)
            feed: bytes | memoryview = compressed[position:chunk_end]
            position = chunk_end
            yield from self._consume_feed(decoder, feed)
            if decoder.eof:
                break
        yield from self._drain(decoder)
        self._fed = position

    def _consume_feed(
        self, decoder: zlib._Decompress, feed: bytes | memoryview
    ) -> Iterator[bytes]:
        while True:
            produced = self._decompress(decoder, feed)
            tail = decoder.unconsumed_tail
            if produced:
                yield from self._emit(produced)
            if not tail:
                return
            if not produced and len(tail) >= len(feed):
                raise ArtifactMemberIntegrityError(
                    "The ZIP member left compressed input unconsumed."
                )
            feed = tail

    def _drain(self, decoder: zlib._Decompress) -> Iterator[bytes]:
        while not decoder.eof:
            produced = self._decompress(decoder, b"")
            if not produced:
                return
            yield from self._emit(produced)

    def _decompress(self, decoder: zlib._Decompress, feed: bytes | memoryview) -> bytes:
        try:
            return decoder.decompress(feed, _DECOMPRESSED_BLOCK_BYTES)
        except zlib.error:
            raise ArtifactMemberIntegrityError(
                "The ZIP member DEFLATE stream is invalid."
            ) from None

    def _emit(self, produced: bytes) -> Iterator[bytes]:
        offset = 0
        total = len(produced)
        while offset < total:
            stop = min(offset + _DECOMPRESSED_BLOCK_BYTES, total)
            block = produced if offset == 0 and stop == total else produced[offset:stop]
            offset = stop
            if self._count + len(block) > self._cap:
                raise ArtifactDecompressedSizeError(
                    "The ZIP member decompressed size exceeds the limit."
                )
            self._count += len(block)
            self._crc = zlib.crc32(block, self._crc) & _ZIP64_UINT32
            yield block

    def _assert_postconditions(self, decoder: zlib._Decompress, resolved: _ResolvedMember) -> None:
        try:
            flushed = decoder.flush()
        except zlib.error:
            raise ArtifactMemberIntegrityError(
                "The ZIP member DEFLATE stream is invalid."
            ) from None
        if not decoder.eof:
            raise ArtifactMemberIntegrityError(
                "The ZIP member did not reach the end of the DEFLATE stream."
            )
        if decoder.unused_data:
            raise ArtifactMemberIntegrityError("The ZIP member contains trailing compressed bytes.")
        if decoder.unconsumed_tail:
            raise ArtifactMemberIntegrityError("The ZIP member left compressed input unconsumed.")
        if self._fed != len(resolved.compressed):
            raise ArtifactMemberIntegrityError(
                "The ZIP member compressed range was not fully consumed."
            )
        if flushed:
            raise ArtifactMemberIntegrityError("The ZIP member decompressor retained output.")
        if self._count != resolved.uncompressed_size:
            raise ArtifactMemberIntegrityError(
                "The ZIP member decompressed size does not match the advertised size."
            )
        if self._crc != resolved.crc32:
            raise ArtifactMemberIntegrityError("The ZIP member CRC-32 does not match.")


def open_zip_member_stream(
    archive: bytes | memoryview,
    *,
    member_name: str,
    max_uncompressed_bytes: int | None = None,
) -> ZipMemberStream:
    """Open a bounded raw-DEFLATE member stream over immutable archive bytes.

    ``max_uncompressed_bytes`` defaults to ``ZIP_MEMBER_MAX_UNCOMPRESSED_BYTES``.
    An explicit value may only lower that cap. It cannot raise it.
    """
    return ZipMemberStream(
        _archive_view(archive),
        member_name,
        _member_name_bytes(member_name),
        _effective_cap(max_uncompressed_bytes),
    )
