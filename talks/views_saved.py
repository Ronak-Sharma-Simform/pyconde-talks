"""
Saved-talk views: the toggle, the merge of logged-out bookmarks, and the calendar download.

Split out from ``talks.views`` so the bookmark endpoints are isolated from the browsing and rating
views.
"""

import json
from http import HTTPStatus
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST, require_safe

from .ics import CalendarEvent, build_calendar
from .models import SavedTalk, Talk
from .utils import is_htmx_request


if TYPE_CHECKING:
    from django.http import HttpRequest

    from users.models import CustomUser


# Upper bound on a merge payload, matching the cap the browser applies when storing. Bounded so
# a hand-crafted request cannot make the server look up an unlimited number of ids.
MAX_MERGE_IDS = 500
# Longest description put into a calendar event, in characters. Calendar clients show the text as a
# single block, so a full abstract would only bury the link back to the talk.
DESCRIPTION_LIMIT = 300
CALENDAR_FILENAME = "saved-talks.ics"


@require_POST
def toggle_save_talk(request: HttpRequest, talk_id: int) -> HttpResponse:
    """
    Toggle a talk's saved/bookmarked status for the current user.

    If the talk is already saved, it removes the saved status. Otherwise, it saves the talk. Returns
    an HTMX partial with the updated bookmark button.
    """
    user = cast("CustomUser", request.user)
    talk = get_object_or_404(Talk.objects.accessible_to(user), pk=talk_id)
    saved_talk, created = SavedTalk.objects.get_or_create(
        user=request.user,
        talk=talk,
    )

    if not created:
        saved_talk.delete()

    is_saved = created
    is_htmx = is_htmx_request(request)

    if is_htmx:
        # Schedule cards use a compact icon-only partial (no text label).
        hx_target = request.headers.get("HX-Target", "")
        template = (
            "talks/partials/schedule_save_button.html"
            if hx_target.startswith("sched-save-")
            else "talks/partials/save_button.html"
        )
        return render(
            request,
            template,
            {"talk": talk, "is_saved": is_saved},
        )

    if is_saved:
        messages.success(request, _("Talk saved!"))
    else:
        messages.info(request, _("Talk removed from saved."))
    return redirect("talk_detail", pk=talk_id)


def _parse_merge_ids(body: bytes) -> list[int] | None:
    """Return the talk ids from a merge payload, or None when it is not usable."""
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    raw_ids = payload.get("ids", [])
    if not isinstance(raw_ids, list) or len(raw_ids) > MAX_MERGE_IDS:
        return None
    # ``True`` is an int in Python, so exclude bools explicitly rather than by type alone.
    return [i for i in raw_ids if isinstance(i, int) and not isinstance(i, bool) and i > 0]


@login_required
@require_POST
def merge_saved_talks(request: HttpRequest) -> JsonResponse:
    """
    Fold bookmarks made while logged out into the account.

    Called once by ``saved-talks.js`` on the first authenticated page view after a login that
    followed anonymous browsing. It has to be client-initiated: the bookmarks live in localStorage,
    which a login signal on the server cannot see.

    Ids are scoped through ``accessible_to``, so a hand-crafted payload cannot be used to probe
    which talk ids exist on an event the user cannot see. The merge is a union and never deletes, so
    an account's own bookmarks always win, and it is idempotent: the client clears its copy only on
    a 200, and retries on the next page view otherwise.
    """
    talk_ids = _parse_merge_ids(request.body)
    if talk_ids is None:
        return JsonResponse({"error": "invalid payload"}, status=HTTPStatus.BAD_REQUEST)

    user = cast("CustomUser", request.user)
    accessible = set(
        Talk.objects.accessible_to(user).filter(pk__in=talk_ids).values_list("pk", flat=True),
    )
    existing = SavedTalk.talk_ids_for(user)
    to_add = accessible - existing

    SavedTalk.objects.bulk_create(
        [SavedTalk(user=user, talk_id=pk) for pk in to_add],
        # Belt and braces against a double submit racing itself: the unique constraint on
        # (user, talk) already prevents duplicates, and this keeps the race from being a 500.
        ignore_conflicts=True,
    )

    return JsonResponse({"merged": len(to_add), "saved": sorted(accessible | existing)})


@login_required
@require_safe
def saved_talks_calendar(request: HttpRequest) -> HttpResponse:
    """
    Return the current user's saved talks as an iCalendar file.

    The queryset is the talk list's saved filter narrowed by ``accessible_to``, so another user's
    bookmarks, hidden talks and events the user may not see never reach the file, and
    ``scheduled()`` leaves out talks still sitting at the ``FAR_FUTURE`` sentinel. It covers every
    saved talk the user may see, whatever filters the talk list was showing.
    """
    user = cast("CustomUser", request.user)
    talks = (
        Talk.objects.accessible_to(user)
        .filter(saved_by__user=user)
        .scheduled()
        .select_related("room")
        .order_by("start_time")
    )
    body = build_calendar(_calendar_event(talk, request) for talk in talks)

    response = HttpResponse(body, content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{CALENDAR_FILENAME}"'
    # The file is one user's own bookmarks, so no shared cache may keep a copy of it.
    response["Cache-Control"] = "private, no-store"
    return response


def _calendar_event(talk: Talk, request: HttpRequest) -> CalendarEvent:
    """Map a talk to the plain values the iCalendar builder needs."""
    url = request.build_absolute_uri(reverse("talk_detail", kwargs={"pk": talk.pk}))
    description = " ".join((talk.description or talk.abstract).split())
    if len(description) > DESCRIPTION_LIMIT:
        description = f"{description[:DESCRIPTION_LIMIT]}..."
    return CalendarEvent(
        uid=f"talk-{talk.pk}@{urlsplit(url).netloc}",
        title=talk.title,
        start=talk.start_time,
        end=talk.end_time or talk.start_time + talk.duration,
        location=talk.room.name if talk.room else "",
        # The link goes on its own line, so a client showing only the text still offers the way
        # back to the talk page.
        description=f"{description}\n\n{url}" if description else url,
        url=url,
    )
