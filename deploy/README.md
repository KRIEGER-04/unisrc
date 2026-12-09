# Installation and operation target

This guide specifies the intended installation experience; implementation and acceptance are tracked in [the implementation plan](../docs/IMPLEMENTATION.md).

## Defaults

Install the Python package with its locked dependencies. SQLite is included with Python. Optional extraction tools are installed only for selected capabilities. No separate database, container runtime or persistent process is needed.

`docsrc init` creates a private state directory in the platform-appropriate application state location, a SQLite registry and a Markdown library at `~/Documents/Docsrc` by default. The user may select another root using `--library`, including their Obsidian vault. Explicit installation paths support multiple independent libraries. Use one default collection; no connectors or consumers enabled initially.

## Use locally

```sh
docsrc init
docsrc save URL
docsrc save /path/to/document.pdf
docsrc save /path/to/books --profile book
docsrc save /path/to/screenshots --profile tweet-screenshot
docsrc stage URL
docsrc review
docsrc library list
docsrc export ...
```

The CLI opens the shared core directly when no service is running and exits after its operation. No idle scheduler or HTTP listener is necessary.

## Use as a service

`docsrc serve` starts the HTTP API and dashboard, defaulting to loopback and port 8000. The dashboard configures connectors, intervals, per-item admission, review, saved history, consumer subscriptions and operational state. Continuous polling and delivery occur only for explicitly enabled instances/subscriptions.

Local CLI commands route to the active service for the same installation. For remote access, configure trusted HTTPS, private network access and scoped authentication. Configure a named remote profile (for example prod), then use `docsrc save URL --remote prod`. For screenshots, the HTTP capture API or dashboard accepts one JPEG/PNG or other supported image per request and processes it on the server. Local directory processing remains a CLI capability. Generalized remote CLI file/directory uploads are post-MVP. See the [acquisition specification](../docs/ACQUISITION.md). A standard operating-system service manager is optional for continuous operation. Use one writer authority and local filesystem storage; do not share the active SQLite database through a network mount or sync directory.

## Maintenance

`docsrc status` and `docsrc doctor` check library/registry health, permissions, SQLite capabilities, free storage and optional extraction dependencies. Quiesce the installation for a verified coordinated backup using `docsrc backup BACKUP`; restore into a fresh target with `docsrc restore BACKUP --installation NEW_ROOT`. Reprovision secrets separately and keep external collection and delivery paused until reviewed. See the [design](../docs/DESIGN.md) for recovery and deletion guarantees.

These CLI examples describe the target behavior, not commands guaranteed to work before the corresponding implementation gates pass.
