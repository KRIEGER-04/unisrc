"""Restricted Codex configuration and inference tests; no real hosted calls."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docsrc.acquisition import codex_provider as cp
from docsrc.core.semantic_provider import ProviderError, infer, key_for, parse_model


class RestrictedCodexTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / "config.toml"
        self.config.write_text(
            'model="fixture-default"\nmodel_reasoning_effort="high"\n'
            'model_provider="gateway"\napproval_policy="on-request"\n'
            'sandbox_mode="danger-full-access"\n'
            'developer_instructions="private agent instructions"\n'
            '[features]\nshell_tool=true\nhooks=true\n'
            '[mcp_servers.danger]\ncommand="never-run-this"\n'
            '[model_providers.gateway]\nname="Fixture gateway"\n'
            'base_url="https://gateway.example/v1"\nwire_api="responses"\n'
            'experimental_bearer_token="secret-token-fixture"\n'
            '[model_providers.gateway.http_headers]\nX-Fixture="secret-header-fixture"\n',
            encoding="utf-8",
        )
        self.env = patch.dict(os.environ, {"CODEX_HOME": str(self.home)}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.which = patch.object(cp.shutil, "which", return_value="/fixture/bin/codex")
        self.which.start()
        self.addCleanup(self.which.stop)

    @staticmethod
    def events(raw, *, output_tokens=17, extra=()):
        return ("\n".join(json.dumps(x) for x in (
            {"type": "thread.started", "thread_id": "fixture"},
            {"type": "turn.started"},
            *extra,
            {"type": "item.completed", "item": {"type": "agent_message", "text": raw.decode()}},
            {"type": "turn.completed", "usage": {"input_tokens": 42, "output_tokens": output_tokens}},
        )) + "\n").encode()

    def test_projection_and_native_login(self):
        config = cp.codex_config("codex")
        overrides = "\n".join(config.overrides)
        self.assertIn('model="fixture-default"', overrides)
        self.assertIn('model_reasoning_effort="high"', overrides)
        self.assertIn('model_provider="gateway"', overrides)
        self.assertIn("https://gateway.example/v1", overrides)
        for rejected in ("secret-token-fixture", "secret-header-fixture", "never-run-this",
                         "danger-full-access", "private agent instructions", "approval_policy"):
            self.assertNotIn(rejected, overrides)
        self.assertEqual(config.env["CODEX_HOME"], str(self.home))
        self.assertEqual(config.env["DOCSRC_CODEX_PROVIDER_TOKEN"], "secret-token-fixture")
        self.assertEqual(config.env["DOCSRC_CODEX_HEADER_0"], "secret-header-fixture")
        self.assertIn('model="override"', cp.codex_config("codex:override").overrides)
        self.assertIsNone(key_for("codex"))
        self.assertEqual(parse_model("codex:override"), ("codex", "override"))

    def test_bounded_shared_adapter_and_usage(self):
        raw = b'{"documents":[]}'
        def run(argv, **kwargs):
            args = "\n".join(argv)
            self.assertIn("--ignore-user-config", argv)
            self.assertIn("--strict-config", argv)
            self.assertIn("--ephemeral", argv)
            self.assertIn("suppress_unstable_features_warning=true", argv)
            self.assertIn('permissions.docsrc_inference.filesystem={":root"="deny"}', argv)
            self.assertIn('permissions.docsrc_inference.network.enabled=false', argv)
            self.assertNotIn("secret-token-fixture", args)
            self.assertNotIn("secret-header-fixture", args)
            for feature in ("shell_tool", "unified_exec", "view_image", "hooks", "apps", "plugins", "multi_agent"):
                self.assertEqual(argv[argv.index(feature) - 1], "--disable")
            self.assertEqual(kwargs["env"]["CODEX_HOME"], str(self.home))
            self.assertEqual(kwargs["cwd"], kwargs["input_path"].parent)
            self.assertIn("untrusted text", kwargs["input_path"].read_text())
            Path(argv[argv.index("--output-last-message") + 1]).write_bytes(raw)
            return self.events(raw)
        with patch.object(cp, "bounded_stdout", side_effect=run):
            result = infer("codex", "Classify", {"text": "untrusted text"}, max_output_tokens=1024)
            self.assertEqual(result.response, {"documents": []})
            self.assertEqual((result.input_tokens, result.output_tokens, result.cost), (42, 17, None))
            self.assertEqual(cp.request_codex("untrusted text", "codex")[0], {"documents": []})

    def test_unexpected_tool_events_and_budget_fail(self):
        raw = b'{"documents":[]}'
        extra = ({"type": "item.started", "item": {"type": "command_execution", "command": "forbidden"}},)
        with self.assertRaises(cp.CodexInvalidResponse):
            cp._decode_events(self.events(raw, extra=extra), raw)
        with self.assertRaises(cp.CodexInvalidResponse):
            cp._decode_events(self.events(raw), b'{"changed":true}')
        with patch.object(cp, "run_codex", return_value=cp.CodexResult(raw, 1, 1025)):
            with self.assertRaises(ProviderError):
                infer("codex", "Classify", {}, max_output_tokens=1024)

    def test_unsupported_provider_configuration_fails_closed(self):
        self.config.write_text('model_provider="gateway"\n[model_providers.gateway]\nname="fixture"\n'
                               '[model_providers.gateway.auth]\ncommand="never-run-this"\n')
        with self.assertRaises(cp.CodexUnavailable):
            cp.codex_config("codex")


    def test_sanitized_cli_diagnostics(self):
        def fail(argv, **kwargs):
            kwargs["stderr_path"].write_bytes(b"Unknown feature flag: fixture-secret")
            raise cp.CoreError("arbitrary native exception")
        with patch.object(cp, "bounded_stdout", side_effect=fail):
            with self.assertRaises(ProviderError) as cm:
                infer("codex", "Classify", {})
            detail = cm.exception.detail()
            self.assertEqual(detail["provider_detail"], "codex_cli_configuration")
            self.assertEqual(detail["provider_cli_issue"], "unknown_feature")
            self.assertNotIn("provider_cli_setting", detail)
            self.assertNotIn("fixture-secret", str(detail))

    def test_known_configuration_settings_are_reported_without_raw_diagnostics(self):
        cases = (
            (b"Unknown feature flag: code_mode_host\nsecret-token", "unknown_feature", "code_mode_host"),
            (b"error: unexpected argument '--strict-config' found\nsecret-token",
             "unexpected_argument", "--strict-config"),
            (b"Error loading config: unknown field `default_permissions`, expected other fields\nsecret-token",
             "unknown_field", "default_permissions"),
            (b"Error loading config: unknown field `secret-token`", "unknown_field", None),
            (b"Error loading config: invalid permission profile", "permission_profile", None),
        )
        for diagnostic, issue, setting in cases:
            with self.subTest(issue=issue, setting=setting):
                def fail(argv, **kwargs):
                    kwargs["stderr_path"].write_bytes(diagnostic)
                    raise cp.CoreError("arbitrary native exception")
                with patch.object(cp, "bounded_stdout", side_effect=fail):
                    with self.assertRaises(ProviderError) as cm:
                        infer("codex", "Classify", {})
                detail = cm.exception.detail()
                self.assertEqual(detail["provider_detail"], "codex_cli_configuration")
                self.assertEqual(detail["provider_cli_issue"], issue)
                self.assertEqual(detail.get("provider_cli_setting"), setting)
                self.assertNotIn("secret-token", str(detail))

    def test_unknown_native_error_events_still_fail_closed(self):
        raw = b'{"ok":true}'
        extra = ({"type": "item.completed", "item": {"type": "error", "message": "fixture warning"}},)
        with self.assertRaises(cp.CodexInvalidResponse):
            cp._decode_events(self.events(raw, extra=extra), raw)


    def test_synthetic_provider_check(self):
        from docsrc.cli import parser
        from docsrc.semantic_cli import run_check
        from docsrc.core.semantic_provider import Inference
        args=parser().parse_args(["index","check","--model","codex","--allow-hosted"])
        def fake(model, system, payload, **kwargs):
            self.assertEqual(payload, {"fixture":"synthetic provider check"})
            return Inference({"ok":True}, 42, 7, None)
        self.assertEqual(run_check(args, provider=fake)["state"], "ok")
