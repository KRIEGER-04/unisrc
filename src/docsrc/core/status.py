"""Read-only installation health for local and service adapters."""
from __future__ import annotations

from .commands import Actor
from .library import Library
from .staging import Staging


def status(library: Library, actor: Actor) -> dict:
    actor.require("reference",save=True)
    if not actor.can_review or not actor.can_manage_identity:
        raise ValueError("installation status requires owner access")
    installation,db=library.installation,library.db
    pending = db.execute("SELECT count(*) FROM save_intents").fetchone()[0]
    deletions = db.execute("SELECT count(*) FROM deletion_operations WHERE status='pending'").fetchone()[0]
    cleanup = db.execute("SELECT count(*) FROM requests WHERE status IN ('saved','duplicate') AND operation_id IS NOT NULL").fetchone()[0]
    groups = db.execute("SELECT count(*) FROM acquisition_groups WHERE completed_at IS NULL").fetchone()[0]
    uncertain_vision = db.execute(
        """SELECT count(*) FROM acquisition_requests a WHERE a.vision_attempted=1
           AND NOT EXISTS (SELECT 1 FROM acquisition_groups g
           WHERE (g.actor,g.collection,g.id)=(a.actor,a.collection,a.id))"""
    ).fetchone()[0]
    return {"installation_id": installation.id, "library": str(installation.library),
          "sources": db.execute("SELECT count(*) FROM sources WHERE visibility='active'").fetchone()[0],
          "withdrawn_sources": db.execute("SELECT count(*) FROM sources WHERE visibility='withdrawn'").fetchone()[0],
          "pending_deletions": deletions,
          "versions": db.execute("SELECT count(*) FROM versions").fetchone()[0],
          "pending_saves": pending, "pending_save_cleanup": cleanup, "pending_acquisition_groups": groups,
          "uncertain_vision_attempts": uncertain_vision,
          "connectors": db.execute("SELECT count(*) FROM connector_instances").fetchone()[0],
          "enabled_connectors": db.execute("SELECT count(*) FROM connector_instances WHERE enabled=1").fetchone()[0],
          "pending_connector_batches": db.execute("SELECT count(*) FROM connector_batches").fetchone()[0],
          "staging": Staging(library).capacity(actor),
          "pending_stage_payload_cleanup": db.execute("SELECT count(*) FROM stage_payloads WHERE status IN ('writing','cleanup')").fetchone()[0],
          "pending_reviews": db.execute("SELECT count(*) FROM review_requests WHERE status='pending'").fetchone()[0],
          "recovery_required": pending + cleanup + groups + deletions > 0 or bool(db.execute("SELECT 1 FROM connector_batches LIMIT 1").fetchone()) or bool(db.execute("SELECT 1 FROM review_requests WHERE status='pending' LIMIT 1").fetchone()) or bool(db.execute("SELECT 1 FROM stage_payloads WHERE status IN ('writing','cleanup') LIMIT 1").fetchone())}


def operations(library: Library, actor: Actor) -> dict:
    """Bounded summaries of durable work; never expose prepared payloads."""
    health=status(library,actor)
    db=library.db
    collection="reference"
    queries={
        "connectors": """SELECT i.id,i.enabled,r.due_at,r.last_attempt,r.last_success,r.lease_until,r.failure_count,r.coverage,r.error_code FROM connector_instances i JOIN connector_runtime r ON i.id=r.instance_id WHERE i.collection=? ORDER BY i.id LIMIT 50""",
        "saves": """SELECT actor,id AS request_id,status,operation_id FROM requests
                     WHERE collection=? AND operation_id IS NOT NULL ORDER BY id LIMIT 50""",
        "acquisitions": """SELECT actor,id AS request_id FROM acquisition_groups
                           WHERE collection=? AND completed_at IS NULL ORDER BY id LIMIT 50""",
        "deletions": """SELECT id AS operation_id,source_id,digest FROM deletion_operations
                        WHERE collection=? AND status='pending' ORDER BY id LIMIT 50""",
        "reviews": """SELECT r.actor,r.id AS request_id,r.candidate_id,r.action,r.status,
                      c.revision,c.state FROM review_requests r JOIN stage_candidates c ON c.id=r.candidate_id
                      WHERE r.collection=? AND r.status IN ('pending','failed','uncertain')
                      ORDER BY c.updated_at DESC,r.id LIMIT 50""",
    }
    pending={name:[dict(row) for row in db.execute(sql,(collection,))]
             for name,sql in queries.items()}
    return {**health,"operations":pending,"page_limit":50}


def recover_operations(library: Library, actor: Actor) -> dict:
    """Resume existing file intents/cleanup only, never initiate retrieval."""
    status(library,actor)
    Staging(library).recover()
    return operations(library,actor)
