#!/usr/bin/env python3
"""A stand-in for `eigenmol-plugin-check --manifest-only --json`, for the tests.

It answers in the validator's JSON shape (`eigenmol-plugin-declaration-check`
schema 1). The answer is chosen by the manifest's own `x_test_answer` field
(`compliant`, `incomplete`, `legacy`, `invalid`; default: `legacy`), so a test
states what EigenMol's validator would say without needing EigenMol.
"""
import json
import sys

manifest = json.load(open(sys.argv[1], encoding="utf-8"))
answer = manifest.get("x_test_answer", "legacy")
report = {
    "format": "eigenmol-plugin-declaration-check",
    "schema_version": 1,
    "plugin_id": manifest.get("id", ""),
    "version": manifest.get("version", ""),
    "validator": {"name": "eigenmol-plugin-check", "version": "test"},
    "valid": answer != "invalid",
    "problems": [{"field": "actions[0].parameters[0].kind", "message": "`float` is not a parameter kind", "fatal": True}]
    if answer == "invalid" else [],
    "configuration": {
        "level": "" if answer == "invalid" else answer,
        "gaps": [{"field": "actions[0].parameters[0].meaning", "message": "`n` does not say what it is (`meaning`)", "fatal": False}]
        if answer == "incomplete" else [],
    },
}
print(json.dumps(report))
sys.exit(0 if answer != "invalid" else 1)
