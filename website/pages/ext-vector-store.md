---
title: vector_store
head_title: vector_store · ragbits v2 extensions
eyebrow: Extension
lede: Vector indexes your code fills and searches by similarity, kept in the app's own database or in a backend you bring, and open to operators in the console.
meta:
  - Package <code>rb2-vector-store</code>
  - Shows up in the console, and in the chat through a tool you write
---

## Use case {#use-case}

**Answer from the help centre.** "How do I reset my password?" is answered from Acme's help-centre articles, searched by meaning rather than by keyword.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With the vector store on, each article is stored with its embedding: a list of numbers that places texts with similar meaning close together. A tool the agent calls returns the closest articles for a question, and the team lead can browse the same index in the console.

## Set it up {#set-it-up}

```bash
uv add rb2-vector-store
```

Installed alone, the extension stays off: no routes and no store until the app lists `vector_store(...)`. No embedding model is bundled either. You pass an embedding strategy, an object with two async methods: one for documents, one for queries. Acme uses a small offline one where you would call your embedding model.

```python title="server.py"
import hashlib
import math
import re

from rb2.vector_store import vector_store


class HashingEmbedder:
    dimensions = 64

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        for word in re.findall(r"\w+", text.casefold()):
            vector[int(hashlib.sha1(word.encode()).hexdigest(), 16) % self.dimensions] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


app.configure([vector_store(embedding_strategy=HashingEmbedder())])
```

The store exists once the server runs. A background task picks it up, creates the index for the default tenant and stores the articles. A per-tenant lock keeps a turn from searching the index between its creation and its fill. `HELP_CENTRE` is a list of `(slug, title, body)` tuples, and `upsert_text` embeds each text with your strategy.

```python title="server.py"
import asyncio

import rb2
from rb2.vector_store import IndexSpec, TextRecord

_help_store = None
# One lock per tenant: an index exists from `create_index` on but is empty until `upsert_text` commits,
# so a caller that only checked for the index could search it in between and find nothing.
_index_locks: dict[str, asyncio.Lock] = {}


async def _ensure_index(tenant: str) -> None:
    """Return once the tenant's help-centre index holds the articles, creating and filling it if not."""
    async with _index_locks.setdefault(tenant, asyncio.Lock()):
        index = next((i for i in await _help_store.indexes(tenant) if i.id == "help-centre"), None)
        if index is not None and index.count:
            return
        if index is None:
            await _help_store.create_index(
                tenant,
                IndexSpec(
                    id="help-centre", dimensions=HashingEmbedder.dimensions, description="Acme help-centre articles"
                ),
            )
        # One write: the index is either empty (a fill that failed, refilled here) or holds every article.
        await _help_store.upsert_text(
            tenant,
            "help-centre",
            [
                TextRecord(id=slug, text=f"{title}. {body}", metadata={"title": title})
                for slug, title, body in HELP_CENTRE
            ],
        )


async def seed_help_centre(task: rb2.TaskContext) -> None:
    global _help_store
    _help_store = task.runtime.extension_state("vector_store")
    await _ensure_index(rb2.config.default_tenant())
    task.ready()


app.background("seed_help_centre", seed_help_centre)
help_centre_seeded = app.task("seed_help_centre")
```

The agent's tool searches the index. The tenant, the organisation the person belongs to, comes from the turn and never from the model, so one organisation cannot read another's articles.

```python title="server.py"
from rb2.vector_store import TextSearchQuery


@agent.tool_plain
async def search_docs(query: str) -> str:
    """Search the Acme help centre by meaning and return the best matching articles."""
    await help_centre_seeded.wait(timeout=30)  # a turn can arrive before the task has picked up the store
    tenant = rb2.current_context().tenant_id
    await _ensure_index(tenant)
    hits = await _help_store.search_text(tenant, "help-centre", TextSearchQuery(text=query, limit=3))
    return "\n".join(f"- {hit.record.metadata.get('title')}: {hit.record.text}" for hit in hits)
```

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/vector-store-answer.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/vector-store-answer.webp" width="1600" height="950" loading="lazy" alt="The agent calls search_docs and answers how to find invoices, citing the help-centre article."></a><a href="assets/tour/vector-store-console.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/vector-store-console.webp" width="1600" height="950" loading="lazy" alt="The console's Vector store page: the help-centre index with five records and a search form."></a><figcaption>The answer cites its article. Console → <i>Vector store</i> shows the index behind it.</figcaption></figure>

- **In the chat:** nothing of its own. People see the tool you wrote, here the `search_docs` call, and an answer built from what it found.
- **In the console:** the Vector store page. Operators see each index with its record count, browse records and try a search. Those allowed to manage also create and delete indexes and add or delete records.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `store` | `None` | A backend of yours that implements the `VectorStore` protocol. `None` uses the local store in the app's database. |
| `embedding_strategy` | `None` | An object with async `embed_documents(texts)` and `embed_query(text)`. It adds `upsert_text` and `search_text` to the store. Without one you pass vectors yourself. |
| `tenants` | the default tenant | The tenants an operator may open in the console. |

The extension reads no environment variables of its own. The default tenant is `rb2.config.default_tenant()`, which reads `RAGBITS_TENANT_ID`.

## How it works {#how-it-works}

- **Storage.** The local store keeps two tables in the app's database: indexes keyed by tenant and index id, records keyed by tenant, index id and record id. A vector index has a fixed number of dimensions (1 to 16,384) and a metric (`cosine` by default, `dot` or `euclidean`), both set at creation. A vector record is an id, a vector, optional text and metadata. Storing the same id again replaces the whole record.
- **Not part of the turn.** The extension runs no hook and gives the model no tool. Your code calls the store: `runtime.extension_state("vector_store")` off the agent runtime, as the background task above does, or `ExtensionState("vector_store")` from `rb2.ext.http` in a route. Every method takes the tenant first: `indexes`, `create_index`, `delete_index`, `upsert`, `delete_record`, `browse` and `search`.
- **Search.** The local store compares the query with every record, which suits small collections. It returns up to 100 hits, best score first. A `metadata` filter keeps the records whose top-level keys equal the values you give. For large indexes, pass an external backend as `store=`.
- **Embedding.** One strategy serves every index, so an index's dimensions must match the model. Texts are embedded before anything is written: a failed embedding call writes nothing. One `upsert` or `upsert_text` call takes 1 to 100 records.
- **Routes.** Only console routes, under `/api/console/vector-store`, reached through the launcher. There is no route for end users. The console actions are `admin:vector_store:read` (see counts, browse, search) and `admin:vector_store:manage` (create and delete indexes, write records). Text records and text searches from the console answer 422 without an embedding strategy.
- **Erasure.** An index does not belong to a conversation, so deleting a conversation removes nothing. Erasing a tenant removes its indexes and records from the local store. With `store=`, erasure and the client's start and stop are your application's job.
- **Off means off.** Installed but not listed, it serves nothing and `features["vector_store"]` reads `{"enabled": false}`. `RAGBITS_DISABLE_EXTENSIONS=vector_store` removes a configured one at deploy.

## Related {#related}

- [search](ext-search.html): find what was said in earlier conversations. It does not use these indexes.
- [memory](ext-memory.html): facts about one person, kept apart from any index.
- [evaluations](ext-evaluations.html): score whether answers cite a help-centre source.
- [Configure in one place](extensions.html#configure-in-one-place): listing an extension and what an operator can switch.
- Source: [`extensions/rb2-vector-store`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-vector-store), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
