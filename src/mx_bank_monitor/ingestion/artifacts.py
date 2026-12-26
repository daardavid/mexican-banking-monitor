from __future__ import annotations

import json
import os
import re
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import NoReturn, Protocol
from urllib.parse import quote

import httpx

REGULATORY_ARTIFACTS_BUCKET = "regulatory-artifacts"
PART_BYTES = 40 * 1024 * 1024
_MAX_PART_BYTES = 50 * 1024 * 1024
_MAX_MANIFEST_BYTES = 64 * 1024
_MANIFEST_FORMAT = 1
_MANIFEST_KEYS = frozenset({"format", "sha256", "byte_length", "parts"})
_MANIFEST_PART_KEYS = frozenset({"sha256", "byte_length"})
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_CANONICAL_KEY_PATTERN = re.compile(r"^sha256/([0-9a-f]{2})/([0-9a-f]{64})$")
_MANIFEST_KEY_PATTERN = re.compile(r"^sha256-parts/([0-9a-f]{2})/([0-9a-f]{64})$")
# Supabase sends these as HTTP 400, so the code decides and not the status.
_NOT_FOUND_CODES = frozenset({"NoSuchKey", "not_found"})
_TRANSIENT_CODES = frozenset({"LockTimeout"})
_DUPLICATE_CODES = frozenset(
    {"ResourceAlreadyExists", "KeyAlreadyExists", "already_exists"}
)
_AUTHORIZATION_CODES = frozenset({"AccessDenied", "InvalidJWT", "unauthorized"})
_TRANSIENT_STATUS_CODES = frozenset({408, 429, *range(500, 600)})


class InvalidArtifactPayloadError(ValueError):
    """The caller supplied bytes and identity metadata that disagree."""


class InvalidArtifactLocationError(ValueError):
    """A storage location is malformed or incompatible with its backend."""


class ArtifactStoreError(Exception):
    """Base class for artifact storage failures."""


class ArtifactNotFoundError(ArtifactStoreError):
    """The requested canonical artifact does not exist."""


class ArtifactIntegrityError(ArtifactStoreError):
    """Stored bytes do not satisfy their immutable content identity."""


class ArtifactCollisionError(ArtifactIntegrityError):
    """An existing canonical key contains different bytes."""


class ArtifactCorruptionError(ArtifactIntegrityError):
    """A stored artifact cannot be read back with its recorded identity."""


class ArtifactBackendError(ArtifactStoreError):
    """The storage backend could not complete an operation safely."""


class ArtifactAuthorizationError(ArtifactBackendError):
    """The storage backend rejected its server-side credentials."""


class ArtifactWriteOutcomeUnknownError(ArtifactBackendError):
    """A create-only upload could not be resolved through read-back."""


class _TransientBackendError(ArtifactBackendError):
    pass


class StorageBackend(StrEnum):
    LOCAL = "local"
    SUPABASE = "supabase"


class PutOutcome(StrEnum):
    STORED = "stored"
    REUSED = "reused"


def _validate_sha256(value: str, *, error_type: type[ValueError]) -> str:
    if not _SHA256_PATTERN.fullmatch(value):
        raise error_type("SHA-256 must be exactly 64 lowercase hexadecimal characters")
    return value


def canonical_artifact_key(artifact_sha256: str) -> str:
    validated = _validate_sha256(
        artifact_sha256,
        error_type=InvalidArtifactPayloadError,
    )
    return f"sha256/{validated[:2]}/{validated}"


def _manifest_artifact_key(artifact_sha256: str) -> str:
    validated = _validate_sha256(
        artifact_sha256,
        error_type=InvalidArtifactPayloadError,
    )
    return f"sha256-parts/{validated[:2]}/{validated}"


def _is_manifest_key(storage_key: str) -> bool:
    return storage_key.startswith("sha256-parts/")


def _sha256_from_key(storage_key: str, *, allow_manifest: bool = False) -> str:
    match = _CANONICAL_KEY_PATTERN.fullmatch(storage_key)
    if match is None and allow_manifest:
        match = _MANIFEST_KEY_PATTERN.fullmatch(storage_key)
    if match is None or match.group(1) != match.group(2)[:2]:
        raise InvalidArtifactLocationError("Storage key is not a canonical artifact key")
    return match.group(2)


@dataclass(frozen=True, slots=True)
class _ManifestPart:
    sha256: str
    byte_length: int


@dataclass(frozen=True, slots=True)
class _ArtifactManifest:
    sha256: str
    byte_length: int
    parts: tuple[_ManifestPart, ...]


def _parse_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_json_constant(_token: str) -> NoReturn:
    raise ValueError("Non-standard JSON constant")


def _encode_manifest(payload: ArtifactPayload, parts: tuple[_ManifestPart, ...]) -> bytes:
    document = {
        "format": _MANIFEST_FORMAT,
        "sha256": payload.sha256,
        "byte_length": payload.byte_length,
        "parts": [{"sha256": part.sha256, "byte_length": part.byte_length} for part in parts],
    }
    return json.dumps(
        document,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _parse_manifest_part(entry: object, *, storage_key: str) -> _ManifestPart:
    if not isinstance(entry, dict) or set(entry.keys()) != _MANIFEST_PART_KEYS:
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest has invalid part entry: {storage_key}"
        )
    part_sha256: object = entry["sha256"]
    part_length: object = entry["byte_length"]
    if not isinstance(part_sha256, str) or not _SHA256_PATTERN.fullmatch(part_sha256):
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest has invalid part SHA-256: {storage_key}"
        )
    if type(part_length) is not int or not 0 < part_length <= _MAX_PART_BYTES:
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest has invalid part byte length: {storage_key}"
        )
    return _ManifestPart(sha256=part_sha256, byte_length=part_length)


def _parse_manifest(
    manifest_bytes: bytes,
    *,
    expected_sha256: str,
    storage_key: str,
) -> _ArtifactManifest:
    try:
        raw: object = json.loads(
            manifest_bytes.decode("utf-8"),
            object_pairs_hook=_parse_json_object,
            parse_constant=_reject_json_constant,
        )
    except (RecursionError, UnicodeDecodeError, ValueError):
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest is not valid JSON: {storage_key}"
        ) from None

    if not isinstance(raw, dict) or set(raw.keys()) != _MANIFEST_KEYS:
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest has invalid structure: {storage_key}"
        )
    manifest_format: object = raw["format"]
    if type(manifest_format) is not int or manifest_format != _MANIFEST_FORMAT:
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest has unsupported format: {storage_key}"
        )
    manifest_sha256: object = raw["sha256"]
    if (
        not isinstance(manifest_sha256, str)
        or not _SHA256_PATTERN.fullmatch(manifest_sha256)
        or manifest_sha256 != expected_sha256
    ):
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest SHA-256 does not match key: {storage_key}"
        )
    byte_length: object = raw["byte_length"]
    if type(byte_length) is not int or byte_length <= 0:
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest has invalid byte length: {storage_key}"
        )
    raw_parts: object = raw["parts"]
    if not isinstance(raw_parts, list) or len(raw_parts) < 2:
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest must list at least two parts: {storage_key}"
        )
    parts = tuple(_parse_manifest_part(entry, storage_key=storage_key) for entry in raw_parts)
    if sum(part.byte_length for part in parts) != byte_length:
        raise ArtifactCorruptionError(
            f"Supabase artifact manifest part lengths do not match total: {storage_key}"
        )
    return _ArtifactManifest(sha256=manifest_sha256, byte_length=byte_length, parts=parts)


@dataclass(frozen=True, slots=True)
class ArtifactPayload:
    content: bytes
    sha256: str
    byte_length: int
    mime_type: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.content, bytes):
            raise InvalidArtifactPayloadError("Artifact content must be bytes")
        if self.byte_length <= 0:
            raise InvalidArtifactPayloadError("Artifact byte length must be positive")
        _validate_sha256(self.sha256, error_type=InvalidArtifactPayloadError)
        if len(self.content) != self.byte_length:
            raise InvalidArtifactPayloadError("Artifact byte length does not match its content")
        if sha256(self.content).hexdigest() != self.sha256:
            raise InvalidArtifactPayloadError("Artifact SHA-256 does not match its content")
        if self.mime_type is not None:
            if not self.mime_type.strip():
                raise InvalidArtifactPayloadError("Artifact MIME type must not be blank")
            if any(ord(character) < 32 or ord(character) == 127 for character in self.mime_type):
                raise InvalidArtifactPayloadError(
                    "Artifact MIME type contains unsafe control characters"
                )

    @classmethod
    def from_bytes(
        cls,
        content: bytes,
        *,
        mime_type: str | None = None,
    ) -> ArtifactPayload:
        return cls(
            content=content,
            sha256=sha256(content).hexdigest(),
            byte_length=len(content),
            mime_type=mime_type,
        )


@dataclass(frozen=True, slots=True)
class StoredArtifactLocation:
    storage_backend: StorageBackend
    storage_bucket: str | None
    storage_key: str

    def __post_init__(self) -> None:
        if self.storage_backend is StorageBackend.LOCAL:
            if self.storage_bucket is not None:
                raise InvalidArtifactLocationError("Local artifact locations cannot name a bucket")
            _sha256_from_key(self.storage_key, allow_manifest=False)
            return
        if self.storage_backend is StorageBackend.SUPABASE:
            if self.storage_bucket != REGULATORY_ARTIFACTS_BUCKET:
                raise InvalidArtifactLocationError(
                    "Supabase artifact location uses an unexpected bucket"
                )
            _sha256_from_key(self.storage_key, allow_manifest=True)
            return
        raise InvalidArtifactLocationError("Unsupported artifact storage backend")


@dataclass(frozen=True, slots=True)
class StoredArtifact:
    location: StoredArtifactLocation
    sha256: str
    byte_length: int

    def __post_init__(self) -> None:
        _validate_sha256(self.sha256, error_type=InvalidArtifactLocationError)
        if self.byte_length <= 0:
            raise InvalidArtifactLocationError("Stored artifact byte length must be positive")
        allow_manifest = self.location.storage_backend is StorageBackend.SUPABASE
        key_sha256 = _sha256_from_key(self.location.storage_key, allow_manifest=allow_manifest)
        if key_sha256 != self.sha256:
            raise InvalidArtifactLocationError(
                "Stored artifact identity does not match its canonical location"
            )


@dataclass(frozen=True, slots=True)
class PutArtifactResult:
    artifact: StoredArtifact
    outcome: PutOutcome


class ArtifactStore(Protocol):
    def put_if_absent(self, payload: ArtifactPayload, /) -> PutArtifactResult: ...

    def get(self, location: StoredArtifactLocation, /) -> bytes: ...

    def verify(self, artifact: StoredArtifact, /) -> None: ...


class LocalArtifactStore:
    def __init__(self, root: Path = Path("data/raw")) -> None:
        try:
            root.mkdir(parents=True, exist_ok=True)
            self._root = root.resolve(strict=True)
        except OSError:
            raise ArtifactBackendError("Local artifact root could not be prepared") from None
        self._directory_lock = Lock()

    def __repr__(self) -> str:
        return "LocalArtifactStore()"

    def put_if_absent(self, payload: ArtifactPayload, /) -> PutArtifactResult:
        self._validate_payload(payload)
        artifact = self._artifact_for(payload)
        target = self._target_path(artifact.location, prepare_parent=True)

        if target.exists():
            return self._reuse_existing(target, payload, artifact)

        temporary_path: Path | None = None
        published = False
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{payload.sha256}.",
                suffix=".tmp",
                dir=target.parent,
            )
            temporary_path = Path(temporary_name)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload.content)
                handle.flush()
                os.fsync(handle.fileno())

            try:
                os.link(temporary_path, target)
                published = True
            except FileExistsError:
                return self._reuse_existing(target, payload, artifact)
            except OSError:
                raise ArtifactBackendError(
                    f"Local create-only publication failed for {artifact.location.storage_key}"
                ) from None

            self._assert_exact_payload(target, payload, collision=False)
            return PutArtifactResult(artifact=artifact, outcome=PutOutcome.STORED)
        except ArtifactStoreError:
            raise
        except OSError:
            if published:
                raise ArtifactWriteOutcomeUnknownError(
                    "Local artifact publication outcome is unknown for "
                    f"{artifact.location.storage_key}"
                ) from None
            raise ArtifactBackendError(
                f"Local artifact write failed for {artifact.location.storage_key}"
            ) from None
        finally:
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)

    def get(self, location: StoredArtifactLocation, /) -> bytes:
        target = self._target_path(location)
        try:
            content = target.read_bytes()
        except FileNotFoundError:
            raise ArtifactNotFoundError(
                f"Local artifact not found: {location.storage_key}"
            ) from None
        except OSError:
            raise ArtifactBackendError(
                f"Local artifact read failed: {location.storage_key}"
            ) from None
        expected_sha256 = _sha256_from_key(location.storage_key)
        if sha256(content).hexdigest() != expected_sha256:
            raise ArtifactCorruptionError(
                f"Local artifact failed SHA-256 verification: {location.storage_key}"
            )
        return content

    def verify(self, artifact: StoredArtifact, /) -> None:
        self._validate_location(artifact.location)
        content = self.get(artifact.location)
        if len(content) != artifact.byte_length:
            raise ArtifactCorruptionError(
                f"Local artifact failed byte-length verification: {artifact.location.storage_key}"
            )

    @staticmethod
    def _validate_payload(payload: ArtifactPayload) -> None:
        ArtifactPayload(
            content=payload.content,
            sha256=payload.sha256,
            byte_length=payload.byte_length,
            mime_type=payload.mime_type,
        )

    def _validate_location(self, location: StoredArtifactLocation) -> None:
        if (
            location.storage_backend is not StorageBackend.LOCAL
            or location.storage_bucket is not None
        ):
            raise InvalidArtifactLocationError(
                "Location does not belong to the local artifact store"
            )
        _sha256_from_key(location.storage_key)

    def _target_path(
        self,
        location: StoredArtifactLocation,
        *,
        prepare_parent: bool = False,
    ) -> Path:
        self._validate_location(location)
        candidate = self._root.joinpath(*location.storage_key.split("/"))
        with self._directory_lock:
            if prepare_parent:
                try:
                    candidate.parent.mkdir(parents=True, exist_ok=True)
                except OSError:
                    raise ArtifactBackendError(
                        f"Local artifact directory could not be prepared: {location.storage_key}"
                    ) from None
            target = candidate.resolve(strict=False)
        if not target.is_relative_to(self._root):
            raise InvalidArtifactLocationError("Local artifact path escapes its configured root")
        return target

    @staticmethod
    def _artifact_for(payload: ArtifactPayload) -> StoredArtifact:
        return StoredArtifact(
            location=StoredArtifactLocation(
                storage_backend=StorageBackend.LOCAL,
                storage_bucket=None,
                storage_key=canonical_artifact_key(payload.sha256),
            ),
            sha256=payload.sha256,
            byte_length=payload.byte_length,
        )

    def _reuse_existing(
        self,
        target: Path,
        payload: ArtifactPayload,
        artifact: StoredArtifact,
    ) -> PutArtifactResult:
        self._assert_exact_payload(target, payload, collision=True)
        return PutArtifactResult(artifact=artifact, outcome=PutOutcome.REUSED)

    @staticmethod
    def _assert_exact_payload(
        target: Path,
        payload: ArtifactPayload,
        *,
        collision: bool,
    ) -> None:
        try:
            existing = target.read_bytes()
        except FileNotFoundError:
            raise ArtifactBackendError(
                "Local artifact changed during verification: "
                f"{canonical_artifact_key(payload.sha256)}"
            ) from None
        except OSError:
            raise ArtifactBackendError(
                f"Local artifact verification failed: {canonical_artifact_key(payload.sha256)}"
            ) from None
        if (
            len(existing) != payload.byte_length
            or sha256(existing).hexdigest() != payload.sha256
            or existing != payload.content
        ):
            error_type = ArtifactCollisionError if collision else ArtifactCorruptionError
            raise error_type(
                f"Local artifact content conflicts with {canonical_artifact_key(payload.sha256)}"
            )


class SupabaseArtifactStore:
    def __init__(
        self,
        *,
        supabase_url: str,
        secret_key: str,
        client: httpx.Client | None = None,
        read_attempts: int = 3,
        create_attempts: int = 2,
        retry_backoff_seconds: float = 0.1,
        part_bytes: int = PART_BYTES,
    ) -> None:
        if not supabase_url.strip():
            raise ValueError("Supabase URL must not be blank")
        if not secret_key:
            raise ValueError("Supabase secret key must not be blank")
        if read_attempts < 1 or create_attempts < 1:
            raise ValueError("Artifact retry attempts must be positive")
        if retry_backoff_seconds < 0:
            raise ValueError("Artifact retry backoff must not be negative")
        if isinstance(part_bytes, bool) or part_bytes < 1 or part_bytes > _MAX_PART_BYTES:
            raise ValueError(
                f"Artifact part size must be between 1 and {_MAX_PART_BYTES} bytes"
            )
        self._supabase_url = supabase_url.rstrip("/")
        self._secret_key = secret_key
        self._client = client or httpx.Client(timeout=60.0)
        self._owns_client = client is None
        self._read_attempts = read_attempts
        self._create_attempts = create_attempts
        self._retry_backoff_seconds = retry_backoff_seconds
        self._part_bytes = part_bytes

    def __repr__(self) -> str:
        return f"SupabaseArtifactStore(bucket={REGULATORY_ARTIFACTS_BUCKET!r})"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> SupabaseArtifactStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def put_if_absent(self, payload: ArtifactPayload, /) -> PutArtifactResult:
        LocalArtifactStore._validate_payload(payload)
        if payload.byte_length <= self._part_bytes:
            return self._create(payload, self._artifact_for(payload), attempt=1)
        return self._put_multipart(payload)

    def get(self, location: StoredArtifactLocation, /) -> bytes:
        self._validate_location(location)
        if _is_manifest_key(location.storage_key):
            return self._get_multipart(location)
        content = self._read_with_retries(location)
        expected_sha256 = _sha256_from_key(location.storage_key)
        if sha256(content).hexdigest() != expected_sha256:
            raise ArtifactCorruptionError(
                f"Supabase artifact failed SHA-256 verification: {location.storage_key}"
            )
        return content

    def verify(self, artifact: StoredArtifact, /) -> None:
        self._validate_location(artifact.location)
        content = self.get(artifact.location)
        if len(content) != artifact.byte_length:
            raise ArtifactCorruptionError(
                "Supabase artifact failed byte-length verification: "
                f"{artifact.location.storage_key}"
            )

    def _put_multipart(self, payload: ArtifactPayload) -> PutArtifactResult:
        artifact = self._manifest_artifact_for(payload)
        # Check the manifest first so a rerun skips part uploads.
        try:
            self._assert_remote_payload(artifact.location, payload, collision=True)
        except ArtifactNotFoundError:
            pass
        else:
            return PutArtifactResult(artifact=artifact, outcome=PutOutcome.REUSED)

        parts = self._upload_parts(payload)
        manifest_bytes = _encode_manifest(payload, parts)
        if len(manifest_bytes) > _MAX_MANIFEST_BYTES:
            raise ArtifactBackendError(
                f"Supabase artifact manifest exceeds size limit: {artifact.location.storage_key}"
            )
        return self._create_manifest(payload, artifact, manifest_bytes, attempt=1)

    def _upload_parts(self, payload: ArtifactPayload) -> tuple[_ManifestPart, ...]:
        parts: list[_ManifestPart] = []
        for offset in range(0, payload.byte_length, self._part_bytes):
            chunk = payload.content[offset : offset + self._part_bytes]
            part_payload = ArtifactPayload.from_bytes(chunk, mime_type="application/octet-stream")
            self._create(part_payload, self._artifact_for(part_payload), attempt=1)
            parts.append(
                _ManifestPart(sha256=part_payload.sha256, byte_length=part_payload.byte_length)
            )
        return tuple(parts)

    def _create_manifest(
        self,
        payload: ArtifactPayload,
        artifact: StoredArtifact,
        manifest_bytes: bytes,
        *,
        attempt: int,
    ) -> PutArtifactResult:
        try:
            response = self._client.post(
                self._upload_url(artifact.location),
                headers={
                    "apikey": self._secret_key,
                    "Content-Type": "application/json",
                    "x-upsert": "false",
                },
                content=manifest_bytes,
            )
        except (httpx.TimeoutException, httpx.TransportError):
            return self._resolve_ambiguous_manifest(
                payload, artifact, manifest_bytes, attempt=attempt
            )

        if response.is_success:
            self._verify_uploaded_manifest(artifact.location, manifest_bytes)
            return PutArtifactResult(artifact=artifact, outcome=PutOutcome.STORED)

        code = self._error_code(response)
        if code in _DUPLICATE_CODES:
            try:
                self._assert_remote_payload(artifact.location, payload, collision=True)
            except ArtifactNotFoundError:
                raise ArtifactWriteOutcomeUnknownError(
                    f"Supabase object exists but cannot be read: {artifact.location.storage_key}"
                ) from None
            return PutArtifactResult(artifact=artifact, outcome=PutOutcome.REUSED)
        if self._is_transient(response):
            return self._resolve_ambiguous_manifest(
                payload, artifact, manifest_bytes, attempt=attempt
            )
        self._raise_response_error(response, operation="upload")
        raise AssertionError("unreachable")

    def _verify_uploaded_manifest(
        self,
        location: StoredArtifactLocation,
        manifest_bytes: bytes,
    ) -> None:
        try:
            stored_manifest = self._read_with_retries(location, max_bytes=_MAX_MANIFEST_BYTES)
            if stored_manifest != manifest_bytes:
                raise ArtifactCorruptionError(
                    f"Supabase artifact manifest failed verification: {location.storage_key}"
                )
        except ArtifactIntegrityError:
            raise
        except ArtifactStoreError:
            raise ArtifactWriteOutcomeUnknownError(
                f"Supabase upload could not be verified: {location.storage_key}"
            ) from None

    def _resolve_ambiguous_manifest(
        self,
        payload: ArtifactPayload,
        artifact: StoredArtifact,
        manifest_bytes: bytes,
        *,
        attempt: int,
    ) -> PutArtifactResult:
        try:
            self._assert_remote_payload(artifact.location, payload, collision=False)
        except ArtifactNotFoundError:
            if attempt < self._create_attempts:
                return self._create_manifest(
                    payload, artifact, manifest_bytes, attempt=attempt + 1
                )
            raise ArtifactWriteOutcomeUnknownError(
                f"Supabase upload outcome is unresolved: {artifact.location.storage_key}"
            ) from None
        except ArtifactIntegrityError:
            raise
        except ArtifactStoreError:
            raise ArtifactWriteOutcomeUnknownError(
                f"Supabase upload outcome is unresolved: {artifact.location.storage_key}"
            ) from None
        return PutArtifactResult(artifact=artifact, outcome=PutOutcome.REUSED)

    def _get_multipart(self, location: StoredArtifactLocation) -> bytes:
        expected_sha256 = _sha256_from_key(location.storage_key, allow_manifest=True)
        manifest_bytes = self._read_with_retries(location, max_bytes=_MAX_MANIFEST_BYTES)
        manifest = _parse_manifest(
            manifest_bytes,
            expected_sha256=expected_sha256,
            storage_key=location.storage_key,
        )
        chunks = [
            self._read_part(part, manifest_key=location.storage_key)
            for part in manifest.parts
        ]
        content = b"".join(chunks)
        if len(content) != manifest.byte_length or sha256(content).hexdigest() != expected_sha256:
            raise ArtifactCorruptionError(
                f"Supabase artifact failed SHA-256 verification: {location.storage_key}"
            )
        return content

    def _read_part(self, part: _ManifestPart, *, manifest_key: str) -> bytes:
        part_location = StoredArtifactLocation(
            storage_backend=StorageBackend.SUPABASE,
            storage_bucket=REGULATORY_ARTIFACTS_BUCKET,
            storage_key=canonical_artifact_key(part.sha256),
        )
        try:
            part_bytes = self._read_with_retries(part_location)
        except ArtifactNotFoundError:
            raise ArtifactCorruptionError(
                f"Supabase artifact part is missing: {manifest_key}"
            ) from None
        if len(part_bytes) != part.byte_length:
            raise ArtifactCorruptionError(
                f"Supabase artifact part failed byte-length verification: {manifest_key}"
            )
        if sha256(part_bytes).hexdigest() != part.sha256:
            raise ArtifactCorruptionError(
                f"Supabase artifact part failed SHA-256 verification: {manifest_key}"
            )
        return part_bytes

    def _create(
        self,
        payload: ArtifactPayload,
        artifact: StoredArtifact,
        *,
        attempt: int,
    ) -> PutArtifactResult:
        try:
            response = self._client.post(
                self._upload_url(artifact.location),
                headers={
                    "apikey": self._secret_key,
                    "Content-Type": payload.mime_type or "application/octet-stream",
                    "x-upsert": "false",
                },
                content=payload.content,
            )
        except (httpx.TimeoutException, httpx.TransportError):
            return self._resolve_ambiguous(payload, artifact, attempt=attempt)

        if response.is_success:
            try:
                self._assert_remote_payload(artifact.location, payload, collision=False)
            except ArtifactIntegrityError:
                raise
            except ArtifactStoreError:
                raise ArtifactWriteOutcomeUnknownError(
                    f"Supabase upload could not be verified: {artifact.location.storage_key}"
                ) from None
            return PutArtifactResult(artifact=artifact, outcome=PutOutcome.STORED)

        code = self._error_code(response)
        if code in _DUPLICATE_CODES:
            try:
                self._assert_remote_payload(artifact.location, payload, collision=True)
            except ArtifactNotFoundError:
                raise ArtifactWriteOutcomeUnknownError(
                    f"Supabase object exists but cannot be read: {artifact.location.storage_key}"
                ) from None
            return PutArtifactResult(artifact=artifact, outcome=PutOutcome.REUSED)
        if self._is_transient(response):
            return self._resolve_ambiguous(payload, artifact, attempt=attempt)
        self._raise_response_error(response, operation="upload")
        raise AssertionError("unreachable")

    def _resolve_ambiguous(
        self,
        payload: ArtifactPayload,
        artifact: StoredArtifact,
        *,
        attempt: int,
    ) -> PutArtifactResult:
        try:
            self._assert_remote_payload(artifact.location, payload, collision=False)
        except ArtifactNotFoundError:
            if attempt < self._create_attempts:
                return self._create(payload, artifact, attempt=attempt + 1)
            raise ArtifactWriteOutcomeUnknownError(
                f"Supabase upload outcome is unresolved: {artifact.location.storage_key}"
            ) from None
        except ArtifactIntegrityError:
            raise
        except ArtifactStoreError:
            raise ArtifactWriteOutcomeUnknownError(
                f"Supabase upload outcome is unresolved: {artifact.location.storage_key}"
            ) from None
        return PutArtifactResult(artifact=artifact, outcome=PutOutcome.REUSED)

    def _read_with_retries(
        self,
        location: StoredArtifactLocation,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        last_transient = False
        for attempt in range(1, self._read_attempts + 1):
            try:
                if max_bytes is None:
                    return self._read_once(location)
                return self._read_bounded_once(location, max_bytes=max_bytes)
            except _TransientBackendError:
                last_transient = True
                if attempt < self._read_attempts:
                    self._backoff(attempt)
        if last_transient:
            raise ArtifactBackendError(
                f"Supabase artifact read exhausted retries: {location.storage_key}"
            ) from None
        raise AssertionError("unreachable")

    def _read_once(self, location: StoredArtifactLocation) -> bytes:
        try:
            response = self._client.get(
                self._download_url(location),
                headers={"apikey": self._secret_key},
            )
        except httpx.RequestError:
            raise _TransientBackendError(
                f"Transient Supabase read failure: {location.storage_key}"
            ) from None
        if response.is_success:
            return response.content
        if self._is_transient(response):
            raise _TransientBackendError(
                f"Transient Supabase read failure: {location.storage_key}"
            )
        self._raise_response_error(response, operation="read")
        raise AssertionError("unreachable")

    def _read_bounded_once(
        self,
        location: StoredArtifactLocation,
        *,
        max_bytes: int,
    ) -> bytes:
        try:
            with self._client.stream(
                "GET",
                self._download_url(location),
                headers={"apikey": self._secret_key},
            ) as response:
                if response.is_success:
                    return self._read_bounded(response, location, max_bytes)
                response.read()
                if self._is_transient(response):
                    raise _TransientBackendError(
                        f"Transient Supabase read failure: {location.storage_key}"
                    )
                self._raise_response_error(response, operation="read")
        except httpx.RequestError:
            raise _TransientBackendError(
                f"Transient Supabase read failure: {location.storage_key}"
            ) from None
        raise AssertionError("unreachable")

    @staticmethod
    def _read_bounded(
        response: httpx.Response,
        location: StoredArtifactLocation,
        max_bytes: int,
    ) -> bytes:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise ArtifactCorruptionError(
                    f"Supabase artifact manifest exceeds size limit: {location.storage_key}"
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _assert_remote_payload(
        self,
        location: StoredArtifactLocation,
        payload: ArtifactPayload,
        *,
        collision: bool,
    ) -> None:
        existing = self.get(location)
        if len(existing) != payload.byte_length or existing != payload.content:
            error_type = ArtifactCollisionError if collision else ArtifactCorruptionError
            raise error_type(
                f"Supabase artifact content conflicts with {location.storage_key}"
            )

    def _raise_response_error(self, response: httpx.Response, *, operation: str) -> None:
        code = self._error_code(response)
        safe_code = code or "unknown"
        if response.status_code in {401, 403} or code in _AUTHORIZATION_CODES:
            raise ArtifactAuthorizationError(
                f"Supabase artifact {operation} was unauthorized ({safe_code})"
            )
        if code in _NOT_FOUND_CODES:
            raise ArtifactNotFoundError("Supabase artifact was not found")
        if code == "NoSuchBucket":
            raise ArtifactBackendError("Supabase artifact bucket does not exist")
        raise ArtifactBackendError(
            f"Supabase artifact {operation} failed with status "
            f"{response.status_code} ({safe_code})"
        )

    @classmethod
    def _is_transient(cls, response: httpx.Response) -> bool:
        return (
            response.status_code in _TRANSIENT_STATUS_CODES
            or cls._error_code(response) in _TRANSIENT_CODES
        )

    @staticmethod
    def _error_code(response: httpx.Response) -> str | None:
        try:
            body = response.json()
        except ValueError:
            return None
        if not isinstance(body, dict):
            return None
        for field in ("code", "error"):
            value = body.get(field)
            if isinstance(value, str) and value:
                return value
        return None

    def _validate_location(self, location: StoredArtifactLocation) -> None:
        if (
            location.storage_backend is not StorageBackend.SUPABASE
            or location.storage_bucket != REGULATORY_ARTIFACTS_BUCKET
        ):
            raise InvalidArtifactLocationError(
                "Location does not belong to the Supabase artifact store"
            )
        _sha256_from_key(location.storage_key, allow_manifest=True)

    @staticmethod
    def _artifact_for(payload: ArtifactPayload) -> StoredArtifact:
        return StoredArtifact(
            location=StoredArtifactLocation(
                storage_backend=StorageBackend.SUPABASE,
                storage_bucket=REGULATORY_ARTIFACTS_BUCKET,
                storage_key=canonical_artifact_key(payload.sha256),
            ),
            sha256=payload.sha256,
            byte_length=payload.byte_length,
        )

    @staticmethod
    def _manifest_artifact_for(payload: ArtifactPayload) -> StoredArtifact:
        return StoredArtifact(
            location=StoredArtifactLocation(
                storage_backend=StorageBackend.SUPABASE,
                storage_bucket=REGULATORY_ARTIFACTS_BUCKET,
                storage_key=_manifest_artifact_key(payload.sha256),
            ),
            sha256=payload.sha256,
            byte_length=payload.byte_length,
        )

    def _upload_url(self, location: StoredArtifactLocation) -> str:
        return f"{self._supabase_url}/storage/v1/object/{self._quoted_location(location)}"

    def _download_url(self, location: StoredArtifactLocation) -> str:
        return (
            f"{self._supabase_url}/storage/v1/object/authenticated/"
            f"{self._quoted_location(location)}"
        )

    @staticmethod
    def _quoted_location(location: StoredArtifactLocation) -> str:
        assert location.storage_bucket is not None
        segments = (location.storage_bucket, *location.storage_key.split("/"))
        return "/".join(quote(segment, safe="") for segment in segments)

    def _backoff(self, attempt: int) -> None:
        delay = self._retry_backoff_seconds * (2 ** (attempt - 1))
        if delay:
            time.sleep(delay)
