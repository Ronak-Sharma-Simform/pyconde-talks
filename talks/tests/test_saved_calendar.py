"""
Tests for the saved-talks calendar download.

Pins the .ics text rules (escaping, folding at 75 octets, one VEVENT per talk), the access rules
that keep another attendee's or another event's talks out of the file, and the visibility of the
"Download calendar" link in the talk list.
"""

# ruff: noqa: PLR2004

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.ics import MAX_LINE_OCTETS, escape_text, fold_line
from talks.models import FAR_FUTURE, Room, SavedTalk, Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test.client import Client


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _utc(moment: datetime) -> str:
    """Return a datetime in the UTC form a calendar file uses, with the trailing Z."""
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _unfolded_lines(body: str) -> list[str]:
    """Return the logical content lines of an iCalendar body, joining folded continuations."""
    lines: list[str] = []
    for raw in body.split("\r\n"):
        if raw.startswith(" "):
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def _events(body: str) -> list[dict[str, str]]:
    """
    Return one property map per VEVENT in the body.

    Tests assert through this so none of them depends on the order of the properties inside a single
    event.
    """
    lines = _unfolded_lines(body)
    events: list[dict[str, str]] = []
    for index, line in enumerate(lines):
        if line != "BEGIN:VEVENT":
            continue
        properties: dict[str, str] = {}
        for inner in lines[index + 1 :]:
            if inner == "END:VEVENT":
                break
            name, _, value = inner.partition(":")
            properties[name] = value
        events.append(properties)
    return events


def _scheduled_talk(
    event: Event,
    *,
    title: str = "Saved Talk",
    room: Room | None = None,
    start_time: datetime | None = None,
    **overrides: Any,
) -> Talk:
    """Create a talk with a real slot, so no test relies on the FAR_FUTURE default by accident."""
    talk: Talk = baker.make(
        Talk,
        event=event,
        title=title,
        room=room,
        start_time=start_time or timezone.now() + timedelta(days=1),
        duration=timedelta(minutes=30),
        **overrides,
    )
    return talk


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def event() -> Event:
    """Return the public event the calendar tests share, since talks are event-scoped."""
    return Event.objects.create(
        slug="calendar",
        name="Calendar Event",
        year=2099,
        visibility=Event.Visibility.PUBLIC,
    )


@pytest.fixture
def room(event: Event) -> Room:
    """Return a room of the test event, whose name becomes the event LOCATION."""
    return baker.make(Room, event=event, name="Room Alpha")


@pytest.fixture
def user(event: Event) -> CustomUser:
    """Create a regular user with access to the test event."""
    user = baker.make(CustomUser, email="calendar@example.com")
    user.events.add(event)
    return user


@pytest.fixture
def other_user(event: Event) -> CustomUser:
    """Create another user with access to the test event."""
    user = baker.make(CustomUser, email="calendar-other@example.com")
    user.events.add(event)
    return user


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
class TestEscapeText:
    """Escaping covers the four characters RFC 5545 names for a TEXT value."""

    def test_backslash_is_escaped_first(self) -> None:
        """A backslash is doubled once, not once per replacement."""
        assert escape_text("a\\b") == "a\\\\b"

    def test_comma_semicolon_and_newline(self) -> None:
        """Comma, semicolon and newline each get their escape sequence."""
        assert escape_text("a,b;c\nd") == "a\\,b\\;c\\nd"

    def test_carriage_returns_become_newlines(self) -> None:
        """CRLF and a lone CR become the same escaped newline as a bare LF."""
        assert escape_text("a\r\nb") == "a\\nb"
        assert escape_text("a\rb") == "a\\nb"

    def test_plain_text_is_untouched(self) -> None:
        """Text without a special character passes through unchanged."""
        assert escape_text("A plain title") == "A plain title"


class TestFoldLine:
    """Folding keeps every physical line inside the 75-octet limit."""

    def test_short_line_is_untouched(self) -> None:
        """A line that already fits is returned as it is."""
        assert fold_line("SUMMARY:Short") == "SUMMARY:Short"

    def test_long_line_is_folded(self) -> None:
        """A long ASCII line breaks at 75 octets with a space-led continuation."""
        line = f"DESCRIPTION:{'x' * 200}"

        physical = fold_line(line).split("\r\n")

        assert len(physical) > 1
        assert all(len(part.encode("utf-8")) <= MAX_LINE_OCTETS for part in physical)
        assert all(part.startswith(" ") for part in physical[1:])
        assert physical[0] + "".join(part[1:] for part in physical[1:]) == line

    def test_multi_byte_characters_are_never_split(self) -> None:
        """Width is measured in octets per character, so no character is cut in half."""
        line = f"SUMMARY:{'é' * 60} and {'🎉' * 30}"

        physical = fold_line(line).split("\r\n")

        assert len(physical) > 1
        assert all(len(part.encode("utf-8")) <= MAX_LINE_OCTETS for part in physical)
        assert all(part.startswith(" ") for part in physical[1:])
        assert physical[0] + "".join(part[1:] for part in physical[1:]) == line


# ---------------------------------------------------------------------------
# File content and access rules
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestSavedTalksCalendarView:
    """The download carries exactly the caller's own, listable, scheduled saved talks."""

    def test_response_is_an_ics_attachment(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
        room: Room,
    ) -> None:
        """A signed-in user with a saved talk gets a calendar file as a download."""
        SavedTalk.objects.create(user=user, talk=_scheduled_talk(event, room=room))
        client.force_login(user)

        response = client.get(reverse("saved_talks_calendar"))

        assert response.status_code == HTTPStatus.OK
        assert response["Content-Type"].startswith("text/calendar")
        assert "attachment" in response["Content-Disposition"]
        assert ".ics" in response["Content-Disposition"]
        # One attendee's own schedule, so a shared cache must not keep it.
        assert "no-store" in response["Cache-Control"]

    def test_one_vevent_per_saved_talk(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
        room: Room,
    ) -> None:
        """Each saved talk becomes a VEVENT with its title, room and UTC times."""
        first = _scheduled_talk(event, title="Morning Talk", room=room)
        second = _scheduled_talk(
            event,
            title="Afternoon Talk",
            room=room,
            start_time=timezone.now() + timedelta(hours=4),
        )
        SavedTalk.objects.create(user=user, talk=first)
        SavedTalk.objects.create(user=user, talk=second)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        lines = _unfolded_lines(body)
        assert body.startswith("BEGIN:VCALENDAR")
        assert "VERSION:2.0" in lines
        assert any(line.startswith("PRODID:") for line in lines)

        events = _events(body)
        assert len(events) == 2
        by_summary = {entry["SUMMARY"]: entry for entry in events}
        for talk in (first, second):
            entry = by_summary[talk.title]
            assert entry["LOCATION"] == room.name
            assert entry["DTSTART"] == _utc(talk.start_time)
            assert entry["DTSTART"].endswith("Z")
            assert talk.end_time is not None
            assert entry["DTEND"] == _utc(talk.end_time)
            assert entry["DTEND"].endswith("Z")

    def test_description_carries_text_and_absolute_talk_link(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """The description holds the talk text and a link back to the talk page."""
        talk = _scheduled_talk(event, title="Described Talk", description="A talk about calendars.")
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        description = _events(body)[0]["DESCRIPTION"]
        talk_url = f"http://testserver{reverse('talk_detail', kwargs={'pk': talk.pk})}"
        assert "A talk about calendars." in description
        assert description.endswith(talk_url)

    def test_abstract_is_used_when_the_description_is_blank(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A talk with no description falls back to its abstract."""
        talk = _scheduled_talk(event, abstract="An abstract about testing.", description="")
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "An abstract about testing." in _events(body)[0]["DESCRIPTION"]

    def test_talk_without_text_still_links_to_the_talk(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A talk with neither description nor abstract still links to its page."""
        talk = _scheduled_talk(event, abstract="", description="")
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        talk_url = f"http://testserver{reverse('talk_detail', kwargs={'pk': talk.pk})}"
        assert _events(body)[0]["DESCRIPTION"] == talk_url

    def test_events_are_ordered_by_start_time(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """The file lists the earliest saved talk first, whatever the saving order was."""
        later = _scheduled_talk(
            event,
            title="Later Talk",
            start_time=timezone.now() + timedelta(days=3),
        )
        earlier = _scheduled_talk(
            event,
            title="Earlier Talk",
            start_time=timezone.now() + timedelta(days=1),
        )
        SavedTalk.objects.create(user=user, talk=later)
        SavedTalk.objects.create(user=user, talk=earlier)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert [entry["SUMMARY"] for entry in _events(body)] == ["Earlier Talk", "Later Talk"]

    def test_another_users_saved_talk_is_absent(
        self,
        client: Client,
        user: CustomUser,
        other_user: CustomUser,
        event: Event,
    ) -> None:
        """Only the requesting user's own bookmarks reach the file."""
        mine = _scheduled_talk(event, title="My Talk")
        theirs = _scheduled_talk(event, title="Their Talk")
        SavedTalk.objects.create(user=user, talk=mine)
        SavedTalk.objects.create(user=other_user, talk=theirs)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "My Talk" in body
        assert "Their Talk" not in body

    def test_talk_on_an_unlisted_event_is_absent(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A saved talk on an event the user is neither a member of nor public is left out."""
        hidden_event = Event.objects.create(
            slug="hidden-event",
            name="Hidden Event",
            year=2099,
            visibility=Event.Visibility.HIDDEN,
        )
        talk = _scheduled_talk(hidden_event, title="Unlisted Event Talk")
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "Unlisted Event Talk" not in body

    def test_superuser_sees_a_talk_on_an_unlisted_event(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A superuser may list every event, so their saved talk is in the file."""
        hidden_event = Event.objects.create(
            slug="hidden-event",
            name="Hidden Event",
            year=2099,
            visibility=Event.Visibility.HIDDEN,
        )
        talk = _scheduled_talk(hidden_event, title="Unlisted Event Talk")
        user.is_superuser = True
        user.save()
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "Unlisted Event Talk" in body

    def test_talk_on_a_deactivated_event_is_absent(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Deactivating an event takes its talks out of the file, membership or not."""
        inactive_event = Event.objects.create(
            slug="inactive-event",
            name="Inactive Event",
            year=2099,
            visibility=Event.Visibility.PUBLIC,
            is_active=False,
        )
        user.events.add(inactive_event)
        talk = _scheduled_talk(inactive_event, title="Deactivated Event Talk")
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "Deactivated Event Talk" not in body

    def test_hidden_talk_is_absent_for_a_regular_user(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A hidden talk stays out of a regular user's calendar even when they saved it."""
        talk = _scheduled_talk(event, title="Embargoed Talk", hide=True)
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "Embargoed Talk" not in body

    def test_hidden_talk_is_present_for_a_superuser(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A superuser sees every talk, hidden ones included."""
        talk = _scheduled_talk(event, title="Embargoed Talk", hide=True)
        user.is_superuser = True
        user.save()
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "Embargoed Talk" in body

    def test_unscheduled_talk_is_left_out(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A talk still on the FAR_FUTURE sentinel has no slot to put on a calendar."""
        unscheduled = baker.make(
            Talk,
            event=event,
            title="Unscheduled Talk",
            room=None,
            start_time=FAR_FUTURE,
            duration=timedelta(minutes=30),
        )
        scheduled = _scheduled_talk(event, title="Scheduled Talk")
        SavedTalk.objects.create(user=user, talk=unscheduled)
        SavedTalk.objects.create(user=user, talk=scheduled)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert [entry["SUMMARY"] for entry in _events(body)] == ["Scheduled Talk"]

    def test_only_unscheduled_talks_give_an_empty_calendar(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """With nothing scheduled the file is still a valid VCALENDAR with no events."""
        unscheduled = baker.make(
            Talk,
            event=event,
            title="Unscheduled Talk",
            room=None,
            start_time=FAR_FUTURE,
            duration=timedelta(minutes=30),
        )
        SavedTalk.objects.create(user=user, talk=unscheduled)
        client.force_login(user)

        response = client.get(reverse("saved_talks_calendar"))

        body = response.content.decode()
        assert response.status_code == HTTPStatus.OK
        assert body.startswith("BEGIN:VCALENDAR")
        assert "END:VCALENDAR" in body
        assert _events(body) == []

    def test_special_characters_are_escaped(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Commas, semicolons, backslashes and newlines arrive in their escaped form."""
        tricky = "Tricky, title; with \\ backslash\nand newline"
        talk = _scheduled_talk(event, title=tricky, description=tricky)
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        entry = _events(body)[0]
        escaped = "Tricky\\, title\\; with \\\\ backslash\\nand newline"
        assert entry["SUMMARY"] == escaped
        assert entry["DESCRIPTION"].startswith(escaped)

    def test_long_description_is_folded_with_crlf_endings(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Long values fold at 75 octets and every line ends with CRLF, never a bare LF."""
        talk = _scheduled_talk(
            event,
            title="Long Talk",
            description="A long description sentence about the talk. " * 10,
        )
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert body.count("\n") == body.count("\r\n")
        physical = [line for line in body.split("\r\n") if line]
        assert all(len(line.encode("utf-8")) <= MAX_LINE_OCTETS for line in physical)
        assert any(line.startswith(" ") for line in physical)
        description = _events(body)[0]["DESCRIPTION"]
        talk_url = f"http://testserver{reverse('talk_detail', kwargs={'pk': talk.pk})}"
        assert description.startswith("A long description sentence about the talk.")
        assert description.endswith(talk_url)

    def test_talk_without_a_room_has_no_location(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A talk without a room is listed without an empty LOCATION line."""
        talk = _scheduled_talk(event, title="No Room Talk", room=None)
        SavedTalk.objects.create(user=user, talk=talk)
        client.force_login(user)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        entry = _events(body)[0]
        assert entry["SUMMARY"] == "No Room Talk"
        assert "LOCATION" not in entry

    def test_anonymous_visitor_is_sent_to_login(self, client: Client) -> None:
        """The download is closed to anonymous visitors."""
        response = client.get(reverse("saved_talks_calendar"))

        assert response.status_code == HTTPStatus.FOUND
        assert "/accounts/login/" in response.headers.get("Location", "")


# ---------------------------------------------------------------------------
# Download link in the talk list
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestCalendarDownloadLink:
    """The talk list offers the download only to a signed-in user with saved talks."""

    def test_link_is_shown_to_a_user_with_a_saved_talk(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
        room: Room,
    ) -> None:
        """A signed-in attendee with a bookmark sees the link to the endpoint."""
        SavedTalk.objects.create(user=user, talk=_scheduled_talk(event, room=room))
        client.force_login(user)

        content = client.get(reverse("talk_list")).content.decode()

        calendar_url = reverse("saved_talks_calendar")
        assert f'href="{calendar_url}"' in content
        assert "Download calendar" in content

    def test_link_is_absent_without_saved_talks(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A signed-in attendee with nothing saved is not offered the download."""
        client.force_login(user)

        content = client.get(reverse("talk_list")).content.decode()

        assert reverse("saved_talks_calendar") not in content
        assert "Download calendar" not in content

    def test_link_is_absent_for_anonymous_visitors(
        self,
        client: Client,
        event: Event,
    ) -> None:
        """The link never reaches an anonymous visitor, who has no saved talks to export."""
        content = client.get(reverse("talk_list")).content.decode()

        assert reverse("saved_talks_calendar") not in content
        assert "Download calendar" not in content

    def test_schedule_page_has_no_calendar_link(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """The link belongs to the talk list only, not to the schedule page."""
        SavedTalk.objects.create(user=user, talk=_scheduled_talk(event))
        client.force_login(user)

        content = client.get(reverse("schedule")).content.decode()

        assert reverse("saved_talks_calendar") not in content
        assert "Download calendar" not in content
