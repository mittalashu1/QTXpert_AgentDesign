"""The bank practice app allows http, trusts user certificates and permits backups: none of that may go unreported."""
import zipfile

import pytest

from app.config import Settings
from app.schemas.autopilot import AutopilotAnalysis
from app.schemas.autopilot import QTXIRStep
from app.services import android_security
from app.services.android_security import android_security_findings, android_security_settings
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_report import _nonfunctional_checks
from app.services.autopilot_suite import AutopilotSuiteService
from tests.test_autopilot import _fixture_binary_manifest
from tests.test_autopilot_suite import _test_ir

WEAK = {"cleartext_traffic": True, "cleartext_domains": [], "user_certificates": True, "unrestricted_backup": True}


def _config(monkeypatch, xml):
    from lxml import etree

    monkeypatch.setattr(android_security, "_network_security_file", lambda _path: etree.fromstring(xml))


def test_defaults_follow_the_target_sdk(tmp_path):
    old = android_security_settings(tmp_path, {}, "27")
    new = android_security_settings(tmp_path, {}, "28")
    assert old["cleartext_traffic"] is True and new["cleartext_traffic"] is False
    # Android backs up app data when the manifest says nothing.
    assert new["unrestricted_backup"] is True


def test_explicit_safe_settings_have_no_findings(tmp_path):
    settings = android_security_settings(
        tmp_path, {"allowBackup": "false", "usesCleartextTraffic": "false"}, "27",
    )
    assert android_security_findings(settings) == []
    with_rules = android_security_settings(tmp_path, {"allowBackup": "true", "dataExtractionRules": "@resource"}, "34")
    assert android_security_findings(with_rules) == []


def test_network_security_file_overrides_the_manifest(monkeypatch, tmp_path):
    _config(monkeypatch, """<network-security-config><base-config cleartextTrafficPermitted="true">
        <trust-anchors><certificates src="system"/><certificates src="user"/></trust-anchors>
        </base-config></network-security-config>""")
    settings = android_security_settings(
        tmp_path, {"networkSecurityConfig": "@resource", "usesCleartextTraffic": "false", "allowBackup": "true"}, "29",
    )
    assert settings == WEAK
    assert len(android_security_findings(settings)) == 3


def test_debug_only_and_local_rules_do_not_reach_users(monkeypatch, tmp_path):
    _config(monkeypatch, """<network-security-config>
        <domain-config cleartextTrafficPermitted="true"><domain>10.0.2.2</domain></domain-config>
        <debug-overrides><trust-anchors><certificates src="user"/></trust-anchors></debug-overrides>
        </network-security-config>""")
    application = {"networkSecurityConfig": "@resource", "allowBackup": "false"}
    assert android_security_findings(android_security_settings(tmp_path, application, "34")) == []


def test_named_http_domain_is_reported(monkeypatch, tmp_path):
    _config(monkeypatch, """<network-security-config><domain-config cleartextTrafficPermitted="true">
        <domain>pay.example</domain></domain-config></network-security-config>""")
    settings = android_security_settings(tmp_path, {"networkSecurityConfig": "@resource", "allowBackup": "false"}, "34")
    assert android_security_findings(settings) == ["The app allows unencrypted (http) connections to pay.example"]


def test_an_unreadable_network_file_never_stops_the_analysis(tmp_path):
    apk = tmp_path / "app.apk"
    with zipfile.ZipFile(apk, "w") as archive:
        archive.writestr("AndroidManifest.xml", _fixture_binary_manifest())
        archive.writestr("res/xml/network.xml", b"network-security-config but not binary xml")
    settings = android_security_settings(apk, {"networkSecurityConfig": "@resource"}, "34")
    assert settings["network_security_file_read"] is False
    metadata = AutopilotPrototypeService._bounded_apk_manifest_metadata(apk)
    assert metadata["security_settings"]["unrestricted_backup"] is True
    assert "application_settings" not in metadata


def _analysis(**kw):
    return AutopilotAnalysis(
        job_id="weak", filename="bank.apk", sha256="d" * 64, target_kind="android", package_name="com.example.bank",
        target_sdk="29", debuggable=False, manifest_metadata_complete=True, main_activity="com.example.bank.Main",
        manifest_components=[{
            "kind": "activity", "name": "com.example.bank.Main", "exported": True, "permission": None,
            "has_intent_filter": True,
        }], **kw,
    )


def _run_security_case(analysis):
    test = _test_ir([
        QTXIRStep(action="static_assertion", description="Inspect Android application metadata"),
    ]).model_copy(update={"test_id": "QT-AUTO-SEC-001", "bucket": "security"})
    return AutopilotSuiteService(Settings(), prototype=object())._execute_static_test(test, analysis)


def test_security_case_fails_on_weak_settings_and_accepts_the_launcher():
    failed = _run_security_case(_analysis(security_settings=WEAK))
    assert failed.status == "failed"
    assert failed.evidence["findings"] == android_security_findings(WEAK)
    # A saved analysis without these settings, and a normal exported launcher, still pass.
    assert _run_security_case(_analysis()).status == "passed"


def test_report_names_each_weak_setting():
    check = next(item for item in _nonfunctional_checks(_analysis(security_settings=WEAK), None, True) if item.key == "security")
    assert check.status == "warning"
    assert all(finding in check.summary for finding in android_security_findings(WEAK))


@pytest.mark.parametrize("rule", [
    "A wrong current password is refused.",
    "Password is case-sensitive.",
    "The app stores no password as readable text.",
    "The username is required, the OTP is not shown again.",
])
def test_requirement_rules_are_not_redacted(rule):
    assert AutopilotPrototypeService._redact_context(rule) == rule


@pytest.mark.parametrize("secret", ["hunter2", "correct123", "refused-Horse1", "sunshine", '"the one"'])
def test_shared_secrets_are_still_redacted(secret):
    assert secret not in AutopilotPrototypeService._redact_context(f"The password is {secret}.")
