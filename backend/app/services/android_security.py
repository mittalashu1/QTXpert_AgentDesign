"""Read the network and backup settings that an Android app declares about itself."""
import logging
import zipfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Android refuses unencrypted traffic by default from this target SDK.
_CLEARTEXT_OFF_BY_DEFAULT_SDK = 28
_MAX_CONFIG_BYTES = 64 * 1024
_MAX_SCANNED_BYTES = 16 * 1024 * 1024
# A build may reach a developer's own machine without encryption.
_LOCAL_DOMAINS = {"localhost", "127.0.0.1", "10.0.2.2", "10.0.3.2"}


def _is_true(value: str | None) -> bool:
    return str(value or "").casefold() == "true"


def android_security_settings(apk_path: Path, application: dict[str, str], target_sdk: str | None) -> dict[str, Any]:
    """Combine the manifest's application attributes with the network security file."""
    sdk = int(target_sdk) if str(target_sdk or "").isdigit() else 1
    has_backup_rules = "fullBackupContent" in application or "dataExtractionRules" in application
    settings: dict[str, Any] = {
        # Android backs up app data unless the manifest says otherwise.
        "unrestricted_backup": _is_true(application.get("allowBackup", "true")) and not has_backup_rules,
        "cleartext_traffic": (
            _is_true(application["usesCleartextTraffic"])
            if "usesCleartextTraffic" in application
            else sdk < _CLEARTEXT_OFF_BY_DEFAULT_SDK
        ),
        "cleartext_domains": [],
        "user_certificates": False,
    }
    if "networkSecurityConfig" in application:
        root = _network_security_file(apk_path)
        if root is None:
            settings["network_security_file_read"] = False
        else:
            settings.update(_network_rules(root, sdk))
    return settings


def _network_security_file(apk_path: Path):
    """Find the file by content, because release builds can shorten resource names."""
    scanned = 0
    try:
        with zipfile.ZipFile(apk_path) as archive:
            entries = [
                info for info in archive.infolist()
                if info.filename.startswith("res/") and info.filename.endswith(".xml")
                and 0 < info.file_size <= _MAX_CONFIG_BYTES
            ]
            # The usual folder first, so most apps need only a few reads.
            entries.sort(key=lambda info: not info.filename.startswith("res/xml"))
            for info in entries:
                scanned += info.file_size
                if scanned > _MAX_SCANNED_BYTES:
                    return None
                payload = archive.read(info)
                if b"network-security-config" not in payload and "network-security-config".encode("utf-16le") not in payload:
                    continue
                from androguard.core.axml import AXMLPrinter
                from loguru import logger as androguard_logger

                androguard_logger.disable("androguard")
                root = AXMLPrinter(payload).get_xml_obj()
                if root is not None and root.tag == "network-security-config":
                    return root
    except Exception as exc:  # noqa: BLE001 - an unusual file must not stop the whole analysis
        logger.warning("Android network security file could not be read: %s", type(exc).__name__)
    return None


def _network_rules(root, sdk: int) -> dict[str, Any]:
    # debug-overrides apply only to debuggable builds, so they do not reach users.
    cleartext = sdk < _CLEARTEXT_OFF_BY_DEFAULT_SDK
    domains: list[str] = []
    user_certificates = False
    for part in root.iter("base-config", "domain-config"):
        permitted = part.get("cleartextTrafficPermitted")
        if part.tag == "base-config":
            if permitted is not None:
                cleartext = _is_true(permitted)
        elif _is_true(permitted):
            domains.extend(
                name for name in ((item.text or "").strip() for item in part.findall("domain"))
                if name and name not in _LOCAL_DOMAINS
            )
        user_certificates = user_certificates or any(
            item.get("src") == "user" for item in part.findall("trust-anchors/certificates")
        )
    return {
        "cleartext_traffic": cleartext,
        "cleartext_domains": sorted(set(domains))[:20],
        "user_certificates": user_certificates,
    }


def android_security_findings(settings: dict[str, Any] | None) -> list[str]:
    """Describe each weak setting in plain words."""
    if not settings:
        return []
    findings = []
    if settings.get("cleartext_traffic"):
        findings.append("The app allows unencrypted (http) connections")
    elif settings.get("cleartext_domains"):
        findings.append(
            "The app allows unencrypted (http) connections to " + ", ".join(settings["cleartext_domains"])
        )
    if settings.get("user_certificates"):
        findings.append("The app trusts certificates that the phone's user adds, so its traffic can be intercepted")
    if settings.get("unrestricted_backup"):
        findings.append("Android may copy the app's private data into a backup (allowBackup has no rules)")
    return findings
