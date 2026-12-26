from datetime import UTC, date, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import RequestFactory, SimpleTestCase, override_settings

from library.services import task_calendar


class AgendaCalendarTests(SimpleTestCase):
    def setUp(self):
        self.request = RequestFactory().get("/workbench/agenda/?q=confidential", secure=True)
        self.request.user = SimpleNamespace(username="private_member")

    def row(self, source, **fields):
        return {
            "source": source,
            "item_id": 31,
            "parent_id": 14 if source == "meeting" else None,
            "project_id": 5 if source != "review" else None,
            "agenda_date": date(2024, 2, 29),
            "title": "内部审批事项\r\nATTENDEE:someone",
            "url": "https://other.invalid/unsafe",
            "project_names": ["机密项目"],
            **fields,
        }

    def test_project_meeting_and_review_links_and_privacy(self):
        rows = [self.row(source) for source in ("task", "meeting", "review")]
        paths = ["/projects/5/plan/?task=31", "/research/meetings/?meeting=14#task-31", "/materials/31/"]
        self.assertEqual([task_calendar.agenda_item_url(item) for item in rows], paths)
        reply, count = task_calendar.agenda_calendar_response(self.request, iter(rows))
        self.assertEqual(count, 3)
        self.assertEqual(reply["Content-Type"], "text/calendar; charset=utf-8")
        self.assertEqual(reply["Content-Disposition"], 'attachment; filename="teaminfo-agenda.ics"')
        text = reply.content.decode().replace("\r\n ", "")
        for path, title in zip(paths, ("项目任务截止", "组会任务截止", "资料审阅截止"), strict=True):
            self.assertIn(f"URL:https://testserver{path}\r\n", text)
            self.assertIn(f"SUMMARY:{title}\r\n", text)
        self.assertEqual(text.count("CLASS:PRIVATE"), 3)
        self.assertEqual(text.count("TRANSP:TRANSPARENT"), 3)
        self.assertEqual(text.count("DTSTART;VALUE=DATE:20240229"), 3)
        self.assertEqual(len({line for line in text.splitlines() if line.startswith("UID:")}), 3)
        for secret in ("内部审批事项", "ATTENDEE", "机密项目", "private_member", "confidential", "other.invalid"):
            self.assertNotIn(secret, text)

    @patch("library.services.task_calendar.timezone.now", return_value=datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC))
    def test_legacy_meeting_events_are_identical(self, _now):
        tasks = Mock()
        tasks.iterator.return_value = iter([SimpleNamespace(meeting_id=14, pk=31, deadline=date(2024, 2, 29))])
        original = task_calendar.calendar_response(self.request, tasks)
        agenda, _ = task_calendar.agenda_calendar_response(self.request, [self.row("meeting")])
        self.assertEqual(original.content, agenda.content)
        self.assertEqual(original["Content-Disposition"], 'attachment; filename="teaminfo-tasks.ics"')
        expected_uid = sha256(b"https://testserver/research/meetings/?meeting=14#task-31").hexdigest()[:48]
        self.assertIn(f"UID:{expected_uid}@teaminfo", original.content.decode())
        self.assertIn(b"DTSTAMP:20240102T030405Z", original.content)

    def test_no_deadline_or_duplicated_review_is_not_an_extra_event(self):
        review = self.row("review")
        undated = self.row("review", item_id=32, agenda_date=None)
        result, count = task_calendar.agenda_calendar_response(self.request, [undated, review, review])
        self.assertEqual(count, 1)
        self.assertEqual(result.content.count(b"BEGIN:VEVENT"), 1)
        self.assertNotIn(b"/materials/32/", result.content)
        empty, count = task_calendar.agenda_calendar_response(self.request, [undated])
        self.assertEqual(count, 0)
        self.assertNotIn(b"BEGIN:VEVENT", empty.content)
        self.assertTrue(empty.content.endswith(b"END:VCALENDAR\r\n"))

    @override_settings(ALLOWED_HOSTS=[".example.org"])
    def test_long_absolute_urls_are_folded_without_changing_the_link(self):
        host = f"{'a' * 60}.{'b' * 60}.example.org"
        req = RequestFactory().get("/", HTTP_HOST=host)
        response, _ = task_calendar.agenda_calendar_response(req, [self.row("meeting")])
        data = response.content
        self.assertIn(b"\r\n ", data)
        self.assertTrue(all(len(line) <= 75 for line in data.split(b"\r\n")))
        unfolded = data.replace(b"\r\n ", b"").decode()
        self.assertIn(f"URL:http://{host}/research/meetings/?meeting=14#task-31\r\n", unfolded)
