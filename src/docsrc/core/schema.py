"""Initial unified registry schema; no legacy database is opened."""
SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS installation (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    id TEXT NOT NULL UNIQUE,
    library TEXT NOT NULL,
    bound INTEGER NOT NULL DEFAULT 0 CHECK (bound IN (0,1))
);
CREATE TABLE IF NOT EXISTS collections (
    id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    namespace TEXT NOT NULL,
    external_id TEXT NOT NULL,
    UNIQUE (collection, namespace, external_id),
    UNIQUE (collection, id)
);
CREATE TABLE IF NOT EXISTS versions (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id),
    fingerprint TEXT NOT NULL,
    metadata TEXT NOT NULL,
    coverage TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    UNIQUE (source_id, fingerprint)
);
CREATE TABLE IF NOT EXISTS artifacts (
    version_id TEXT NOT NULL REFERENCES versions(id),
    role TEXT NOT NULL,
    name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    PRIMARY KEY (version_id, role, name)
);
CREATE TABLE IF NOT EXISTS requests (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL REFERENCES collections(id),
    id TEXT NOT NULL,
    binding TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','saved','duplicate')),
    version_id TEXT REFERENCES versions(id),
    operation_id TEXT UNIQUE,
    PRIMARY KEY (actor, collection, id),
    CHECK ((status = 'pending' AND version_id IS NULL AND operation_id IS NOT NULL)
           OR (status <> 'pending' AND version_id IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS observations (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL,
    request_id TEXT NOT NULL,
    version_id TEXT NOT NULL REFERENCES versions(id),
    producer TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    detail TEXT NOT NULL,
    PRIMARY KEY (actor, collection, request_id),
    FOREIGN KEY (actor, collection, request_id) REFERENCES requests(actor, collection, id)
);
CREATE TABLE IF NOT EXISTS save_intents (
    id TEXT PRIMARY KEY REFERENCES requests(operation_id),
    plan TEXT NOT NULL
);
"""
