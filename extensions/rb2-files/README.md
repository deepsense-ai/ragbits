# rb2-files

**Generated files** for the ragbits serving layer — a serve extension (id `files`).

A file the agent *produces* for the user — a report it wrote, a workbook it filled — that
outlives the reply: downloaded by its owner, previewed page by page in the chat, revised into a
new version. Installing this distribution turns the feature on; an application configures it
with `app.use(files(...))`:

```python
from rb2.files import files

app.use(files(storage=my_bucket, render_pages=render_docx_pages, retention_days=30))
```

and a tool registers what it produced, mid-turn, with no handle on the turn:

```python
from rb2.files import register_generated_file

stored = await register_generated_file("report.docx", data, DOCX_MIME, pages=page_pngs)
return f"Created {stored.filename} — {stored.download_url}"
```

The file is owned by the principal the turn ran for, tied to the turn's conversation, announced
on the wire as a `files.generated` custom event once the turn commits, and listed afterwards by
`GET /api/files?conversation_id=…`.

## What it contributes

- the `files/*` tables (records, indexes, tombstones, and the built-in byte table);
- `GET /api/files`, `GET /api/files/{id}` (forced download) and `GET /api/files/{id}/pages/{n}`
  (an immutable PNG) — **owner-only**, every non-owner outcome the 404 a missing id gets;
- `on_erase` / `on_tenant_erase` sweeps: rows go with the erase, bytes are tombstoned and freed
  by the cleanup pass;
- the turn hooks that install the registration seam and emit the card;
- a chat plugin rendering the card (download, page previews) and a "Generated files" list.

Bytes live behind `rb2.core.files.FileStorage` — the framework's file-storage seam. Without a
`storage=` the extension keeps them in its own table on the embedded database.

See [Generated files](../../docs/features/files-and-multimodal/generated-files.md) and
[ADR 0105](../../docs/adr/0105-generated-files-are-owned-and-ride-the-file-storage-seam.md).
