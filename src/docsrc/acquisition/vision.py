"""Native vision JSON decoder and OpenAI-compatible request policy, extracted from the ingestor."""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

from .tls import tls_context
from typing import Callable

from .native_io import log

MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def progress_log(label: str | None, message: str) -> None:
    log(f"{label} {message}" if label else message)


class VisionJSONError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        raw_content: str = "",
        finish_reason: str | None = None,
        attempt_details: list[dict] | None = None,
        counts_toward_content_limit: bool = True,
    ):
        super().__init__(message)
        self.raw_content = raw_content
        self.finish_reason = finish_reason
        self.attempt_details = attempt_details or []
        self.counts_toward_content_limit = counts_toward_content_limit


class VisionRequestError(RuntimeError):
    """Per-file vision transport/provider failure."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        reason: str | None = None,
        retry_after: int | None = None,
        provider_attempts: int | None = None,
        total_wait_seconds: float | None = None,
        provider: str | None = None,
        chain_failures: list[dict] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.retry_after = retry_after
        self.provider_attempts = provider_attempts
        self.total_wait_seconds = total_wait_seconds
        self.provider = provider
        self.chain_failures = chain_failures or []


def provider_error_info(body: str) -> tuple[str | None, str | None, int | None]:
    """Extract OpenAI/OpenRouter-style error metadata without depending on it."""
    try:
        obj = json.loads(body)
    except Exception:
        return None, None, None

    err = obj.get("error") if isinstance(obj, dict) else None
    if not isinstance(err, dict):
        return None, None, None

    message = err.get("message")
    metadata = err.get("metadata")
    reason = metadata.get("reason") if isinstance(metadata, dict) else None

    retry_after = None
    if isinstance(metadata, dict):
        headers = metadata.get("headers")
        if isinstance(headers, dict):
            raw = headers.get("Retry-After") or headers.get("retry-after")
            try:
                retry_after = int(float(raw))
            except (TypeError, ValueError):
                pass

    return message, reason, retry_after


def retry_after_from_http_error(
    error: urllib.error.HTTPError,
    body: str,
) -> int | None:
    raw = None
    try:
        raw = error.headers.get("Retry-After")
    except Exception:
        pass

    if raw is not None:
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError):
            pass

    _, _, body_retry = provider_error_info(body)
    return body_retry


def extract_message_text(response: dict) -> tuple[str, str | None]:
    choice = (response.get("choices") or [{}])[0]
    finish_reason = choice.get("finish_reason")
    content = (choice.get("message") or {}).get("content", "")

    if isinstance(content, list):
        content = "".join(
            x.get("text", "")
            for x in content
            if isinstance(x, dict)
        )

    return str(content or ""), finish_reason


def isolate_json_object(content: str) -> str:
    content = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        content.strip(),
        flags=re.I,
    )
    a, b = content.find("{"), content.rfind("}")
    if a >= 0 and b > a:
        return content[a:b + 1]
    return content


def decode_model_json(content: str) -> tuple[dict, str | None]:
    """
    Decode one JSON object from model output.

    Handles common LLM formatting failures:
    - prose/code fences before or after the JSON;
    - a valid JSON object followed by harmless prose;
    - the exact same JSON object emitted twice.

    Distinct multiple JSON objects remain an error because silently choosing one
    could lose source material.
    """
    cleaned = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        content.strip(),
        flags=re.I,
    )

    first_brace = cleaned.find("{")
    if first_brace < 0:
        raise json.JSONDecodeError("No JSON object found", cleaned, 0)

    candidate = cleaned[first_brace:]

    last_error = None
    for strict in (True, False):
        decoder = json.JSONDecoder(strict=strict)
        try:
            obj, end = decoder.raw_decode(candidate)
        except json.JSONDecodeError as e:
            last_error = e
            continue

        if not isinstance(obj, dict):
            raise json.JSONDecodeError(
                "Top-level JSON value is not an object",
                candidate,
                0,
            )

        remainder = candidate[end:].strip()
        remainder = re.sub(
            r"^```(?:json)?\s*|\s*```$",
            "",
            remainder,
            flags=re.I,
        ).strip()

        if not remainder:
            return obj, None

        # Harmless prose after a complete object: accept the JSON but record it.
        if "{" not in remainder and "[" not in remainder:
            return obj, "ignored trailing non-JSON text"

        # A surprisingly common model failure is emitting the exact same JSON
        # object twice. Accept it only when the duplicate is identical.
        next_brace = remainder.find("{")
        if next_brace >= 0:
            second_candidate = remainder[next_brace:]
            try:
                second, second_end = decoder.raw_decode(second_candidate)
                second_rest = second_candidate[second_end:].strip()
                second_rest = re.sub(
                    r"^```(?:json)?\s*|\s*```$",
                    "",
                    second_rest,
                    flags=re.I,
                ).strip()

                if isinstance(second, dict) and second == obj and not second_rest:
                    return obj, "ignored duplicated JSON object"

                # If a second distinct object exists, do not guess which one is
                # authoritative.
                if isinstance(second, dict):
                    raise json.JSONDecodeError(
                        "Multiple distinct JSON objects returned",
                        candidate,
                        end,
                    )
            except json.JSONDecodeError as e:
                if "Multiple distinct JSON objects" in str(e):
                    raise
                # Fall through: unresolved trailing structured content.
                pass

        raise json.JSONDecodeError(
            "Extra structured data after complete JSON object",
            candidate,
            end,
        )

    assert last_error is not None
    raise last_error


def request_vision_json(
    *,
    base_url: str,
    key: str | None,
    payload: dict,
    attempts: int = 2,
    validator=None,
    progress_label: str | None = None,
    retry_content: bool = True,
    retry_quota: bool = True,
    load_response: Callable[[urllib.request.Request], bytes] | None = None,
    progress: Callable[[str | None, str], None] = progress_log,
) -> dict:
    """
    Call an OpenAI-compatible vision endpoint and require one usable JSON object.

    Retries transient network/5xx failures once by default.

    402/429 quota/rate-limit responses are retried only when `retry_quota`
    is true, normally only when there is no later active provider.

    Content/model retries (malformed JSON or semantic extraction failure) are
    optional. Dedicated tweet parsing disables them because retrying the same
    screenshot immediately with the same model rarely improves extraction.

    Authentication/model-configuration failures remain global fatal errors.
    """
    last_error = None
    last_content = ""
    last_finish_reason = None
    attempt_details = []
    retry_instruction = None
    requested_max_tokens = int(payload.get("max_tokens") or 4096)
    total_wait_seconds = 0.0

    for attempt in range(1, attempts + 1):
        request_payload = json.loads(json.dumps(payload))
        request_payload["max_tokens"] = requested_max_tokens

        if attempt > 1 and retry_instruction:
            content_items = request_payload["messages"][0]["content"]
            for item in content_items:
                if isinstance(item, dict) and item.get("type") == "text":
                    item["text"] += "\n\nRETRY REQUIREMENT: " + retry_instruction
                    break

        req = urllib.request.Request(
            base_url + "/chat/completions",
            data=json.dumps(request_payload).encode(),
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {key}"} if key else {}),
            },
            method="POST",
        )

        try:
            if load_response is None:
                with urllib.request.urlopen(req, timeout=180, context=tls_context()) as r:
                    raw = r.read(MAX_RESPONSE_BYTES + 1)
            else:
                raw = load_response(req)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise VisionRequestError("vision response exceeds byte budget")
            response = json.loads(raw)

        except urllib.error.HTTPError as e:
            body = e.read(MAX_RESPONSE_BYTES).decode(errors="replace")
            message, reason, body_retry = provider_error_info(body)
            retry_after = retry_after_from_http_error(e, body)
            if retry_after is None:
                retry_after = body_retry

            # These normally indicate bad global configuration/credentials.
            if e.code in {401, 403, 404}:
                raise VisionRequestError(
                    f"vision API HTTP {e.code}: credentials or configuration rejected",
                    status=e.code, reason="auth_error", provider="openrouter",
                ) from e

            last_error = (
                f"vision API HTTP {e.code}: "
                f"{message or body[:1200]}"
            )
            attempt_details.append({
                "attempt": attempt,
                "type": "http_error",
                "status": e.code,
                "provider_reason": reason,
                "retry_after": retry_after,
                "error": last_error,
            })

            retryable_budget = (
                e.code == 402
                and reason == "in_flight_budget_exhausted"
            )
            retryable_rate = e.code == 429
            retryable_server = 500 <= e.code <= 599

            if attempt < attempts and (
                retryable_server
                or (
                    retry_quota
                    and (retryable_budget or retryable_rate)
                )
            ):
                if retryable_budget or retryable_rate:
                    wait = (
                        retry_after
                        if retry_after is not None
                        else min(30, 2 ** (attempt - 1))
                    )
                else:
                    wait = min(5, 2 ** (attempt - 1))

                if retryable_budget:
                    progress(
                        progress_label,
                        f"WAIT OpenRouter in-flight budget exhausted; "
                        f"sleeping {wait}s before retry "
                        f"{attempt + 1}/{attempts}",
                    )
                elif retryable_rate:
                    progress(
                        progress_label,
                        f"WAIT provider rate limit; sleeping {wait}s before "
                        f"retry {attempt + 1}/{attempts}",
                    )
                else:
                    progress(
                        progress_label,
                        f"RETRY provider HTTP {e.code}; sleeping {wait}s "
                        f"before retry {attempt + 1}/{attempts}",
                    )
                total_wait_seconds += float(wait)
                time.sleep(wait)
                retry_instruction = None
                continue

            raise VisionRequestError(
                message or last_error,
                status=e.code,
                reason=reason,
                retry_after=retry_after,
                provider_attempts=attempt,
                total_wait_seconds=total_wait_seconds,
                provider="openrouter",
            )

        except urllib.error.URLError as e:
            last_error = f"vision API network error: {e}"
            attempt_details.append({
                "attempt": attempt,
                "type": "network_error",
                "error": last_error,
            })
            if attempt < attempts:
                wait = min(10, 2 ** (attempt - 1))
                progress(
                    progress_label,
                    f"RETRY network error; sleeping {wait}s before "
                    f"retry {attempt + 1}/{attempts}",
                )
                total_wait_seconds += float(wait)
                time.sleep(wait)
                retry_instruction = None
                continue
            raise VisionRequestError(
                last_error,
                provider_attempts=attempt,
                total_wait_seconds=total_wait_seconds,
                provider="openrouter",
            )

        content, finish_reason = extract_message_text(response)
        last_content = content
        last_finish_reason = finish_reason

        try:
            parsed, parse_warning = decode_model_json(content)
            if parse_warning:
                progress(
                    progress_label,
                    f"JSON warning: {parse_warning}",
                )
        except Exception as e:
            last_error = (
                f"invalid JSON: {e}"
                + (
                    f" (finish_reason={finish_reason})"
                    if finish_reason
                    else ""
                )
            )
            attempt_details.append({
                "attempt": attempt,
                "type": "invalid_json",
                "finish_reason": finish_reason,
                "parse_error": str(e),
                "response_chars": len(content),
                "raw_model_response": content,
            })

            if finish_reason == "length":
                requested_max_tokens = max(requested_max_tokens, 8000)
                retry_instruction = (
                    "The previous response was truncated. Return the same "
                    "schema, but be concise enough to complete the entire JSON "
                    "object. Do not omit the focal tweet text."
                )
            else:
                retry_instruction = (
                    "Your previous response was not valid JSON. Return exactly "
                    "one complete JSON object. Escape every quote, backslash, "
                    "tab, carriage return, and newline that occurs inside a "
                    "JSON string. Do not use Markdown fences."
                )

            if retry_content and attempt < attempts:
                progress(
                    progress_label,
                    f"RETRY invalid JSON on attempt {attempt}/{attempts}",
                )
                time.sleep(min(2, attempt))
                continue
            break

        if validator is not None:
            try:
                parsed = validator(parsed)
            except Exception as e:
                last_error = f"semantic extraction error: {e}"
                attempt_details.append({
                    "attempt": attempt,
                    "type": "semantic_error",
                    "finish_reason": finish_reason,
                    "error": str(e),
                    "response_chars": len(content),
                    "raw_model_response": content,
                })
                retry_instruction = (
                    "The previous response was valid JSON but did not satisfy "
                    f"the extraction requirement: {e}. Inspect the screenshot "
                    "again. It is being processed as a tweet screenshot, so "
                    "identify the visually selected/in-focus tweet and return "
                    "it in tweets[0]. In an A -> B reply chain with B selected "
                    "at the bottom, tweets[0] MUST use B's author/handle/text; "
                    "put A and other thread/reply context only in nested fields."
                )
                if retry_content and attempt < attempts:
                    progress(
                        progress_label,
                        f"RETRY extraction incomplete on attempt "
                        f"{attempt}/{attempts}: {e}",
                    )
                    time.sleep(min(2, attempt))
                    continue
                break

        return parsed

    raise VisionJSONError(
        f"vision extraction failed: {last_error}",
        raw_content=last_content,
        finish_reason=last_finish_reason,
        attempt_details=attempt_details,
    )
