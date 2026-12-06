# src

Standalone command-line tool for ingesting, browsing and exporting an Obsidian reference library. Install Python 3.12 and put this checkout's tools directory on PATH. Keep the executable, its companion modules and aliases together.

    git clone git@github-krieger:KRIEGER-04/unisrc.git src
    export PATH="$PWD/src/tools:$PATH"
    src machine capabilities

Try a disposable vault on Linux or macOS.

    demo=$(mktemp -d)
    mkdir -p "$demo/vault/.obsidian"
    printf 'Example reference\n' > "$demo/example.txt"
    (cd "$demo/vault" && src document "$demo/example.txt")
    ls "$demo/vault/reference/documents"

For machine ingestion run from the intended vault root. The backend exchanges IngestResult/v1 receipts. The native ledger, receipts, locks and exact snapshots live under reference/.ingest. Keep that directory local to the writer. Manual PDF, tweet archive, transcript, author export and other existing commands retain their native dependencies. Automated capture currently accepts local UTF-8 text. Provider credentials and optional media tools are configured separately by the operator. No server is required.

Run the regression suite with python3 -m unittest discover -s tests -v. Shells can reserve “source” as a builtin. Use src or an absolute path to a legacy alias.

## Provenance and changes

Extracted from KRIEGER-04/etiograph commit db1041b2c986ea151f679b4cc1bb01f1dbb2e25d, paths tools/ and tests/test_sources.py, including the owner's original ingest-source and export-author. The new machine capabilities command is read-only. The upstream checkout carries no standalone redistribution license. Preserve authorship and verify rights before redistribution.

### Capture supplied media with an exact receipt

From the vault root run `/absolute/path/to/tools/src machine capabilities`.
The original text command still emits IngestResult/v1. The offline bundle
command emits IngestResult/v2. Keep the complete tools directory together.

    src machine bundle --vault-id scratch --policy-ref private --request-id first -- /absolute/path/to/descriptor.json

For a PDF with two attachments, place this descriptor beside all three files.

    {"profile":"document","source_id":"paper-7","source":"paper.pdf","attachments":["figure.png","appendix.txt"]}

Profiles include document (TXT, Markdown, PDF), tweet (authorized Markdown with
a matching post ID), youtube (VTT plus language and caption_source), article
(supplied text/Markdown plus canonical source_url and timezone-aware captured_at),
image (PNG/JPEG with optional local Tesseract) and audio (WAV with optional supplied
transcript). YouTube IDs are the original 11-character video ID. Caption sources
are creator, automatic or transcription. The offline bundle command consumes supplied files. A tweet archive and OCR text are partial.
Use native manual commands for already-authorized captures. A retry with identical
inputs and request ID returns the immutable receipt. A changed observation needs
a new request ID and preserves the stable source_id. The bundle limit is 24 MiB
of supplied bytes across up to seven files, with 16 MiB per file. The normalized
note and original attachments remain separately addressable.


The machine interface can archive a supplied web observation with its paired server response and reports exact artifact hashes. Browser text, raw HTML, PDF, focal post responses and WebVTT use separate artifacts. `src machine receipt` reopens a rich receipt and `src machine document-receipt` checks a legacy document receipt. Both bind the vault, request and policy IDs. The read-only `provider-plan` and `web-check` subcommands resolve and check supported public-provider inputs for an authorized caller. Manual commands continue to work in an independent clone.

For online capture, `src machine provider-fetch` shares the CLI tweet fetcher and YouTube subtitle downloader. It returns a local observation for a subsequent bundle commit. Website notes live in `reference/websites`, tweets in `reference/tweets/posts` and YouTube transcripts in `reference/transcripts/youtube`. An explicit text selection stays the body of its note. Source URLs, retrieval outcomes and asset paths are in YAML frontmatter.


Browser and CLI tweet saves share the same vault index. The status ID selects one note under `reference/tweets/posts`, including across X and Twitter URL variants. The default note contains the post or thread, media embeds, and a clickable **View source** footer. Both entry points use the vault's tweet plugin preferences. With the defaults, image and video files are archived in `reference/tweets/assets`. A failed download leaves the remote link and adds a warning to the note.

Each capture keeps its exact provider observation. Saving an unchanged status reuses the canonical note. A later capture can fill in missing media. Existing user-edited notes keep their text, and existing duplicate paths remain available to preserve links.

YouTube transcript notes require a retrieved caption track with readable, timed text. An explicitly saved video bookmark or browser excerpt belongs under `reference/websites/`.
