"""Autopilot must get past welcome pages without sending a form, and read their fields correctly."""
from app.services.autopilot_discovery import AutopilotDiscoveryService as Discovery


def page(*nodes: str) -> str:
    return "<hierarchy>" + "".join(nodes) + "</hierarchy>"


def button(text: str, top: int = 100, enabled: str = "true") -> str:
    """A Jetpack Compose button: the tap is on a box and the words are inside it."""
    return (
        f'<node package="demo" class="android.view.View" clickable="true" enabled="{enabled}" bounds="[0,{top}][600,{top + 90}]">'
        f'<node package="demo" class="android.widget.TextView" text="{text}" clickable="false" bounds="[200,{top}][400,{top + 60}]" />'
        "</node>"
    )


FIELD = '<node package="demo" class="android.widget.EditText" text="" clickable="true" enabled="true" bounds="[0,10][600,90]" />'
TITLE = '<node package="demo" class="android.widget.TextView" text="Get started" clickable="false" bounds="[0,0][200,9]" />'


def tappable(source: str) -> list[str]:
    controls = Discovery.parse_controls(source)
    return [control.semantic_label for control in Discovery._eligible_navigation_controls(controls, set())]


def test_a_setup_page_with_fields_and_a_repeated_title_can_be_left():
    assert tappable(page(TITLE, FIELD, button("Get started"))) == ["Get started"]


def test_the_tap_goes_to_the_button_and_not_to_the_title():
    control = next(
        item for item in Discovery.parse_controls(page(TITLE, FIELD, button("Get started"))) if item.clickable and not item.input_capable
    )
    assert control.locators[0].value == (
        '//*[@class="android.view.View" and @clickable="true" and .//*[@text="Get started"]]'
    )


def test_other_buttons_on_a_form_stay_untouched():
    assert tappable(page(FIELD, *(button(text, 100 + 100 * index) for index, text in enumerate(
        ["Save", "Create account", "Pay now", "Saved payee", "Submit"]
    )))) == []


def test_a_button_that_is_off_is_not_offered():
    assert tappable(page(FIELD, button("Next", enabled="false"))) == []


def test_two_buttons_with_the_same_words_are_left_alone():
    assert tappable(page(FIELD, button("Get started"), button("Get started", 300))) == []


def test_a_transfer_is_never_moved_forward():
    controls = Discovery.parse_controls(page(FIELD, button("Next"), button("Get started", 300)))
    assert Discovery._eligible_navigation_controls(controls, set(), transaction_context=True) == []


def outlined_field(label: str, top: int) -> str:
    """A Jetpack Compose field: its label is listed after it and drawn inside its outline."""
    return (
        f'<node class="android.widget.EditText" text="" clickable="true" enabled="true" bounds="[96,{top}][624,{top + 128}]" />'
        f'<node class="android.widget.TextView" text="{label}" clickable="false" bounds="[128,{top}][320,{top + 32}]" />'
    )


def static(text: str, top: int = 0) -> str:
    return f'<node class="android.widget.TextView" text="{text}" clickable="false" bounds="[96,{top}][624,{top + 30}]" />'


def inputs(source: str) -> list[tuple[str, str]]:
    return [(item.semantic_label, item.input_kind) for item in Discovery.parse_controls(source) if item.input_capable]


def test_fields_take_the_label_inside_their_own_outline():
    source = page(static("Create your first account"), outlined_field("Label", 100), outlined_field("Opening balance", 300))
    assert [label for label, _ in inputs(source)] == ["Label", "Opening balance"]


def test_a_label_above_a_field_still_works():
    field = '<node class="android.widget.EditText" text="" clickable="true" bounds="[96,140][624,240]" />'
    assert [label for label, _ in inputs(page(static("City", 100), field))] == ["City"]


def test_an_amount_or_currency_inside_a_field_is_not_its_label():
    source = page(static("Fee", 60), outlined_field("AED 12.00", 100))
    assert [label for label, _ in inputs(source)] == ["Fee"]


def test_a_licence_form_is_not_a_sign_in():
    source = page(static("Enter key"), outlined_field("Email address", 100), outlined_field("Licence Key", 300), button("Validate", 500, "false"))
    assert "credential" not in [kind for _, kind in inputs(source)]
    assert Discovery._auth_submit_control(Discovery.parse_controls(source), include_disabled=True) is None


def test_real_sign_in_forms_still_ask_for_credentials():
    with_password = page(outlined_field("Email address", 100), outlined_field("Password", 300), button("Go", 500))
    assert [kind for _, kind in inputs(with_password)] == ["credential", "credential"]
    email_first = page(outlined_field("Email address", 100), button("Go", 300))
    assert [kind for _, kind in inputs(email_first)] == ["credential"]
    with_company = page(outlined_field("Company", 100), outlined_field("Email address", 300), button("Next", 500))
    assert "credential" in [kind for _, kind in inputs(with_company)]
