"""Tests for the CalDAV backend.

The adapter exists because Apple restricted password sign-in: pyicloud speaks the web
API, which accepts only a real account password, while CalDAV accepts an app-specific
one. Its whole job is to present that protocol through the five operations the rest of
the module already speaks, so most of these assert the *shape* it hands back rather than
CalDAV behaviour -- a field renamed here is a silent no-op sync everywhere else.
"""

import re
import socket
import threading
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from icalendar import Calendar as ICalendar
from pyicloud.services.calendar import EventObject

import merge

WINDOW = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))


def ics_event(summary="standup", start="20260901T130000Z", end="20260901T133000Z", all_day=False):
    """A one-VEVENT calendar, as caldav hands back from a search."""
    if all_day:
        start, end = "20260901", "20260902"
        stamp = f"DTSTART;VALUE=DATE:{start}\r\nDTEND;VALUE=DATE:{end}"
    else:
        stamp = f"DTSTART:{start}\r\nDTEND:{end}"
    return ICalendar.from_ical(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\nBEGIN:VEVENT\r\n"
        f"UID:x@test\r\nDTSTAMP:20260901T120000Z\r\n{stamp}\r\nSUMMARY:{summary}\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )


class FakeFound:
    """One search hit: a URL and a parsed calendar."""

    def __init__(self, url, calendar=None, raises=False):
        self.url = url
        self._calendar = calendar if calendar is not None else ics_event()
        self._raises = raises

    @property
    def icalendar_instance(self):
        if self._raises:
            raise ValueError("unparseable")
        return self._calendar


class FakeDavCalendar:
    def __init__(
        self, url, name="Familia", found=(), name_raises=False, components=("VEVENT",), components_raises=False
    ):
        self.url = url
        self._name = name
        self._found = list(found)
        self._name_raises = name_raises
        self._components = list(components)
        self._components_raises = components_raises
        self.saved: list[str] = []
        self.searched: dict | None = None

    def get_supported_components(self):
        if isinstance(self._components_raises, BaseException):
            raise self._components_raises
        if self._components_raises:
            raise RuntimeError("server does not publish supported-calendar-component-set")
        return self._components

    def get_display_name(self):
        if isinstance(self._name_raises, BaseException):
            raise self._name_raises
        if self._name_raises:
            raise RuntimeError("no displayname property")
        return self._name

    def search(self, **kwargs):
        self.searched = kwargs
        return self._found

    def save_event(self, ics):
        self.saved.append(ics)


class FakeResponse:
    def __init__(self, status):
        self.status = status


class FakeDavClient:
    def __init__(self, calendars=(), principal_raises=False, delete_status=204):
        self._calendars = list(calendars)
        self._principal_raises = principal_raises
        self._delete_status = delete_status
        self.requested_urls: list[str] = []
        self.deleted: list[str] = []
        self.calendars_calls = 0

    def delete(self, url):
        self.deleted.append(url)
        return FakeResponse(self._delete_status)

    def principal(self):
        if self._principal_raises:
            raise RuntimeError("401 Unauthorized")
        return self

    def calendars(self):
        self.calendars_calls += 1
        return self._calendars

    def calendar(self, **kwargs):
        # **kwargs to match caldav's own signature, which the DavClientLike protocol
        # mirrors -- a positional `url` here would not satisfy it.
        url = kwargs["url"]
        self.requested_urls.append(url)
        return next((c for c in self._calendars if c.url == url), self._calendars[0])


class TestCalDavCalendarService:
    def test_get_calendars_uses_the_url_as_the_guid(self):
        """CalDAV addresses a collection by URL; there is no Apple GUID to report.

        The caller only ever hands the value back, so the URL is the identifier.
        """
        client = FakeDavClient([FakeDavCalendar("https://x/fam/", "Familia")])
        service = merge.CalDavCalendarService(client)

        assert service.get_calendars() == [{"guid": "https://x/fam/", "title": "Familia"}]

    def test_get_events_reports_pyicloud_field_shape(self):
        client = FakeDavClient([FakeDavCalendar("https://x/fam/", found=[FakeFound("https://x/fam/1.ics")])])

        (event,) = merge.CalDavCalendarService(client).get_events(*WINDOW)

        assert event == {
            "startDate": [0, 2026, 9, 1, 13, 0],
            "endDate": [0, 2026, 9, 1, 13, 30],
            "title": "standup",
            "tz": "UTC",
            "allDay": False,
            "guid": "https://x/fam/1.ics",
            "pGuid": "https://x/fam/",
        }

    def test_get_events_passes_the_window_through(self):
        calendar = FakeDavCalendar("https://x/fam/")
        start, end = datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 9, 8, tzinfo=UTC)

        merge.CalDavCalendarService(FakeDavClient([calendar])).get_events(from_dt=start, to_dt=end)

        assert calendar.searched is not None, "the calendar must have been searched"
        assert calendar.searched["start"] == start
        assert calendar.searched["end"] == end
        assert calendar.searched["expand"] is True, "recurrences must arrive already expanded"

    def test_get_events_spans_every_collection(self):
        client = FakeDavClient(
            [
                FakeDavCalendar("https://x/a/", found=[FakeFound("https://x/a/1.ics")]),
                FakeDavCalendar("https://x/b/", found=[FakeFound("https://x/b/1.ics")]),
            ]
        )

        events = merge.CalDavCalendarService(client).get_events(*WINDOW)

        assert {e["pGuid"] for e in events} == {"https://x/a/", "https://x/b/"}

    def test_all_day_events_are_reported_as_such(self):
        """The merge handles timed events only; the caller filters on this flag."""
        found = FakeFound("https://x/fam/1.ics", ics_event(all_day=True))
        client = FakeDavClient([FakeDavCalendar("https://x/fam/", found=[found])])

        assert merge.CalDavCalendarService(client).get_events(*WINDOW) == [{"allDay": True}]

    def test_an_unparseable_event_is_skipped_not_fatal(self):
        """One bad event must not cost the whole sync."""
        client = FakeDavClient(
            [
                FakeDavCalendar(
                    "https://x/fam/",
                    found=[FakeFound("https://x/fam/bad.ics", raises=True), FakeFound("https://x/fam/1.ics")],
                )
            ]
        )

        events = merge.CalDavCalendarService(client).get_events(*WINDOW)

        assert [e["guid"] for e in events] == ["https://x/fam/1.ics"]

    def test_an_event_without_an_end_is_skipped(self):
        """A VEVENT may carry DURATION instead of DTEND; neither shape is syncable here."""
        no_end = ICalendar.from_ical(
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\nBEGIN:VEVENT\r\n"
            "UID:x@test\r\nDTSTAMP:20260901T120000Z\r\nDTSTART:20260901T130000Z\r\n"
            "DURATION:PT30M\r\nSUMMARY:standup\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        client = FakeDavClient([FakeDavCalendar("https://x/fam/", found=[FakeFound("https://x/f/1.ics", no_end)])])

        assert merge.CalDavCalendarService(client).get_events(*WINDOW) == []

    def test_add_event_writes_to_the_collection_named_by_pguid(self):
        calendar = FakeDavCalendar("https://x/fam/")
        service = merge.CalDavCalendarService(FakeDavClient([calendar]))

        service.add_event(
            EventObject(
                pguid="https://x/fam/",
                title="standup",
                start_date=datetime(2026, 9, 1, 13, 0, tzinfo=UTC),
                end_date=datetime(2026, 9, 1, 13, 30, tzinfo=UTC),
            )
        )

        assert len(calendar.saved) == 1, "exactly one event should have been written"
        assert "SUMMARY:standup" in calendar.saved[0]

    def test_remove_event_deletes_by_url(self):
        client = FakeDavClient([FakeDavCalendar("https://x/fam/")])
        service = merge.CalDavCalendarService(client)

        service.remove_event(EventObject(pguid="https://x/fam/", guid="https://x/fam/1.ics", title="standup"))

        assert client.deleted == ["https://x/fam/1.ics"]

    def test_a_404_is_reported_as_already_gone_not_as_a_deletion(self):
        """caldav treats 404 as success, which would inflate the deleted tally.

        CLAUDE.md keeps "already gone" apart from "deleted" so a systemic fault
        404-ing every delete cannot look like a run that removed events. The raised
        error must be classified by the same predicate the pyicloud path uses.
        """
        client = FakeDavClient([FakeDavCalendar("https://x/fam/")], delete_status=404)
        service = merge.CalDavCalendarService(client)
        event = EventObject(pguid="https://x/fam/", guid="https://x/f/1.ics", title="standup")

        with pytest.raises(merge.CalDavEventMissing) as caught:
            service.remove_event(event)

        # The type alone is not the point: the predicate is what both backends share,
        # and it reads `code` rather than the class.
        assert merge._is_missing_event_error(caught.value), "must classify as already gone"

    def test_any_other_delete_failure_still_stops_the_run(self):
        client = FakeDavClient([FakeDavCalendar("https://x/fam/")], delete_status=500)
        service = merge.CalDavCalendarService(client)
        event = EventObject(pguid="https://x/fam/", guid="https://x/f/1.ics", title="standup")

        with pytest.raises(RuntimeError, match="server returned 500") as caught:
            service.remove_event(event)

        assert not merge._is_missing_event_error(caught.value)


class TestEventCalendarFilter:
    """Apple serves reminder lists from the same endpoint as calendars.

    Measured on the live account: six collections come back, of which two advertise
    VTODO -- a `Reminders` list and a `Familia` list sitting beside the real `Familia`
    calendar. Only a trailing warning sign in its display name keeps the reminders list
    from colliding with the calendar the merge is configured to write to.
    """

    def test_reminder_lists_are_not_offered_as_calendars(self):
        client = FakeDavClient(
            [
                FakeDavCalendar("https://x/fam/", "Familia", components=["VEVENT"]),
                FakeDavCalendar("https://x/todo/", "Familia ⚠️", components=["VTODO"]),
            ]
        )

        assert merge.CalDavCalendarService(client).get_calendars() == [{"guid": "https://x/fam/", "title": "Familia"}]

    def test_reminder_lists_are_not_searched_for_events(self):
        """Searching a task list costs a round trip and can only return nothing."""
        todo = FakeDavCalendar("https://x/todo/", "Reminders ⚠️", components=["VTODO"])
        client = FakeDavClient([FakeDavCalendar("https://x/fam/"), todo])

        merge.CalDavCalendarService(client).get_events(*WINDOW)

        assert todo.searched is None, "a VTODO collection must never be searched"

    def test_a_collection_that_cannot_report_components_is_kept(self):
        """Fail open: Apple publishes the property, so this is for a server that does not.

        Dropping such a collection would hide every calendar it has, which is worse than
        searching one too many.
        """
        client = FakeDavClient([FakeDavCalendar("https://x/fam/", components_raises=True)])

        assert len(merge.CalDavCalendarService(client).get_calendars()) == 1


class TestCalDavCalendarName:
    def test_prefers_the_display_name(self):
        assert merge._caldav_calendar_name(FakeDavCalendar("https://x/fam/", "Familia")) == "Familia"

    def test_falls_back_when_the_property_is_missing(self):
        """Not every collection publishes a displayname; the URL always identifies it."""
        calendar = FakeDavCalendar("https://x/fam/", name_raises=True)

        assert merge._caldav_calendar_name(calendar) == "https://x/fam/"


class TestAppleDatetimeParts:
    def test_converts_to_utc_before_splitting(self):
        from zoneinfo import ZoneInfo

        moment = datetime(2026, 9, 1, 10, 0, tzinfo=ZoneInfo("America/New_York"))

        assert merge._apple_datetime_parts(moment) == [0, 2026, 9, 1, 14, 0]

    def test_leaves_a_naive_datetime_alone(self):
        assert merge._apple_datetime_parts(datetime(2026, 9, 1, 10, 0)) == [0, 2026, 9, 1, 10, 0]


class TestBuildIcsEvent:
    def test_renders_a_parseable_vevent_in_utc(self):
        ics = merge._build_ics_event(
            EventObject(
                pguid="https://x/fam/",
                title="standup",
                start_date=datetime(2026, 9, 1, 13, 0, tzinfo=UTC),
                end_date=datetime(2026, 9, 1, 13, 30, tzinfo=UTC),
            )
        )

        (event,) = ICalendar.from_ical(ics).walk("VEVENT")
        assert event.decoded("DTSTART") == datetime(2026, 9, 1, 13, 0, tzinfo=UTC)
        assert event.decoded("DTEND") == datetime(2026, 9, 1, 13, 30, tzinfo=UTC)
        assert str(event["SUMMARY"]) == "standup"

    def test_every_event_gets_its_own_uid(self):
        args = dict(
            pguid="https://x/fam/",
            title="standup",
            start_date=datetime(2026, 9, 1, 13, 0, tzinfo=UTC),
            end_date=datetime(2026, 9, 1, 13, 30, tzinfo=UTC),
        )
        first = merge._build_ics_event(EventObject(**args))
        second = merge._build_ics_event(EventObject(**args))

        uid = lambda ics: str(ICalendar.from_ical(ics).walk("VEVENT")[0]["UID"])  # noqa: E731
        assert uid(first) != uid(second), "a shared UID would make the second event replace the first"


class TestBuildIcsEscaping:
    """The document must be right independently of how forgiving the server is.

    Apple accepts unescaped commas, semicolons, backslashes and unfolded 90-octet
    titles -- all four round-tripped intact through iCloud. That is leniency, not
    correctness: a SUMMARY that came back altered would fail the
    `event.title == source_tag` match in `_select_source_icloud_events` and add a
    duplicate block on every run.
    """

    @pytest.mark.parametrize(
        "title",
        [
            "[ACME, Inc] meet/parat",
            "[MCP] plan; review/parat",
            "[MCP] back\\slash/parat",
            "[MCP] " + "x" * 90 + "/parat",
        ],
    )
    def test_special_characters_survive_a_round_trip(self, title):
        ics = merge._build_ics_event(
            EventObject(
                pguid="https://x/fam/",
                title=title,
                start_date=datetime(2026, 9, 1, 13, 0, tzinfo=UTC),
                end_date=datetime(2026, 9, 1, 13, 30, tzinfo=UTC),
            )
        )

        (event,) = ICalendar.from_ical(ics).walk("VEVENT")
        assert str(event["SUMMARY"]) == title

    def test_long_lines_are_folded_to_the_rfc_limit(self):
        """RFC 5545 caps a content line at 75 octets; longer ones must be folded."""
        ics = merge._build_ics_event(
            EventObject(
                pguid="https://x/fam/",
                title="[MCP] " + "y" * 200,
                start_date=datetime(2026, 9, 1, 13, 0, tzinfo=UTC),
                end_date=datetime(2026, 9, 1, 13, 30, tzinfo=UTC),
            )
        )

        too_long = [line for line in ics.split("\r\n") if len(line.encode("utf-8")) > 75]
        assert not too_long, f"unfolded lines: {too_long}"


class TestCalendarListCaching:
    def test_the_collection_list_is_fetched_once_per_run(self):
        """get_calendars and get_events both need it; the set cannot change mid-run."""
        client = FakeDavClient([FakeDavCalendar("https://x/fam/")])
        service = merge.CalDavCalendarService(client)

        service.get_calendars()
        service.get_events(*WINDOW)
        service.get_calendars()

        assert client.calendars_calls == 1


class TestSelectDestinationCalendar:
    """Which calendar the merge writes to must be a decision, not an accident."""

    def test_selects_by_configured_title(self):
        calendars = [
            {"guid": "https://x/work/", "title": "Work"},
            {"guid": "https://x/fam/", "title": "Familia"},
        ]

        assert merge._select_destination_calendar(calendars, "Familia") == "https://x/fam/"

    def test_names_what_is_available_when_the_destination_is_missing(self):
        """The error has to be actionable: the likely cause is a typo or a renamed calendar."""
        calendars = [{"guid": "https://x/work/", "title": "Work"}]

        with pytest.raises(RuntimeError, match=re.escape("not found. Available: Work")):
            merge._select_destination_calendar(calendars, "Familia")

    def test_unset_keeps_the_previous_first_calendar_behaviour(self):
        """Upgrading without setting it must not break an existing deployment."""
        calendars = [{"guid": "https://x/work/", "title": "Work"}, {"guid": "https://x/fam/", "title": "Familia"}]

        assert merge._select_destination_calendar(calendars, None) == "https://x/work/"

    def test_raises_when_nothing_has_a_guid(self):
        with pytest.raises(RuntimeError, match="No calendar GUID available"):
            merge._select_destination_calendar([{"title": "Work"}], None)

    def test_skips_a_matching_calendar_that_has_no_guid(self):
        calendars = [{"title": "Familia"}, {"guid": "https://x/fam2/", "title": "Familia"}]

        assert merge._select_destination_calendar(calendars, "Familia") == "https://x/fam2/"


class TestAuthenticateBackend:
    """An app-specific password selects CalDAV; without one nothing changes."""

    def test_an_app_password_selects_caldav(self, monkeypatch):
        monkeypatch.setenv(merge.ENV_ICLOUD_APP_PASSWORD, "abcd-efgh-ijkl-mnop")
        monkeypatch.setenv(merge.ENV_ICLOUD_USER, "someone@example.com")
        seen: dict[str, str] = {}
        monkeypatch.setattr(merge, "_authenticate_caldav", lambda user, pw: seen.update(user=user, pw=pw) or "caldav")
        monkeypatch.setattr(merge, "_authenticate_icloud", lambda: pytest.fail("pyicloud must not be reached"))

        assert merge._authenticate_backend() == "caldav"
        assert seen == {"user": "someone@example.com", "pw": "abcd-efgh-ijkl-mnop"}

    def test_without_one_the_pyicloud_path_still_runs(self, monkeypatch):
        monkeypatch.delenv(merge.ENV_ICLOUD_APP_PASSWORD, raising=False)
        monkeypatch.setattr(merge, "_authenticate_caldav", lambda *a: pytest.fail("CalDAV must not be reached"))
        monkeypatch.setattr(merge, "_authenticate_icloud", lambda: "pyicloud")

        assert merge._authenticate_backend() == "pyicloud"

    def test_a_missing_username_names_the_variable(self, monkeypatch):
        """str(None) is "None" -- a valid-looking username Apple would simply reject.

        Setting only the app password is a plausible reading of the README, and the
        run then failed as a 401 wrapped in "Unable to start iCloud CalDAV service"
        rather than saying which variable was absent.
        """
        monkeypatch.setenv(merge.ENV_ICLOUD_APP_PASSWORD, "abcd-efgh-ijkl-mnop")
        monkeypatch.delenv(merge.ENV_ICLOUD_USER, raising=False)
        monkeypatch.setattr(merge, "_authenticate_caldav", lambda *a: pytest.fail("must not attempt to connect"))

        with pytest.raises(RuntimeError, match=merge.ENV_ICLOUD_USER):
            merge._authenticate_backend()

    def test_an_empty_app_password_does_not_select_caldav(self, monkeypatch):
        """An unset variable and a blank one mean the same thing to a shell."""
        monkeypatch.setenv(merge.ENV_ICLOUD_APP_PASSWORD, "")
        monkeypatch.setattr(merge, "_authenticate_caldav", lambda *a: pytest.fail("CalDAV must not be reached"))
        monkeypatch.setattr(merge, "_authenticate_icloud", lambda: "pyicloud")

        assert merge._authenticate_backend() == "pyicloud"


class TestAuthenticateCalDav:
    def test_returns_a_service_exposing_the_calendar_attribute(self, monkeypatch, quiet_terminal):
        monkeypatch.setattr(merge, "DAVClient", lambda **kw: FakeDavClient([FakeDavCalendar("https://x/fam/")]))

        service = merge._authenticate_caldav("someone@example.com", "abcd-efgh")

        assert isinstance(service.calendar, merge.CalDavCalendarService)

    def test_passes_the_credentials_to_the_client(self, monkeypatch, quiet_terminal):
        seen: dict[str, str] = {}

        def client(**kwargs):
            seen.update(kwargs)
            return FakeDavClient([FakeDavCalendar("https://x/fam/")])

        monkeypatch.setattr(merge, "DAVClient", client)
        merge._authenticate_caldav("someone@example.com", "abcd-efgh")

        assert seen == {
            "url": merge.CALDAV_URL,
            "username": "someone@example.com",
            "password": "abcd-efgh",
            "timeout": merge.CALDAV_TIMEOUT_SECONDS,
        }

    def test_a_stalled_server_fails_the_run_instead_of_hanging_it(self, monkeypatch, quiet_terminal):
        """Against a real socket: a fake client cannot show that the timeout is honoured."""
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        stop = threading.Event()
        received = threading.Event()

        def serve():
            conn, _ = server.accept()
            conn.recv(4096)
            received.set()
            stop.wait(6)  # bounded, so a regression fails after a few seconds instead of hanging
            conn.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        monkeypatch.setattr(merge, "CALDAV_URL", f"http://127.0.0.1:{server.getsockname()[1]}/")
        monkeypatch.setattr(merge, "CALDAV_TIMEOUT_SECONDS", 1)
        # A configured proxy would take the request away from the local server.
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        started = time.monotonic()

        try:
            with pytest.raises(RuntimeError, match="Unable to start iCloud CalDAV service") as caught:
                merge._authenticate_caldav("someone@example.com", "abcd-efgh")
            elapsed = time.monotonic() - started
        finally:
            stop.set()
            thread.join(timeout=5)
            server.close()

        # Without these, a connection that failed before reaching the server would pass too.
        assert received.is_set(), "the request never reached the stalled server"
        assert merge._is_timeout(caught.value.__cause__), f"not a timeout: {caught.value.__cause__!r}"
        assert elapsed < 5

    def test_a_rejected_password_is_wrapped_with_its_cause(self, monkeypatch, quiet_terminal):
        """The alert must say the CalDAV session failed and why, not just that something did."""
        monkeypatch.setattr(merge, "DAVClient", lambda **kw: FakeDavClient(principal_raises=True))

        with pytest.raises(RuntimeError, match="Unable to start iCloud CalDAV service") as caught:
            merge._authenticate_caldav("someone@example.com", "wrong")

        assert "401 Unauthorized" in merge._describe_error(caught.value)


class TestZeroLengthEvents:
    """Regression: a source event starting and ending at the same moment failed its calendar every run.

    pyicloud's EventObject refuses start == end. iCloud CalDAV accepts DTEND = DTSTART
    and serves it back unchanged (checked live 2026-12-15), so CalDAV adds bypass it.
    """

    MOMENT = datetime(2026, 12, 15, 12, 30, tzinfo=UTC)

    def test_caldav_adds_a_zero_length_event(self):
        calendar = FakeDavCalendar("https://x/fam/")
        service = merge.CalDavCalendarService(FakeDavClient([calendar]))
        event = merge.MergeEvent("[MCP] meet/parat", self.MOMENT, self.MOMENT, None, merge.EventAction.add)
        outcome = merge.SyncOutcome()

        merge._apply_event_actions(service, "https://x/fam/", ZoneInfo("UTC"), [event], outcome)

        assert outcome.added == 1
        (vevent,) = ICalendar.from_ical(calendar.saved[0]).walk("VEVENT")
        assert vevent.decoded("DTSTART") == vevent.decoded("DTEND") == self.MOMENT

    def test_a_zero_length_event_reads_back_as_the_slot_it_was_written_with(self):
        found = FakeFound("https://x/fam/1.ics", ics_event(start="20261215T123000Z", end="20261215T123000Z"))
        client = FakeDavClient([FakeDavCalendar("https://x/fam/", found=[found])])

        (event,) = merge.CalDavCalendarService(client).get_events(*WINDOW)

        assert event["startDate"] == event["endDate"] == [0, 2026, 12, 15, 12, 30]

    def test_other_backends_still_get_an_event_object(self):
        end = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)

        event = merge._event_to_add(object(), "guid", "title", self.MOMENT, end)

        assert isinstance(event, EventObject)

    def test_caldav_still_refuses_an_event_that_ends_before_it_starts(self):
        service = merge.CalDavCalendarService(FakeDavClient([FakeDavCalendar("https://x/fam/")]))
        earlier = datetime(2026, 12, 15, 11, 30, tzinfo=UTC)

        with pytest.raises(ValueError, match="must not be after"):
            merge._event_to_add(service, "https://x/fam/", "title", self.MOMENT, earlier)


class TestListingStallsAreTimeouts:
    """Regression: a stall while listing was swallowed as a missing property.

    Each collection then waited the full timeout, and the run failed with a misleading
    "Destination calendar not found" naming collection URLs.
    """

    def test_a_stalled_display_name_reaches_the_caller(self):
        calendar = FakeDavCalendar("https://x/fam/", name_raises=TimeoutError("read timeout=30"))
        service = merge.CalDavCalendarService(FakeDavClient([calendar]))

        with pytest.raises(TimeoutError):
            service.get_calendars()

    def test_a_stalled_component_probe_reaches_the_caller(self):
        calendar = FakeDavCalendar("https://x/fam/", components_raises=TimeoutError("read timeout=30"))
        service = merge.CalDavCalendarService(FakeDavClient([calendar]))

        with pytest.raises(TimeoutError):
            service.get_calendars()
