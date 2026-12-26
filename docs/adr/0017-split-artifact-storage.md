# ADR 0017: Split storage for large artifacts

- Status: Accepted
- Date: 2026-12-26

## Context

The CNBV historical ZIP is 68,899,653 bytes. The production bucket accepts objects of up to
52,428,800 bytes, and that limit cannot grow on the current plan. The artifact is evidence, so it must
be stored complete and byte for byte.

## Decision

`SupabaseArtifactStore` splits a payload of more than 40 MiB. Smaller payloads are stored as before.
`LocalArtifactStore` does not change.

- Each part is a normal create-only object at `sha256/<first two>/<sha256 of the part>`.
- A manifest at `sha256-parts/<first two>/<sha256 of the whole artifact>` lists the parts in order,
  with the hash and length of each one. It is canonical JSON with `format` 1.
- The manifest is written last. Until it exists, the artifact is not stored. A retry reuses the parts
  that are already there.
- The artifact location holds the manifest key. Its `sha256` and `byte_length` are always those of the
  whole artifact, so the evidence catalog and the callers do not change.
- A read checks the manifest, then the length and hash of every part, then the hash of the whole
  artifact. Any difference, or a missing part, is a corruption error.
- An existing manifest wins, even if it was written with another part size.
- Someone who downloads the manifest key by hand gets the manifest, not the file.

## Invariants

- A stored artifact is the exact file that CNBV published.
- No object is overwritten or deleted.
- Changing the part size never changes the SHA-256 identity of an artifact. It can change the storage key
  of a file near the threshold, which would then be stored twice. Both copies stay readable.

## Consequences

The size of one file no longer blocks a production run. The total space and the monthly download
allowance of the plan still do: each new CNBV snapshot adds about 69 MB. Every run, even an unchanged
one, downloads about 138 MB from Storage, because the store and then the caller verify the whole file.
Parts left by an upload that never finished stay in the bucket.

## Non-goals

This ADR changes no bucket setting, plan, or migration, and it authorizes no upload. It does not cover
retention, compression, or resumable upload inside one part.
