"""Validate browser fixture requests against the checked-in interface schemas."""
import json
from pathlib import Path
import subprocess

from jsonschema import Draft202012Validator, FormatChecker

root = Path(__file__).resolve().parents[1]
contracts = root / "contracts"
fixtures = root / "tests/fixtures"
caps = fixtures / "capabilities-v2.json"
partial = fixtures / "partial-status.json"
request = Draft202012Validator(
    json.loads((contracts / "CaptureRequest-v2.schema.json").read_text()),
    format_checker=FormatChecker(),
)
status = Draft202012Validator(
    json.loads((contracts / "CaptureStatus-v2.schema.json").read_text()),
    format_checker=FormatChecker(),
)
status.validate(json.loads(partial.read_text()))
cases = json.loads(subprocess.check_output(
    ["node", str(root / "tests/server-cases.mjs"), str(caps), str(partial)], cwd=root
))
for name, body in cases.items():
    request.validate(body)
    print("PASS", name)
print(f"{len(cases)} fixture requests and partial-status fixture validated")
