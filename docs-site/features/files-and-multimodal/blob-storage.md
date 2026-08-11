# Blob storage

Bytes — images, files — never live in the event log. They live in the **blob store** under a content-addressed reference (`blob://<sha256>`), so identical bytes deduplicate naturally, and always scoped to a tenant: dedup never crosses tenants, and deleting one tenant's data can never strand or expose another's. Locally the store is the `core/blobs` table in the server's embedded database file; the same interface is designed to be backed by GCS in production (the GCS backend is currently a stub). The log stores only the small reference; bytes are *hydrated* to real content right before a model call and *dehydrated* back to a reference before storage.

## Attachments and artifacts

Two distinct concepts ride on blobs:

- **Attachment** — a file the user uploads *to* the agent. It rides native AG-UI multimodal content on the trailing user message — no custom event on the inbound wire; the model sees the inline bytes, while the stored log-only `ragbits.user_message` event keeps only a dehydrated blob reference. Uploads have a server-side size backstop (10 MB, `MAX_ATTACHMENT_BYTES`): they ride the request body as base64 and are buffered in memory, so an oversized upload is rejected before the run starts — a non-browser client cannot bypass the composer's own limit.
- **Artifact** — a file the agent produces *for* the user. AG-UI multimodal is input-only, so artifacts ride the reserved `ragbits.artifact` custom event; the bytes are stored as a tenant blob and downloaded via `GET /blobs/{id}`.

## Download authorization

Downloads are tenant-guarded (a ref from another tenant 404s), and authorization within the tenant flows through `conversation_blobs` links — a blob is downloadable because a conversation the caller can read references it, never because someone learned its id. A share grant extends this the same way: the recipient of a shared conversation can download the blobs that conversation references, and nothing else.

Two further hardening details: a blob id that is not a bare sha256 hexdigest 404s before touching the database (no real id has any other shape), and every response is a forced download (`Content-Disposition: attachment` plus `X-Content-Type-Options: nosniff`) — a blob's media type is client- or agent-supplied, so an uploaded HTML or SVG file must never render inline on the cookie-authenticated origin.

The blob store holds **only** multimodal content: agent memory lives entirely in the memory journal and never touches blobs. On erasure, a conversation's referenced blobs are removed unless another conversation still references the same content-addressed bytes.

## Decisions behind this

- **ADR 0011 — Uploads ride native multimodal, produced files ride `ragbits.artifact` over a blob endpoint.** The inbound/outbound split and the tenant-guarded `GET /blobs/{id}` surface.
