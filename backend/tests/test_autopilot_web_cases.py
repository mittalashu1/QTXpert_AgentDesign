"""Each case of a website shows something that no other case shows."""
from app.config import Settings
from app.schemas.autopilot import AutopilotAnalysis, AutopilotDiscoveryResult, DiscoveredControl, DiscoveredScreen, DiscoveredTransition
from app.services.autopilot import AutopilotPrototypeService
from app.services.autopilot_labels import _without_site_name
from app.services.autopilot_web import _NAMED_ROLE, _WAITING_PAGE


def _analysis() -> AutopilotAnalysis:
    return AutopilotAnalysis(
        job_id="job", filename="shop.test", sha256="0" * 64, platform="web", target_kind="web", target_url="https://shop.test/0",
    )


def test_a_site_name_is_not_part_of_each_page_name():
    shop = "https://www.automationexercise.com/contact_us"
    assert _without_site_name("Automation Exercise - Contact Us", shop) == "Contact Us"
    assert _without_site_name("All products | Books to Scrape", "https://books.toscrape.com/") == "All products | Books to Scrape"
    assert _without_site_name("Automation Exercise", shop) == "Automation Exercise"
    assert _without_site_name("Check-in", None) == "Check-in"


def test_a_control_with_a_colon_in_its_name_has_a_name():
    assert _NAMED_ROLE.match('- \'link "Sapiens: A Brief History ..."\'')
    assert _NAMED_ROLE.match('- link "Home"')
    assert not _NAMED_ROLE.match("- link")
    assert not _NAMED_ROLE.match("- link:\n  - /url: /")


def _web_page(number: int, name: str, controls: list[DiscoveredControl]) -> DiscoveredScreen:
    return DiscoveredScreen(
        screen_id=f"screen-{number}", fingerprint=f"f{number}", url=f"https://shop.test/{number}", title=name,
        page_label=name, controls=controls,
    )


def _web_control(name: str, tag: str = "a", confidence: float = 0.93, **values) -> DiscoveredControl:
    return DiscoveredControl(
        risk="safe",
        control_id=f"{tag}-{name}-{confidence}", semantic_label=name, class_name=tag, text=name, clickable=tag == "a",
        locators=[{"strategy": "css", "value": f"{tag}:has-text('{name}')", "confidence": confidence}], **values,
    )


def test_a_website_menu_is_tested_once_and_each_page_by_what_only_it_shows():
    menu = [_web_control(name) for name in ("Shop", "Books", "Games", "Help")]
    news = _web_control("Newsletter email", "input", input_capable=True, input_kind="text")
    names = ["Shop", "Books", "Games", "Help"]
    pages = [
        _web_page(index, name, [*menu, _web_control(f"Picture {name}", confidence=0.82), _web_control(f"All about {name}", "h1"), news])
        for index, name in enumerate(names)
    ]
    transitions = [
        DiscoveredTransition(
            from_screen_id=page.screen_id, to_screen_id=f"screen-{index}", control_id=menu[index].control_id,
            control_label=name, action="tap", duplicate_state=page.screen_id == f"screen-{index}",
        )
        for page in pages for index, name in enumerate(names)
    ]
    discovery = AutopilotDiscoveryResult(
        job_id="job", status="completed", target_kind="web", target_url="https://shop.test/0", provider="playwright", device_name="Chromium",
        started_at="2027-01-01T00:00:00+00:00", finished_at="2027-01-01T00:01:00+00:00", duration_seconds=1,
        screens=pages, transitions=transitions,
    )
    tests = AutopilotPrototypeService(Settings()).expand_discovered_coverage(_analysis(), discovery).tests
    titles = [test.title for test in tests if test.id.startswith("QT-RUNTIME-")]

    for name in names:
        assert sum(title.startswith(f"“{name}” on ") and " opens " in title for title in titles) == 1
        assert f"{name} opens and shows “All about {name}”" in titles
    assert [title for title in titles if "screen readers" in title] == [
        f"Everything on {name} has a name for screen readers" for name in names[1:]
    ]
    assert [title for title in titles if "Newsletter email" in title and "valid value" in title] == [
        "“Newsletter email” on Shop accepts a valid value",
    ]


def test_a_waiting_page_is_not_a_page_of_the_website():
    assert _WAITING_PAGE.match("One moment, please...") and _WAITING_PAGE.match("Just a moment...")
    assert not _WAITING_PAGE.match("Moments of joy")
