"""One-off personal calendar snapshots without project or task descriptions."""

from datetime import UTC
from hashlib import sha256

from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone

_SUMMARIES = {"meeting": "组会任务截止", "task": "项目任务截止", "review": "资料审阅截止"}


def agenda_item_url(row):
    """Use the same canonical internal links for the board and private calendar."""
    source, pk = row["source"], row["item_id"]
    if source == "meeting":
        return reverse("research_meetings") + f"?meeting={row['parent_id']}#task-{pk}"
    if source == "task":
        return reverse("project_plan", args=[row["project_id"]]) + f"?task={pk}"
    if source == "review":
        return reverse("material_detail", args=[pk])
    raise ValueError(f"Unknown agenda source: {source}")


def _calendar(request, rows, filename):
    stamp = timezone.now().astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//TeamInfo//Tasks//ZH", "CALSCALE:GREGORIAN"]
    seen = set()
    for row in rows:
        deadline = row["agenda_date"]
        if deadline is None:
            continue
        url = request.build_absolute_uri(agenda_item_url(row))
        uid = sha256(url.encode()).hexdigest()[:48]
        if uid in seen:
            continue
        seen.add(uid)
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}@teaminfo",
                f"DTSTAMP:{stamp}",
                f"DTSTART;VALUE=DATE:{deadline:%Y%m%d}",
                f"SUMMARY:{_SUMMARIES[row['source']]}",
                "CLASS:PRIVATE",
                "TRANSP:TRANSPARENT",
                f"URL:{url}",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    # All variable-length fields are ASCII URIs or identifiers.
    text = "".join(
        line[:75] + "".join("\r\n " + line[i : i + 74] for i in range(75, len(line), 74)) + "\r\n" for line in lines
    )
    response = HttpResponse(
        text,
        content_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
    return response, len(seen)


def calendar_response(request, tasks):
    rows = (
        dict(source="meeting", item_id=task.pk, parent_id=task.meeting_id, agenda_date=task.deadline)
        for task in tasks.iterator(chunk_size=250)
    )
    response, _ = _calendar(request, rows, "teaminfo-tasks.ics")
    return response


def agenda_calendar_response(request, rows):
    """Return the download and its actual event count for the audit log."""
    return _calendar(request, rows, "teaminfo-agenda.ics")
