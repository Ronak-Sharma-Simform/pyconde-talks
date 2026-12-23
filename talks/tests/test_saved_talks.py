"""Tests for the SavedTalk model, views, and template filter."""

# ruff: noqa: PLR2004

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest
from django.db import IntegrityError
from django.template import Context, Template
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from talks.ics import CalendarEvent, build_calendar, escape_text, fold_line, format_utc
from talks.models import FAR_FUTURE, Room, SavedTalk, Talk
from talks.templatetags.saved_tags import is_in
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test.client import Client


def _ics_lines(body: str) -> list[str]:
    """Unfold an iCalendar body and return its content lines."""
    return body.replace("\r\n ", "").split("\r\n")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def event() -> Event:
    """Return the event the test talks and users share (talks are event-scoped)."""
    return Event.objects.create(slug="saved", name="Saved", year=2099)


@pytest.fixture
def user(event: Event) -> CustomUser:
    """Create a regular user with access to the test event."""
    user = baker.make(CustomUser, email="saver@example.com")
    user.events.add(event)
    return user


@pytest.fixture
def other_user(event: Event) -> CustomUser:
    """Create another user with access to the test event."""
    user = baker.make(CustomUser, email="other@example.com")
    user.events.add(event)
    return user


@pytest.fixture
def talk(event: Event) -> Talk:
    """Create a talk in the test event."""
    return baker.make(Talk, title="Saved Test Talk", event=event, start_time=timezone.now())


# ---------------------------------------------------------------------------
# Model Tests
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestSavedTalkModel:
    """Tests for the SavedTalk model."""

    def test_create_saved_talk(self, user: CustomUser, talk: Talk) -> None:
        """Create a saved talk with valid data."""
        saved = SavedTalk.objects.create(user=user, talk=talk)
        assert saved.user == user
        assert saved.talk == talk
        assert saved.created_at is not None

    def test_str_representation(self, user: CustomUser, talk: Talk) -> None:
        """Verify the string representation of a saved talk."""
        saved = SavedTalk.objects.create(user=user, talk=talk)
        assert str(user) in str(saved)
        assert "saved" in str(saved)

    def test_unique_constraint(self, user: CustomUser, talk: Talk) -> None:
        """A user cannot save the same talk twice."""
        SavedTalk.objects.create(user=user, talk=talk)

        with pytest.raises(IntegrityError):
            SavedTalk.objects.create(user=user, talk=talk)

    def test_different_users_can_save_same_talk(
        self,
        user: CustomUser,
        other_user: CustomUser,
        talk: Talk,
    ) -> None:
        """Different users can save the same talk."""
        SavedTalk.objects.create(user=user, talk=talk)
        SavedTalk.objects.create(user=other_user, talk=talk)
        assert SavedTalk.objects.filter(talk=talk).count() == 2

    def test_cascade_delete_user(self, user: CustomUser, talk: Talk) -> None:
        """Deleting a user cascades to their saved talks."""
        SavedTalk.objects.create(user=user, talk=talk)
        user.delete()
        assert SavedTalk.objects.count() == 0

    def test_talk_ids_for_returns_empty_set_when_nothing_saved(
        self,
        user: CustomUser,
    ) -> None:
        """A user who has saved no talks yields an empty set (not ``None``)."""
        assert SavedTalk.talk_ids_for(user) == set()

    def test_talk_ids_for_scopes_to_requested_user(
        self,
        user: CustomUser,
        other_user: CustomUser,
        talk: Talk,
    ) -> None:
        """Only the requested user's saved talks are returned; other users are ignored."""
        other_talk = baker.make(Talk, title="Other Talk", start_time=timezone.now())
        SavedTalk.objects.create(user=user, talk=talk)
        SavedTalk.objects.create(user=other_user, talk=other_talk)

        assert SavedTalk.talk_ids_for(user) == {talk.pk}
        assert SavedTalk.talk_ids_for(other_user) == {other_talk.pk}

    def test_cascade_delete_talk(self, user: CustomUser, talk: Talk) -> None:
        """Deleting a talk cascades to saved entries."""
        SavedTalk.objects.create(user=user, talk=talk)
        talk.delete()
        assert SavedTalk.objects.count() == 0


# ---------------------------------------------------------------------------
# View Tests
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestToggleSaveTalkView:
    """Tests for the toggle_save_talk view."""

    def test_save_talk(self, client: Client, user: CustomUser, talk: Talk) -> None:
        """POST to toggle_save_talk creates a SavedTalk."""
        client.force_login(user)
        url = reverse("toggle_save_talk", args=[talk.pk])
        response = client.post(url)
        assert response.status_code == HTTPStatus.FOUND
        assert SavedTalk.objects.filter(user=user, talk=talk).exists()

    def test_unsave_talk(self, client: Client, user: CustomUser, talk: Talk) -> None:
        """POST to toggle_save_talk removes an existing SavedTalk."""
        client.force_login(user)
        SavedTalk.objects.create(user=user, talk=talk)
        url = reverse("toggle_save_talk", args=[talk.pk])
        response = client.post(url)
        assert response.status_code == HTTPStatus.FOUND
        assert not SavedTalk.objects.filter(user=user, talk=talk).exists()

    def test_htmx_save_returns_partial(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """HTMX request returns a partial HTML response."""
        client.force_login(user)
        url = reverse("toggle_save_talk", args=[talk.pk])
        response = client.post(url, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        assert b"save-btn-" in response.content

    def test_htmx_unsave_returns_partial(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """HTMX unsave request returns partial with outline bookmark."""
        client.force_login(user)
        SavedTalk.objects.create(user=user, talk=talk)
        url = reverse("toggle_save_talk", args=[talk.pk])
        response = client.post(url, HTTP_HX_REQUEST="true")
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "Save" in content

    def test_requires_login(self, client: Client, talk: Talk) -> None:
        """Unauthenticated users are redirected to login."""
        url = reverse("toggle_save_talk", args=[talk.pk])
        response = client.post(url)
        assert response.status_code == HTTPStatus.FOUND
        assert "/accounts/login/" in response.url  # type: ignore[attr-defined]

    def test_nonexistent_talk_returns_404(
        self,
        client: Client,
        user: CustomUser,
    ) -> None:
        """POST for a nonexistent talk returns 404."""
        client.force_login(user)
        url = reverse("toggle_save_talk", args=[99999])
        response = client.post(url)
        assert response.status_code == HTTPStatus.NOT_FOUND


# ---------------------------------------------------------------------------
# Filter Tests (saved filter in talk list)
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestSavedTalkFilter:
    """Tests for filtering talks by saved status in the list view."""

    def test_filter_saved_shows_only_saved_talks(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Filtering by saved=1 shows only the user's saved talks."""
        client.force_login(user)
        talk1 = baker.make(Talk, title="Saved Talk", event=event, start_time=timezone.now())
        baker.make(Talk, title="Unsaved Talk", event=event, start_time=timezone.now())
        SavedTalk.objects.create(user=user, talk=talk1)

        url = reverse("talk_list") + "?saved=1"
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        content = response.content.decode()
        assert "Saved Talk" in content
        assert "Unsaved Talk" not in content

    def test_no_filter_shows_all_talks(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Without saved filter, all talks are shown."""
        client.force_login(user)
        baker.make(Talk, title="Talk A", event=event, start_time=timezone.now())
        baker.make(Talk, title="Talk B", event=event, start_time=timezone.now())

        url = reverse("talk_list")
        response = client.get(url)
        content = response.content.decode()
        assert "Talk A" in content
        assert "Talk B" in content


# ---------------------------------------------------------------------------
# Template Filter Tests
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestIsInFilter:
    """Tests for the is_in template filter."""

    def test_value_in_set(self) -> None:
        """Returns True when value is in the set."""
        template = Template("{% load saved_tags %}{{ value|is_in:container }}")
        context = Context({"value": 1, "container": {1, 2, 3}})
        assert template.render(context) == "True"

    def test_value_not_in_set(self) -> None:
        """Returns False when value is not in the set."""
        template = Template("{% load saved_tags %}{{ value|is_in:container }}")
        context = Context({"value": 5, "container": {1, 2, 3}})
        assert template.render(context) == "False"

    def test_empty_container(self) -> None:
        """Returns False for an empty container."""
        template = Template("{% load saved_tags %}{{ value|is_in:container }}")
        context = Context({"value": 1, "container": set()})
        assert template.render(context) == "False"

    def test_non_iterable_container_returns_false(self) -> None:
        """Falls back to False when the container is not iterable (e.g. None)."""
        assert is_in(1, None) is False
        assert is_in("x", 42) is False


# ---------------------------------------------------------------------------
# iCalendar Helper Tests
# ---------------------------------------------------------------------------
class TestIcsEscaping:
    """Tests for the RFC 5545 text escaping."""

    def test_special_characters_are_escaped(self) -> None:
        """Comma, semicolon, backslash and newline are escaped in one pass."""
        assert escape_text("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"

    def test_utc_format_converts_an_offset_datetime(self) -> None:
        """A Berlin local time is written as the UTC instant, not as the local hour."""
        moment = datetime(2026, 4, 6, 11, 0, tzinfo=ZoneInfo("Europe/Berlin"))
        assert format_utc(moment) == "20260406T090000Z"

    def test_a_newline_in_a_title_cannot_forge_a_property(self) -> None:
        """An escaped newline keeps a crafted title inside its own property."""
        event = CalendarEvent(
            uid="talk-1@example.com",
            title="Chat\r\nBEGIN:VEVENT",
            start=datetime(2026, 4, 6, 9, 0, tzinfo=UTC),
            end=datetime(2026, 4, 6, 9, 30, tzinfo=UTC),
            location="",
            description="",
            url="https://example.com/talks/1/",
        )

        body = build_calendar([event], stamp=datetime(2026, 1, 1, tzinfo=UTC))

        lines = _ics_lines(body)
        assert lines.count("BEGIN:VEVENT") == 1
        assert "SUMMARY:Chat\\nBEGIN:VEVENT" in lines


class TestIcsFolding:
    """Tests for the 75-octet line folding."""

    def test_no_line_exceeds_75_octets(self) -> None:
        """Every folded piece fits the RFC 5545 octet limit."""
        pieces = fold_line("x" * 400).split("\r\n")
        assert len(pieces) > 1
        assert all(len(piece.encode()) <= 75 for piece in pieces)

    def test_continuation_lines_start_with_one_space(self) -> None:
        """A continuation line is marked by exactly one leading space."""
        pieces = fold_line("x" * 400).split("\r\n")
        for piece in pieces[1:]:
            assert piece.startswith(" ")
            assert not piece.startswith("  ")

    def test_a_multibyte_character_is_not_split(self) -> None:
        """Folding counts octets, so no character is cut in half."""
        line = "ä" * 200
        pieces = fold_line(line).split("\r\n")
        assert all(len(piece.encode()) <= 75 for piece in pieces)
        assert sum(piece.count("ä") for piece in pieces) == 200

    def test_unfolding_restores_the_original_line(self) -> None:
        """Removing the folds gives back the line that was folded."""
        line = "x" * 400
        assert fold_line(line).replace("\r\n ", "") == line

    def test_a_short_line_is_unchanged(self) -> None:
        """A line under the limit is left alone."""
        line = "SUMMARY:A short title"
        assert fold_line(line) == line


# ---------------------------------------------------------------------------
# Calendar Download View Tests
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestSavedTalkCalendarView:
    """Tests for the saved_talks_calendar view."""

    @staticmethod
    def _make_talk(event: Event, **overrides: Any) -> Talk:
        """Create a talk on *event* with the fields the calendar assertions depend on pinned."""
        fields: dict[str, Any] = {
            "event": event,
            "start_time": datetime(2026, 4, 6, 9, 0, tzinfo=UTC),
            "duration": timedelta(minutes=30),
            "hide": False,
            "description": "",
            "abstract": "",
        }
        fields.update(overrides)
        talk: Talk = baker.make(Talk, **fields)
        return talk

    def test_returns_calendar_attachment_for_two_saved_talks(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """The download is a calendar attachment holding one event per saved talk."""
        client.force_login(user)
        first = self._make_talk(event, title="First Talk")
        second = self._make_talk(
            event,
            title="Second Talk",
            start_time=datetime(2026, 4, 6, 10, 0, tzinfo=UTC),
        )
        SavedTalk.objects.create(user=user, talk=first)
        SavedTalk.objects.create(user=user, talk=second)

        response = client.get(reverse("saved_talks_calendar"))

        assert response.status_code == HTTPStatus.OK
        assert response["Content-Type"] == "text/calendar; charset=utf-8"
        assert "attachment" in response["Content-Disposition"]
        assert "saved-talks.ics" in response["Content-Disposition"]
        assert "private" in response["Cache-Control"]
        body = response.content.decode()
        assert body.startswith("BEGIN:VCALENDAR")
        assert body.count("BEGIN:VEVENT") == 2
        assert body.count("END:VEVENT") == 2
        assert body.endswith("END:VCALENDAR\r\n")

    def test_event_carries_title_utc_times_room_and_link(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """One event carries the title, UTC start and end, the room and the talk link."""
        client.force_login(user)
        room = baker.make(Room, name="Room A", event=event)
        talk = self._make_talk(event, title="Saved Test Talk", room=room)
        SavedTalk.objects.create(user=user, talk=talk)

        body = client.get(reverse("saved_talks_calendar")).content.decode()
        lines = _ics_lines(body)

        assert "SUMMARY:Saved Test Talk" in lines
        assert "DTSTART:20260406T090000Z" in lines
        assert "DTEND:20260406T093000Z" in lines
        assert "LOCATION:Room A" in lines
        talk_path = f"/talks/{talk.pk}/"
        assert any(line.startswith("DESCRIPTION:") and talk_path in line for line in lines)
        assert any(line.startswith("URL:") and talk_path in line for line in lines)

    def test_end_time_falls_back_to_start_plus_duration(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A talk with no stored end time ends at its start plus its duration."""
        client.force_login(user)
        talk = self._make_talk(event, title="Talk Without Stored End")
        # A plain save would recompute end_time, so null it in the database directly.
        Talk.objects.filter(pk=talk.pk).update(end_time=None)
        SavedTalk.objects.create(user=user, talk=talk)

        lines = _ics_lines(client.get(reverse("saved_talks_calendar")).content.decode())

        assert "DTEND:20260406T093000Z" in lines

    def test_unscheduled_talk_is_omitted(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A talk left at the FAR_FUTURE sentinel is left out of the file."""
        client.force_login(user)
        scheduled = self._make_talk(event, title="Scheduled Talk")
        unscheduled = self._make_talk(event, title="Unscheduled Talk", start_time=FAR_FUTURE)
        SavedTalk.objects.create(user=user, talk=scheduled)
        SavedTalk.objects.create(user=user, talk=unscheduled)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert body.count("BEGIN:VEVENT") == 1
        assert "Unscheduled Talk" not in body

    def test_title_and_description_are_escaped(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Special characters in the text values are escaped per RFC 5545."""
        client.force_login(user)
        talk = self._make_talk(
            event,
            title="Rust, Go; C\\C++",
            description="First line\nSecond line",
        )
        SavedTalk.objects.create(user=user, talk=talk)

        lines = _ics_lines(client.get(reverse("saved_talks_calendar")).content.decode())

        assert "SUMMARY:Rust\\, Go\\; C\\\\C++" in lines
        description = next(line for line in lines if line.startswith("DESCRIPTION:"))
        assert "First line Second line\\n\\n" in description

    def test_long_lines_are_folded_with_crlf(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """Long content lines are folded at 75 octets and every line ends with CRLF."""
        client.force_login(user)
        talk = self._make_talk(event, title="Long Description", description="word " * 80)
        SavedTalk.objects.create(user=user, talk=talk)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        lines = body.split("\r\n")
        assert all(len(line.encode()) <= 75 for line in lines)
        assert any(line.startswith(" ") for line in lines)
        assert "\n" not in body.replace("\r\n", "")
        assert "\r" not in body.replace("\r\n", "")

    def test_anonymous_is_redirected_to_login(self, client: Client) -> None:
        """An anonymous request goes to the login page rather than to a file."""
        response = client.get(reverse("saved_talks_calendar"))

        assert response.status_code == HTTPStatus.FOUND
        assert "/accounts/login/" in response["Location"]

    def test_another_users_saved_talk_is_excluded(
        self,
        client: Client,
        user: CustomUser,
        other_user: CustomUser,
        event: Event,
    ) -> None:
        """Only the requesting user's own bookmarks reach the file."""
        client.force_login(user)
        mine = self._make_talk(event, title="My Talk")
        theirs = self._make_talk(event, title="Their Talk")
        SavedTalk.objects.create(user=user, talk=mine)
        SavedTalk.objects.create(user=other_user, talk=theirs)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "My Talk" in body
        assert "Their Talk" not in body

    def test_hidden_saved_talk_is_excluded(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A hidden talk stays out of a regular user's download."""
        client.force_login(user)
        hidden = self._make_talk(event, title="Embargoed Talk", hide=True)
        SavedTalk.objects.create(user=user, talk=hidden)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "BEGIN:VEVENT" not in body
        assert "Embargoed Talk" not in body

    def test_superuser_sees_a_hidden_saved_talk(
        self,
        client: Client,
        event: Event,
    ) -> None:
        """A superuser sees every talk they saved, hidden ones included."""
        admin = baker.make(CustomUser, email="admin@example.com", is_superuser=True, is_staff=True)
        client.force_login(admin)
        hidden = self._make_talk(event, title="Embargoed Talk", hide=True)
        SavedTalk.objects.create(user=admin, talk=hidden)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "BEGIN:VEVENT" in body
        assert "Embargoed Talk" in body

    def test_talk_on_an_inaccessible_event_is_excluded(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A saved talk on an event the user may not see stays out of the file."""
        client.force_login(user)
        # A hidden event the user is not a member of, which is the default for a new event.
        other_event = Event.objects.create(slug="other", name="Other Event", year=2098)
        talk = self._make_talk(other_event, title="Other Event Talk")
        SavedTalk.objects.create(user=user, talk=talk)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "BEGIN:VEVENT" not in body
        assert "Other Event Talk" not in body

    def test_talk_on_an_inactive_event_is_excluded(
        self,
        client: Client,
        user: CustomUser,
        event: Event,
    ) -> None:
        """A deactivated event takes its saved talks out of the file, ticket or not."""
        client.force_login(user)
        event.is_active = False
        event.save()
        talk = self._make_talk(event, title="Inactive Event Talk")
        SavedTalk.objects.create(user=user, talk=talk)

        body = client.get(reverse("saved_talks_calendar")).content.decode()

        assert "BEGIN:VEVENT" not in body
        assert "Inactive Event Talk" not in body

    def test_a_user_without_saved_talks_gets_an_empty_calendar(
        self,
        client: Client,
        user: CustomUser,
    ) -> None:
        """A user with nothing saved still gets a well-formed calendar, holding no event."""
        client.force_login(user)

        response = client.get(reverse("saved_talks_calendar"))

        assert response.status_code == HTTPStatus.OK
        body = response.content.decode()
        assert body.startswith("BEGIN:VCALENDAR")
        assert "BEGIN:VEVENT" not in body


# ---------------------------------------------------------------------------
# Calendar Link Tests
# ---------------------------------------------------------------------------
@pytest.mark.django_db
class TestCalendarLinkVisibility:
    """Tests for the "Download calendar" link in the talk list filter panel."""

    def test_link_is_shown_with_saved_talks(
        self,
        client: Client,
        user: CustomUser,
        talk: Talk,
    ) -> None:
        """A signed-in user with a saved talk sees the link to the download."""
        client.force_login(user)
        SavedTalk.objects.create(user=user, talk=talk)

        content = client.get(reverse("talk_list")).content.decode()

        assert "Download calendar" in content
        assert f'href="{reverse("saved_talks_calendar")}"' in content

    def test_link_is_hidden_without_saved_talks(
        self,
        client: Client,
        user: CustomUser,
    ) -> None:
        """A signed-in user with nothing saved is not offered an empty download."""
        client.force_login(user)

        content = client.get(reverse("talk_list")).content.decode()

        assert "Download calendar" not in content

    def test_link_is_hidden_for_anonymous_visitors(self, client: Client) -> None:
        """Anonymous visitors have no account bookmarks, so there is nothing to download."""
        response = client.get(reverse("talk_list"))

        assert response.status_code == HTTPStatus.OK
        assert "Download calendar" not in response.content.decode()
