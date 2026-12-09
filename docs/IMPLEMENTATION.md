# Implementation plan

Implement Docsrc as one Python application, starting with an empty installation. [Design](DESIGN.md) and [connector contract](CONNECTORS.md) are the requirements. Use straightforward typed interfaces, SQLite from the standard library, an ordinary Markdown directory, an optional HTTP service and one scheduler.

## Order of work

1. **Core and packaging (U1).** Establish the docsrc package and CLI. Organize retrieval, parsing, normalization, source identity and export functions into modules. Implement the complete [acquisition capability matrix](ACQUISITION.md), including automatic URL/format dispatch, explicit screenshot/clipping/book profiles, recursive directory batches, EPUB/MOBI/AZW3 and structured PDF conversion, document ingestion, audio/video transcription, subtitles and image OCR. Define validated acquisition requests, finalized document packets, artifacts and typed command results. Extract and reuse existing acquisition, extraction, normalization, identity and export functions from `tools/_docsrc.py` and its supporting modules; preserve established behavior and regression fixtures. Do not reimplement working functionality. Separate the existing acquisition algorithms from their old persistence and CLI boundaries.
2. **Registry and filesystem (U2).** Implement the shared SQLite registry and managed library with short transactions, durable file intents, deduplication, versioning, ownership and exact-byte verification. Complete direct CLI initialization, save (single and batch), inspect, library search and export. Test canonical screenshot identity across overlapping evidence and URL captures, chapter/section ownership, reprocessing and cheap metadata reconciliation. Choose simple defaults that require no setup beyond initialization.
3. **Admission and deletion (U3).** Implement generic staging, review, promotion, filtering, discard and safe deletion. Exercise replay, edited/missing/shared files, recovery, quotas and suppression.
4. **Service and dashboard (U4).** Expose the core commands through authenticated HTTP. Implement the owner dashboard with Capture, Staging, Library, Connectors, Settings, Overview and Operations. Verify identical behavior with or without the server and no competing writers. Implement remote URL submission and a bounded single-image HTTP capture endpoint with private server-side input storage, shared-core parsing, durable request identity, retry and scope checks. Generalized remote file/directory transfer is post-MVP.
5. **Connectors and consumers (U5).** Configure and run a single scheduler, RSS and PubMed adapters, per-item policy and deferred acquisition. Add optional scoped delivery with durable events and independent acknowledgments. Verify the contract with Etiograph and a second independent fixture consumer; update their integration code to use Docsrc.
6. **Installation and client (U6).** Provide native installation, optional supervision, coordinated backup/restore, persistent Firefox packaging and restart-safe retry, and an actual browser integration test.

## Current working tree

Acquisition functions and their fixture tests, dashboard assets, Firefox client and contract fixtures are implementation inputs. The shared command handlers and final HTTP contract must be wired to the SQLite core before the dashboard or browser client is an integrated service. The browser client's own tests use a fixture server.

### Implemented U1/U2 slices

- Installable `docsrc` CLI: init, single local UTF-8 Markdown/text save, explicit bookmark, list/show, status.
- Scoped typed intake and receipt; one private SQLite WAL registry with foreign keys, writer lock, library binding, source/version/artifact records, observations and durable save intents.
- Exact original/managed Markdown verification, request replay/conflict, duplicate saves, interrupted publication recovery and refusal to overwrite changed or symlinked content.
- Verified source revision replacement at a stable current note path, independent exact history beside the current note (preserving relative asset references), replay of historical versions without rolling back current state, and durable recovery across displacement/publication/registration. The writer lock governs Docsrc processes; external editors are not coordinated writers. Changed bytes are refused or preserved for reconciliation.
- Explicit owner-attested identity aliases with collision/scope checks and per-observation original identity; no automated fuzzy merges. Collection-scoped content-addressed assets with ownership by version manifest references. Deletion and cleanup of unreferenced assets remain U3 work.
- Acquisition requests now accept validated URL or supplied bytes, with profile/tags/reprocess options. The shared intake reserves durable request identity before extraction, replays completed requests without retrieval, caches exact local inputs and uses the existing save command. Local batches enumerate only selected roots and report per-item outcomes.
- Implemented plain text/Markdown, WebVTT timed cues, bounded PDF text-layer extraction (partial coverage), public web HTML/text/PDF retrieval with bounded redirects and supplied HTML. Specialized provider URLs and unsupported formats fail explicitly. No live provider tests or automatic paid processing.
- Native PDF page/reflow/rendering helpers, WebVTT cue/prose conversion (including rolling-caption deduplication), and inert HTML extraction now live in shared acquisition modules extracted from the original tools. Both existing regression inputs and the unified producers use those functions; no parallel parser implementations. Continue extracting the original ebook/PDF structure, screenshot, media, identity and export functions rather than rewriting them.
- Disposable real-SQLite and CLI tests. Neither U1 nor U2 is closed: remaining specialized profiles, structured book/document extraction, multi-packet results, vocabulary-based path tags, automatic screenshot/URL identity reconciliation, section ownership, metadata reconciliation, search/export, and recovery/maintenance completeness are outstanding. The remaining original tool functions are extraction sources and regression inputs; the unified core does not invoke their legacy persistence or CLI.
- Fresh installations only. No database migration, legacy compatibility or conversion code; any later one-off migration of the separate old database is explicitly out of scope.

## Acceptance

All U1–U6 gates in the design are open until implementation and verification. Test incrementally against fresh disposable databases and library directories, real SQLite, synthetic provider fixtures, CLI, HTTP, Chromium and independent consumers. No additional infrastructure is needed for a normal installation.

Default to the smallest implementation that satisfies the design. Use sensible defaults rather than introducing configuration knobs without a concrete use case. Ask the operator only when a consequential product or data-handling choice cannot be inferred. Do not introduce alternate database engines, parallel lifecycle implementations, or unused compatibility machinery.

Record actual passing tests and any limitations as each phase is completed. Deployment and real provider commissioning require separate operator authorization.
