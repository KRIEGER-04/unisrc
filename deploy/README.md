# Installation and operation target

This guide specifies the intended installation experience; implementation and acceptance are tracked in [the implementation plan](../docs/IMPLEMENTATION.md).

## Defaults

Install the Python package with its locked dependencies. SQLite is included with Python. Optional extraction tools are installed only for selected capabilities. No separate database, container runtime or persistent process is needed.

`docsrc init` creates a private state directory in the platform-appropriate application state location, a SQLite registry and a Markdown library at `~/Documents/Docsrc` by default. The user may select another root using `--library`, including their Obsidian vault. Explicit installation paths support multiple independent libraries. Use one default collection (`reference`); create additional domain collections as needed in the same SQLite registry. No connectors or consumers enabled initially.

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

`docsrc serve` starts the HTTP API and dashboard, defaulting to loopback and port 8765. The dashboard configures connectors, intervals, per-item admission, review, saved history, consumer subscriptions and operational state. Continuous polling and delivery occur only for explicitly enabled instances/subscriptions.

Local CLI commands route to the active service for the same installation. For trusted LAN access, explicitly select the server's private IPv4 interface, for example `docsrc serve --lan 192.168.1.50 --port 8765`, and connect to that HTTP address with a scoped credential. Loopback remains the default. LAN HTTP is unencrypted; use only a trusted network, with no public port forwarding. There is no mandatory domain or certificate setup. Named remote CLI profiles are not yet implemented. For screenshots, the HTTP capture API or dashboard accepts one JPEG/PNG or other supported image per request and processes it on the server. Local directory processing remains a CLI capability. Generalized remote CLI file/directory uploads are post-MVP. See the [acquisition specification](../docs/ACQUISITION.md). A standard operating-system service manager is optional for continuous operation. Use one writer authority and local filesystem storage; do not share the active SQLite database through a network mount or sync directory.

## Collection placement and transfer

Initially biology and finance can share a Docsrc installation and subscribe independent backends to their authorized collections. Later deploy a separate Docsrc installation on each host; use the planned explicit verified collection bundle transfer to a fresh same-schema registry and managed library. Preserve collection/source/version/event IDs and state, pause work and fence the old authority before resuming at the new host, reprovision secrets and update only the migrated destination profile in each client. Do not manually copy active SQLite/WAL files or filter only the sources table. Transfer and multi-destination client commands remain implementation targets; see [Design §6](../docs/DESIGN.md#6-collection-export-and-optional-delivery).

## Maintenance

`docsrc status` and `docsrc doctor` check library/registry health, permissions, SQLite capabilities, free storage and optional extraction dependencies. Quiesce the installation for a verified coordinated backup using `docsrc backup BACKUP`; restore into a fresh target with `docsrc restore BACKUP --installation NEW_ROOT`. Reprovision secrets separately and keep external collection and delivery paused until reviewed. See the [design](../docs/DESIGN.md) for recovery and deletion guarantees.

These CLI examples describe the target behavior, not commands guaranteed to work before the corresponding implementation gates pass.
