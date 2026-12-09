# Docsrc

A lightweight document acquisition and library application for personal use and optional downstream consumers.

- One CLI for retrieval, saving, staging, review, deletion, search, export and configuration.
- One SQLite registry and one canonical Markdown library with original files and attachments.
- Optional HTTP service and dashboard; configure automatic source collection and independent consumer delivery when needed.
- Source connectors return documents or acquisition requests through a common typed contract. Obsidian is an optional editor, not a runtime dependency.

## Specification and implementation

[Technical design](docs/DESIGN.md) · [Acquisition profiles](docs/ACQUISITION.md) · [Connector contract](docs/CONNECTORS.md) · [Implementation plan](docs/IMPLEMENTATION.md) · [Installation target](deploy/README.md)

Implementation is in development.

### Currently available (first U1/U2 slice)

Install with `pip install -e .` (Python 3.12+). The unified CLI now supports a private installation, saving supplied UTF-8 Markdown/text and explicit bookmarks, verified Markdown reads, and registry status:

```sh
docsrc --installation /path/to/private-state init --library /path/to/library
docsrc --installation /path/to/private-state save note.md
docsrc --installation /path/to/private-state save https://example.org/ --bookmark
docsrc --installation /path/to/private-state library list
docsrc --installation /path/to/private-state library show SOURCE_ID
docsrc --installation /path/to/private-state status
```

The first slice registers initial versions and exact duplicate/replayed saves. Changed revisions fail closed pending version replacement; other acquisition profiles, staging, service and delivery are not wired into this CLI yet. Do not point it at an existing production library for development tests.

### Intended workflow

 The acquisition modules and their tests are in tools/ and tests/; service assets and the browser client are in src/docsrc/server/static/ and clients/firefox/. The intended workflow is:

```sh
docsrc init
docsrc save URL
docsrc save book.epub
docsrc save ./screenshots --profile tweet-screenshot
docsrc save URL --remote prod
docsrc stage URL
docsrc review
docsrc library list
docsrc serve
```

The CLI works without a persistent process. Starting the service makes the same library available through the API and dashboard and runs configured connectors. No external database or container runtime is required.

Docsrc manages general documents, not clinical records, domain datasets, scientific interpretation or financial analysis.
