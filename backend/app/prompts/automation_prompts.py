"""Prompt contract for turning written test cases into executable steps."""
from __future__ import annotations

import json


def draft_automation_prompt(target_kind: str, cases: list[dict], pages: list[dict]) -> tuple[str, str]:
    navigation = (
        'Start each case with {"action": "navigate", "value": "<path of an observed page>"}. '
        if target_kind == "web"
        else "The app is already open when a case starts, so never use navigate. "
    )
    system = (
        "You convert written test cases into executable UI steps for one application that has already been explored. "
        "Use only the controls listed for its observed pages. Copy each locator and strategy exactly as listed. "
        "Never invent, shorten or edit a locator. If a case needs a control that is not listed, return null automation "
        "for it and name the missing control in reason. Return one valid JSON object only, without markdown."
    )
    user = f"""Return exactly this JSON shape:
{{"cases": [
  {{"case_key": string,
    "automation": null or {{"target_kind": "{target_kind}", "steps": [step]}},
    "inputs": [{{"key": string, "kind": "username|password|invalid|data", "value": string or null}}],
    "reason": string or null}}
]}}

Each step contains only the fields shown for its action:
  {{"action": "navigate", "value": path}}
  {{"action": "tap", "locator": string, "strategy": string}}
  {{"action": "fill", "locator": string, "strategy": string, "input_key": string}}
  {{"action": "back"}}
  {{"action": "assert_text", "value": exact visible text}}
  {{"action": "assert_visible", "locator": string, "strategy": string}}

{navigation}Include every step the case needs, such as signing in first. Use fill for text fields and for
choosing an option in a list. End each case with an assertion that proves its expected result. For assert_text,
copy the wording the case gives for the application's message. If the case does not give the wording, assert a listed
control instead, or return null automation.

Every fill names its data with input_key in snake_case, and each key is described once in inputs:
  username and password are the saved test account. Set value to null for them.
  invalid is a value that must be rejected as a credential, such as a wrong password. Set value to null.
  data is any other value. Take it from the case's test_data or wording. Set value to null if the case gives none.
Never write a real password in the response.

INPUT JSON:
{json.dumps({"cases": cases, "pages": pages}, ensure_ascii=False)}"""
    return system, user
