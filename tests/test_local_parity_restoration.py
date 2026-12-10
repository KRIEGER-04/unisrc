"""Disposable regressions for restored local workflows; no live provider calls."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import json
import base64
import os
import posixpath
import tempfile
import unittest
from unittest.mock import patch

from docsrc.core.commands import CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity
from docsrc.core.author_views import refresh
from docsrc.core.author_resolution import suggest_author
from docsrc.core.deletion import withdraw, plan_delete, delete
from docsrc.core.source_preferences import set_root, set_value, load
from docsrc.core.screenshot_maintenance import audit_screenshots, stage_reprocess
from docsrc.core.staging import Staging
from docsrc.core.link_audit import audit_links
from docsrc.export.service import ExportOptions, prepare_export
from docsrc.acquisition.codex_provider import request_codex


class LocalParityRestorationTest(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root=Path(directory.name)
        self.state=self.root/"state"
        self.notes=self.root/"library"
        initialize(self.state,self.notes)

    def save(self,lib,key,body="Body.",assets=(),*,namespace="fixture",author="Alice",identity=None,date="2024-06-01"):
        packet=DocumentPacket(SourceIdentity(namespace,identity or key),
            DocumentMetadata("Fixture",authors=(author,) if author else (),published_at=date),
            body.encode(),assets,"full_text",Provenance("fixture",datetime.now(timezone.utc)))
        return acquire(lib,LOCAL_OWNER,IntakeRequest(key,"reference",AdmissionPolicy.AUTO_SAVE,packet))

    def test_configurable_storage_limit_and_read_after_lowering(self):
        asset=Artifact("original","large.bin","application/octet-stream",b"x"*(26*1024**2))
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch.dict(os.environ,{"DOCSRC_MAX_ARTIFACT_MIB":"25","DOCSRC_MAX_PACKET_MIB":"100"}):
                with self.assertRaises(CoreError):
                    self.save(lib,"large",assets=(asset,))
            with patch.dict(os.environ,{"DOCSRC_MAX_ARTIFACT_MIB":"0","DOCSRC_MAX_PACKET_MIB":"0"}):
                receipt=self.save(lib,"large",assets=(asset,))
            with patch.dict(os.environ,{"DOCSRC_MAX_ARTIFACT_MIB":"1","DOCSRC_MAX_PACKET_MIB":"1"}):
                self.assertEqual(lib.read_artifact(LOCAL_OWNER,receipt.source_id,receipt.version_id,
                                                 "original","large.bin","reference"),asset.data)
                plan=plan_delete(lib,LOCAL_OWNER,receipt.source_id)
                self.assertTrue(plan["can_delete"],plan)
                delete(lib,LOCAL_OWNER,receipt.source_id,plan["digest"])

    def test_author_views_and_external_asset_link(self):
        asset=Artifact("media","photo.png","image/png",b"fixture image")
        body=f"Unique annual tweet body.\n\n![[docsrc-asset:{asset.digest}]]\n"
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            r=self.save(lib,"tweet",body,(asset,),namespace="tweet_status",identity="123")
            self.assertTrue(refresh(lib,"reference",enable=True)["enabled"])
            annual=next((self.notes/"reference"/"_authors").rglob("2024.md"))
            self.assertIn("Unique annual tweet body.",annual.read_text())
            target=next(a["path"] for a in lib._artifacts(r.version_id) if a["role"]=="media")
            self.assertIn(posixpath.relpath(self.notes/target,annual.parent),annual.read_text())
            result,_=prepare_export(lib,LOCAL_OWNER,ExportOptions(raw=True,output_path=self.root/"export.md"))
            self.assertIn(posixpath.relpath(self.notes/target,self.root),result.markdown)
            withdraw(lib,LOCAL_OWNER,r.source_id,r.version_id)
            self.assertFalse(annual.exists())

    def test_named_roots_and_review_only_author_suggestion(self):
        incoming=self.root/"incoming"
        incoming.mkdir()
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            set_root(lib,"reference","incoming",incoming)
            set_value(lib,"reference","author-model","fixture/model")
            set_value(lib,"reference","youtube-audio-fallback","on")
            self.assertEqual(load(lib,"reference")["roots"]["incoming"],str(incoming))
            self.assertTrue(load(lib,"reference")["youtube_audio_fallback"])
            r=self.save(lib,"byline","By Alice Example.\n\nBody.",author="")
            suggestion={"decision":"new","author":"Alice Example","confidence":0.95,
                        "evidence":"By Alice Example."}
            with patch("docsrc.core.author_resolution._request_model",return_value=suggestion) as model:
                result=suggest_author(lib,LOCAL_OWNER,"reference",r.source_id,r.version_id)
                self.assertEqual(result["suggestion"]["proposed_authors"],["Alice Example"])
                self.assertFalse(result["applied"])
                self.assertEqual(model.call_args.args[0],"fixture/model")
            with patch("docsrc.core.author_resolution._request_model",return_value={**suggestion,"evidence":"invented"}):
                self.assertIsNone(suggest_author(lib,LOCAL_OWNER,"reference",r.source_id,r.version_id)["suggestion"])
            self.assertEqual(lib.db.execute("SELECT current_version_id FROM sources WHERE id=?",(r.source_id,)).fetchone()[0],r.version_id)
            h=self.save(lib,"handle",author="@ExactHandle")
            with patch("docsrc.core.author_resolution._request_model",side_effect=AssertionError("must not call")):
                self.assertIsNone(suggest_author(lib,LOCAL_OWNER,"reference",h.source_id,h.version_id)["suggestion"])

    def test_screenshot_audit_and_staged_reprocess(self):
        image=Artifact("original","shot.png","image/png",base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l2sAAAAASUVORK5CYII="))
        evidence=Artifact("screenshot_extraction","result.json","application/json",json.dumps({
            "image_sha256":image.digest,"post":{"author_key":"alice","author":"Alice",
            "timestamp":"2024-05-01","timestamp_raw":"May 1"}}).encode())
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            r=self.save(lib,"shot1",assets=(image,evidence))
            self.save(lib,"shot2",assets=(image,evidence))
            report=audit_screenshots(lib,LOCAL_OWNER,"reference",author="@Alice")
            self.assertEqual(report["split_count"],1)
            self.assertEqual(report["date_count"],2)
            staged=stage_reprocess(lib,LOCAL_OWNER,"reference",r.source_id,r.version_id,"fixture/model","retry-shot")
            self.assertEqual(staged.status,"staged")
            self.assertEqual(lib.db.execute("SELECT current_version_id FROM sources WHERE id=?",(r.source_id,)).fetchone()[0],r.version_id)

    def test_retain_definite_failed_input(self):
        request=AcquisitionRequest("https://example.org/fixture")
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            with patch("docsrc.core.intake.produce",side_effect=CoreError("fixture retrieval failure")):
                with self.assertRaises(CoreError):
                    acquire(lib,LOCAL_OWNER,IntakeRequest("failed","reference",AdmissionPolicy.AUTO_SAVE,request))
            s=Staging(lib)
            first=s.retain_failed(LOCAL_OWNER,"reference","failed",request)
            self.assertIsNotNone(first)
            self.assertEqual(first.retrieval,"failed")
            replay=s.retain_failed(LOCAL_OWNER,"reference","failed",request)
            self.assertEqual(first.candidate_id,replay.candidate_id)
            self.assertEqual(lib.db.execute("SELECT count(*) FROM sources").fetchone()[0],0)

    def test_codex_adapter_and_link_diagnostics(self):
        def fake(argv,**kwargs):
            self.assertIn("--ephemeral",argv)
            self.assertIn("read-only",argv)
            self.assertEqual(kwargs["input_path"].read_text(),"fixture prompt")
            (kwargs["cwd"]/"last-message.json").write_bytes(b'{"author":"Alice"}')
            return b""
        with patch("docsrc.acquisition.codex_provider.shutil.which",return_value="/usr/bin/codex"), \
             patch("docsrc.acquisition.codex_provider.bounded_stdout",side_effect=fake):
            parsed,raw=request_codex("fixture prompt","codex")
            self.assertEqual(parsed,{"author":"Alice"})
            self.assertEqual(raw,b'{"author":"Alice"}')
        paths={"reference/a/note.md","reference/a/other.md","reference/b/same.md","reference/c/same.md"}
        self.assertEqual(list(audit_links("[[./other]] [[same]] [missing](no.md) [web](https://example.org)", 
                                         "reference/a/note.md",paths)),
                         [("ambiguous_local_link","same"),("unresolved_local_link","no.md")])
