# Docsrc

A lightweight document acquisition and library application for personal use and optional downstream consumers.

- One CLI for retrieval, saving, staging, review, deletion, search, export and configuration.
- One SQLite registry and one canonical Markdown library with original files and attachments.
- Optional HTTP service and dashboard; configure automatic source collection and independent consumer delivery when needed.
- Source connectors return documents or acquisition requests through a common typed contract. Obsidian is an optional editor, not a runtime dependency.

## Specification and implementation

[Technical design](docs/DESIGN.md) · [Acquisition profiles](docs/ACQUISITION.md) · [Connector contract](docs/CONNECTORS.md) · [Implementation plan](docs/IMPLEMENTATION.md) · [Installation target](deploy/README.md)

Implementation is in development.

### Currently available (U1/U2 foundation)

Install with `pip install -e .` (Python 3.12+). The unified CLI now supports a private installation, saving UTF-8 Markdown/text, PDF text layers, WebVTT, supplied HTML, public websites and explicit bookmarks, deterministic local batches, verified Markdown reads, and registry status:

```sh
docsrc --installation /path/to/private-state init --library /path/to/library
docsrc --installation /path/to/private-state save note.md
docsrc --installation /path/to/private-state save ./documents --tag research
docsrc --installation /path/to/private-state save https://example.org/article
docsrc --installation /path/to/private-state save https://example.org/ --bookmark
docsrc --installation /path/to/private-state library list
docsrc --installation /path/to/private-state library search "research" --tag science
docsrc --installation /path/to/private-state library show SOURCE_ID
docsrc --installation /path/to/private-state library versions SOURCE_ID
docsrc --installation /path/to/private-state library show SOURCE_ID --version VERSION_ID
docsrc --installation /path/to/private-state status
```

The core retains exact previous revisions when the same verified source changes, and replays old requests against their historical manifests. Shared original/attachment bytes are scoped to collections. An owner can attest a verified identity alias with `library alias SOURCE_ID NAMESPACE EXTERNAL_ID --evidence ...`; the original conservative tweet screenshot/URL matcher is integrated; other provider reconciliation remains outstanding. PDF, web and tweet representations currently declare partial coverage. X/Twitter status URLs use the extracted native thread/media fetcher and deduplicate by status ID for identical options; use --reprocess to refresh. EPUB, MOBI/AZW3, DOCX and structured PDF use the extracted original conversion algorithms. Use --profile book for PDF books, --preserve-layout/--page-markers for PDFs, --sections for derived Markdown, and inspect to examine source structure without saving. Pandoc, Poppler, MuPDF (outline detection), and Calibre (MOBI/AZW3) are optional capability dependencies. Local image OCR and semantic screenshot/clipping acquisition are available. `--profile tweet-screenshot` or `--profile clipping` requires an explicit `--vision-model provider/model` and an operator-configured `OPENROUTER_API_KEY`; one hosted call per image, no automatic hosted processing. The same request ID replays prepared outputs without another call. An uncertain hosted attempt without a prepared result requires a new request ID to authorize another call. YouTube uses the original caption-only yt-dlp pipeline (creator before automatic; `--language en` by default). `--caption-file FILE --caption-kind creator --language en` supplies a WebVTT track for one YouTube URL without retrieval. Explicit `--profile audio` / `--profile video` uses the original MLX Whisper invocation and local FFmpeg decoding; install the optional native tools and set `DOCSRC_WHISPER_MODEL` to a preinstalled absolute model directory (optional `DOCSRC_WHISPER_MODEL_ID` label). `--language`, `--transcription-model` and `--continuous-context` select the processor options; auto language and independent windows are defaults. Input files remain subject to the existing 25 MiB artifact limit and a one-hour decoded audio budget. No automatic model downloads, hosted transcription, or YouTube audio fallback. Manual PubMed/DOI, RSS/Atom, Reddit and podcast feed/episode acquisition are available. `docsrc save pmid:12345`, `docsrc save doi:10.1234/example`, `docsrc save FEED_URL --profile feed`, and `docsrc save FEED_URL --profile podcast --episode GUID --podcast-transcript` use the common registry. `--record-file FILE` supplies an authorized provider response without retrieving it; `--transcript-file FILE` supplies a podcast text or WebVTT transcript. Reddit public JSON is subject to provider access restrictions; access denial fails closed. Feed responses and DOI lookup responses are retained as observation evidence without versioning unchanged items. Existing Crossref-only and later PubMed sources are not automatically merged. Current-version keyword search (SQLite FTS5), exact author/year and nested tag filters, metadata-only corrections, vocabulary-based path tags, and corpus/timeline exports are available. `library reconcile` verifies current Markdown and rebuilds the index without OCR, transcription or network access; it reports edited/missing notes without overwriting them. `library metadata SOURCE_ID --version VERSION_ID --tag TAG --author NAME` explicitly corrects metadata through normal version history (supplied tag/author lists replace existing lists); stale versions are refused. `library tag-vocabulary --add history/ww1` configures approved path tags; `save DIRECTORY --tags-from-path` matches only that vocabulary, with selected-root-relative input paths retained privately. `export --author NAME --timeline`, `export --query WORDS --tokens N`, and `export --checkpoint NAME` reuse the original lexical ranking, rendering and output budgeting; `--new-since NAME --checkpoint NAME` advances the same selection after output succeeds. Exports are textual corpus Markdown, not self-contained asset bundles; managed note-relative links refer to the source note. Private staging and explicit review are available: `docsrc stage INPUT` stores supplied evidence without retrieval or library writes; `docsrc review list` and `docsrc review show ID` inspect candidates. `docsrc review acquire ID --revision N` freezes acquired output for review (explicit `--allow-hosted-vision` is additionally required for a configured hosted vision request). Promote only a reviewed ready representation with `docsrc review promote ID --revision N`. Filter/restore/discard and refresh use the same revision fence; bulk actions accept explicit ID:REVISION pairs. Use `--request-id` for replay; resume interrupted promotion with the original action ID and expected revision. `review capacity` and `review limits` expose quotas/backpressure. Discard erases private payloads, retaining minimal replay state; no automatic expiry. Multi-output candidates are reviewed as a group. `docsrc withdraw SOURCE_ID --version VERSION_ID` fences normal reads and exports without deleting bytes; `library withdrawn` lists retained IDs. `docsrc delete SOURCE_ID --plan` reports an exact read-only ownership plan and digest; `docsrc delete SOURCE_ID --confirm DIGEST` applies only that unchanged, unblocked plan. Resume interrupted deletion with the same digest. Exclusive files and linked single-source staged payloads are removed; shared/untracked/external files are preserved. Mixed candidates must be resolved explicitly. Deletion blocks automatic readmission of known identities and cached requests. An owner may explicitly readmit one known identity with `save INPUT --resave-deleted SOURCE_ID --request-id NEW_ID`; this creates a fresh source and never revives old receipts or versions. Multi-output re-save and other suppressed aliases require separate reconciliation. Local deletion does not erase backups, sync peers, SSD/WAL remnants or downstream copies. The first U4 service slice is available. `docsrc auth create --role owner --label dashboard` issues a one-time-displayed owner token; `docsrc auth create --role capture --label firefox` issues an independent capture-only token. `docsrc serve --port 8765` serves the owner dashboard at `http://127.0.0.1:8765/` and the v2 capture API. While serving, ordinary local CLI commands use the authenticated private Unix socket; they never open a competing writer or fall back after an uncertain service response. `auth list` omits secrets and `auth revoke ID` disables a credential and its sessions. Browser sessions expire after 15 minutes; owner writes require same-origin CSRF protection. Capture-only credentials submit or check their own receipts, not read library or review content. The HTTP adapter accepts one URL, bookmark, supplied text/snapshot or JPEG/PNG image (up to 8 MiB) per capture, never arbitrary server paths. It uses the original acquisition and registry lifecycle; observation-only evidence does not change single-input cache keys, although different tags/options still can. Supplied browser snapshots have scoped content identities and never replace more complete native provider records automatically. The dashboard supports capture, staging, library/version previews and downloads, withdrawal/deletion planning, and basic health/settings. Recurring polling, consumer delivery, trusted remote HTTPS, full settings and real Firefox-extension commissioning remain outstanding. Use --profile to select an implemented profile and --reprocess to bypass the unchanged-local-input cache. The database schema targets fresh installations only; no legacy compatibility or migration path is included. Do not point development tests at a production library.

### Intended workflow

 The acquisition modules and their tests are in tools/ and tests/; service assets and the browser client are in src/docsrc/server/static/ and clients/firefox/. The intended workflow is:

```sh
docsrc init
docsrc save URL
docsrc save book.epub
docsrc save ./screenshots --profile tweet-screenshot
docsrc stage URL
docsrc review list
docsrc library list
docsrc auth create --role owner --label dashboard
docsrc serve
```

The CLI works without a persistent process. Starting the service makes the same library available through the authenticated local API and dashboard; recurring connectors are integrated in U5. No external database or container runtime is required.

Docsrc manages general documents, not clinical records, domain datasets, scientific interpretation or financial analysis.
