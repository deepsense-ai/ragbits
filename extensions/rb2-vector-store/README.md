# rb2-vector-store

Vector storage for ragbits with a local default and a replaceable async backend. Enable it explicitly:

```python
from rb2.vector_store import vector_store

app.use(vector_store())
# Or: app.use(vector_store(store=my_external_backend, tenants=("acme",)))
```

The local backend uses the host's record database, under `vector_store/*`; it persists through
restarts and participates in tenant erasure. Indexes are tenant-scoped and independent of
conversations. Deleting a conversation does not delete an index. The default console tenant is
`rb2.config.default_tenant()`; set `tenants` to expose additional tenants to operators.
The extension borrows the backend and database; the application owns external client startup,
shutdown and erasure. Installing the package alone does not expose its routes.

Application code can use the same interface. The store is the extension's **state**, available
during the host lifespan: in a route, take it as `store: VectorStore = ExtensionState("vector_store")`
(from `rb2.ext.http`); elsewhere, read `runtime.extension_state("vector_store")` off the agent
runtime. `fastapi_app.state.vector_store` still holds the same object for one release, and is
deprecated in favour of those two.

```python
from fastapi import Depends
from rb2.ext.http import ExtensionState, get_principal
from rb2.vector_store import IndexSpec, SearchQuery, VectorRecord, VectorStore


@router.post("/knowledge/search")
async def search_knowledge(
    store: VectorStore = ExtensionState("vector_store"),
    principal=Depends(get_principal),
):
    # For end-user actions, tenant must come from the authenticated principal.
    tenant = principal.tenant_key
    await store.create_index(tenant, IndexSpec(id="knowledge", dimensions=3))
    await store.upsert(
        tenant,
        "knowledge",
        [
            VectorRecord(id="guide", vector=[1, 0, 0], text="Getting started", metadata={"kind": "guide"}),
        ],
    )
    page = await store.browse(tenant, "knowledge", limit=50)
    return await store.search(tenant, "knowledge", SearchQuery(vector=[0.9, 0.1, 0], metadata={"kind": "guide"}))
```

`VectorStore` is the protocol for external adapters: list/create/delete indexes, atomically upsert
records, delete records, browse with an exclusive cursor, and search. All methods take the tenant
as their first argument. Index and record IDs accept 1–128 ASCII letters, digits, `_`, `-`, `.`,
starting with a letter or digit. Dimensions are 1–16,384. Upserts accept 1–100 records and replace
an existing record completely; repeated IDs in one batch are refused. Index dimensions and metric
are fixed at creation. Unknown indexes/records return 404; duplicate index creation returns 409.
An external adapter must enforce the same isolation, validation, atomicity and score semantics.
No vendor-specific adapter or embedding model is bundled. Supply vectors directly or configure
an application-owned embedding strategy.

The local implementation performs **exact scans**, suitable for small corpora. It bounds the
number of materialized candidates and returns up to 100 results. Search is O(records × dimensions),
so use an external vector database for large indexes. Cosine requires a nonzero vector; dot product
and Euclidean allow zero. Scores sort descending: cosine similarity, dot product, or **negative**
Euclidean distance; equal scores sort by record ID. Metadata filters compare every supplied
top-level key by JSON equality. Browse returns up to 100 records ordered by ID plus `next_cursor`.
A browse sequence reflects live data; each page is a consistent snapshot, not a frozen export.

In the launcher console, open **Vector store**. Operators with `vector_store.read` can see counts,
browse records, and search; `vector_store.manage` adds index creation/deletion and record writes.
Both permissions are project-scoped and initially belong to the built-in admin role.
The console UI accepts vectors and record batches as JSON. With a configured embedding strategy,
the same HTTP endpoints also accept text-only record batches and `{text: "query", limit: 10,
metadata: {}}` searches. Without a strategy, text operations return 422. Batches must contain
either vector records or text records; mixing the two is refused.

## Embedding strategy

Pass a strategy with async `embed_documents(texts)` and `embed_query(text)` methods. Document
embeddings must contain one vector per input, in order; both methods must use the same embedding
space. Separate methods support models with different document and query encodings.

```python
from rb2.vector_store import TextRecord, TextSearchQuery, vector_store


class MyEmbeddings:
    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await embedding_client.encode_documents(texts)

    async def embed_query(self, text: str) -> list[float]:
        return await embedding_client.encode_query(text)


app.use(vector_store(embedding_strategy=MyEmbeddings()))
# Also works with store=my_external_backend.

# During the host lifespan, using the authenticated principal's tenant:
store = runtime.extension_state("vector_store")  # or ExtensionState("vector_store") in a route
await store.upsert_text(tenant, "knowledge", [TextRecord(id="guide", text="Getting started")])
hits = await store.search_text(tenant, "knowledge", TextSearchQuery(text="How do I start?"))
```

Create the index first with dimensions matching the model. The strategy is shared across this
extension's indexes; keep its model compatible with previously stored vectors. The application
owns provider credentials, startup and shutdown. Embeddings complete before the backend opens
its write transaction; failed or cancelled embedding calls write nothing. Existing `upsert` and
`search` operations still accept explicit vectors and never invoke the strategy. External backends
continue to implement only the vector-based `VectorStore` protocol.

## Console contract: `ragbits.vector-store.v1`

The launcher's fixed relay prefix is `/api/agents/{name}/vector-store`;
the extension prefix is `/api/console/vector-store`. Every operation except the descriptor requires
`?tenant=<configured tenant>`. End-user sessions cannot open these routes. The launcher's project
permission gate and the extension's audience-bound signed token check both apply.

| Suffix | Method | Token scope | Result |
| --- | --- | --- | --- |
| (empty) | GET | `vector-store-read` | contract and configured tenants |
| `/indexes` | GET | `vector-store-read` | indexes, index count, record count |
| `/indexes` | POST | `vector-store-manage` | created index (201) |
| `/indexes/{id}` | DELETE | `vector-store-manage` | status |
| `/indexes/{id}/records` | GET | `vector-store-read` | records, next cursor; optional `cursor`, `limit` |
| `/indexes/{id}/records` | PUT | `vector-store-manage` | status; body `{records: [...]}` |
| `/indexes/{id}/records/{record}` | DELETE | `vector-store-manage` | status |
| `/indexes/{id}/search` | POST | `vector-store-read` | hits; body `{vector: [...], limit: 10, metadata: {}}` |

The launcher's normal 2 MiB JSON body limit applies; split larger ingests into batches. Backend
credentials are configured in application code and never travel through the console.
