# Docsrc for Firefox

The browser extension is a client of Docsrc's capture API, not a separate library or acquisition service. See the [product design](../../docs/DESIGN.md) and [implementation plan](../../docs/IMPLEMENTATION.md).

## Target behavior

Connect to an authenticated localhost or trusted private LAN Docsrc service using a dedicated capture-scoped credential. Enter its literal local address (for example, http://127.0.0.1:8765 or http://192.168.1.50:8765), enable explicit local HTTP consent, and grant only that host. No domain or certificate is needed. LAN HTTP is unencrypted; do not use public Wi-Fi or expose the port externally. Submit a URL for retrieval, bookmark, selected text, visible page snapshot or a supplied single supported image. Choose the authorized collection and Save or Stage. Optional private capture reasons, confidence and tags remain distinct from source content.

Display a receipt with truthful staged, queued, saved, partial or failed status. A capture-only credential must not grant review, library administration, connector configuration or consumer access. No embedded source instructions may execute. Use minimal browser permissions and bounded extraction.

Persist exact serialized pending requests and stable request IDs in a private bounded retry outbox across browser restarts; never persist bearer credentials inside request envelopes. Retry only after authentication and preserve uncertain outcomes until reconciled or explicitly discarded.

## Distribution and verification

Use a stable extension ID and a reproducible build. Provide persistent installation/signing instructions and a disposable browser fixture for authenticated capture, selection, review, replay after a lost response and restart, permissions and status display. Final server endpoints and client tests follow the shared Docsrc contract.

The final integration and packaging are tracked by U4 and U6.
