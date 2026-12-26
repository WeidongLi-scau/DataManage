"""One-off personal calendar snapshots without project or task descriptions."""

from datetime import UTC
from hashlib import sha256

from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone


def calendar_response(request, tasks):
    stamp = timezone.now().astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//TeamInfo//Tasks//ZH", "CALSCALE:GREGORIAN"]
    for task in tasks.iterator(chunk_size=250):
        url = request.build_absolute_uri(reverse("research_meetings") + f"?meeting={task.meeting_id}#task-{task.pk}")
        uid = sha256(url.encode()).hexdigest()[:48]
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}@teaminfo",
                f"DTSTAMP:{stamp}",
                f"DTSTART;VALUE=DATE:{task.deadline:%Y%m%d}",
                "SUMMARY:组会任务截止",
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
    return HttpResponse(
        text,
        content_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="teaminfo-tasks.ics"'},
    )
