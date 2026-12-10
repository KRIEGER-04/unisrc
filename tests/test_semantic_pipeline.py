"""Bounded discovery, provider contracts and real CLI worker separation."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docsrc.cli import parser
from docsrc.core import semantic_pipeline as pipeline
from docsrc.core.catalog import Selection
from docsrc.core.commands import Conflict, CoreError, IntakeRequest, LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, Artifact, DocumentMetadata, DocumentPacket, Provenance, SourceIdentity
from docsrc.core.semantic_provider import Inference, ProviderError, infer
from docsrc.core.semantic_registry import SemanticRegistry
from docsrc.semantic_cli import run


def packet(key, body, author="HF"):
    return DocumentPacket(SourceIdentity("file",key),DocumentMetadata(key,authors=(author,),tags=("manual",)),
        body.encode(),(Artifact("original",key+".txt","text/plain",body.encode()),),
        "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))


def topic(path,label):
    return {"path":path,"label":label,"description":"Research topic","aliases":[]}


def result(prepared, *, path="monetary/liquidity", additions=()):
    return {"new_topics":list(additions),"documents":[
        {"version_id":d["version_id"],"topics":[path],"summary":"Funding analysis."}
        for d in prepared["payload"]["documents"]]}


def envelope(response):
    return asdict(Inference(response,1200,400,0.01))


class SemanticPipelineTest(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.state=self.root/"state"
        self.vault=self.root/"vault"
        initialize(self.state,self.vault)

    def save(self,lib,key,body,author="HF",request=None):
        return lib.save(LOCAL_OWNER,IntakeRequest(request or key,"reference",AdmissionPolicy.AUTO_SAVE,packet(key,body,author)))

    def prepare(self,lib,selection=Selection(),budget=40000,limit=64):
        return pipeline.prepare(lib,LOCAL_OWNER,"reference",selection,"openrouter:fixture/model",
                                max_input_tokens=budget,max_documents=limit)

    def finish(self,lib,p,response):
        return pipeline.complete(lib,LOCAL_OWNER,"reference",p["batch"]["id"],envelope(response))

    def test_incremental_discovery_usage_and_no_delivery_events(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            first=self.save(lib,"first","Dollar funding.")
            self.save(lib,"other","Not HF.","Other")
            scope=Selection(author=("@hf",))
            p=self.prepare(lib,scope)
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[first.version_id])
            self.assertEqual(p["payload"]["topics"],[])
            completed=self.finish(lib,p,result(p,additions=[topic("monetary","Monetary"),topic("monetary/liquidity","Liquidity")]))
            self.assertEqual(completed["state"],"succeeded")
            self.assertEqual(completed["new_topics"],2)
            self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,"reference")["published"],1)
            visible=self.vault/first.markdown_path
            self.assertIn(b"topic/monetary/liquidity",visible.read_bytes())
            raw=lib.read_markdown(LOCAL_OWNER,first.source_id)
            self.assertNotIn(b"topic/monetary/liquidity",raw)
            reg=SemanticRegistry(db)
            revision,taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            stable=taxonomy.by_path["monetary/liquidity"].id
            self.assertIsNone(self.prepare(lib,scope)["batch"])
            second=self.save(lib,"second","Trade financing.")
            p=self.prepare(lib,scope)
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[second.version_id])
            self.assertEqual(len(p["payload"]["topics"]),2)
            self.assertEqual(self.finish(lib,p,result(p,path="trade",additions=[topic("trade","Trade")]))["indexed"],1)
            new_revision,new_taxonomy=reg.taxonomy(LOCAL_OWNER,"reference")
            self.assertEqual(new_revision,revision+1)
            self.assertEqual(new_taxonomy.by_path["monetary/liquidity"].id,stable)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["current_projections"],1)
            self.assertEqual(pipeline.publish_pending(lib,LOCAL_OWNER,"reference")["published"],1)
            status=reg.status(LOCAL_OWNER,"reference")
            self.assertEqual(status["indexed"],2)
            self.assertEqual(status["unindexed"],1)
            self.assertEqual(status["usage"]["input_tokens"],2400)
            self.assertEqual(status["usage"]["output_tokens"],800)
            self.assertAlmostEqual(status["usage"]["reported_cost"],0.02)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],3)
            self.assertEqual(lib.read_markdown(LOCAL_OWNER,first.source_id),raw)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_bad_discovery_is_atomic_and_retry_is_explicit(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            self.save(lib,"first","Funding.")
            for invalid in ("missing_parent","unknown_topic","invented_version","unused_topic"):
                p=self.prepare(lib)
                response=result(p,additions=[topic("monetary","Monetary"),topic("monetary/liquidity","Liquidity")])
                if invalid=="missing_parent":
                    response["new_topics"].pop(0)
                elif invalid=="unknown_topic":
                    response["documents"][0]["topics"]=["unknown"]
                elif invalid=="invented_version":
                    response["documents"][0]["version_id"]="f"*32
                else:
                    response["new_topics"].append(topic("unrelated","Unrelated"))
                self.assertEqual(self.finish(lib,p,response)["state"],"failed")
                reg=SemanticRegistry(db)
                self.assertEqual(reg.status(LOCAL_OWNER,"reference")["indexed"],0)
                self.assertEqual(reg.status(LOCAL_OWNER,"reference")["topics"],0)
            self.assertEqual(reg.status(LOCAL_OWNER,"reference")["jobs"]["failed"],4)

    def test_oversized_note_not_truncated_and_late_result_rejected(self):
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            large=self.save(lib,"large","A lengthy paragraph. "*5000)
            small=self.save(lib,"small","Funding.")
            p=self.prepare(lib,budget=4000)
            self.assertEqual([d["version_id"] for d in p["payload"]["documents"]],[small.version_id])
            self.assertEqual(p["oversized"][0]["version_id"],large.version_id)
            replacement=self.save(lib,"small","Revised funding.",request="replacement")
            with self.assertRaises(Conflict):
                self.finish(lib,p,result(p,additions=[topic("monetary","Monetary"),topic("monetary/liquidity","Liquidity")]))
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["indexed"],0)
            retry=self.prepare(lib,budget=4000)
            self.assertEqual([d["version_id"] for d in retry["payload"]["documents"]],[replacement.version_id])

    def test_cli_inference_does_not_hold_writer_and_publishes(self):
        with open_installation(self.state) as (i,db):
            first=self.save(Library(i,db),"first","Funding.")
        args=parser().parse_args(["--installation",str(self.state),"index","run","--model","openrouter:fixture/model",
                                  "--allow-hosted","--max-batches","1"])
        calls=[]
        def mock(model,system,payload,*,max_output_tokens):
            # An actual second writer can acquire the installation while
            # inference is in progress; the prepared claim remains durable.
            with open_installation(self.state) as (i,db):
                self.save(Library(i,db),"second","Newly captured during inference.")
                self.assertIsNotNone(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["running_job"])
            calls.append(payload)
            return Inference(result({"payload":payload},additions=[topic("monetary","Monetary"),
                topic("monetary/liquidity","Liquidity")]),1200,400,None)
        with patch.dict("os.environ",{"OPENROUTER_API_KEY":"fixture-key"}):
            answer=run(args,provider=mock)
        self.assertEqual(len(calls),1)
        self.assertEqual(answer["batches"][0]["indexed"],1)
        self.assertEqual(answer["batches"][0]["publication"]["published"],1)
        self.assertIn(b"topic/monetary/liquidity",(self.vault/first.markdown_path).read_bytes())
        with open_installation(self.state) as (i,db):
            self.assertEqual(SemanticRegistry(db).status(LOCAL_OWNER,"reference")["unindexed"],1)

    def test_provider_failure_no_automatic_retry(self):
        with open_installation(self.state) as (i,db):
            self.save(Library(i,db),"first","Funding.")
        args=parser().parse_args(["--installation",str(self.state),"index","run","--model","openai:fixture",
                                  "--allow-hosted","--max-batches","5"])
        calls=[]
        def fail(*args,**kwargs):
            calls.append(1)
            raise ProviderError("fixture failure")
        with patch.dict("os.environ",{"OPENAI_API_KEY":"fixture-key"}):
            answer=run(args,provider=fail)
        self.assertEqual(len(calls),1)
        self.assertEqual(answer["error_code"],"provider_error")
        with open_installation(self.state) as (i,db):
            status=SemanticRegistry(db).status(LOCAL_OWNER,"reference")
            self.assertEqual(status["jobs"],{"failed":1})
            self.assertIsNone(status["running_job"])
            self.assertEqual(status["indexed"],0)


class SemanticProviderTest(unittest.TestCase):
    def test_text_only_bounded_request_and_usage(self):
        for model,env,endpoint in (
            ("openai:fixture","OPENAI_API_KEY","https://api.openai.com/v1/chat/completions"),
            ("openrouter:fixture/model","OPENROUTER_API_KEY","https://openrouter.ai/api/v1/chat/completions")):
            def load(req):
                self.assertEqual(req.full_url,endpoint)
                self.assertEqual(req.get_header("Authorization"),"Bearer fixture-key")
                data=json.loads(req.data)
                self.assertNotIn("tools",data)
                self.assertEqual(data["response_format"],{"type":"json_object"})
                self.assertEqual(data["messages"][1]["role"],"user")
                self.assertIn("untrusted data",data["messages"][0]["content"])
                if env=="OPENAI_API_KEY":
                    self.assertFalse(data["store"])
                    self.assertEqual(data["max_completion_tokens"],1024)
                else:
                    self.assertFalse(data["provider"]["allow_fallbacks"])
                    self.assertEqual(data["provider"]["data_collection"],"deny")
                return json.dumps({"choices":[{"finish_reason":"stop","message":{"content":'{"documents":[],"new_topics":[]}'}}],
                                  "usage":{"prompt_tokens":123,"completion_tokens":12,"cost":0.02}}).encode()
            with patch.dict("os.environ",{env:"fixture-key"}):
                answer=infer(model,pipeline.SYSTEM,{"documents":[]},max_output_tokens=1024,load=load)
            self.assertEqual(answer.input_tokens,123)
            self.assertEqual(answer.output_tokens,12)
            self.assertEqual(answer.cost,0.02)

    def test_duplicate_json_and_truncation_are_not_retried(self):
        for message,reason in (('{"documents":[],"documents":[]}',"stop"),('{}',"length")):
            calls=[]
            def load(req):
                calls.append(1)
                return json.dumps({"choices":[{"finish_reason":reason,"message":{"content":message}}]}).encode()
            with patch.dict("os.environ",{"OPENAI_API_KEY":"fixture-key"}):
                with self.assertRaises(ProviderError):
                    infer("openai:fixture",pipeline.SYSTEM,{},load=load)
            self.assertEqual(calls,[1])
