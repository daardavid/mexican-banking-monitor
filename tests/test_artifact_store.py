from __future__ import annotations

import json
import os
import random
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from mx_bank_monitor.ingestion.artifacts import (
    PART_BYTES,
    REGULATORY_ARTIFACTS_BUCKET,
    ArtifactAuthorizationError,
    ArtifactBackendError,
    ArtifactCollisionError,
    ArtifactCorruptionError,
    ArtifactNotFoundError,
    ArtifactPayload,
    ArtifactWriteOutcomeUnknownError,
    InvalidArtifactLocationError,
    InvalidArtifactPayloadError,
    LocalArtifactStore,
    PutOutcome,
    StorageBackend,
    StoredArtifact,
    StoredArtifactLocation,
    SupabaseArtifactStore,
    canonical_artifact_key,
)

CONTENT = b"immutable-regulatory-artifact"
MIME_TYPE = "application/pdf"
SECRET_MARKER = "sb_secret_THIS_MUST_NEVER_APPEAR"
SUPABASE_URL = "https://project.example.test"


def payload(content: bytes = CONTENT, *, mime_type: str | None = MIME_TYPE) -> ArtifactPayload:
    return ArtifactPayload.from_bytes(content, mime_type=mime_type)


def local_location(artifact_sha256: str) -> StoredArtifactLocation:
    return StoredArtifactLocation(
        storage_backend=StorageBackend.LOCAL,
        storage_bucket=None,
        storage_key=canonical_artifact_key(artifact_sha256),
    )


def supabase_location(artifact_sha256: str) -> StoredArtifactLocation:
    return StoredArtifactLocation(
        storage_backend=StorageBackend.SUPABASE,
        storage_bucket=REGULATORY_ARTIFACTS_BUCKET,
        storage_key=canonical_artifact_key(artifact_sha256),
    )


def supabase_manifest_location(artifact_sha256: str) -> StoredArtifactLocation:
    return StoredArtifactLocation(
        storage_backend=StorageBackend.SUPABASE,
        storage_bucket=REGULATORY_ARTIFACTS_BUCKET,
        storage_key=f"sha256-parts/{artifact_sha256[:2]}/{artifact_sha256}",
    )


def response(
    status_code: int,
    *,
    request: httpx.Request,
    content: bytes | None = None,
    json: object | None = None,
) -> httpx.Response:
    if json is not None:
        return httpx.Response(status_code, request=request, json=json)
    return httpx.Response(status_code, request=request, content=content or b"")


def supabase_store(
    handler: httpx.MockTransport,
    *,
    read_attempts: int = 3,
    create_attempts: int = 2,
    part_bytes: int = PART_BYTES,
) -> SupabaseArtifactStore:
    return SupabaseArtifactStore(
        supabase_url=SUPABASE_URL,
        secret_key=SECRET_MARKER,
        client=httpx.Client(transport=handler),
        read_attempts=read_attempts,
        create_attempts=create_attempts,
        retry_backoff_seconds=0,
        part_bytes=part_bytes,
    )


def make_bytes(length: int, *, seed: int = 0) -> bytes:
    return random.Random(seed).randbytes(length)


class _InMemoryBucket:
    def __init__(self, *, max_object_bytes: int) -> None:
        self.max_object_bytes = max_object_bytes
        self.objects: dict[str, bytes] = {}
        self.content_types: dict[str, str] = {}
        self.requests: list[httpx.Request] = []
        self.on_request: Callable[[httpx.Request, str], httpx.Response | None] | None = None

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _key_from_request(self, request: httpx.Request) -> str:
        prefix = (
            f"/storage/v1/object/authenticated/{REGULATORY_ARTIFACTS_BUCKET}/"
            if request.method == "GET"
            else f"/storage/v1/object/{REGULATORY_ARTIFACTS_BUCKET}/"
        )
        assert request.url.path.startswith(prefix), request.url.path
        return request.url.path.removeprefix(prefix)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = self._key_from_request(request)
        if self.on_request is not None:
            override = self.on_request(request, key)
            if override is not None:
                return override
        if request.method == "POST":
            assert request.headers["x-upsert"] == "false"
            assert request.headers["apikey"] == SECRET_MARKER
            assert "authorization" not in request.headers
            if len(request.content) > self.max_object_bytes:
                return response(
                    413,
                    request=request,
                    json={"code": "EntityTooLarge", "message": "object too large"},
                )
            if key in self.objects:
                return response(
                    400,
                    request=request,
                    json={"statusCode": "409", "code": "KeyAlreadyExists", "error": "Duplicate"},
                )
            self.objects[key] = request.content
            self.content_types[key] = request.headers["content-type"]
            return response(200, request=request, json={"Key": key})
        if request.method == "GET":
            assert request.headers["apikey"] == SECRET_MARKER
            assert "authorization" not in request.headers
            if key not in self.objects:
                return response(
                    400,
                    request=request,
                    json={"statusCode": "404", "code": "NoSuchKey", "error": "not_found"},
                )
            return response(200, request=request, content=self.objects[key])
        raise AssertionError(f"unexpected method: {request.method}")


def test_canonical_key_is_deterministic_lowercase_and_sharded() -> None:
    digest = sha256(CONTENT).hexdigest()

    assert canonical_artifact_key(digest) == f"sha256/{digest[:2]}/{digest}"
    assert canonical_artifact_key(digest) == canonical_artifact_key(digest)
    assert "." not in canonical_artifact_key(digest)


@pytest.mark.parametrize(
    "invalid_hash",
    ["a" * 63, "a" * 65, "G" * 64, "A" * 64, "../" + "a" * 61],
)
def test_canonical_key_rejects_invalid_or_uppercase_hashes(invalid_hash: str) -> None:
    with pytest.raises(InvalidArtifactPayloadError):
        canonical_artifact_key(invalid_hash)


def test_canonical_key_has_no_editorial_identity_inputs() -> None:
    digest = sha256(CONTENT).hexdigest()
    key = canonical_artifact_key(digest)

    for forbidden in ("cnbv", "release", "2026", "artifact.pdf", "https"):
        assert forbidden not in key


def test_payload_from_bytes_calculates_identity() -> None:
    artifact_payload = payload()

    assert artifact_payload.content == CONTENT
    assert artifact_payload.sha256 == sha256(CONTENT).hexdigest()
    assert artifact_payload.byte_length == len(CONTENT)
    assert artifact_payload.mime_type == MIME_TYPE


def test_payload_rejects_incorrect_expected_sha() -> None:
    with pytest.raises(InvalidArtifactPayloadError, match="SHA-256 does not match"):
        ArtifactPayload(
            content=CONTENT,
            sha256="0" * 64,
            byte_length=len(CONTENT),
            mime_type=MIME_TYPE,
        )


def test_payload_rejects_incorrect_expected_length() -> None:
    with pytest.raises(InvalidArtifactPayloadError, match="byte length does not match"):
        ArtifactPayload(
            content=CONTENT,
            sha256=sha256(CONTENT).hexdigest(),
            byte_length=len(CONTENT) + 1,
            mime_type=MIME_TYPE,
        )


def test_payload_rejects_empty_content() -> None:
    with pytest.raises(InvalidArtifactPayloadError, match="must be positive"):
        ArtifactPayload.from_bytes(b"")


@pytest.mark.parametrize("mime_type", ["", "   ", "application/pdf\r\nX-Unsafe: yes"])
def test_payload_rejects_unsafe_optional_mime(mime_type: str) -> None:
    with pytest.raises(InvalidArtifactPayloadError):
        ArtifactPayload.from_bytes(CONTENT, mime_type=mime_type)


def test_payload_accepts_absent_or_safe_mime() -> None:
    assert payload(mime_type=None).mime_type is None
    assert payload(mime_type="application/pdf; charset=binary").mime_type is not None


def test_location_validates_backend_bucket_compatibility() -> None:
    digest = sha256(CONTENT).hexdigest()

    with pytest.raises(InvalidArtifactLocationError):
        StoredArtifactLocation(
            storage_backend=StorageBackend.LOCAL,
            storage_bucket=REGULATORY_ARTIFACTS_BUCKET,
            storage_key=canonical_artifact_key(digest),
        )
    with pytest.raises(InvalidArtifactLocationError):
        StoredArtifactLocation(
            storage_backend=StorageBackend.SUPABASE,
            storage_bucket="unexpected",
            storage_key=canonical_artifact_key(digest),
        )


def test_local_store_put_get_verify_and_reuse(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "raw")
    artifact_payload = payload()

    first = store.put_if_absent(artifact_payload)
    second = store.put_if_absent(artifact_payload)

    assert first.outcome is PutOutcome.STORED
    assert second.outcome is PutOutcome.REUSED
    assert first.artifact == second.artifact
    assert first.artifact.location.storage_backend is StorageBackend.LOCAL
    assert first.artifact.location.storage_bucket is None
    assert first.artifact.location.storage_key == canonical_artifact_key(artifact_payload.sha256)
    assert not Path(first.artifact.location.storage_key).is_absolute()
    assert "\\" not in first.artifact.location.storage_key
    assert store.get(first.artifact.location) == CONTENT
    assert store.verify(first.artifact) is None

    target = tmp_path / "raw" / Path(*first.artifact.location.storage_key.split("/"))
    assert target.read_bytes() == CONTENT
    assert target.parent.is_dir()


def test_local_store_detects_tampered_existing_object_without_overwrite(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "raw")
    artifact_payload = payload()
    location = local_location(artifact_payload.sha256)
    target = tmp_path / "raw" / Path(*location.storage_key.split("/"))
    target.parent.mkdir(parents=True)
    target.write_bytes(b"corrupt")

    with pytest.raises(ArtifactCollisionError):
        store.put_if_absent(artifact_payload)

    assert target.read_bytes() == b"corrupt"


def test_local_store_get_detects_corruption(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "raw")
    artifact_payload = payload()
    result = store.put_if_absent(artifact_payload)
    target = tmp_path / "raw" / Path(*result.artifact.location.storage_key.split("/"))
    target.write_bytes(b"tampered")

    with pytest.raises(ArtifactCorruptionError):
        store.get(result.artifact.location)


def test_local_store_verify_detects_wrong_expected_length(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "raw")
    result = store.put_if_absent(payload())
    wrong_length = StoredArtifact(
        location=result.artifact.location,
        sha256=result.artifact.sha256,
        byte_length=result.artifact.byte_length + 1,
    )

    with pytest.raises(ArtifactCorruptionError, match="byte-length"):
        store.verify(wrong_length)


def test_local_store_reports_missing_object(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "raw")

    with pytest.raises(ArtifactNotFoundError):
        store.get(local_location(sha256(CONTENT).hexdigest()))


def test_local_store_rejects_supabase_location(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "raw")

    with pytest.raises(InvalidArtifactLocationError):
        store.get(supabase_location(sha256(CONTENT).hexdigest()))


def test_local_concurrent_identical_writers_converge(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "raw")
    artifact_payload = payload()

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = tuple(executor.map(store.put_if_absent, [artifact_payload] * 16))

    assert sum(result.outcome is PutOutcome.STORED for result in results) == 1
    assert sum(result.outcome is PutOutcome.REUSED for result in results) == 15
    assert {result.artifact for result in results} == {results[0].artifact}
    assert store.get(results[0].artifact.location) == CONTENT


def test_local_store_fails_closed_when_hard_links_are_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = LocalArtifactStore(tmp_path / "raw")

    def unsupported_link(_source: os.PathLike[str], _target: os.PathLike[str]) -> None:
        raise OSError("unsupported")

    monkeypatch.setattr(os, "link", unsupported_link)

    with pytest.raises(ArtifactBackendError, match="create-only publication failed"):
        store.put_if_absent(payload())

    assert not tuple((tmp_path / "raw").rglob("*.tmp"))
    location = local_location(sha256(CONTENT).hexdigest())
    canonical_target = tmp_path / "raw" / Path(*location.storage_key.split("/"))
    assert not canonical_target.exists()


def test_supabase_new_upload_uses_exact_create_only_request_and_verifies() -> None:
    requests: list[httpx.Request] = []
    artifact_payload = payload()

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return response(200, request=request, json={"Key": "stored"})
        return response(200, request=request, content=CONTENT)

    store = supabase_store(httpx.MockTransport(handler))
    result = store.put_if_absent(artifact_payload)

    assert result.outcome is PutOutcome.STORED
    assert result.artifact.location == supabase_location(artifact_payload.sha256)
    assert [request.method for request in requests] == ["POST", "GET"]
    expected_path = (
        "/storage/v1/object/regulatory-artifacts/"
        f"sha256/{artifact_payload.sha256[:2]}/{artifact_payload.sha256}"
    )
    assert requests[0].url.path == expected_path
    assert "%2F" not in str(requests[0].url)
    assert requests[0].headers["x-upsert"] == "false"
    assert requests[0].headers["content-type"] == MIME_TYPE
    assert requests[0].headers["apikey"] == SECRET_MARKER
    assert "authorization" not in requests[0].headers
    assert requests[0].content == CONTENT
    assert requests[1].url.path.startswith(
        "/storage/v1/object/authenticated/regulatory-artifacts/sha256/"
    )
    assert "authorization" not in requests[1].headers


def test_supabase_upload_defaults_to_binary_content_type() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return response(200, request=request, json={})
        return response(200, request=request, content=CONTENT)

    store = supabase_store(httpx.MockTransport(handler))
    store.put_if_absent(payload(mime_type=None))

    assert requests[0].headers["content-type"] == "application/octet-stream"


@pytest.mark.parametrize(
    ("status_code", "error_body"),
    [
        (409, {"code": "ResourceAlreadyExists", "message": "exists"}),
        (409, {"code": "KeyAlreadyExists", "message": "exists"}),
        (400, {"error": "already_exists", "message": "exists"}),
    ],
)
def test_supabase_explicit_duplicate_reuses_exact_existing_object(
    status_code: int,
    error_body: dict[str, str],
) -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "POST":
            return response(status_code, request=request, json=error_body)
        return response(200, request=request, content=CONTENT)

    result = supabase_store(httpx.MockTransport(handler)).put_if_absent(payload())

    assert result.outcome is PutOutcome.REUSED
    assert methods == ["POST", "GET"]


def test_supabase_duplicate_detects_corrupt_existing_object() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return response(409, request=request, json={"code": "KeyAlreadyExists"})
        return response(200, request=request, content=b"corrupt")

    with pytest.raises(ArtifactCorruptionError):
        supabase_store(httpx.MockTransport(handler)).put_if_absent(payload())


def test_supabase_timeout_then_exact_read_returns_reused_without_post_retry() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("ambiguous", request=request)
        return response(200, request=request, content=CONTENT)

    result = supabase_store(httpx.MockTransport(handler)).put_if_absent(payload())

    assert result.outcome is PutOutcome.REUSED
    assert methods == ["POST", "GET"]


def test_supabase_timeout_then_missing_retries_only_create_only_post() -> None:
    requests: list[httpx.Request] = []
    post_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        requests.append(request)
        if request.method == "POST":
            post_count += 1
            if post_count == 1:
                raise httpx.ReadTimeout("ambiguous", request=request)
            return response(200, request=request, json={})
        if post_count == 1:
            return response(404, request=request, json={"code": "NoSuchKey"})
        return response(200, request=request, content=CONTENT)

    result = supabase_store(httpx.MockTransport(handler)).put_if_absent(payload())

    assert result.outcome is PutOutcome.STORED
    assert [request.method for request in requests] == ["POST", "GET", "POST", "GET"]
    assert [request.headers["x-upsert"] for request in requests if request.method == "POST"] == [
        "false",
        "false",
    ]


def test_supabase_unresolved_timeout_fails_closed() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("ambiguous", request=request)
        return response(503, request=request, json={"code": "InternalError"})

    with pytest.raises(ArtifactWriteOutcomeUnknownError):
        supabase_store(httpx.MockTransport(handler), read_attempts=2).put_if_absent(payload())

    assert methods == ["POST", "GET", "GET"]


@pytest.mark.parametrize("status_code", [408, 500, 501, 599])
def test_supabase_ambiguous_server_response_is_resolved_by_read(status_code: int) -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "POST":
            return response(status_code, request=request, json={"code": "InternalError"})
        return response(200, request=request, content=CONTENT)

    result = supabase_store(httpx.MockTransport(handler)).put_if_absent(payload())

    assert result.outcome is PutOutcome.REUSED
    assert methods == ["POST", "GET"]


def test_supabase_get_retries_throttling() -> None:
    get_count = 0
    artifact_payload = payload()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_count
        get_count += 1
        if get_count == 1:
            return response(429, request=request, json={"code": "SlowDown"})
        return response(200, request=request, content=CONTENT)

    store = supabase_store(httpx.MockTransport(handler))

    assert store.get(supabase_location(artifact_payload.sha256)) == CONTENT
    assert get_count == 2


def test_supabase_get_and_verify_detect_corruption_and_wrong_length() -> None:
    artifact_payload = payload()

    def corrupt_handler(request: httpx.Request) -> httpx.Response:
        return response(200, request=request, content=b"corrupt")

    store = supabase_store(httpx.MockTransport(corrupt_handler))
    with pytest.raises(ArtifactCorruptionError):
        store.get(supabase_location(artifact_payload.sha256))

    def exact_handler(request: httpx.Request) -> httpx.Response:
        return response(200, request=request, content=CONTENT)

    exact_store = supabase_store(httpx.MockTransport(exact_handler))
    wrong_length = StoredArtifact(
        location=supabase_location(artifact_payload.sha256),
        sha256=artifact_payload.sha256,
        byte_length=artifact_payload.byte_length + 1,
    )
    with pytest.raises(ArtifactCorruptionError, match="byte-length"):
        exact_store.verify(wrong_length)


def test_supabase_distinguishes_missing_object_and_bucket() -> None:
    artifact_payload = payload()

    def missing_key(request: httpx.Request) -> httpx.Response:
        return response(404, request=request, json={"code": "NoSuchKey"})

    with pytest.raises(ArtifactNotFoundError):
        supabase_store(httpx.MockTransport(missing_key)).get(
            supabase_location(artifact_payload.sha256)
        )

    def missing_bucket(request: httpx.Request) -> httpx.Response:
        return response(404, request=request, json={"code": "NoSuchBucket"})

    with pytest.raises(ArtifactBackendError, match="bucket does not exist"):
        supabase_store(httpx.MockTransport(missing_bucket)).get(
            supabase_location(artifact_payload.sha256)
        )


@pytest.mark.parametrize("status_code", [401, 403])
def test_supabase_authorization_errors_are_sanitized(status_code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response(status_code, request=request, json={"code": "AccessDenied"})

    store = supabase_store(httpx.MockTransport(handler))
    with pytest.raises(ArtifactAuthorizationError) as raised:
        store.get(supabase_location(sha256(CONTENT).hexdigest()))

    assert SECRET_MARKER not in repr(store)
    assert SECRET_MARKER not in str(raised.value)
    assert SECRET_MARKER not in repr(raised.value)
    assert SUPABASE_URL not in str(raised.value)


def test_supabase_unknown_or_malformed_response_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response(400, request=request, content=b"not-json")

    with pytest.raises(ArtifactBackendError, match=r"status 400 \(unknown\)"):
        supabase_store(httpx.MockTransport(handler)).get(
            supabase_location(sha256(CONTENT).hexdigest())
        )


def test_supabase_does_not_treat_arbitrary_conflict_as_duplicate() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return response(409, request=request, json={"code": "ResourceLocked"})

    with pytest.raises(ArtifactBackendError, match="ResourceLocked"):
        supabase_store(httpx.MockTransport(handler)).put_if_absent(payload())

    assert methods == ["POST"]


def test_supabase_store_rejects_local_location() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("backend must not be contacted")

    store = supabase_store(httpx.MockTransport(handler))

    with pytest.raises(InvalidArtifactLocationError):
        store.get(local_location(sha256(CONTENT).hexdigest()))


def test_supabase_part_bytes_default_and_validation() -> None:
    assert PART_BYTES == 41_943_040
    bucket = _InMemoryBucket(max_object_bytes=1024)

    for invalid in (0, -1, 52_428_801, True, False):
        with pytest.raises(ValueError, match="part size"):
            supabase_store(bucket.transport(), part_bytes=invalid)

    assert supabase_store(bucket.transport(), part_bytes=1) is not None
    assert supabase_store(bucket.transport(), part_bytes=52_428_800) is not None


def test_key_validation_for_local_and_supabase_backends(tmp_path: Path) -> None:
    digest = sha256(CONTENT).hexdigest()
    other_digest = sha256(b"other").hexdigest()
    manifest_key = f"sha256-parts/{digest[:2]}/{digest}"

    assert canonical_artifact_key(digest) == f"sha256/{digest[:2]}/{digest}"

    local_plain = local_location(digest)
    supabase_plain = supabase_location(digest)
    supabase_manifest = supabase_manifest_location(digest)
    assert local_plain.storage_key == canonical_artifact_key(digest)
    assert supabase_plain.storage_key == canonical_artifact_key(digest)
    assert supabase_manifest.storage_key == manifest_key

    stored_manifest = StoredArtifact(
        location=supabase_manifest,
        sha256=digest,
        byte_length=len(CONTENT),
    )
    assert stored_manifest.location == supabase_manifest

    with pytest.raises(InvalidArtifactLocationError):
        StoredArtifact(
            location=supabase_manifest,
            sha256=other_digest,
            byte_length=len(CONTENT),
        )

    with pytest.raises(InvalidArtifactLocationError):
        StoredArtifactLocation(
            storage_backend=StorageBackend.LOCAL,
            storage_bucket=None,
            storage_key=manifest_key,
        )

    wrong_shard = "ff" if digest[:2] != "ff" else "00"
    for bad_key in (
        f"sha256-parts/{wrong_shard}/{digest}",
        f"sha256-parts/{digest[:2].upper()}/{digest.upper()}",
        f"sha256-parts/{digest[:2]}/{digest[:-1]}",
        f"sha256-part/{digest[:2]}/{digest}",
        f"sha256-parts/../{digest}",
    ):
        with pytest.raises(InvalidArtifactLocationError):
            StoredArtifactLocation(
                storage_backend=StorageBackend.SUPABASE,
                storage_bucket=REGULATORY_ARTIFACTS_BUCKET,
                storage_key=bad_key,
            )

    local_store = LocalArtifactStore(tmp_path / "raw")
    with pytest.raises(InvalidArtifactLocationError):
        local_store.get(supabase_manifest)
    with pytest.raises(InvalidArtifactLocationError):
        local_store.verify(stored_manifest)

    large_payload = payload(make_bytes(1300))
    local_result = local_store.put_if_absent(large_payload)
    assert local_result.artifact.location.storage_key == canonical_artifact_key(
        large_payload.sha256
    )
    assert local_store.get(local_result.artifact.location) == large_payload.content


def test_supabase_multipart_boundary_sizes() -> None:
    part_bytes = 512
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=part_bytes)

    for size in (part_bytes - 1, part_bytes):
        bucket.requests.clear()
        item = payload(make_bytes(size, seed=size), mime_type="application/zip")
        result = store.put_if_absent(item)
        assert result.outcome is PutOutcome.STORED
        assert result.artifact.location.storage_key == canonical_artifact_key(item.sha256)
        assert [req.method for req in bucket.requests] == ["POST", "GET"]
        assert store.get(result.artifact.location) == item.content

    for size, expected_parts in (
        (part_bytes + 1, 2),
        (2 * part_bytes, 2),
        (2 * part_bytes + 1, 3),
    ):
        item = payload(make_bytes(size, seed=size), mime_type="application/zip")
        result = store.put_if_absent(item)
        assert result.outcome is PutOutcome.STORED
        expected_key = f"sha256-parts/{item.sha256[:2]}/{item.sha256}"
        assert result.artifact.location.storage_key == expected_key
        assert result.artifact.sha256 == item.sha256
        assert result.artifact.byte_length == size
        manifest = json.loads(bucket.objects[expected_key].decode("utf-8"))
        assert len(manifest["parts"]) == expected_parts
        assert store.get(result.artifact.location) == item.content
        assert store.verify(result.artifact) is None


def test_supabase_multipart_exact_round_trip() -> None:
    part_bytes = 512
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=part_bytes)
    content = make_bytes(1300, seed=7)
    item = payload(content, mime_type="application/zip")

    result = store.put_if_absent(item)

    manifest_key = f"sha256-parts/{item.sha256[:2]}/{item.sha256}"
    assert result.outcome is PutOutcome.STORED
    assert result.artifact.location == supabase_manifest_location(item.sha256)
    assert result.artifact.sha256 == item.sha256
    assert result.artifact.byte_length == len(content)

    chunks = [
        content[offset : offset + part_bytes]
        for offset in range(0, len(content), part_bytes)
    ]
    expected_part_keys = [canonical_artifact_key(sha256(chunk).hexdigest()) for chunk in chunks]
    for key, chunk in zip(expected_part_keys, chunks, strict=True):
        assert bucket.objects[key] == chunk
        assert bucket.content_types[key] == "application/octet-stream"

    expected_manifest_json = json.dumps(
        {
            "byte_length": len(content),
            "format": 1,
            "parts": [
                {"byte_length": len(chunk), "sha256": sha256(chunk).hexdigest()}
                for chunk in chunks
            ],
            "sha256": item.sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    assert bucket.objects[manifest_key] == expected_manifest_json
    assert bucket.content_types[manifest_key] == "application/json"

    post_keys = [
        req.url.path.removeprefix(f"/storage/v1/object/{REGULATORY_ARTIFACTS_BUCKET}/")
        for req in bucket.requests
        if req.method == "POST"
    ]
    assert post_keys == [*expected_part_keys, manifest_key]

    assert store.get(result.artifact.location) == content
    assert store.verify(result.artifact) is None

    wrong_length = StoredArtifact(
        location=result.artifact.location,
        sha256=result.artifact.sha256,
        byte_length=result.artifact.byte_length + 1,
    )
    with pytest.raises(ArtifactCorruptionError, match="byte-length"):
        store.verify(wrong_length)


def test_supabase_small_payload_behavior_unchanged() -> None:
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=512)
    item = payload(CONTENT, mime_type=MIME_TYPE)

    result = store.put_if_absent(item)

    key = canonical_artifact_key(item.sha256)
    assert result.outcome is PutOutcome.STORED
    assert result.artifact.location == supabase_location(item.sha256)
    assert [req.method for req in bucket.requests] == ["POST", "GET"]
    assert bucket.content_types[key] == MIME_TYPE
    assert store.get(result.artifact.location) == CONTENT


def test_supabase_multipart_rerun_uploads_nothing() -> None:
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=512)
    item = payload(make_bytes(1300, seed=11))

    first = store.put_if_absent(item)
    bucket.requests.clear()
    second = store.put_if_absent(item)

    assert first.outcome is PutOutcome.STORED
    assert second.outcome is PutOutcome.REUSED
    assert second.artifact == first.artifact
    assert all(req.method == "GET" for req in bucket.requests)


def test_supabase_multipart_interrupted_after_first_part_then_retry() -> None:
    part_bytes = 512
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=part_bytes)
    content = make_bytes(1300, seed=19)
    item = payload(content)
    part1_key = canonical_artifact_key(sha256(content[:part_bytes]).hexdigest())
    part2_key = canonical_artifact_key(sha256(content[part_bytes : 2 * part_bytes]).hexdigest())
    part3_key = canonical_artifact_key(sha256(content[2 * part_bytes :]).hexdigest())
    manifest_key = f"sha256-parts/{item.sha256[:2]}/{item.sha256}"

    def fail_part_two(request: httpx.Request, key: str) -> httpx.Response | None:
        if request.method == "POST" and key == part2_key:
            return response(400, request=request, json={"code": "SimulatedFailure"})
        return None

    bucket.on_request = fail_part_two
    with pytest.raises(ArtifactBackendError, match="SimulatedFailure"):
        store.put_if_absent(item)

    assert part1_key in bucket.objects
    assert part2_key not in bucket.objects
    assert part3_key not in bucket.objects
    assert manifest_key not in bucket.objects

    bucket.on_request = None
    bucket.requests.clear()
    retried = store.put_if_absent(item)

    assert retried.outcome is PutOutcome.STORED
    assert manifest_key in bucket.objects
    assert store.get(retried.artifact.location) == content


def test_supabase_multipart_lost_manifest_response_when_stored_returns_reused() -> None:
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=512)
    item = payload(make_bytes(1300, seed=23))
    manifest_key = f"sha256-parts/{item.sha256[:2]}/{item.sha256}"
    manifest_posts = 0

    def drop_after_store(request: httpx.Request, key: str) -> httpx.Response | None:
        nonlocal manifest_posts
        if request.method == "POST" and key == manifest_key:
            manifest_posts += 1
            bucket.objects[key] = request.content
            bucket.content_types[key] = request.headers["content-type"]
            raise httpx.ReadTimeout("lost response", request=request)
        return None

    bucket.on_request = drop_after_store
    result = store.put_if_absent(item)

    assert result.outcome is PutOutcome.REUSED
    assert manifest_posts == 1
    assert store.get(result.artifact.location) == item.content


def test_supabase_multipart_lost_manifest_response_when_missing_retries_manifest_only() -> None:
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=512, create_attempts=2)
    item = payload(make_bytes(1300, seed=29))
    manifest_key = f"sha256-parts/{item.sha256[:2]}/{item.sha256}"
    manifest_posts = 0

    def fail_first_manifest(request: httpx.Request, key: str) -> httpx.Response | None:
        nonlocal manifest_posts
        if request.method == "POST" and key == manifest_key:
            manifest_posts += 1
            if manifest_posts == 1:
                raise httpx.ReadTimeout("lost before write", request=request)
        return None

    bucket.on_request = fail_first_manifest
    result = store.put_if_absent(item)

    assert result.outcome is PutOutcome.STORED
    assert manifest_posts == 2
    part_posts = [
        req
        for req in bucket.requests
        if req.method == "POST" and "/sha256/" in req.url.path
    ]
    assert len(part_posts) == 3
    assert store.get(result.artifact.location) == item.content


def test_supabase_multipart_ambiguous_manifest_exhausted_fails_closed() -> None:
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=512, create_attempts=2, read_attempts=2)
    item = payload(make_bytes(1300, seed=31))
    manifest_key = f"sha256-parts/{item.sha256[:2]}/{item.sha256}"

    def transient_manifest(request: httpx.Request, key: str) -> httpx.Response | None:
        if request.method == "POST" and key == manifest_key:
            return response(503, request=request, json={"code": "InternalError"})
        return None

    bucket.on_request = transient_manifest
    with pytest.raises(ArtifactWriteOutcomeUnknownError):
        store.put_if_absent(item)
    assert manifest_key not in bucket.objects

    bucket2 = _InMemoryBucket(max_object_bytes=1024)
    store2 = supabase_store(bucket2.transport(), part_bytes=512, create_attempts=2, read_attempts=2)
    manifest_posted = False

    def timeout_and_unreadable(request: httpx.Request, key: str) -> httpx.Response | None:
        nonlocal manifest_posted
        if key == manifest_key and request.method == "POST":
            manifest_posted = True
            raise httpx.ReadTimeout("ambiguous", request=request)
        if key == manifest_key and request.method == "GET" and manifest_posted:
            return response(503, request=request, json={"code": "InternalError"})
        return None

    bucket2.on_request = timeout_and_unreadable
    with pytest.raises(ArtifactWriteOutcomeUnknownError):
        store2.put_if_absent(item)


def test_supabase_multipart_corrupt_and_missing_part_and_missing_manifest() -> None:
    part_bytes = 512
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=part_bytes)
    content = make_bytes(1300, seed=37)
    item = payload(content)
    result = store.put_if_absent(item)
    location = result.artifact.location
    part2_key = canonical_artifact_key(sha256(content[part_bytes : 2 * part_bytes]).hexdigest())
    original_part2 = bucket.objects[part2_key]

    bucket.objects[part2_key] = bytes([original_part2[0] ^ 0xFF]) + original_part2[1:]
    with pytest.raises(ArtifactCorruptionError, match="SHA-256"):
        store.get(location)

    bucket.objects[part2_key] = original_part2[:-1]
    with pytest.raises(ArtifactCorruptionError, match="byte-length"):
        store.get(location)

    del bucket.objects[part2_key]
    with pytest.raises(ArtifactCorruptionError, match="missing") as missing_part:
        store.get(location)
    assert not isinstance(missing_part.value, ArtifactNotFoundError)

    bucket.requests.clear()
    with pytest.raises(ArtifactCorruptionError, match="missing"):
        store.put_if_absent(item)
    assert all(req.method == "GET" for req in bucket.requests)

    del bucket.objects[location.storage_key]
    with pytest.raises(ArtifactNotFoundError):
        store.get(location)


@pytest.mark.parametrize(
    "case",
    [
        "non_utf8",
        "invalid_json",
        "empty",
        "duplicate_key",
        "nan_constant",
        "top_list",
        "top_null",
        "missing_format",
        "missing_sha256",
        "missing_byte_length",
        "missing_parts",
        "extra_top_key",
        "format_two",
        "format_zero",
        "format_str",
        "format_bool",
        "format_float",
        "sha_mismatch",
        "sha_upper",
        "sha_short",
        "sha_non_str",
        "length_zero",
        "length_negative",
        "length_bool",
        "length_float",
        "length_str",
        "parts_not_list",
        "parts_empty",
        "parts_single",
        "part_not_dict",
        "part_missing_sha",
        "part_missing_length",
        "part_extra_key",
        "part_sha_upper",
        "part_sha_short",
        "part_sha_non_str",
        "part_length_zero",
        "part_length_negative",
        "part_length_bool",
        "part_length_float",
        "part_length_str",
        "sum_too_small",
        "sum_too_large",
        "whole_sha_mismatch",
        "oversized_manifest",
        "deeply_nested",
        "part_over_limit",
    ],
)
def test_supabase_multipart_invalid_manifests_fail_closed(case: str) -> None:
    part_a = b"alpha-part"
    part_b = b"beta-part"
    whole = part_a + part_b
    whole_sha = sha256(whole).hexdigest()
    sha_a = sha256(part_a).hexdigest()
    sha_b = sha256(part_b).hexdigest()
    other_sha = sha256(b"different").hexdigest()
    body_sentinel = "SENSITIVE_BODY_SENTINEL"

    bucket = _InMemoryBucket(max_object_bytes=128 * 1024)
    bucket.objects[canonical_artifact_key(sha_a)] = part_a
    bucket.objects[canonical_artifact_key(sha_b)] = part_b
    location = supabase_manifest_location(whole_sha)

    valid: dict[str, object] = {
        "format": 1,
        "sha256": whole_sha,
        "byte_length": len(whole),
        "parts": [
            {"sha256": sha_a, "byte_length": len(part_a)},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ],
    }

    raw_bytes: bytes | None = None
    if case == "non_utf8":
        raw_bytes = b"\xff\xfe" + body_sentinel.encode("ascii")
    elif case == "invalid_json":
        raw_bytes = f"{{bad:{body_sentinel}".encode("ascii")
    elif case == "empty":
        raw_bytes = b""
    elif case == "duplicate_key":
        raw_bytes = (
            f'{{"byte_length":{len(whole)},"format":1,"format":1,'
            f'"parts":[{{"byte_length":{len(part_a)},"sha256":"{sha_a}"}},'
            f'{{"byte_length":{len(part_b)},"sha256":"{sha_b}"}}],'
            f'"sha256":"{whole_sha}"}}'
        ).encode()
    elif case == "nan_constant":
        raw_bytes = (
            f'{{"byte_length":NaN,"format":1,'
            f'"parts":[{{"byte_length":{len(part_a)},"sha256":"{sha_a}"}},'
            f'{{"byte_length":{len(part_b)},"sha256":"{sha_b}"}}],'
            f'"sha256":"{whole_sha}"}}'
        ).encode()
    elif case == "top_list":
        raw_bytes = b"[]"
    elif case == "top_null":
        raw_bytes = b"null"
    elif case == "missing_format":
        del valid["format"]
    elif case == "missing_sha256":
        del valid["sha256"]
    elif case == "missing_byte_length":
        del valid["byte_length"]
    elif case == "missing_parts":
        del valid["parts"]
    elif case == "extra_top_key":
        valid["extra"] = body_sentinel
    elif case == "format_two":
        valid["format"] = 2
    elif case == "format_zero":
        valid["format"] = 0
    elif case == "format_str":
        valid["format"] = "1"
    elif case == "format_bool":
        valid["format"] = True
    elif case == "format_float":
        valid["format"] = 1.0
    elif case == "sha_mismatch":
        valid["sha256"] = other_sha
    elif case == "sha_upper":
        valid["sha256"] = whole_sha.upper()
    elif case == "sha_short":
        valid["sha256"] = whole_sha[:-1]
    elif case == "sha_non_str":
        valid["sha256"] = 123
    elif case == "length_zero":
        valid["byte_length"] = 0
    elif case == "length_negative":
        valid["byte_length"] = -5
    elif case == "length_bool":
        valid["byte_length"] = True
    elif case == "length_float":
        valid["byte_length"] = float(len(whole))
    elif case == "length_str":
        valid["byte_length"] = str(len(whole))
    elif case == "parts_not_list":
        valid["parts"] = {"sha256": sha_a, "byte_length": len(part_a)}
    elif case == "parts_empty":
        valid["parts"] = []
    elif case == "parts_single":
        valid["byte_length"] = len(part_a)
        valid["parts"] = [{"sha256": sha_a, "byte_length": len(part_a)}]
    elif case == "part_not_dict":
        valid["parts"] = ["bad", "bad"]
    elif case == "part_missing_sha":
        valid["parts"] = [
            {"byte_length": len(part_a)},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    elif case == "part_missing_length":
        valid["parts"] = [
            {"sha256": sha_a},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    elif case == "part_extra_key":
        valid["parts"] = [
            {"sha256": sha_a, "byte_length": len(part_a), "extra": body_sentinel},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    elif case == "part_sha_upper":
        valid["parts"] = [
            {"sha256": sha_a.upper(), "byte_length": len(part_a)},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    elif case == "part_sha_short":
        valid["parts"] = [
            {"sha256": sha_a[:-1], "byte_length": len(part_a)},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    elif case == "part_sha_non_str":
        valid["parts"] = [
            {"sha256": 999, "byte_length": len(part_a)},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    elif case == "part_length_zero":
        valid["parts"] = [
            {"sha256": sha_a, "byte_length": 0},
            {"sha256": sha_b, "byte_length": len(whole)},
        ]
    elif case == "part_length_negative":
        valid["parts"] = [
            {"sha256": sha_a, "byte_length": -1},
            {"sha256": sha_b, "byte_length": len(whole) + 1},
        ]
    elif case == "part_length_bool":
        valid["byte_length"] = 1 + len(part_b)
        valid["parts"] = [
            {"sha256": sha_a, "byte_length": True},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    elif case == "part_length_float":
        valid["parts"] = [
            {"sha256": sha_a, "byte_length": float(len(part_a))},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    elif case == "part_length_str":
        valid["parts"] = [
            {"sha256": sha_a, "byte_length": str(len(part_a))},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    elif case == "sum_too_small":
        valid["byte_length"] = len(whole) + 1
    elif case == "sum_too_large":
        valid["byte_length"] = len(whole) - 1
    elif case == "whole_sha_mismatch":
        # Swapping parts keeps every part hash and total length valid, but changes the whole hash.
        valid["parts"] = [
            {"sha256": sha_b, "byte_length": len(part_b)},
            {"sha256": sha_a, "byte_length": len(part_a)},
        ]
    elif case == "oversized_manifest":
        raw_bytes = json.dumps(valid).encode("utf-8") + b" " * (64 * 1024)
    elif case == "deeply_nested":
        raw_bytes = b"[" * 60_000
    elif case == "part_over_limit":
        valid["byte_length"] = 52_428_801 + len(part_b)
        valid["parts"] = [
            {"sha256": sha_a, "byte_length": 52_428_801},
            {"sha256": sha_b, "byte_length": len(part_b)},
        ]
    else:
        raise AssertionError(f"unhandled case: {case}")

    bucket.objects[location.storage_key] = (
        raw_bytes if raw_bytes is not None else json.dumps(valid).encode("utf-8")
    )
    store = supabase_store(bucket.transport(), part_bytes=8)

    with pytest.raises(ArtifactCorruptionError) as raised:
        store.get(location)

    assert SECRET_MARKER not in str(raised.value)
    assert body_sentinel not in str(raised.value)
    if case == "oversized_manifest":
        assert "exceeds size limit" in str(raised.value)
    if case == "part_over_limit":
        assert "invalid part byte length" in str(raised.value)


def _manifest_item(seed: int) -> tuple[ArtifactPayload, str]:
    item = payload(make_bytes(1300, seed=seed))
    return item, f"sha256-parts/{item.sha256[:2]}/{item.sha256}"


def test_supabase_multipart_manifest_is_read_back_after_upload() -> None:
    item, manifest_key = _manifest_item(47)
    bucket = _InMemoryBucket(max_object_bytes=1024)

    def alter_when_stored(request: httpx.Request, key: str) -> httpx.Response | None:
        if key == manifest_key and request.method == "POST":
            bucket.objects[key] = request.content + b" "
            return response(200, request=request, json={"Key": key})
        return None

    bucket.on_request = alter_when_stored
    with pytest.raises(ArtifactCorruptionError, match="manifest failed verification"):
        supabase_store(bucket.transport(), part_bytes=512).put_if_absent(item)


def test_supabase_multipart_unreadable_manifest_after_upload_is_unknown() -> None:
    item, manifest_key = _manifest_item(53)
    bucket = _InMemoryBucket(max_object_bytes=1024)

    def unreadable_once_stored(request: httpx.Request, key: str) -> httpx.Response | None:
        if key == manifest_key and request.method == "GET" and key in bucket.objects:
            return response(503, request=request, json={"code": "InternalError"})
        return None

    bucket.on_request = unreadable_once_stored
    with pytest.raises(ArtifactWriteOutcomeUnknownError):
        supabase_store(bucket.transport(), part_bytes=512).put_if_absent(item)


@pytest.mark.parametrize("stored", [b"{}", None], ids=["corrupt", "vanished"])
def test_supabase_multipart_duplicate_manifest_is_read_before_reuse(stored: bytes | None) -> None:
    item, manifest_key = _manifest_item(59)
    bucket = _InMemoryBucket(max_object_bytes=1024)

    def duplicate(request: httpx.Request, key: str) -> httpx.Response | None:
        if key == manifest_key and request.method == "POST":
            if stored is not None:
                bucket.objects[key] = stored
            return response(400, request=request, json={"code": "KeyAlreadyExists"})
        return None

    bucket.on_request = duplicate
    expected = ArtifactWriteOutcomeUnknownError if stored is None else ArtifactCorruptionError
    with pytest.raises(expected):
        supabase_store(bucket.transport(), part_bytes=512).put_if_absent(item)


@pytest.mark.parametrize("failure", ["status", "lock", "timeout", "undecodable"])
def test_supabase_multipart_manifest_read_retries_transient_failures(failure: str) -> None:
    item, manifest_key = _manifest_item(61)
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=512)
    location = store.put_if_absent(item).artifact.location
    failed = False

    def fail_once(request: httpx.Request, key: str) -> httpx.Response | None:
        nonlocal failed
        if key != manifest_key or failed:
            return None
        failed = True
        if failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if failure == "undecodable":
            raise httpx.DecodingError("bad gzip", request=request)
        if failure == "lock":
            return response(400, request=request, json={"code": "LockTimeout"})
        return response(503, request=request, json={"code": "InternalError"})

    bucket.on_request = fail_once
    assert store.get(location) == item.content
    assert failed


def test_supabase_legacy_not_found_body_still_allows_the_first_upload() -> None:
    item, manifest_key = _manifest_item(67)
    bucket = _InMemoryBucket(max_object_bytes=1024)

    def legacy_missing(request: httpx.Request, key: str) -> httpx.Response | None:
        if request.method == "GET" and key not in bucket.objects:
            return response(
                400, request=request, json={"statusCode": "404", "error": "not_found"}
            )
        return None

    bucket.on_request = legacy_missing
    result = supabase_store(bucket.transport(), part_bytes=512).put_if_absent(item)
    assert result.outcome is PutOutcome.STORED
    assert manifest_key in bucket.objects


def test_supabase_corrupt_part_is_reported_as_a_part() -> None:
    item, _ = _manifest_item(71)
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=512)
    location = store.put_if_absent(item).artifact.location
    part_key = canonical_artifact_key(sha256(item.content[:512]).hexdigest())
    bucket.objects[part_key] = bytes(512)
    with pytest.raises(ArtifactCorruptionError, match="part failed SHA-256"):
        store.get(location)


def test_supabase_default_store_splits_just_over_forty_mebibytes() -> None:
    bucket = _InMemoryBucket(max_object_bytes=50 * 1024 * 1024)
    item = payload(bytes(40 * 1024 * 1024 + 1))
    store = SupabaseArtifactStore(
        supabase_url=SUPABASE_URL,
        secret_key=SECRET_MARKER,
        client=httpx.Client(transport=bucket.transport()),
    )
    result = store.put_if_absent(item)
    assert result.artifact.location.storage_key.startswith("sha256-parts/")
    assert sorted(len(value) for value in bucket.objects.values())[-1] == 40 * 1024 * 1024


def test_supabase_oversized_new_manifest_is_never_uploaded() -> None:
    bucket = _InMemoryBucket(max_object_bytes=1024)
    item = payload(make_bytes(700, seed=73))
    with pytest.raises(ArtifactBackendError, match="exceeds size limit"):
        supabase_store(bucket.transport(), part_bytes=1).put_if_absent(item)
    assert not any(key.startswith("sha256-parts/") for key in bucket.objects)


def test_supabase_multipart_collision_raises_collision_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bucket = _InMemoryBucket(max_object_bytes=1024)
    store = supabase_store(bucket.transport(), part_bytes=512)
    item = payload(make_bytes(1300, seed=41))
    store.put_if_absent(item)
    bucket.requests.clear()

    def colliding_get(_location: StoredArtifactLocation) -> bytes:
        return make_bytes(1300, seed=99)

    monkeypatch.setattr(store, "get", colliding_get)
    with pytest.raises(ArtifactCollisionError):
        store.put_if_absent(item)
    assert bucket.requests == []


def test_supabase_multipart_reuses_manifest_with_other_part_size() -> None:
    bucket = _InMemoryBucket(max_object_bytes=1024)
    writer_a = supabase_store(bucket.transport(), part_bytes=400)
    writer_b = supabase_store(bucket.transport(), part_bytes=512)
    item = payload(make_bytes(1300, seed=43))

    first = writer_a.put_if_absent(item)
    assert first.outcome is PutOutcome.STORED

    bucket.requests.clear()
    second = writer_b.put_if_absent(item)
    assert second.outcome is PutOutcome.REUSED
    assert second.artifact == first.artifact
    assert all(req.method == "GET" for req in bucket.requests)
    assert writer_b.get(second.artifact.location) == item.content

    # A concurrent writer can also publish with another part size after our initial GET saw 404.
    race_bucket = _InMemoryBucket(max_object_bytes=1024)
    racer_a = supabase_store(race_bucket.transport(), part_bytes=400)
    racer_b = supabase_store(race_bucket.transport(), part_bytes=512)
    manifest_key = f"sha256-parts/{item.sha256[:2]}/{item.sha256}"
    injected = False

    def race_on_manifest_post(request: httpx.Request, key: str) -> httpx.Response | None:
        nonlocal injected
        if request.method == "POST" and key == manifest_key and not injected:
            injected = True
            race_bucket.on_request = None
            racer_a.put_if_absent(item)
            return response(409, request=request, json={"code": "KeyAlreadyExists"})
        return None

    race_bucket.on_request = race_on_manifest_post
    raced = racer_b.put_if_absent(item)
    assert raced.outcome is PutOutcome.REUSED
    assert racer_b.get(raced.artifact.location) == item.content
