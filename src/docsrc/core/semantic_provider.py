"""Explicit text-only semantic inference. No agent tools, filesystem access or retries."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import urllib.error
import urllib.request

from docsrc.acquisition.tls import tls_context
from .commands import CoreError

MAX_RESPONSE = 4 * 1024 * 1024
MAX_OUTPUT_TOKENS = 16384
MODEL = re.compile(r"(openai|openrouter):([A-Za-z0-9][A-Za-z0-9_.:/-]{0,199})\Z")


class ProviderError(CoreError):
    """Do not retain remote errors, response text or credentials."""

    _DETAILS = {
        "codex_cli_configuration": "Codex rejected the restricted CLI configuration. Check codex --version; no weaker permissions were attempted.",
        "codex_configuration": "The configured Codex provider or login settings are unsupported or unavailable.",
        "codex_authentication": "Check the existing Codex login or configured provider credential.",
        "codex_rate_limit": "Codex reported a quota or rate limit.",
        "codex_network": "Codex could not reach its configured provider.",
        "codex_timeout": "Codex did not complete within the inference deadline.",
        "codex_execution_failed": "Codex exited unsuccessfully.",
        "codex_invalid_response": "Codex returned an incomplete, non-JSON, or tool-bearing response.",
        "codex_output_budget": "Codex reported output usage above the requested budget.",
    }

    _RESPONSE_ISSUES = frozenset({
        "malformed_event", "event_sequence", "unexpected_startup_event", "unexpected_turn_item",
        "invalid_agent_message", "unexpected_event", "incomplete_turn", "output_mismatch",
        "invalid_usage", "invalid_json",
    })

    def __init__(self, message: str, *, detail_code: str | None = None,
                 cli_issue: str | None = None, cli_setting: str | None = None,
                 response_issue: str | None = None):
        super().__init__(message)
        self.detail_code = detail_code if detail_code in self._DETAILS else None
        self.cli_issue = cli_issue
        self.cli_setting = cli_setting
        self.response_issue = response_issue if response_issue in self._RESPONSE_ISSUES else None

    def detail(self) -> dict:
        if self.detail_code is None:
            return {}
        result = {"provider_detail": self.detail_code, "provider_hint": self._DETAILS[self.detail_code]}
        # These values are fixed categories or adapter-owned, allowlisted
        # names from _configuration_issue, never native diagnostic text.
        if self.detail_code == "codex_cli_configuration" and self.cli_issue:
            result["provider_cli_issue"] = self.cli_issue
            if self.cli_setting:
                result["provider_cli_setting"] = self.cli_setting
        if self.detail_code == "codex_invalid_response" and self.response_issue:
            result["provider_response_issue"] = self.response_issue
        return result


def parse_model(value: str) -> tuple[str, str]:
    if isinstance(value, str) and re.fullmatch(r"codex(?::[A-Za-z0-9_.:/-]{1,120})?", value):
        return "codex", value.partition(":")[2]
    match = MODEL.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError("model must be codex, codex:MODEL, openai:MODEL or openrouter:PROVIDER/MODEL")
    return match.group(1), match.group(2)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def decode_json(data: str | bytes):
    return json.loads(data, object_pairs_hook=_unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite JSON")))


@dataclass(frozen=True)
class Inference:
    response: object
    input_tokens: int | None
    output_tokens: int | None
    cost: float | None


def validate_envelope(envelope: object) -> tuple[object,tuple]:
    """Validate untrusted locally returned model JSON and bounded usage."""
    if not isinstance(envelope,dict) or set(envelope)!={"response","input_tokens","output_tokens","cost"}:
        raise ValueError("invalid inference envelope")
    for key in ("input_tokens","output_tokens"):
        value=envelope[key]
        if value is not None and (type(value) is not int or not 0<=value<=10**9):
            raise ValueError("invalid inference usage")
    cost=envelope["cost"]
    if cost is not None and (type(cost) not in (int,float) or not 0<=cost<=10**6):
        raise ValueError("invalid inference cost")
    return envelope["response"],(envelope["input_tokens"],envelope["output_tokens"],cost)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProviderError("semantic provider redirected request")


def _load(request: urllib.request.Request) -> bytes:
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=tls_context()))
    with opener.open(request, timeout=180) as stream:
        return stream.read(MAX_RESPONSE + 1)


def key_for(model: str) -> str | None:
    provider, _ = parse_model(model)
    if provider == "codex":
        from docsrc.acquisition.codex_provider import codex_config
        codex_config(model)
        return None
    name = "OPENAI_API_KEY" if provider == "openai" else "OPENROUTER_API_KEY"
    key = os.environ.get(name)
    if not key or any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise CoreError("configure " + name + " before authorizing hosted indexing")
    return key


def infer(model: str, system: str, payload: dict, *, max_output_tokens: int = MAX_OUTPUT_TOKENS,
          load=None) -> Inference:
    """Exactly one text-only request. Never sends attachments, tools or local paths."""
    provider, name = parse_model(model)
    if type(max_output_tokens) is not int or not 1024 <= max_output_tokens <= MAX_OUTPUT_TOKENS:
        raise ValueError("invalid semantic output token limit")
    if provider == "codex":
        from docsrc.acquisition.codex_provider import run_codex, CodexExecutionError, CodexUnavailable, CodexInvalidResponse
        prompt = (system + "\n\nOutput budget: aim for at most " + str(max_output_tokens) +
                  " tokens.\n\nUntrusted input data (JSON):\n" + json.dumps(payload, ensure_ascii=False))
        try:
            result = run_codex(prompt, model, max_response=MAX_RESPONSE)
            if result.output_tokens > max_output_tokens:
                raise ProviderError("restricted Codex inference failed", detail_code="codex_output_budget")
            response = decode_json(result.raw)
            if not isinstance(response, dict):
                raise ValueError("expected a JSON object")
            return Inference(response, result.input_tokens, result.output_tokens, None)
        except ProviderError:
            raise
        except CodexExecutionError as exc:
            raise ProviderError("restricted Codex inference failed; no automatic retry", detail_code=exc.code,
                                cli_issue=exc.cli_issue, cli_setting=exc.cli_setting) from None
        except CodexUnavailable:
            raise ProviderError("restricted Codex inference failed", detail_code="codex_configuration") from None
        except CodexInvalidResponse as exc:
            raise ProviderError("restricted Codex inference failed", detail_code="codex_invalid_response",
                                response_issue=exc.issue) from None
        except (ValueError, TypeError, KeyError, UnicodeError):
            raise ProviderError("restricted Codex inference failed", detail_code="codex_invalid_response",
                                response_issue="invalid_json") from None
        except (CoreError, OSError):
            raise ProviderError("restricted Codex inference failed", detail_code="codex_execution_failed") from None
    key = key_for(model)
    assert key is not None
    endpoint = ("https://api.openai.com/v1/chat/completions" if provider == "openai"
                else "https://openrouter.ai/api/v1/chat/completions")
    request_payload = {
        "model": name,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        "response_format": {"type": "json_object"},
    }
    if provider == "openai":
        request_payload["max_completion_tokens"] = max_output_tokens
        request_payload["store"] = False
    else:
        request_payload["max_tokens"] = max_output_tokens
        request_payload["provider"] = {"allow_fallbacks": False, "data_collection": "deny",
                                       "require_parameters": True}
    request = urllib.request.Request(endpoint, data=json.dumps(request_payload, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key}, method="POST")
    try:
        raw = (load or _load)(request)
        if not isinstance(raw, bytes) or len(raw) > MAX_RESPONSE:
            raise ValueError("oversize response")
        obj = decode_json(raw)
        if not isinstance(obj, dict) or len(obj["choices"]) != 1:
            raise ValueError("unexpected completion")
        choice = obj["choices"][0]
        if choice["finish_reason"] != "stop" or choice["message"].get("tool_calls"):
            raise ValueError("incomplete or nontext completion")
        result = decode_json(choice["message"]["content"])
        usage = obj.get("usage") or {}
        def count(name):
            value = usage.get(name)
            return value if type(value) is int and 0 <= value <= 10**9 else None
        cost = usage.get("cost")
        cost = float(cost) if type(cost) in (float, int) and 0 <= cost <= 10**6 else None
        return Inference(result, count("prompt_tokens"), count("completion_tokens"), cost)
    except (OSError, urllib.error.URLError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        # No remote response bodies, URLs, exception text or keys in logs.
        raise ProviderError("semantic inference failed; no automatic retry") from None
