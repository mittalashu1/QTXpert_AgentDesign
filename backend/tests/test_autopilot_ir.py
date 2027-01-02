import pytest

from app.schemas.autopilot import (
    AutopilotAnalysis,
    AutopilotDiscoveryResult,
    AutopilotInputRequest,
    AutopilotSavedInput,
    AutopilotSetupProfile,
    AutopilotTest,
    DiscoveredControl,
    DiscoveredScreen,
    DiscoveredTransition,
    DiscoveryLocator,
    RuntimePromptChoice,
    RuntimePromptObservation,
)
from app.services.autopilot_ir import AutopilotIRCompiler, build_input_requests, credential_value_available


def _analysis(tests):
    return AutopilotAnalysis(
        job_id="11111111-1111-1111-1111-111111111111",
        filename="demo.apk",
        package_name="com.qtxpert.demo",
        sha256="0" * 64,
        tests=tests,
    )


def _control(control_id, label, *, risk="safe", clickable=True, locator="id", value=None):
    return DiscoveredControl(
        control_id=control_id,
        semantic_label=label,
        class_name="android.widget.Button",
        text=label,
        resource_id=value or f"com.qtxpert.demo:id/{control_id}",
        clickable=clickable,
        enabled=True,
        risk=risk,
        locators=[DiscoveryLocator(strategy=locator, value=value or f"com.qtxpert.demo:id/{control_id}", confidence=0.97)],
    )


def _discovery():
    login = _control("login", "Sign in")
    help_control = _control("help", "Help")
    support = _control("support", "Support")
    transfer = _control("transfer", "Transfer money", risk="blocked")
    return AutopilotDiscoveryResult(
        job_id="11111111-1111-1111-1111-111111111111",
        status="completed",
        provider="appium",
        started_at="2026-08-27T00:00:00+00:00",
        finished_at="2026-08-27T00:00:05+00:00",
        duration_seconds=5,
        device_name="Android Emulator",
        screen_count=2,
        control_count=4,
        safe_control_count=3,
        blocked_control_count=1,
        screens=[
            DiscoveredScreen(
                screen_id="screen-001",
                fingerprint="a" * 64,
                package_name="com.qtxpert.demo",
                activity_name=".MainActivity",
                controls=[login, help_control, transfer],
            ),
            DiscoveredScreen(
                screen_id="screen-002",
                fingerprint="b" * 64,
                package_name="com.qtxpert.demo",
                activity_name=".HelpActivity",
                controls=[support],
            ),
        ],
        transitions=[
            DiscoveredTransition(
                from_screen_id="screen-001",
                to_screen_id="screen-002",
                control_id="help",
                control_label="Help",
            )
        ],
    )


def test_qtx_ir_compiles_safe_smoke_to_executable_appium_python():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AUTO-SMOKE-001",
            suite="Smoke",
            title="Install and cold-launch application",
            priority="critical",
            objective="Launch safely",
            steps=["Launch"],
            expected=["Foreground package exists"],
        )
    ])

    bundle = AutopilotIRCompiler().compile_bundle(analysis)

    assert bundle.executable_count == 1
    assert bundle.discovery_required_count == 0
    generated = bundle.tests[0]
    assert generated.readiness == "executable"
    assert generated.schema_version == "qtx-ir/0.2"
    assert any(step.action == "capture_evidence" for step in generated.steps)
    compile(generated.appium_python, "<qtx-generated>", "exec")


def test_qtx_ir_does_not_fake_executability_before_runtime_discovery():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-001",
            suite="Functional",
            title="Authenticate retail customer",
            priority="critical",
            objective="Validate login",
            steps=["Tap Login", "Enter username", "Submit"],
            expected=["Dashboard is displayed"],
            source="ai",
        )
    ])

    bundle = AutopilotIRCompiler().compile_bundle(analysis)

    assert bundle.executable_count == 0
    assert bundle.discovery_required_count == 1
    generated = bundle.tests[0]
    assert generated.readiness == "discovery_required"
    assert "Runtime screen/element discovery" in generated.appium_python
    compile(generated.appium_python, "<qtx-generated>", "exec")


def test_qtx_ir_requires_approval_for_destructive_business_action():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-002",
            suite="Payments",
            title="Submit live transfer",
            priority="critical",
            objective="Validate transfer",
            steps=["Submit transfer"],
            expected=["Transfer completes"],
            source="ai",
            destructive=True,
            autonomous=False,
        )
    ])

    bundle = AutopilotIRCompiler().compile_bundle(analysis, _discovery())

    assert bundle.approval_required_count == 1
    generated = bundle.tests[0]
    assert generated.readiness == "approval_required"
    assert all(step.safe_for_autopilot is False for step in generated.steps)
    assert "Explicit customer approval" in generated.appium_python
    compile(generated.appium_python, "<qtx-generated>", "exec")


def test_qtx_ir_background_recovery_is_executable_and_uses_package_hint():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AUTO-SMOKE-002",
            suite="Smoke",
            title="Background and foreground recovery",
            priority="high",
            objective="Validate lifecycle",
            steps=["Background", "Restore"],
            expected=["Application recovers"],
        )
    ])

    generated = AutopilotIRCompiler().compile_bundle(analysis).tests[0]

    assert generated.readiness == "executable"
    assert "com.qtxpert.demo" in generated.appium_python
    assert "background_app" in generated.appium_python
    assert "activate_app" in generated.appium_python
    compile(generated.appium_python, "<qtx-generated>", "exec")


def test_runtime_discovery_promotes_resolved_safe_journey():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-010",
            suite="Navigation",
            title="Open help and verify support",
            priority="medium",
            objective="Validate support navigation",
            steps=["Open Help", "Verify Support"],
            expected=["Support is visible"],
            source="ai",
        )
    ])

    bundle = AutopilotIRCompiler().compile_bundle(analysis, _discovery())
    generated = bundle.tests[0]

    assert bundle.discovery_used is True
    assert bundle.promoted_count == 1
    assert generated.readiness == "executable"
    assert generated.promoted_by_discovery is True
    assert [step.action for step in generated.steps[:2]] == ["tap", "assert_visible"]
    assert generated.steps[0].screen_id == "screen-001"
    assert generated.steps[1].screen_id == "screen-002"
    assert generated.steps[0].locator_confidence == 0.97
    compile(generated.appium_python, "<qtx-generated>", "exec")


def test_runtime_case_resolves_against_observed_screen_when_launch_route_is_unknown():
    discovery = _discovery().model_copy(update={"transitions": []})
    analysis = _analysis([
        AutopilotTest(
            id="QT-RUNTIME-FUNC-POS-UNREACHABLE",
            suite="Functional · Positive",
            title="Help journey — activate Help on the observed Help screen",
            priority="high",
            objective="Exercise an observed safe control.",
            steps=["Launch application", "Tap Support", "Verify Support"],
            expected=["Support is visible"],
            runtime_screen_id="screen-002",
        )
    ])

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert generated.readiness == "executable"
    assert [step.screen_id for step in generated.steps[:3]] == ["screen-002", "screen-002", "screen-002"]

def test_native_back_journey_uses_post_action_evidence_without_stale_target_locator():
    back = _control("back", "Back")
    login = _control("login", "Login")
    discovery = _discovery().model_copy(
        update={
            "screens": [
                _discovery().screens[1].model_copy(update={"controls": [back]}),
                _discovery().screens[0].model_copy(update={"controls": [login]}),
            ],
            "transitions": [
                DiscoveredTransition(
                    from_screen_id="screen-002",
                    to_screen_id="screen-001",
                    control_id="back",
                    control_label="Back",
                )
            ],
        }
    )
    analysis = _analysis([
        AutopilotTest(
            id="QT-AUTO-BACK-001",
            suite="Functional",
            title="Return from the observed screen",
            priority="high",
            objective="Validate safe back navigation",
            steps=["Tap Back"],
            expected=["Login is visible"],
            source="deterministic",
        )
    ])

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert generated.readiness == "executable"
    assert [step.action for step in generated.steps] == ["tap", "capture_evidence"]
    assert generated.steps[0].locator_value.endswith("/back")
    compile(generated.appium_python, "<qtx-generated-back>", "exec")


def test_qtx_ir_carries_only_observed_alternate_locators_for_runtime_retry():
    help_control = _control("help", "Help")
    help_control = help_control.model_copy(
        update={
            "locators": [
                DiscoveryLocator(strategy="id", value="com.qtxpert.demo:id/help", confidence=0.97),
                DiscoveryLocator(strategy="accessibility_id", value="Help", confidence=0.96),
            ]
        }
    )
    discovery = _discovery().model_copy(
        update={
            "screens": [
                _discovery().screens[0].model_copy(
                    update={"controls": [help_control, _control("transfer", "Transfer money", risk="blocked")]}
                ),
                _discovery().screens[1],
            ]
        }
    )
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-LOCATOR-FALLBACK",
            suite="Functional",
            title="Open Help",
            priority="medium",
            objective="Verify an observed safe help destination.",
            steps=["Tap Help", "Verify Support"],
            expected=["Support is visible"],
            source="ai",
        )
    ])

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]
    tap = next(step for step in generated.steps if step.action == "tap")

    assert tap.locator_strategy == "id"
    assert [(locator.strategy, locator.value) for locator in tap.locator_fallbacks] == [
        ("accessibility_id", "Help")
    ]


def test_generated_evidence_scripts_redact_runtime_values():
    mobile_analysis = _analysis([
        AutopilotTest(
            id="QT-AUTO-SMOKE-001",
            suite="Smoke",
            title="Install and cold-launch application",
            priority="critical",
            objective="Launch safely",
        )
    ])
    mobile_script = AutopilotIRCompiler().compile_bundle(mobile_analysis).tests[0].appium_python
    assert "_redact_page_source" in mobile_script
    compile(mobile_script, "<qtx-generated-mobile>", "exec")

    web_analysis = mobile_analysis.model_copy(update={
        "platform": "web",
        "target_kind": "web",
        "target_url": "https://example.test",
    })
    web_script = AutopilotIRCompiler().compile_bundle(web_analysis).tests[0].appium_python
    assert "_redact_html" in web_script
    compile(web_script, "<qtx-generated-web>", "exec")


@pytest.mark.parametrize("include_failed_retry", [False, True])
@pytest.mark.parametrize("semantic_clickable", [True, False])
def test_authentication_steps_are_injected_before_observed_sign_in(include_failed_retry, semantic_clickable):
    username = DiscoveredControl(
        control_id="user",
        semantic_label="User ID / email",
        class_name="android.widget.EditText",
        resource_id="com.qtxpert.demo:id/user",
        input_capable=True,
        input_kind="credential",
        locators=[DiscoveryLocator(strategy="id", value="com.qtxpert.demo:id/user", confidence=0.97)],
    )
    password = DiscoveredControl(
        control_id="password",
        semantic_label="Password",
        class_name="android.widget.EditText",
        resource_id="com.qtxpert.demo:id/password",
        input_capable=True,
        input_kind="credential",
        locators=[DiscoveryLocator(strategy="id", value="com.qtxpert.demo:id/password", confidence=0.97)],
    )
    sign_in = _control("sign-in", "Sign in").model_copy(update={"clickable": semantic_clickable})
    dashboard = _control("dashboard", "Dashboard")
    home_tab = _control("home", "Home Tab 1 of 4").model_copy(update={"selected": True})
    cards_tab = _control("cards", "Cards Tab 3 of 4")
    discovery = _discovery().model_copy(update={
        "screens": [
            _discovery().screens[0].model_copy(update={"controls": [username, password, sign_in]}),
            _discovery().screens[1].model_copy(update={"controls": [dashboard, home_tab, cards_tab]}),
        ],
        "transitions": [
            DiscoveredTransition(
                from_screen_id="screen-001",
                to_screen_id="screen-002",
                control_id="sign-in",
                control_label="Sign in",
            )
        ],
    })
    if include_failed_retry:
        discovery.transitions.append(DiscoveredTransition(
            from_screen_id="screen-001",
            to_screen_id="screen-001",
            control_id="sign-in",
            control_label="Sign in",
            duplicate_state=True,
        ))
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-AUTH-REPLAY",
            suite="Functional · Positive",
            title="Authenticate and open the dashboard",
            priority="critical",
            objective="Validate a safe non-production sign-in journey.",
            steps=["Launch application", "Tap Sign in", "Verify Dashboard"],
            expected=["Dashboard is visible"],
            source="ai",
            requires_auth=True,
        )
    ])
    setup = AutopilotSetupProfile(
        job_id=analysis.job_id,
        credential_reference="qtxpert://credentials/uat",
        safe_authentication_approved=True,
    )

    generated = AutopilotIRCompiler().compile_bundle(
        analysis,
        discovery,
        setup,
        input_values={"__username": "qa@example.test", "__password": "not-a-real-secret"},
    ).tests[0]

    assert generated.readiness == "executable"
    assert [step.action for step in generated.steps[:5]] == [
        "launch_app", "fill", "fill", "tap", "assert_visible",
    ]
    assert all(step.value is None for step in generated.steps if step.action == "fill")
    assert "not-a-real-secret" not in generated.model_dump_json()
    assert "not-a-real-secret" not in generated.appium_python
    compile(generated.appium_python, "<qtx-generated>", "exec")

    navigation = analysis.tests[0].model_copy(update={
        "runtime_screen_id": "screen-002",
        "steps": ["Launch application", "Tap Sign in", "Verify selected tab Home Tab 1 of 4", "Verify Dashboard"],
    })
    values = {"__username": "qa@example.test", "__password": "not-a-real-secret"}
    compiler = AutopilotIRCompiler()
    grouped = compiler.compile_test(navigation, analysis, discovery, setup, values, full_uat=True)
    assert grouped.sign_in_setup_count == 4
    functional = compiler.compile_test(navigation, analysis, discovery, setup, values)
    assert functional.sign_in_setup_count == grouped.sign_in_setup_count
    assert grouped.steps[4].assertion == "selected"
    assert grouped.steps[4].screen_id == "screen-002"
    assert [step.action for step in grouped.steps[:4]] == ["launch_app", "fill", "fill", "tap"]
    compile(grouped.appium_python, "<qtx-generated>", "exec")

    for override in ({"runtime_screen_id": "screen-001"}, {"requires_test_data": True}):
        isolated = compiler.compile_test(navigation.model_copy(update=override), analysis, discovery, setup, values, full_uat=True)
        assert isolated.sign_in_setup_count == 0

    cards = navigation.model_copy(update={"steps": [
        "Launch application", "Tap Sign in", "Tap Cards Tab 3 of 4", "Verify selected tab Cards Tab 3 of 4",
    ]})
    grouped_cards = compiler.compile_test(cards, analysis, discovery, setup, values, full_uat=True)
    assert grouped_cards.sign_in_setup_count == 4
    assert grouped_cards.steps[4].expected_resulting_screen_id is None
    assert grouped_cards.steps[5].assertion == "selected"


def test_tab_activation_asserts_its_selected_state_without_a_destination_edge():
    label = "Investments Tab 2 of 4"
    discovery = _discovery()
    discovery.screens[0].controls.append(_control("investments", label))
    analysis = _analysis([AutopilotTest(
        id="QT-RUNTIME-INVESTMENTS-TAB", suite="Functional", title="Activate Investments",
        objective="Verify the observed tab becomes selected.", priority="high",
        steps=["Launch application", f"Tap {label}", f"Verify selected tab {label}"],
        expected=[f"{label} is selected"],
    )])

    case = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert case.readiness == "executable"
    assertion = next(step for step in case.steps if step.action == "assert_visible")
    assert assertion.target == label
    assert assertion.assertion == "selected"
    assert "_wait_for_tab_selection" in case.appium_python
    compile(case.appium_python, "<qtx-generated>", "exec")


def test_generic_submit_is_only_auth_safe_with_credential_controls():
    compiler = AutopilotIRCompiler()
    username = DiscoveredControl(
        control_id="user",
        semantic_label="field1",
        class_name="android.widget.EditText",
        input_capable=True,
        input_kind="credential",
        locators=[DiscoveryLocator(strategy="id", value="com.qtxpert.demo:id/user", confidence=0.97)],
    )
    password = DiscoveredControl(
        control_id="password",
        semantic_label="field2",
        class_name="android.widget.EditText",
        input_capable=True,
        input_kind="credential",
        locators=[DiscoveryLocator(strategy="id", value="com.qtxpert.demo:id/password", confidence=0.97)],
    )
    submit = _control("submit", "Submit", risk="blocked")
    screen = DiscoveredScreen(
        screen_id="screen-login",
        fingerprint="c" * 64,
        controls=[username, password, submit],
    )

    assert compiler._is_auth_submit_control(submit, screen.controls) is True
    assert compiler._best_control(screen, "Submit", interaction=True) is submit


def test_generic_submit_with_unknown_fields_does_not_inject_authentication():
    compiler = AutopilotIRCompiler()
    fields = [
        DiscoveredControl(
            control_id="field-1",
            semantic_label="field1",
            class_name="input",
            input_capable=True,
            locators=[DiscoveryLocator(strategy="id", value="field1", confidence=0.97)],
        ),
        DiscoveredControl(
            control_id="field-2",
            semantic_label="field2",
            class_name="input",
            input_capable=True,
            locators=[DiscoveryLocator(strategy="id", value="field2", confidence=0.97)],
        ),
    ]
    submit = _control("submit", "Submit", risk="blocked")

    assert compiler._is_auth_submit_control(submit, [*fields, submit]) is False


def test_input_dependent_journey_remains_discovery_required_after_discovery():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-011",
            suite="Authentication",
            title="Sign in",
            priority="critical",
            objective="Authenticate",
            steps=["Tap Sign in", "Enter username"],
            expected=["Home is visible"],
            source="ai",
        )
    ])

    generated = AutopilotIRCompiler().compile_bundle(analysis, _discovery()).tests[0]

    assert generated.readiness == "discovery_required"
    assert generated.promoted_by_discovery is False
    assert "Input/test-data step" in (generated.readiness_reason or "")


def test_runtime_input_is_promoted_only_when_encrypted_value_is_available():
    input_control = DiscoveredControl(
        control_id="username",
        semantic_label="Username",
        class_name="android.widget.EditText",
        resource_id="com.qtxpert.demo:id/username",
        input_capable=True,
        input_kind="credential",
        locators=[DiscoveryLocator(strategy="id", value="com.qtxpert.demo:id/username", confidence=0.97)],
    )
    discovery = _discovery().model_copy(update={
        "screens": [
            _discovery().screens[0].model_copy(update={"controls": [input_control]}),
        ],
    })
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-INPUT",
            suite="Functional · Positive",
            title="Accept a username",
            priority="high",
            objective="Validate username entry",
            steps=["Enter username", "Verify username"],
            expected=["Username is visible"],
            source="ai",
        )
    ])

    pending = AutopilotIRCompiler().compile_bundle(analysis, discovery)
    assert pending.tests[0].readiness == "discovery_required"
    assert "Input value is not available" in (pending.tests[0].readiness_reason or "")
    key = AutopilotIRCompiler._runtime_input_key("screen-001", "username", "credential")

    ready = AutopilotIRCompiler().compile_bundle(
        analysis,
        discovery,
        input_values={key: "qa.investor@example.test"},
    )
    generated = ready.tests[0]
    assert generated.readiness == "executable"
    fill = next(step for step in generated.steps if step.action == "fill")
    assert fill.input_key == key
    assert fill.value is None
    assert "qa.investor@example.test" not in generated.model_dump_json()
    assert "runtime_inputs" in generated.appium_python


def test_autonomous_candidate_uses_bounded_synthetic_value_for_non_sensitive_input():
    address = DiscoveredControl(
        control_id="address",
        semantic_label="Address",
        class_name="android.widget.EditText",
        resource_id="com.qtxpert.demo:id/address",
        input_capable=True,
        input_kind="test_data",
        locators=[DiscoveryLocator(strategy="id", value="com.qtxpert.demo:id/address", confidence=0.97)],
    )
    discovery = _discovery().model_copy(update={
        "screens": [_discovery().screens[0].model_copy(update={"controls": [address]})],
        "screen_count": 1,
        "control_count": 1,
        "safe_control_count": 0,
        "blocked_control_count": 0,
        "transitions": [],
    })
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-SYNTHETIC-INPUT",
            suite="Functional · Positive",
            title="Probe address entry",
            priority="high",
            objective="Validate a non-sensitive address field",
            steps=["Enter a valid value into Address", "Verify Address is accepted"],
            expected=["Address is accepted"],
            source="deterministic",
            requires_test_data=True,
            autonomous_candidate=True,
            synthetic_data_strategy="valid_field_probe",
        )
    ])

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert generated.readiness == "executable"
    fill = next(step for step in generated.steps if step.action == "fill")
    assert fill.value == "12 Example Street, Dubai"
    assert generated.autonomous_candidate is True


def test_blocked_control_cannot_be_promoted_to_tap():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-012",
            suite="Payments",
            title="Open transfer",
            priority="high",
            objective="Navigate to transfer",
            steps=["Tap Transfer money", "Verify Transfer money"],
            expected=["Transfer money is visible"],
            source="ai",
        )
    ])

    generated = AutopilotIRCompiler().compile_bundle(analysis, _discovery()).tests[0]

    assert generated.readiness == "discovery_required"
    assert generated.promoted_by_discovery is False
    assert "No high-confidence safe control" in (generated.readiness_reason or "")


def test_setup_references_resolve_data_gate_before_discovery_promotion():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-020",
            suite="Authenticated navigation",
            title="Open authenticated help",
            priority="high",
            objective="Validate a safe signed-in navigation path",
            steps=["Open Help", "Verify Support"],
            expected=["Support is visible"],
            source="ai",
            requires_auth=True,
            requires_test_data=True,
        )
    ])

    pending = AutopilotIRCompiler().compile_bundle(analysis, _discovery())
    assert pending.tests[0].readiness == "discovery_required"
    assert "credential reference" in (pending.tests[0].readiness_reason or "")
    assert "credential reference" in pending.setup_missing_fields

    setup = AutopilotSetupProfile(
        job_id=analysis.job_id,
        credential_reference="qtxpert://credentials/investnation-uat",
        account_role="Retail investor",
        environment_name="UAT",
        test_data_reference="dataset://investnation/synthetic-investor-01",
        reset_hook_reference="hook://investnation/reset-investor-01",
        safe_authentication_approved=True,
        provided_fields=[
            "credential_reference", "account_role", "environment_name",
            "test_data_reference", "reset_hook_reference", "safe_authentication_approved",
        ],
    )
    ready = AutopilotIRCompiler().compile_bundle(analysis, _discovery(), setup)
    assert ready.tests[0].readiness == "executable"
    assert ready.tests[0].promoted_by_discovery is True
    assert ready.setup_missing_fields == []


def test_observed_autonomous_uat_does_not_wait_for_business_role_metadata():
    analysis = _analysis([
        AutopilotTest(
            id="QT-RUNTIME-UAT-POS",
            suite="UAT · Positive",
            title="Reach the observed help journey",
            priority="high",
            objective="Replay the observed read-only journey",
            steps=["Tap Help", "Verify Support"],
            expected=["Support is visible"],
            bucket="uat",
            requires_auth=True,
            autonomous_candidate=True,
        )
    ])
    setup = AutopilotSetupProfile(
        job_id=analysis.job_id,
        credential_reference="qtxpert://credentials/uat",
        safe_authentication_approved=True,
    )

    bundle = AutopilotIRCompiler().compile_bundle(analysis, _discovery(), setup)

    assert bundle.setup_missing_fields == []
    assert bundle.tests[0].readiness == "executable"


def test_input_checkpoint_groups_dependencies_by_safe_reference():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-AUTH",
            suite="Functional",
            title="Authenticate customer",
            priority="high",
            objective="Validate a non-production sign-in",
            requires_auth=True,
            requires_test_data=True,
        ),
        AutopilotTest(
            id="QT-AI-UAT",
            suite="UAT",
            title="Confirm customer acceptance journey",
            priority="high",
            objective="Validate signed-off acceptance criteria",
            bucket="uat",
            requires_auth=True,
            requires_test_data=True,
        ),
    ])

    requests = build_input_requests(analysis)

    # Sign-in is the first actionable checkpoint.  References such as an API
    # oracle or reset hook come later, after the user has been shown the
    # concrete User ID/password requirement.
    assert requests[0].key == "credential_reference"

    by_key = {request.key: request for request in requests}
    assert set(by_key) == {
        "credential_reference",
        "account_role",
        "safe_authentication_approved",
        "test_data_reference",
        "reset_hook_reference",
        "acceptance_criteria_reference",
    }
    assert by_key["credential_reference"].sensitive is True
    assert by_key["credential_reference"].credential_bundle is True
    assert "sign in" in by_key["credential_reference"].question.lower()
    assert "user id" in (by_key["credential_reference"].placeholder or "").lower()
    assert set(by_key["credential_reference"].required_for) == {"QT-AI-AUTH", "QT-AI-UAT"}
    assert all(request.status == "pending" for request in requests)


def test_legacy_credential_reference_decision_does_not_hide_sign_in_fields():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-LEGACY-AUTH",
            suite="Functional",
            title="Authenticate customer",
            priority="high",
            objective="Validate a non-production sign-in",
            requires_auth=True,
        )
    ])
    setup = AutopilotSetupProfile(
        job_id=analysis.job_id,
        input_decisions={"credential_reference": "provide"},
        saved_inputs=[
            AutopilotSavedInput(
                key="credential_reference",
                label="Approved credential-set reference",
                category="credential",
                decision="provide",
                has_value=True,
            )
        ],
    )

    assert credential_value_available(setup) is False
    requests = build_input_requests(analysis, setup)
    assert requests[0].key == "credential_reference"
    assert requests[0].credential_bundle is True


def test_runtime_sign_in_requires_encrypted_value_for_each_field():
    username = AutopilotInputRequest(
        key="runtime_user",
        label="Sign-in · Username · User ID / email",
        category="credential",
        reason="A non-production sign-in value is required.",
        source="runtime",
        input_hint="username",
        screen_id="screen-001",
        control_id="user",
        field_type="credential",
    )
    password = username.model_copy(
        update={
            "key": "runtime_password",
            "label": "Sign-in · Password",
            "input_hint": "password",
            "control_id": "password",
        }
    )
    base = dict(
        job_id="11111111-1111-1111-1111-111111111111",
        credential_reference="legacy://reference",
        runtime_input_requests=[username, password],
        input_decisions={"runtime_user": "provide", "runtime_password": "provide"},
    )
    incomplete = AutopilotSetupProfile(
        **base,
        saved_inputs=[AutopilotSavedInput(key="runtime_user", job_id="11111111-1111-1111-1111-111111111111", label=username.label, category="credential", decision="provide", has_value=True)],
    )
    assert credential_value_available(incomplete) is False

    complete = incomplete.model_copy(
        update={
            "saved_inputs": [
                AutopilotSavedInput(key="runtime_user", job_id="11111111-1111-1111-1111-111111111111", label=username.label, category="credential", decision="provide", has_value=True),
                AutopilotSavedInput(key="runtime_password", job_id="11111111-1111-1111-1111-111111111111", label=password.label, category="credential", decision="provide", has_value=True),
            ]
        }
    )
    assert credential_value_available(complete) is True


def test_safe_authentication_input_decision_counts_as_approval():
    analysis = _analysis([
        AutopilotTest(
            id="QT-AI-010",
            suite="Functional",
            title="Authenticate customer",
            priority="high",
            objective="Validate a non-production sign-in",
            steps=["Open Help", "Verify Support"],
            expected=["Support is visible"],
            requires_auth=True,
        )
    ])
    setup = AutopilotSetupProfile(
        job_id=analysis.job_id,
        credential_reference="qtxpert://credentials/uat",
        account_role="Retail investor",
        safe_authentication_approved=False,
        input_decisions={"safe_authentication_approved": "provide"},
        provided_fields=["credential_reference", "account_role"],
    )

    bundle = AutopilotIRCompiler().compile_bundle(analysis, _discovery(), setup)

    assert bundle.tests[0].readiness == "executable"
    assert "safe authentication approval" not in bundle.setup_missing_fields


def test_short_assertion_does_not_match_a_longer_unrelated_control():
    compiler = AutopilotIRCompiler()
    email = _control("email", "Email address")
    screen = DiscoveredScreen(
        screen_id="screen-email",
        fingerprint="email-fingerprint",
        controls=[email],
    )

    assert compiler._semantic_score("EM", email) == 0
    assert compiler._best_control(screen, "EM", interaction=False) is None
    assert compiler._best_control(screen, "Email address", interaction=False) is email


def test_exact_date_label_wins_over_similar_observed_dates():
    compiler = AutopilotIRCompiler()
    start = _control("from_date", "From Date *", risk="review")
    populated_start = _control("populated_from_date", "From Date * 15 Jun 2026", risk="review")
    end = _control("to_date", "To Date *", risk="review")
    screen = DiscoveredScreen(
        screen_id="screen-statement",
        fingerprint="statement-filters",
        controls=[start, populated_start, end],
    )

    assert compiler._best_control(screen, "To Date *", interaction=True, allow_full_uat=True) is end
    assert compiler._best_control(screen, "To Date *", interaction=False) is end
    assert compiler._best_control(screen, "To Date *", interaction=True) is None

    duplicate = _control("duplicate_date", "To Date *", risk="review")
    ambiguous = screen.model_copy(update={"controls": [*screen.controls, duplicate]})
    assert compiler._best_control(ambiguous, "To Date *", interaction=True, allow_full_uat=True) is None






def test_observed_prompt_choice_compiles_to_executable_ir():
    prompt = RuntimePromptObservation(
        prompt_id="location-prompt-01",
        kind="location_settings",
        title="Location settings prompt",
        observation_ref="runtime-prompt:location-prompt-01",
        choices=[
            RuntimePromptChoice(
                key="turn-on",
                label="Turn on",
                decision="allow",
                outcome_status="observed",
                locators=[
                    DiscoveryLocator(
                        strategy="xpath",
                        value='//*[@text="Turn on"]',
                        confidence=0.88,
                    )
                ],
            )
        ],
    )
    discovery = _discovery().model_copy(update={"runtime_prompts": [prompt], "target_ready": True})
    test_case = AutopilotTest(
        id="QT-RUNTIME-PROMPT-ALLOW-01",
        suite="Permissions",
        bucket="permissions",
        title="Location settings prompt — choose Turn on",
        objective="Exercise the observed allow choice and verify app recovery.",
        steps=["Launch application", "Choose Turn on"],
        expected=["The app returns to its own UI"],
        autonomous_candidate=True,
        runtime_prompt_id=prompt.prompt_id,
        runtime_prompt_choice="turn-on",
    )
    analysis = _analysis([test_case])

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert generated.readiness == "executable"
    assert generated.promoted_by_discovery is True
    assert [step.action for step in generated.steps] == [
        "launch_app",
        "prompt_choice",
        "inspect_ui",
        "capture_evidence",
    ]
    assert generated.steps[1].target == "location_settings"
    assert generated.steps[1].value == "turn-on"
    assert generated.steps[1].locator_value == '//*[@text="Turn on"]'
    assert "_runtime_prompt_kind" in generated.appium_python
    assert "_external_prompt_surface" in generated.appium_python
    compile(generated.appium_python, "<qtx-generated-prompt>", "exec")


def test_prompt_after_saved_sign_in_compiles_replay_route_without_serializing_credentials():
    compiler = AutopilotIRCompiler()
    screen = _discovery().screens[0]
    username = DiscoveredControl(
        control_id="username",
        semantic_label="Username",
        class_name="android.widget.EditText",
        input_capable=True,
        input_kind="credential",
        locators=[DiscoveryLocator(strategy="id", value="user-field", confidence=0.98)],
    )
    password = DiscoveredControl(
        control_id="password",
        semantic_label="Password",
        class_name="android.widget.EditText",
        input_capable=True,
        input_kind="credential",
        locators=[DiscoveryLocator(strategy="id", value="password-field", confidence=0.98)],
    )
    submit = _control("submit", "Sign in")
    login_screen = screen.model_copy(update={"controls": [username, password, submit]})
    prompt = RuntimePromptObservation(
        prompt_id="post-login-permission",
        kind="runtime_permission",
        source_screen_id=login_screen.screen_id,
        trigger_control_id="submit",
        choices=[
            RuntimePromptChoice(
                key="allow",
                label="Allow while using",
                decision="allow",
                locators=[DiscoveryLocator(strategy="id", value="allow", confidence=0.99)],
            )
        ],
    )
    discovery = _discovery().model_copy(update={
        "screens": [login_screen],
        "transitions": [],
        "runtime_prompts": [prompt],
        "target_ready": True,
    })
    username_key = compiler._runtime_input_key(login_screen.screen_id, "username", "credential")
    password_key = compiler._runtime_input_key(login_screen.screen_id, "password", "credential")
    analysis = _analysis([
        AutopilotTest(
            id="QT-RUNTIME-PROMPT-POST-LOGIN-ALLOW",
            suite="Permissions",
            title="Choose allow on the post-login permission prompt",
            objective="Verify the observed permission choice after sign-in.",
            steps=["Choose Allow"],
            expected=["The application remains usable."],
            bucket="permissions",
            runtime_prompt_id=prompt.prompt_id,
            runtime_prompt_choice="allow",
        )
    ])

    generated = compiler.compile_bundle(
        analysis,
        discovery,
        input_values={username_key: "uat-user", password_key: "uat-password"},
    ).tests[0]

    assert generated.readiness == "executable"
    assert [step.action for step in generated.steps] == [
        "launch_app", "fill", "fill", "tap", "prompt_choice", "inspect_ui", "capture_evidence"
    ]
    serialized = generated.model_dump_json()
    assert "uat-user" not in serialized
    assert "uat-password" not in serialized
    assert generated.steps[1].input_key == username_key
    assert generated.steps[2].input_key == password_key

def test_planned_prompt_choice_compiles_for_prompt_only_replay_without_app_page():
    prompt = RuntimePromptObservation(
        prompt_id="permission-planned",
        kind="runtime_permission",
        title="Location permission",
        choices=[
            RuntimePromptChoice(
                key="allow",
                label="Allow",
                decision="allow",
                locators=[DiscoveryLocator(strategy="accessibility_id", value="Allow", confidence=0.99)],
                outcome_status="planned",
            )
        ],
    )
    analysis = _analysis([
        AutopilotTest(
            id="QT-RUNTIME-PROMPT-PLANNED",
            suite="Permissions",
            title="Location permission grant behavior",
            priority="high",
            objective="Exercise the selected permission branch and verify app recovery.",
            steps=["Choose Allow"],
            expected=["The app returns to its own UI or a new native prompt."],
            bucket="permissions",
            runtime_prompt_id=prompt.prompt_id,
            runtime_prompt_choice="allow",
        )
    ])
    discovery = _discovery().model_copy(update={
        "runtime_prompts": [prompt],
        "target_ready": True,
        "interactive_surface_ready": False,
        "status": "partial",
        "last_attempt_status": "partial",
    })

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert generated.readiness == "executable"
    assert generated.promoted_by_discovery is True
    assert [step.action for step in generated.steps] == [
        "launch_app", "prompt_choice", "inspect_ui", "capture_evidence"
    ]
    assert generated.steps[1].value == "allow"
    assert generated.steps[1].locator_value == "Allow"


def test_unavailable_runtime_prompt_choice_still_requires_discovery():
    prompt = RuntimePromptObservation(
        prompt_id="permission-unavailable",
        kind="runtime_permission",
        title="Location permission",
        choices=[
            RuntimePromptChoice(
                key="allow",
                label="Allow",
                decision="allow",
                locators=[DiscoveryLocator(strategy="accessibility_id", value="Allow", confidence=0.99)],
                outcome_status="unavailable",
            )
        ],
    )
    analysis = _analysis([
        AutopilotTest(
            id="QT-RUNTIME-PROMPT-UNAVAILABLE",
            suite="Permissions",
            title="Location permission grant behavior",
            priority="high",
            objective="Exercise the selected permission branch.",
            steps=["Choose Allow"],
            expected=["The app returns to a readable screen."],
            bucket="permissions",
            runtime_prompt_id=prompt.prompt_id,
            runtime_prompt_choice="allow",
        )
    ])
    discovery = _discovery().model_copy(update={
        "runtime_prompts": [prompt],
        "target_ready": True,
        "interactive_surface_ready": False,
        "status": "partial",
        "last_attempt_status": "partial",
    })

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert generated.readiness == "discovery_required"
    assert generated.steps == []


def test_observed_prompt_choice_remains_executable_when_app_surface_is_not_interactive():
    prompt = RuntimePromptObservation(
        prompt_id="location-permission",
        kind="runtime_permission",
        title="Location permission",
        choices=[
            RuntimePromptChoice(
                key="allow",
                label="Allow",
                decision="allow",
                locators=[DiscoveryLocator(strategy="accessibility_id", value="Allow", confidence=0.99)],
                outcome_status="observed",
            )
        ],
    )
    analysis = _analysis([
        AutopilotTest(
            id="QT-RUNTIME-PROMPT-SPLASH",
            suite="Permissions",
            title="Location permission grant behavior",
            priority="high",
            objective="Verify the observed permission branch.",
            steps=["Choose Allow"],
            expected=["The app returns to an interactive screen."],
            bucket="permissions",
            runtime_prompt_id="location-permission",
            runtime_prompt_choice="allow",
        )
    ])
    discovery = _discovery().model_copy(update={
        "runtime_prompts": [prompt],
        "target_ready": True,
        "interactive_surface_ready": False,
        "last_attempt_status": "partial",
    })

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert generated.readiness == "executable"
    assert generated.steps[1].action == "prompt_choice"
    assert generated.steps[1].locator_value == "Allow"


def test_runtime_prompt_branch_metadata_survives_ir_compilation():
    prompt = RuntimePromptObservation(
        prompt_id="location-permission",
        kind="runtime_permission",
        title="Location permission",
        choices=[
            RuntimePromptChoice(
                key="deny",
                label="Don’t allow",
                decision="deny",
                locators=[DiscoveryLocator(strategy="accessibility_id", value="Don’t allow", confidence=0.99)],
                outcome_status="observed",
            )
        ],
    )
    analysis = _analysis([
        AutopilotTest(
            id="QT-RUNTIME-PROMPT-DENY",
            suite="Permissions",
            title="Location permission denial behavior",
            priority="high",
            objective="Verify the observed denial branch.",
            steps=["Choose Don’t allow"],
            expected=["The app returns to a readable screen."],
            bucket="permissions",
            runtime_prompt_id="location-permission",
            runtime_prompt_choice="deny",
        )
    ])

    generated = AutopilotIRCompiler().compile_bundle(
        analysis,
        _discovery().model_copy(update={"runtime_prompts": [prompt], "target_ready": True}),
    ).tests[0]

    assert generated.readiness == "executable"
    assert generated.runtime_prompt_id == "location-permission"
    assert generated.runtime_prompt_choice == "deny"
    assert [step.action for step in generated.steps] == [
        "launch_app",
        "prompt_choice",
        "inspect_ui",
        "capture_evidence",
    ]


def test_followup_prompt_case_replays_observed_parent_allow():
    parent = RuntimePromptObservation(
        prompt_id="runtime-location-permission",
        kind="runtime_permission",
        title="Location permission",
        choices=[
            RuntimePromptChoice(
                key="while-using",
                label="While using the app",
                decision="allow",
                locators=[DiscoveryLocator(strategy="id", value="allow-button", confidence=0.99)],
                outcome_status="observed",
                resulting_prompt_id="location-settings-checkpoint",
            )
        ],
    )
    followup = RuntimePromptObservation(
        prompt_id="location-settings-checkpoint",
        kind="location_settings",
        title="Location settings",
        choices=[
            RuntimePromptChoice(
                key="no-thanks",
                label="No thanks",
                decision="deny",
                outcome_status="observed",
                locators=[DiscoveryLocator(strategy="id", value="no-thanks", confidence=0.99)],
            )
        ],
    )
    analysis = _analysis([
        AutopilotTest(
            id="QT-RUNTIME-PROMPT-FOLLOWUP-ALLOW",
            suite="Permissions",
            title="Location settings denial behavior after permission grant",
            priority="high",
            objective="Verify the observed location settings branch after granting runtime location.",
            steps=["Grant location permission", "Choose No thanks"],
            expected=["The app returns to a readable screen."],
            bucket="permissions",
            runtime_prompt_id=followup.prompt_id,
            runtime_prompt_choice="no-thanks",
        )
    ])
    discovery = _discovery().model_copy(update={"runtime_prompts": [parent, followup], "target_ready": True})

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert generated.readiness == "executable"
    assert [step.action for step in generated.steps] == [
        "launch_app",
        "prompt_choice",
        "prompt_choice",
        "inspect_ui",
        "capture_evidence",
    ]
    assert generated.steps[1].target == "runtime_permission"
    assert generated.steps[1].value == "while-using"
    assert generated.steps[1].assertion == "allow"
    assert generated.steps[1].expected_resulting_prompt_id == followup.prompt_id
    assert generated.steps[2].target == "location_settings"
    assert generated.steps[2].value == "no-thanks"


def test_followup_prompt_case_replays_observed_parent_denial():
    parent = RuntimePromptObservation(
        prompt_id="runtime-location-permission",
        kind="runtime_permission",
        title="Location permission",
        choices=[
            RuntimePromptChoice(
                key="deny",
                label="Don’t allow",
                decision="deny",
                locators=[DiscoveryLocator(strategy="id", value="deny-button", confidence=0.99)],
                outcome_status="observed",
                resulting_prompt_id="location-settings-checkpoint",
            )
        ],
    )
    followup = RuntimePromptObservation(
        prompt_id="location-settings-checkpoint",
        kind="location_settings",
        title="Location settings",
        choices=[
            RuntimePromptChoice(
                key="no-thanks",
                label="No thanks",
                decision="deny",
                outcome_status="observed",
                locators=[DiscoveryLocator(strategy="id", value="no-thanks", confidence=0.99)],
            )
        ],
    )
    analysis = _analysis([
        AutopilotTest(
            id="QT-RUNTIME-PROMPT-FOLLOWUP-DENY",
            suite="Permissions",
            title="Location settings denial behavior",
            priority="high",
            objective="Verify the follow-up location settings denial branch.",
            steps=["Choose No thanks"],
            expected=["The app returns to a readable screen."],
            bucket="permissions",
            runtime_prompt_id=followup.prompt_id,
            runtime_prompt_choice="no-thanks",
        )
    ])
    discovery = _discovery().model_copy(update={"runtime_prompts": [parent, followup], "target_ready": True})

    generated = AutopilotIRCompiler().compile_bundle(analysis, discovery).tests[0]

    assert generated.readiness == "executable"
    assert [step.action for step in generated.steps] == [
        "launch_app",
        "prompt_choice",
        "prompt_choice",
        "inspect_ui",
        "capture_evidence",
    ]
    assert generated.steps[1].target == "runtime_permission"
    assert generated.steps[1].value == "deny"
    assert generated.steps[1].expected_resulting_prompt_id == followup.prompt_id
    assert generated.steps[2].target == "location_settings"
    assert generated.steps[2].value == "no-thanks"


def test_a_menu_row_and_its_text_with_one_name_can_be_checked():
    row = _control("row", "Share", value='//*[@clickable="true" and .//*[@text="Share"]]', locator="xpath")
    text = _control("text", "Share", clickable=False, value="com.qtxpert.demo:id/title")
    menu = _discovery().screens[0].model_copy(update={"controls": [text, row]})
    compiler = AutopilotIRCompiler()
    # Every row of the menu has the id "title", so only the locator with the words proves it.
    assert compiler._best_control(menu, "Share", interaction=False) is row
