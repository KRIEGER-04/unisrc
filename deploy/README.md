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

Initially biology and finance can share a Docsrc installation and subscribe independent backends to their authorized collections. Later deploy a separate Docsrc installation on each host; use the planned explicit verified collection bundle transfer to a fresh same-schema registry and managed library. Preserve collection/source/version/event IDs and state, pause work and fence the old authority before resuming at the new host, reprovision secrets and update only the migrated destination profile in each client. Do not manually copy active SQLite/WAL files or filter only the sources table. Use the offline transfer commands below. Multi-destination client profiles remain an implementation target; see [Design §6](../docs/DESIGN.md#6-collection-export-and-optional-delivery).

### Transfer procedure

Move a single collection to a fresh installation while keeping all other collections on the original host. This is a private same-schema transfer, not a corpus export, live replica, or legacy database migration. Stop the source service, pause the selected collection's connectors and settle unfinished saves/reviews/deletions/batches. Ordinary collection selection (explicit flag, cwd or sole collection) still applies.

```sh
# Source host (choose the actual installation and collection)
umask 077
docsrc --collection biology transfer plan
docsrc --collection biology transfer export /private/biology-bundle --confirm SNAPSHOT_DIGEST
# Copy the private bundle to the destination host using a trusted channel.
docsrc transfer import /private/biology-bundle /private/biology-instance > handoff.json
# Return handoff.json to the source and commit there:
docsrc --collection biology transfer commit handoff.json > approval.json
# Return approval.json securely to the destination:
docsrc --installation /private/biology-instance/state transfer activate approval.json
```

Replace SNAPSHOT_DIGEST with the digest from the successful plan. Import creates `state/` and `library/` beneath a new target directory and rebuilds the search index. It stays read-only until activation; the source remains read-only after commit. The new installation has a single collection, so routine commands do not require a collection flag. Choose an explicit installation path if it is not the default. Reissue owner/capture credentials and explicitly resume connectors as desired. Historical capture principals can be reissued on the activated target with `auth create --role capture --label LABEL --rebind-principal capture-OLD_CREDENTIAL_ID` if they have a retained receipt in that collection. New tokens only; old credentials do not travel. Reconcile uncertain client requests before moving and explicitly change their destination; automated client migration is not yet implemented.

A failed export leaves the source frozen. Use `status` to find the transfer ID; retry into a new bundle directory or run `transfer abort --confirm TRANSFER_ID` on the source before commit. A committed source cannot be aborted; replay commit with the same handoff if its response was lost. Source retirement never deletes files. The handoff/approval and bundle are trusted private operator artifacts, not an authenticated remote protocol; keep approval secrets out of Git and logs. Do not clone an activated installation or manually edit receipts to bypass the single-authority protocol. Pending connector batches and unresolved writes must settle before this initial transfer slice; no live migration or rollback after cutover. A later move back uses another verified transfer.

## Maintenance

`docsrc status` and `docsrc doctor` check library/registry health, permissions, SQLite capabilities, free storage and optional extraction dependencies. Quiesce the installation for a verified coordinated backup using `docsrc backup BACKUP`; restore into a fresh target with `docsrc restore BACKUP --installation NEW_ROOT`. Reprovision secrets separately and keep external collection and delivery paused until reviewed. See the [design](../docs/DESIGN.md) for recovery and deletion guarantees.

These CLI examples describe the target behavior, not commands guaranteed to work before the corresponding implementation gates pass.

### Trusted access and remote capture destinations (U5c)

- `docsrc serve` starts localhost without credentials. `docsrc serve --auth required` enables tokens even on localhost.
- `docsrc serve --lan 192.168.1.50` requires credentials by default; add `--auth trusted` to explicitly permit credential-free access on the trusted private LAN. Anyone able to reach that listener then has full owner access through its dashboard. HTTP is unencrypted; never expose the port publicly.
- In Firefox Settings create a named profile, set the exact local/LAN server, grant the host and opt in to HTTP. Leave collection blank if only one is authorized. Leave token blank for trusted access; otherwise enter a collection capture token. Switch profiles in the popup. Reconcile pending requests before changing their destination.
- Remote CLI capture profiles live privately on the client; no local registry is required. Configure with `docsrc destinations connect local http://127.0.0.1:8765` (singleton auto-selected) or `docsrc --collection biology destinations connect biology http://192.168.1.50:8765 --allow-lan`. For token mode, supply `--token-env DOCSRC_BIOLOGY_TOKEN` and set that environment variable privately. The token itself is not saved. Use `docsrc --destination biology save --bookmark https://example.org/paper`, `stage URL`, or `save --profile image FILE.png` (one JPEG/PNG). Use `capture-status UUID`, `retry-remote`, or `discard-remote --confirm UUID` with the same `--destination`. `destinations list` shows pending request IDs, not payloads. To change the host after migration, reconcile pending work and explicitly use `destinations connect NAME ORIGIN --replace` with the required collection/auth options. No local fallback, arbitrary remote files or owner commands via capture profiles.

### Consumer subscriptions (U5d)

Create an independent consumer for the authorized collection: `docsrc --collection biology consumers create etiograph --backfill current` (or `from_now`). It starts paused. Use `consumers list` and `consumers resume SUBSCRIPTION_ID --revision 1`, or the Consumers dashboard page. On required-auth listeners issue an independent token with `consumers token SUBSCRIPTION_ID`; trusted localhost/LAN needs none. Use the [delivery API contract](../docs/DELIVERY.md) for consumer pulls, artifact verification, ACKs and withdrawal/delete notices. Each accepted version commits its delivery event with Save, and consumer availability never blocks saving. Pause subscriptions before collection transfer; event identities and ACKs travel, credentials do not. Consumer-owned copies are not remotely erased. Etiograph receiver qualification is the next integration gate.
