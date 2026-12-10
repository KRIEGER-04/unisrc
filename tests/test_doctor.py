"""Doctor is a collection-scoped, no-repair audit."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.collections import create_collection, local_collection_actor
from docsrc.core.doctor import doctor
from docsrc.core.commands import IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact


class DoctorTest(unittest.TestCase):
    def test_audit_reports_damage_and_untracked_files_without_repair(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state, notes = root/"state", root/"notes"
            initialize(state, notes)
            with open_installation(state) as (installation, db):
                lib = Library(installation, db)
                actor = LOCAL_OWNER
                request = AcquisitionRequest(file=Artifact("original", "fixture.txt", "text/plain", b"content"))
                receipt = acquire(lib, actor, IntakeRequest("fixture", "reference", AdmissionPolicy.AUTO_SAVE, request))
                healthy = doctor(lib, actor, "reference", deep=True)
                self.assertTrue(healthy["ok"], healthy)
                note = notes/lib.list(actor)[0]["markdown_path"]
                before = note.read_bytes()
                note.write_bytes(before.replace(b"content", b"changed"))
                extra = note.parent/"untracked.txt"
                extra.write_text("not registered")
                # No recovery, repair, retrieval or write is allowed.
                with patch.object(lib, "recover", side_effect=AssertionError("doctor must not recover")):
                    damaged = doctor(lib, actor, "reference", deep=True)
                self.assertFalse(damaged["ok"])
                self.assertEqual(damaged["finding_counts"]["artifact_missing_or_unverified"], 1)
                self.assertEqual(damaged["finding_counts"]["untracked_file"], 1)
                self.assertTrue(extra.exists())
                self.assertNotEqual(note.read_bytes(), before)
                create_collection(db, "other", library=notes)
                other = doctor(lib, local_collection_actor(db, "other"), "other")
                self.assertTrue(other["ok"], other)


if __name__ == "__main__":
    unittest.main()
