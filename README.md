# src

Standalone command-line tool for ingesting, browsing and exporting an Obsidian reference library. Install Python 3.12 and put this checkout's tools directory on PATH. Keep the executable, its companion module and aliases together.

    git clone https://github.com/OpenZLC/src.git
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

Extracted from OpenZLC/etiograph commit db1041b2c986ea151f679b4cc1bb01f1dbb2e25d, paths tools/ and tests/test_sources.py, including the owner's original ingest-source and export-author. The new machine capabilities command is read-only. The upstream checkout carries no standalone redistribution license. Preserve authorship and verify rights before redistribution.
