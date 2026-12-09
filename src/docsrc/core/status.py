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
          "staging": Staging(library).capacity(actor),
          "pending_stage_payload_cleanup": db.execute("SELECT count(*) FROM stage_payloads WHERE status IN ('writing','cleanup')").fetchone()[0],
          "pending_reviews": db.execute("SELECT count(*) FROM review_requests WHERE status='pending'").fetchone()[0],
          "recovery_required": pending + cleanup + groups + deletions > 0 or bool(db.execute("SELECT 1 FROM review_requests WHERE status='pending' LIMIT 1").fetchone()) or bool(db.execute("SELECT 1 FROM stage_payloads WHERE status IN ('writing','cleanup') LIMIT 1").fetchone())}
