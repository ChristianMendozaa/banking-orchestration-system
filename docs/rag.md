# Retrieval-augmented generation

The knowledge subsystem is governed rather than open-ended. It indexes only registered PDF documents and refuses to answer when retrieval or citation validation fails.

```mermaid
flowchart LR
    Manifest[Versioned manifest] --> Validate[Validate PDF,<br/>metadata, and SHA-256]
    Upload[Manager upload] --> Validate
    Validate --> Extract[Extract text by page]
    Extract --> Chunk[Section-aware token chunks]
    Chunk --> Embed[OpenAI embeddings]
    Embed --> Index[(pgvector HNSW index)]

    Query[Masked query] --> QueryEmbed[Query embedding]
    QueryEmbed --> Retrieve[Cosine retrieval]
    Index --> Retrieve
    Retrieve --> Policy[Active, current,<br/>category, and score filters]
    Policy --> Generate[Structured grounded answer<br/>Claude Haiku 5.5]
    Generate --> Verify{All citations belong to<br/>retrieved evidence?}
    Verify -->|Yes| Answer[Answer and citations]
    Verify -->|No| Human[Human fallback]
    Policy -->|No evidence| Human
```

An automatic response requires all of the following:

1. The request is classified as a general consultation and is not marked for forced human handling.
2. The query has already been masked.
3. Retrieved documents are active, within their review period, category-compatible, and above the configured similarity threshold.
4. The prompt context stays within the configured token budget.
5. The orchestration model (Claude Haiku 5.5) returns a structured response with at least one citation and a `coverage` verdict of `FULL` or `PARTIAL`. A fact the evidence does not mention is never stated as absent ("no se pide depósito"): that part is uncovered and is said to be unconfirmed. `PARTIAL` means the question has several parts and the evidence answers some of them: the answer gives the documented part and says, in one sentence, that an executive confirms the rest. A `PARTIAL` that does not name its gap in `missing` is refused, and `NONE` (including evidence about a neighbouring matter) routes to a person.
6. Every cited chunk belongs to the exact retrieved evidence set.
7. Both renderings — the screen `answer` and the `spoken` one — address the person as *tú*. An answer in *usted* (the corpus's own register) is regenerated once with the reason spelled out, and rejected as `ANSWER_LANGUAGE_REJECTED` if it comes back in *usted* again.

Every retrieval attempt records its outcome, prompt version, retrieved chunk metadata, and an answer hash when applicable. The raw generated answer is not duplicated in the RAG audit record.

The corpus itself is eight manifest-managed PDFs (`backend/doc/rag/`), currently at version
`2026.12.2`. Version `2026.08.2` added the sections the eval runs showed missing (agency hours,
accounts for minors, periodic-payment deposits, among others). `2026.12.1` adds the questions
people ask right after the requirements: "¿Cómo y dónde inicio una solicitud de crédito?" and
"¿Cómo abro una cuenta para recibir mi sueldo?". It also lists the Ventanilla 2 platform desk
in the operating manual. `2026.12.2` adds the opening deposit of each savings account to the
salary-account section. Each regeneration writes a fresh `sha256`, `verified_at`, and
`review_after`. The ingestion CLI verifies the `sha256` before
indexing. `verified_at` is the corpus date (`VIGENTE_DESDE`) and `review_after` falls
`_REVIEW_WINDOW_DAYS` later, both set in `render_operational_documents.py`. The window is 1,300
days for all eight documents (until 2030-06-28), lengthened to cover the prototype's
demonstration and evaluation period. Retrieval discards a document past its `review_after`, and
every bootstrap rewrites that date from the manifest, so extend the window and regenerate rather
than editing the date of a managed document in the database.

Two tests guard what the corpus says. `test_every_declared_section_is_indexed` checks that
every manifest section reaches the index. The chunker now carries the current section across
page breaks; it used to drop a section's text that continued onto the next page.
`test_corpus_never_describes_itself_as_unreal` fails if the generated PDFs or the generating
script call the material fictional, simulated, a test, a demonstration or an example. Retrieved
text is read aloud, so such a sentence would be said to the person at the kiosk word for word.

Managers can list, upload, update, version, download, reindex, and archive knowledge documents. Upload validation covers PDF signature, MIME type, file size, page count, extractable text, category metadata, and HTTP(S) source URLs; stored objects use generated UUID keys instead of user-supplied filenames.

## Knowledge base CLI and worker

Bootstrap consumes exclusively `backend/doc/rag/manifest.json`; documents are never generated at
runtime. The managed PDFs and the manifest are themselves generated: after changing their
sources run `cd backend && uv run python scripts/render_operational_documents.py`.

From `backend/`:

```bash
uv run python -m app.knowledge.cli ingest
uv run python -m app.knowledge.cli status
uv run python -m app.knowledge.cli evaluate
```

`ingest` validates the manifest and content hashes, extracts and chunks PDFs, creates embeddings, updates document versions, and backfills executive-skill embeddings. `status` reports active documents and chunks. `evaluate` runs retrieval cases and verifies that policy-ineligible requests are not answered automatically.

The management API under `/api/v1/management/knowledge/documents` queues indexing jobs;
`python -m app.knowledge.worker` claims them with locking, retries recoverable failures,
and keeps the previously active document when a reindex fails. ClamAV scans every upload
before storage. The upload gate lives in `app/knowledge/uploads.py`.
