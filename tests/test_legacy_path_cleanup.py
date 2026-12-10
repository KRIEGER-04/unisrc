"""Explicit legacy filename cleanup and exact approved audit regression tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import quote

from docsrc.core import corpus_audit as audit
from docsrc.core import legacy_path_cleanup as cleanup
from docsrc.core.commands import Conflict

WHEN="2024-03-02T12:30:00+00:00"
OLD="reference/tweets/posts/Bala 🧤 - the ledger story just got 10x worse\nit's not just (1).md"
NEW="reference/tweets/posts/Bala 🧤 - the ledger story just got 10x worse it's not just (1).md"


class PathCleanupTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.vault=self.root/"Vault"
        (self.vault/"reference"/".ingest").mkdir(parents=True)
        self.db=self.vault/cleanup.DB
        with sqlite3.connect(self.db) as db:
            db.executescript((Path(__file__).parent/"fixtures"/"legacy-ingest-schema.sql").read_text())
        self.note=b"---\nauthor: Bala\n---\nOriginal tweet body.\n"
        self.write(OLD,self.note)
        self.write("reference/tweets/posts/Other.md",
                   ("A generated link: [["+OLD[:-3]+"|Keep this label]]\n").encode())
        self.write("Projects/Personal Note.md",
                   ("![[../"+OLD+"#Heading|Embed alias]]\n"
                    "[Source](<"+quote("../"+OLD,safe="/")+">)\n"
                    "[["+Path(OLD).stem+"]]\n"
                    "\x60[["+OLD[:-3]+"]]\x60\n"
                    "\x60\x60\x60md\n[["+OLD[:-3]+"]]\n\x60\x60\x60\n").encode())
        self.write("reference/.ignored",b"must remain exactly intact")
        self.write("Projects/Untouched.md",b"User-authored note.")
        self.insert("tweet_note_index",note_path=OLD,mtime_ns=0,size_bytes=len(self.note),
                    source_kind="plugin",author="Bala",handle="@bala",year="unknown",sortkey="",
                    display_date="",tweet_url="https://x.com/bala/status/123",status_id="123",
                    text="Original tweet body.",indexed_at=WHEN)
        self.insert("tweet_catalog",note_path=OLD[:-3],author="Bala",handle="@bala",
                    year="unknown",display_date="",source_kind="plugin",
                    tweet_url="https://x.com/bala/status/123",text="Original tweet body.")
        self.insert("note_tags",note_path=OLD,tag="research")
        self.insert("tweet_note_fingerprints",note_path=OLD,fingerprint="f"*64)
        self.insert("tweet_aliases",alias_path="reference/tweets/posts/missing-alias.md",
                    canonical_path=OLD,reason="same-status-id")
        self.insert("ingest_files",kind="tweet_screenshot",sha256="a"*64,raw_path="reference/tweets/raw/screenshot.png",
                    output_path=OLD,error="historic failure")
        self.baseline=audit.snapshot(self.vault)
        self.baseline_path=audit.write_json(self.root/"baseline.json",self.baseline,self.vault)

    def write(self,rel,data):
        p=self.vault/rel
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes(data)
        return p

    def insert(self,table,**row):
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO "+table+"("+",".join(row)+") VALUES ("+",".join("?" for _ in row)+")",tuple(row.values()))

    def prepare(self):
        folder=self.root/"cleanup"
        result=cleanup.plan(self.vault,directory=folder,baseline=self.baseline_path)
        self.assertTrue(result["can_apply"],result["issues"])
        return folder,result

    def test_plan_apply_preserve_original_bytes_and_exact_expected_audit(self):
        folder,plan=self.prepare()
        self.assertEqual(plan["renames"],[{"from":OLD[10:],"to":NEW[10:]}])
        self.assertTrue(audit.compare(self.baseline,audit.snapshot(self.vault))["ok"])
        self.assertEqual(plan["registry_updates"]["tweet_catalog.note_path"],1)
        self.assertEqual(plan["registry_updates"]["tweet_note_index.note_path"],1)
        self.assertEqual(plan["registry_updates"]["ingest_files.output_path"],1)
        result=cleanup.apply(self.vault,directory=folder,confirm=plan["digest"],baseline=self.baseline_path)
        self.assertTrue(result["ok"])
        self.assertFalse((self.vault/OLD).exists())
        self.assertEqual((self.vault/NEW).read_bytes(),self.note)
        self.assertEqual((self.vault/"reference/tweets/posts/Other.md").read_text(),
                         "A generated link: [["+NEW[:-3]+"|Keep this label]]\n")
        personal=(self.vault/"Projects/Personal Note.md").read_text()
        self.assertIn("![[../"+NEW+"#Heading|Embed alias]]",personal)
        self.assertIn("[Source](<"+quote("../"+NEW,safe="/.-_~")+">)",personal)
        self.assertIn("[["+NEW[:-3]+"]]",personal)
        self.assertIn("\x60[["+OLD[:-3]+"]]\x60",personal)
        self.assertIn("\x60\x60\x60md\n[["+OLD[:-3]+"]]\n\x60\x60\x60",personal)
        self.assertEqual((self.vault/"Projects/Untouched.md").read_bytes(),b"User-authored note.")
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT note_path FROM tweet_note_index").fetchone()[0],NEW)
            self.assertEqual(db.execute("SELECT note_path FROM tweet_catalog").fetchone()[0],NEW[:-3])
            self.assertEqual(db.execute("SELECT canonical_path FROM tweet_aliases").fetchone()[0],NEW)
            self.assertEqual(db.execute("SELECT output_path,error FROM ingest_files").fetchone(),(NEW,"historic failure"))
            self.assertEqual(db.execute("SELECT note_path,tag FROM note_tags").fetchone(),(NEW,"research"))
        post=audit.snapshot(self.vault)
        self.assertFalse(audit.compare(self.baseline,post)["ok"])
        diff=audit.compare(self.baseline,post,cleanup_plan=audit.load_cleanup(folder/"plan.json"))
        self.assertTrue(diff["ok"],diff)
        self.assertEqual(diff["counts"],{"added":0,"removed":0,"modified":0})
        self.assertEqual(len(diff["approved_renames"]),1)
        # Same exact plan can be replayed without another mutation.
        self.assertTrue(cleanup.apply(self.vault,directory=folder,confirm=plan["digest"])["ok"])
        self.write(NEW,b"changed body")
        tampered=audit.compare(self.baseline,audit.snapshot(self.vault),
                               cleanup_plan=plan,allow_additions=True)
        self.assertFalse(tampered["ok"])
        self.assertIn(NEW[10:],{x["path"] for x in tampered["modified"]})
        self.write(NEW,self.note)
        self.write(OLD,self.note)
        incomplete=audit.compare(self.baseline,audit.snapshot(self.vault),
                                  cleanup_plan=plan,allow_additions=True)
        self.assertFalse(incomplete["ok"])
        self.assertEqual(len(incomplete["incomplete_renames"]),1)

    def test_historical_backup_names_are_preserved_not_blockers(self):
        backup="reference/.ingest/backups/tweets/migration-example/notes/"+OLD
        self.write(backup,b"historical backup bytes")
        baseline=audit.snapshot(self.vault)
        folder=self.root/"backup-plan"
        plan=cleanup.plan(self.vault,directory=folder)
        self.assertTrue(plan["can_apply"],plan["issues"])
        self.assertEqual(plan["preserved_backup_paths"],[backup])
        self.assertEqual(plan["renames"],[{"from":OLD[10:],"to":NEW[10:]}])
        self.assertTrue(cleanup.apply(self.vault,directory=folder,confirm=plan["digest"])["ok"])
        self.assertEqual((self.vault/backup).read_bytes(),b"historical backup bytes")
        self.assertTrue(audit.compare(baseline,audit.snapshot(self.vault),cleanup_plan=plan)["ok"])
        self.write(backup,b"modified backup bytes")
        diff=audit.compare(baseline,audit.snapshot(self.vault),cleanup_plan=plan,allow_additions=True)
        self.assertFalse(diff["ok"])
        self.assertEqual([e["path"] for e in diff["modified"]],[backup[10:]])

    def test_collision_and_non_note_names_are_blockers(self):
        self.write(str(Path(NEW).with_name(Path(NEW).name.upper())),b"collision")
        self.write("reference/tweets/raw/bad\nname.png",b"raw source")
        plan=cleanup.plan(self.vault,directory=self.root/"blocked")
        self.assertFalse(plan["can_apply"])
        self.assertIn("normalized filename collision",str(plan["issues"]))
        self.assertIn("malformed non-note path",str(plan["issues"]))
        self.assertTrue((self.vault/OLD).exists())
        self.assertEqual((self.vault/"reference/tweets/raw/bad\nname.png").read_bytes(),b"raw source")
        with self.assertRaisesRegex(audit.AuditError, "filename cleanup blocked .*normalized filename collision"):
            audit.load_cleanup(self.root/"blocked"/"plan.json")
        # Integrity failures are distinguished from an authentic blocked plan.
        saved=self.root/"blocked"/"plan.json"
        altered=json.loads(saved.read_text())
        altered["can_apply"]=True
        saved.write_text(json.dumps(altered))
        with self.assertRaisesRegex(audit.AuditError, "plan digest mismatch"):
            audit.load_cleanup(saved)

    def test_tampered_payload_and_unapproved_corpus_change_refuse_apply(self):
        folder,plan=self.prepare()
        edit=next(e for e in plan["edits"] if e["kind"]=="links")
        payload=folder/edit["payload"]
        original=payload.read_bytes()
        payload.write_bytes(b"bad")
        with self.assertRaises(Conflict):
            cleanup.apply(self.vault,directory=folder,confirm=plan["digest"])
        payload.write_bytes(original)
        self.write("reference/.ignored",b"changed without approval")
        with self.assertRaisesRegex(Conflict,"unapproved change"):
            cleanup.apply(self.vault,directory=folder,confirm=plan["digest"])
        self.assertTrue((self.vault/OLD).exists())

    def test_interrupted_link_then_unlink_is_resumable(self):
        folder,plan=self.prepare()
        # A crash after hardlink publication but before old name removal.
        os.link(self.vault/OLD,self.vault/NEW)
        self.assertTrue(cleanup.apply(self.vault,directory=folder,confirm=plan["digest"])["ok"])
        self.assertFalse((self.vault/OLD).exists())
        self.assertEqual((self.vault/NEW).read_bytes(),self.note)

    def test_cli_independent_of_registry_and_audit_plan(self):
        folder=self.root/"cli-plan"
        cmd=[sys.executable,"-m","docsrc","--installation",str(self.root/"missing"),"migrate-legacy",
             "--vault",str(self.vault),"--normalize-paths","--audit-dir",str(folder)]
        result=subprocess.run(cmd+["--plan","--baseline",str(self.baseline_path)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        plan=json.loads(result.stdout)
        self.assertFalse((self.root/"missing").exists())
        result=subprocess.run(cmd+["--apply","--confirm",plan["digest"]],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        result=subprocess.run([sys.executable,"-m","docsrc","corpus-audit","verify",str(self.baseline_path),
                               "--cleanup-plan",str(folder/"plan.json"),"--allow-additions",
                               "--audit-dir",str(self.root/"verified")],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(json.loads(result.stdout)["ok"])
        self.assertFalse((self.root/"missing").exists())
