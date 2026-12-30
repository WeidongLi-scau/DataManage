from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from library.models import ArchiveGroup, Material

User = get_user_model()


class ResearchDeskTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user("lead", is_staff=True, is_superuser=True)
        self.author = User.objects.create_user("author")
        self.outside = User.objects.create_user("outside")
        self.group = ArchiveGroup.objects.create(name="Lab")
        self.group.members.add(self.author)
        self.client.force_login(self.manager)

    def material(self, title="Sample", **kwargs):
        obj = Material.objects.create(title=title, uploaded_by=self.author, **kwargs)
        obj.groups.add(self.group)
        return obj

    def test_busy_queue(self):
        for n in range(20):
            self.material(
                str(n),
                assigned_reviewer=self.manager,
                lifecycle_status="in_review",
                due_date=timezone.localdate() - timedelta(days=1) if n == 0 else None,
            )
        response = self.client.get("/workbench/")
        self.assertEqual(response.context["wb_card_counts"]["reviews"], 20)
        self.assertEqual(response.context["assigned_reviews"][0].title, "0")
        page = self.client.get("/workbench/?queue=reviews&page=2")
        self.assertEqual(len(page.context["assigned_reviews"]), 8)
        self.assertNotIn("0", [m.title for m in page.context["assigned_reviews"]])

    def version(self, m, n=1, text="Tactile accuracy reached 92%."):
        from library.models import MaterialVersion

        v = MaterialVersion.objects.create(
            material=m,
            version_number=n,
            created_by=self.author,
            original_name="paper.txt",
            original_file="paper.txt",
            extension=".txt",
            status="ready",
            extracted_text=text,
        )
        m.current_version = v
        m.save()
        return v

    def test_records_and_delivery(self):
        from library.models import DeliveryCheck, MaterialRelation

        m = self.material()
        v = self.version(m)
        other = self.material("artifact")
        ev = self.version(other)
        MaterialRelation.objects.create(from_material=m, to_material=other)
        url = f"/research/materials/{m.pk}/"
        for path in [
            "/research/",
            url,
            "/research/meetings/",
            "/research/handover/",
            "/research/quality/",
            "/research/evidence/",
            "/filters/saved/",
        ]:
            self.assertEqual(self.client.get(path).status_code, 200, path)
        for kind in DeliveryCheck.Kind.values:
            self.assertEqual(
                self.client.post(
                    url, {"version": v.pk, "action": "check", "kind": kind, "evidence": ev.pk, "note": "checked"}
                ).status_code,
                302,
            )
        self.assertEqual(self.client.get(url).context["complete"], 5)
        self.assertEqual(len(self.client.get(url + "?export=manifest").json()["checks"]), 5)
        self.version(other, 2)
        self.assertEqual(self.client.get(url).context["complete"], 2)
        self.version(m, 2)
        self.assertEqual(self.client.get(url).context["complete"], 0)
        self.client.post(url, {"version": v.pk, "action": "check", "kind": "final"})
        self.assertEqual(DeliveryCheck.objects.count(), 5)
        self.client.force_login(self.outside)
        self.assertEqual(self.client.get(url + "?export=manifest").status_code, 404)
        self.assertEqual(self.client.post(url, {"version": v.pk, "action": "check", "kind": "final"}).status_code, 404)

    def test_revision(self):
        from library.models import MaterialAnnotation, RevisionResponse

        m = self.material()
        old = self.version(m)
        ann = MaterialAnnotation.objects.create(material=m, version=old, author=self.manager, body="Explain")
        version = self.version(m, 2)
        url = f"/research/materials/{m.pk}/"
        data = {"version": version.pk, "annotation": ann.pk}
        self.client.force_login(self.author)
        self.assertEqual(self.client.post(url, {**data, "action": "respond", "response": "Done"}).status_code, 302)
        answer = RevisionResponse.objects.get()
        self.assertEqual(self.client.post(url, {**data, "revision": answer.pk, "action": "accept"}).status_code, 403)
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(url), "通过并解决批注")
        self.client.post(url, {**data, "revision": answer.pk, "action": "return", "feedback": "more"})
        self.client.force_login(self.author)
        self.client.post(url, {**data, "action": "respond", "response": "Again"})
        self.client.force_login(self.manager)
        self.client.post(url, {**data, "revision": RevisionResponse.objects.first().pk, "action": "accept"})
        ann.refresh_from_db()
        self.assertTrue(ann.is_resolved)
        self.assertEqual(RevisionResponse.objects.count(), 2)

    def test_experiment_meeting(self):
        from library.models import ExperimentRecord, MaterialRelation, ReadingMeeting

        m = self.material()
        v = self.version(m)
        url = f"/research/materials/{m.pk}/"
        data = {
            "version": v.pk,
            "action": "experiment",
            "commit": "deadbeef",
            "environment": "cpu",
            "parameters": "test",
            "seed": "42",
            "result": "accuracy",
        }
        for key in ("code", "dataset", "output"):
            obj = self.material(key)
            data[key] = self.version(obj).pk
            MaterialRelation.objects.create(from_material=m, to_material=obj)
        self.client.post(url, data)
        exp = ExperimentRecord.objects.get()
        self.client.post(
            url,
            {
                "action": "meeting",
                "version": v.pk,
                "group": self.group.pk,
                "presenter": self.author.pk,
                "title": "lab",
                "date": "2026-12-01",
                "pages": "1",
                "questions": "why",
            },
        )
        meet = ReadingMeeting.objects.get()
        self.client.force_login(self.author)
        self.assertContains(self.client.get(url), "deadbeef")
        self.client.post(
            url,
            {"action": "verify", "version": v.pk, "experiment": exp.pk, "result": "yes", "verification": "confirmed"},
        )
        exp.refresh_from_db()
        self.assertTrue(exp.reproduced)
        self.client.post("/research/meetings/", {"meeting": meet.pk, "conclusion": "OK", "follow_up": "Read"})
        meet.refresh_from_db()
        self.assertEqual(meet.conclusion, "OK")
        obj.groups.clear()
        self.assertNotContains(self.client.get(url), "deadbeef")
        self.group.members.clear()
        self.assertNotContains(self.client.get("/research/meetings/"), "Read")

    def test_handover(self):
        from library.models import ResearchHandover

        self.group.members.add(self.outside)
        m = self.material()
        self.version(m)
        url = "/research/handover/"
        data = {"group": self.group.pk}
        self.client.post(url, {**data, "action": "start", "owner": self.author.pk, "recipient": self.outside.pk})
        ticket = ResearchHandover.objects.get()
        data["ticket"] = ticket.pk
        self.client.force_login(self.outside)
        self.assertContains(self.client.get(url), "确认接收")
        self.client.post(url, {**data, "action": "receive"})
        self.assertEqual(self.client.post(url, {**data, "action": "complete", "confirm": "yes"}).status_code, 404)
        self.client.force_login(self.manager)
        self.client.post(url, {**data, "action": "complete", "confirm": "yes"})
        m.refresh_from_db()
        self.assertEqual(m.uploaded_by, self.outside)

    def test_evidence_and_subscriptions(self):
        from library.models import Notification, SavedFilter
        from library.services.subscriptions import dispatch_subscriptions

        self.client.force_login(self.author)
        saved = SavedFilter.objects.create(user=self.author, name="test", query_string="q=tactile")
        self.client.post(f"/filters/saved/{saved.pk}/subscribe/", {"frequency": "daily"})
        m = self.material("Study")
        self.version(m)
        self.assertContains(self.client.post("/research/evidence/", {"question": "tactile", "topic": "metrics"}), "92%")
        now = timezone.now() + timedelta(days=2)
        self.assertEqual(dispatch_subscriptions(now=now), 1)
        self.assertEqual(dispatch_subscriptions(now=now), 0)
        link = Notification.objects.get(kind="subscription").link_url
        self.assertContains(self.client.get(link), "Study")
        self.group.members.clear()
        old_notice = self.client.get(link)
        self.assertNotContains(old_notice, "Study")
        self.assertContains(old_notice, "目前可见 0 份")
        self.assertContains(old_notice, "权限、版本或筛选条件")
        self.assertNotContains(self.client.post("/research/evidence/", {"question": "tactile"}), "92%")

    def test_lost_evidence_does_not_restore_superseded_check(self):
        from library.models import MaterialRelation

        m = self.material()
        v = self.version(m)
        url = f"/research/materials/{m.pk}/"
        for name in ("old", "confidential"):
            other = self.material(name)
            ev = self.version(other)
            rel = MaterialRelation.objects.create(from_material=m, to_material=other)
            self.client.post(url, {"action": "check", "version": v.pk, "kind": "code", "evidence": ev.pk, "note": name})
        rel.delete()
        self.assertNotContains(self.client.get(url), "confidential")
        self.assertEqual(self.client.get(url).context["complete"], 0)
        other.current_version = None
        other.save()
        other.delete()
        self.assertEqual(self.client.get(url).context["complete"], 0)

    def test_public_write_does_not_grant_meeting_or_handover_roles(self):
        from library.models import ResearchHandover

        self.group.is_public = True
        self.group.save()
        self.group.members.add(self.outside)
        m = self.material()
        v = self.version(m)
        url = "/research/handover/"
        self.client.post(
            url, {"group": self.group.pk, "action": "start", "owner": self.author.pk, "recipient": self.outside.pk}
        )
        ticket = ResearchHandover.objects.get()
        self.group.members.remove(self.outside)
        self.client.force_login(self.outside)
        self.assertEqual(
            self.client.post(url, {"action": "receive", "group": self.group.pk, "ticket": ticket.pk}).status_code, 404
        )
        path = f"/research/materials/{m.pk}/"
        self.assertFalse(self.client.get(path).context["groups"])
        self.assertEqual(
            self.client.post(path, {"action": "meeting", "version": v.pk, "group": self.group.pk}).status_code, 403
        )

    def test_form_retains_input_and_evidence_is_grounded(self):
        m = self.material()
        v = self.version(m, text="触觉识别的准确率达到 96%。")
        r = self.client.post(
            f"/research/materials/{m.pk}/", {"action": "experiment", "version": v.pk, "commit": "abc123"}
        )
        self.assertContains(r, "abc123")
        self.assertTrue(r.context["experiment_form"].errors)
        self.assertContains(self.client.post("/research/evidence/", {"question": "触觉识别的准确率是多少？"}), "96%")
        self.assertNotContains(self.client.post("/research/evidence/", {"question": "语音识别的准确率是多少？"}), "96%")

    def test_delivery_rules_and_archive(self):
        from io import BytesIO
        from tempfile import TemporaryDirectory
        from zipfile import ZipFile

        from django.core.files.uploadedfile import SimpleUploadedFile

        from library.models import MaterialRelation

        with TemporaryDirectory() as root, self.settings(MEDIA_ROOT=root):
            m = self.material()
            code = self.material("code")
            MaterialRelation.objects.create(from_material=m, to_material=code)
            for obj in (m, code):
                v = self.version(obj)
                v.original_file = SimpleUploadedFile("paper.txt", b"hello")
                v.save()
            url = f"/research/materials/{m.pk}/"
            data = {"version": m.current_version_id}
            self.client.post(url, {**data, "action": "rules", "required": "code"})
            for kind in ("code", "data", "slides", "source", "final"):
                self.client.post(
                    url,
                    {
                        **data,
                        "action": "check",
                        "kind": kind,
                        "note": "reason",
                        "waived": int(kind not in ("source", "final")),
                    },
                )
            self.assertEqual(self.client.get(url).context["complete"], 4)
            self.assertEqual(self.client.get(url + "?export=zip").status_code, 302)
            self.client.post(url, {**data, "action": "check", "kind": "code", "evidence": v.pk})
            response = self.client.get(url + "?export=zip")
            self.assertEqual(response.status_code, 200)
            with ZipFile(BytesIO(b"".join(response.streaming_content))) as bundle:
                self.assertIn("MANIFEST.json", bundle.namelist())
                self.assertEqual(len(bundle.namelist()), 3)
            self.version(code, 2)
            self.assertEqual(self.client.get(url + "?export=zip").status_code, 302)

    def test_quality_review_and_restore(self):
        m = self.material(record_type="publication")
        url = "/research/quality/?issue=doi"
        self.assertContains(self.client.get(url), m.title)
        data = {"material": m.pk, "snapshot": m.updated_at.isoformat(), "reason": "legacy"}
        self.client.post(url, data)
        self.assertNotContains(self.client.get(url), m.title)
        self.assertContains(self.client.get(url + "&reviewed=1"), "legacy")
        self.client.post(url + "&reviewed=1", data)
        self.assertContains(self.client.get(url), m.title)
        self.client.force_login(self.outside)
        self.assertEqual(self.client.post(url, data).status_code, 404)

    def test_filtered_queue_and_shared_projects(self):
        lead = self.outside
        self.group.managers.add(lead)
        self.client.force_login(lead)
        today = timezone.localdate()
        for i, due in enumerate((today, today - timedelta(days=1), None)):
            self.material(f"paper{i}", lifecycle_status="in_review", due_date=due)
        m = self.material("other group", lifecycle_status="in_review")
        m.groups.add(ArchiveGroup.objects.create(name="hidden"))
        url = "/workbench/?focus=1&queue=unassigned_reviews"
        self.assertEqual(self.client.get(url).context["page"].paginator.count, 3)
        for i, key in enumerate(("today", "late", "none")):
            response = self.client.get(url + "&due=" + key)
            self.assertEqual([obj.title for obj in response.context["page"]], [f"paper{i}"])
        self.group.managers.clear()
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_delayed_index_and_subscription_boundary(self):
        from library.models import Notification, SavedFilter
        from library.services.subscriptions import dispatch_subscriptions

        saved = SavedFilter.objects.create(user=self.manager, name="reports", query_string="q=neural")
        path = f"/filters/saved/{saved.pk}/subscribe/"
        self.client.post(path, {"frequency": "daily"})
        m = self.material("late")
        v = self.version(m, text="")
        now = timezone.now() + timedelta(days=2)
        self.assertEqual(dispatch_subscriptions(now=now), 0)
        v.extracted_text = "neural"
        v.save()
        self.assertEqual(dispatch_subscriptions(now=now + timedelta(days=2), dry_run=True), 0)
        self.assertEqual(dispatch_subscriptions(now=now + timedelta(days=2)), 1)
        self.assertEqual(dispatch_subscriptions(now=now + timedelta(days=4)), 0)
        link = Notification.objects.get(kind="subscription").link_url
        self.client.force_login(self.outside)
        self.assertEqual(self.client.get(link).status_code, 404)
        self.assertEqual(self.client.post(path, {"frequency": "off"}).status_code, 404)
        self.client.force_login(self.manager)
        self.client.post(path, {"frequency": "off"})
        self.assertEqual(self.client.get(link).status_code, 404)

    def test_stats_breakdown_matches_filters_and_acl(self):
        from library.models import PublicationMetadata

        paper = self.material("with date", record_type="publication")
        PublicationMetadata.objects.create(material=paper, publication_year=2025)
        self.material("undated", record_type="publication")
        self.material("overdue", lifecycle_status="draft", due_date=timezone.localdate() - timedelta(days=1))
        stats = self.client.get("/publications/stats/", {"group": self.group.pk, "year_from": "2024"})
        self.assertEqual(stats.context["stats"]["overview"]["publications_without_file"], 1)
        response = self.client.get(stats.context["missing_file_url"])
        self.assertEqual([m.pk for m in response.context["page"]], [paper.pk])
        self.assertEqual(self.client.get(stats.context["missing_year_url"]).context["page"].paginator.count, 0)
        self.assertContains(self.client.get(stats.context["sla_urls"]["overdue_url"]), "overdue")
        self.client.force_login(self.outside)
        self.assertEqual(self.client.get(stats.context["missing_file_url"]).status_code, 404)

    def test_collection_comparison_and_export(self):
        from library.models import MaterialCollection

        c = MaterialCollection.objects.create(name="collection", created_by=self.author)
        self.client.force_login(self.author)
        ids = []
        for title in ("first", "second"):
            m = self.material(title)
            self.version(m)
            c.materials.add(m)
            ids.append(m.pk)
        self.assertContains(self.client.get("/research/", {"collection": c.pk}), "安排导读")
        data = {"material": ids, "question": "Tactile", "collection": c.pk}
        self.assertContains(self.client.post("/research/evidence/", data), "逐篇对照")
        data["export"] = 1
        export = self.client.post("/research/evidence/", data)
        self.assertIn("evidence.txt", export["Content-Disposition"])
        self.assertIn("second", export.content.decode())
        m.groups.clear()
        self.assertEqual(self.client.post("/research/evidence/", data).status_code, 404)
        self.client.force_login(self.outside)
        self.assertEqual(self.client.get("/research/", {"collection": c.pk}).status_code, 404)

    def test_paged_search_repeatable_order_and_counts(self):
        for n in range(25):
            self.material(f"paper {n}", description="needle")
        self.client.force_login(self.author)
        first = self.client.get("/", {"q": "needle"}).context["page_obj"]
        self.assertEqual(first.paginator.count, 25)
        second = self.client.get("/", {"q": "needle", "page": "2"}).context["page_obj"]
        self.assertEqual(len({item.pk for item in [*first.object_list, *second.object_list]}), 25)
        self.group.members.clear()
        self.assertEqual(self.client.get("/", {"q": "needle"}).context["page_obj"].paginator.count, 0)

    def test_landing_choice_respects_deep_links(self):
        from library.models import UserAccountState

        self.author.set_password("password-long")
        self.author.save()
        UserAccountState.objects.update_or_create(user=self.author, defaults={"must_change_password": False})
        self.client.force_login(self.author)
        self.client.post("/account/", {"section": "landing", "landing": "workbench"})
        for next_path in ("", "/research/"):
            self.client.logout()
            response = self.client.post(
                "/login/", {"username": self.author.username, "password": "password-long", "next": next_path}
            )
            self.assertEqual(response.url, next_path or "/workbench/")

    def test_inbox_only_even_when_external_notifications_enabled(self):
        from library.models import Notification
        from library.services.notifications import dispatch_notification_task

        with self.settings(NOTIFICATION_WEBHOOK_ENABLED=True, NOTIFICATION_EMAIL_ENABLED=True):
            for kind in ("research", "subscription"):
                n = Notification.objects.create(recipient=self.author, title="notice", kind=kind)
                result = dispatch_notification_task(n.pk)
                self.assertFalse(result["email_sent"])
                self.assertEqual(result["dispatched"], 0)

    def test_changed_handover_requires_restart_and_can_be_declined(self):
        from library.models import ResearchHandover

        self.group.members.add(self.outside)
        m = self.material()
        self.version(m)
        shared = self.material("multi-project")
        shared.groups.add(ArchiveGroup.objects.create(name="other"))
        url = "/research/handover/"
        data = {"group": self.group.pk, "owner": self.author.pk, "recipient": self.outside.pk}
        self.client.post(url, {**data, "action": "start"})
        ticket = ResearchHandover.objects.get()
        self.assertEqual(len(ticket.manifest), 1)
        self.version(m, 2)
        self.client.force_login(self.outside)
        self.client.post(url, {**data, "action": "receive", "ticket": ticket.pk})
        ticket.refresh_from_db()
        self.assertEqual(ticket.state, "pending")
        self.client.post(url, {**data, "action": "decline", "ticket": ticket.pk})
        ticket.refresh_from_db()
        self.assertEqual(ticket.state, "cancelled")
        self.client.force_login(self.manager)
        self.client.post(url, {**data, "action": "start"})
        self.assertEqual(ResearchHandover.objects.count(), 2)

    def test_viewer_and_stale_forms_cannot_approve(self):
        from library.models import DeliveryCheck, GroupMembership

        m = self.material()
        v = self.version(m)
        url = f"/research/materials/{m.pk}/"
        data = {
            "action": "check",
            "kind": "final",
            "version": v.pk,
            "signature": self.client.get(url).context["signature"],
        }
        m.title = "changed"
        m.save()
        self.client.post(url, data)
        self.assertFalse(DeliveryCheck.objects.exists())
        GroupMembership.objects.create(group=self.group, user=self.author, role="viewer")
        self.client.force_login(self.author)
        data.pop("signature")
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertFalse(self.client.get(url).context["can_edit"])
        self.assertFalse(DeliveryCheck.objects.exists())

    def test_subscription_scopes_fail_closed_and_isolate_bad_entries(self):
        from unittest.mock import patch

        from library.models import FilterSubscription, Notification, PublicationMetadata, SavedFilter
        from library.services.subscriptions import dispatch_subscriptions, matches

        now = timezone.now()
        saved = []
        for n, query in enumerate(
            ["group=bad", "folder=9999", "collection=9999", "after=wrong", "group=9999", "q=missing", "year_from=2024"]
        ):
            sf = SavedFilter.objects.create(
                name=f"f{n}", query_string=query, scope="publications" if n == 6 else "home", user=self.manager
            )
            FilterSubscription.objects.create(saved_filter=sf, started_at=now, last_run=now, next_run=now)
            saved.append(sf)
        pub = self.material("valid", record_type="publication")
        PublicationMetadata.objects.create(material=pub, publication_year=2025)

        def fail_one(sf):
            if sf.pk == saved[5].pk:
                raise RuntimeError("test")
            return matches(sf)

        with (
            patch("library.services.subscriptions.matches", side_effect=fail_one),
            self.assertLogs("library.services.subscriptions", level="ERROR"),
        ):
            self.assertEqual(dispatch_subscriptions(now=now + timedelta(days=1)), 1)
        self.assertEqual(saved[5].subscription.next_run, now)
        self.assertContains(self.client.get(Notification.objects.get(kind="subscription").link_url), "valid")

    def test_notification_for_each_version_once_and_old_batch_revalidated(self):
        from library.models import Notification, SavedFilter
        from library.services.subscriptions import dispatch_subscriptions

        sf = SavedFilter.objects.create(user=self.manager, name="reports", query_string="q=tactile")
        self.client.post(f"/filters/saved/{sf.pk}/subscribe/", {"frequency": "weekly"})
        obj = self.material("Report")
        self.version(obj)
        now = timezone.now() + timedelta(days=8)
        self.assertEqual(dispatch_subscriptions(now=now), 1)
        old = Notification.objects.get(kind="subscription")
        self.version(obj, 2)
        self.assertEqual(dispatch_subscriptions(now=now + timedelta(days=8)), 1)
        self.assertNotContains(self.client.get(old.link_url), "Report")
        self.assertContains(
            self.client.get(Notification.objects.exclude(pk=old.pk).get(kind="subscription").link_url), "Report"
        )
        self.assertEqual(dispatch_subscriptions(now=now + timedelta(days=16)), 0)

    def test_queue_thresholds(self):
        for size in (0, 1, 12, 13, 20):
            with self.subTest(size=size):
                for n in range(Material.objects.count(), size):
                    self.material(str(n), assigned_reviewer=self.manager, lifecycle_status="in_review")
                response = self.client.get("/workbench/")
                self.assertEqual(response.context["wb_card_counts"]["reviews"], size)
                self.assertEqual(len(response.context["assigned_reviews"]), min(12, size))
                self.assertEqual("reviews" in response.context["pages"], size > 12)

    def test_quality_conflict_inclusive_calendar_year(self):
        from datetime import date

        from library.models import PublicationMetadata

        for year, day in [
            (2024, date(2024, 1, 1)),
            (2024, date(2024, 12, 31)),
            (2023, date(2024, 2, 29)),
            (None, date(2025, 2, 2)),
            (2025, None),
        ]:
            paper = self.material(str(day), record_type="publication")
            PublicationMetadata.objects.create(material=paper, publication_year=year, publication_date=day)
        page = self.client.get("/research/quality/?issue=conflict").context["page"]
        self.assertEqual([m.title for m in page], ["2024-02-29"])

    def test_first_page_reuses_probe(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        for i in range(13):
            self.material(str(i), assigned_reviewer=self.manager, lifecycle_status="in_review")
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get("/workbench/")
        self.assertIsInstance(page.context["pages"]["reviews"].object_list, list)
        self.assertFalse(any("in_review" in q["sql"] and q["sql"].endswith("LIMIT 12") for q in queries))
        self.assertEqual(len(self.client.get("/workbench/?queue=reviews&page=999").context["assigned_reviews"]), 1)

    def test_review_continuation_and_scope(self):
        for n in range(22):
            self.material(f"queued {n}", assigned_reviewer=self.manager, lifecycle_status="in_review")
        other = self.material("elsewhere", assigned_reviewer=self.manager, lifecycle_status="in_review")
        other.groups.clear()
        params = f"queue=reviews&focus=1&due=none&project={self.group.pk}"
        q = self.client.get("/workbench/?" + params + "&page=2")
        self.assertEqual(q.context["page"].paginator.count, 22)
        first, second = list(q.context["page"])
        page = self.client.get(f"/materials/{first.pk}/?" + params)
        nav = page.context["review_nav"]
        self.assertEqual(nav["remaining"], 1)
        self.assertIn(f"page=2#review-{first.pk}", nav["back"])
        self.assertContains(page, "上一篇")
        self.assertIn(f"/materials/{second.pk}/", nav["next"])
        changed = self.client.post(
            f"/materials/{first.pk}/lifecycle/?" + params, {"review_position": 21, "lifecycle_status": "approved"}
        )
        self.assertEqual(changed.url, nav["next"])
        self.client.force_login(self.outside)
        self.assertEqual(self.client.get(nav["next"]).status_code, 404)

    def test_delivery_filter_stale_and_hidden(self):
        from library.models import MaterialRelation

        paper = self.material("For delivery", delivery_required=["code"])
        version = self.version(paper)
        code = self.material("Code")
        evidence = self.version(code)
        MaterialRelation.objects.create(from_material=paper, to_material=code)
        url = f"/research/materials/{paper.pk}/"
        for kind in ("source", "final", "code"):
            self.client.post(
                url, {"action": "check", "kind": kind, "version": version.pk, "note": "OK", "evidence": evidence.pk}
            )
        self.client.force_login(self.author)

        def count(state):
            return self.client.get("/research/", {"status": state, "q": "For delivery"}).context["page"].paginator.count

        self.assertEqual(count("missing"), 0)
        self.version(code, 2)
        self.assertEqual(count("changed"), 1)
        self.assertEqual(count("missing"), 1)
        code.groups.clear()
        self.assertEqual(count("changed"), 0)
        self.assertEqual(count("missing"), 1)
        self.assertNotContains(self.client.get("/research/?status=missing"), "Code")

    def test_meeting_task_confirmation_reassign_and_revocation(self):
        from library.models import MeetingTask, ReadingMeeting

        self.group.members.add(self.outside)
        paper = self.material()
        meet = ReadingMeeting.objects.create(
            group=self.group,
            version=self.version(paper),
            date=timezone.localdate(),
            title="group",
            organizer=self.manager,
            presenter=self.author,
            follow_up="prototype",
            closed_at=timezone.now(),
        )
        url = "/research/meetings/"
        self.assertContains(self.client.get(url), "从纪要创建任务")
        self.assertFalse(MeetingTask.objects.exists())
        data = {
            "meeting": meet.pk,
            "task_action": "create",
            "description": "验证交付实验",
            "deadline": "2027-01-01",
            "assignee": self.author.pk,
        }
        self.client.post(url, data)
        task = MeetingTask.objects.get()
        self.client.force_login(self.author)
        self.assertContains(self.client.get("/workbench/"), "验证交付实验")
        data.update(task=task.pk, task_action="edit", snapshot=task.updated_at.isoformat(), assignee=self.outside.pk)
        self.client.post(url, data)
        self.assertNotContains(self.client.get("/workbench/"), "验证交付实验")
        task.refresh_from_db()
        self.assertEqual(task.assignee_id, self.outside.pk)
        self.client.force_login(self.outside)
        self.assertEqual(self.client.post(url, {**data, "snapshot": task.updated_at.isoformat()}).status_code, 403)
        self.assertContains(self.client.get("/workbench/"), "验证交付实验")
        self.group.members.remove(self.outside)
        self.assertNotContains(self.client.get("/workbench/"), "验证交付实验")
        self.assertEqual(
            self.client.post(
                url, {**data, "task_action": "finish", "snapshot": task.updated_at.isoformat()}
            ).status_code,
            404,
        )
        self.client.force_login(self.manager)
        self.client.post(url, {**data, "task_action": "cancel", "snapshot": task.updated_at.isoformat()})
        task.refresh_from_db()
        self.assertTrue(task.cancelled)
        self.assertNotContains(self.client.get(url + "?status=tasks"), "全部未完成行动项")

    def test_subscription_backlog_and_retry(self):
        from unittest.mock import patch

        from library.models import Notification, SavedFilter, SubscriptionHit
        from library.services.subscriptions import dispatch_subscriptions

        saved = SavedFilter.objects.create(user=self.manager, name="large", query_string="q=sample")
        self.client.post(f"/filters/saved/{saved.pk}/subscribe/", {"frequency": "weekly"})
        Material.objects.bulk_create([Material(title=f"sample {i}", uploaded_by=self.manager) for i in range(1201)])
        now = timezone.now() + timedelta(days=8)
        sub = saved.subscription
        with (
            patch("library.services.subscriptions.matches", side_effect=RuntimeError),
            self.assertLogs("library.services.subscriptions", level="ERROR"),
        ):
            self.assertEqual(dispatch_subscriptions(now=now), 0)
        sub.refresh_from_db()
        self.assertEqual(sub.failed_at, now)
        self.assertContains(self.client.get("/filters/saved/"), "下轮维护重试")
        self.assertEqual(dispatch_subscriptions(now=now), 1)
        self.assertEqual(SubscriptionHit.objects.count(), 1201)
        self.assertEqual(Notification.objects.filter(kind="subscription").count(), 1)
        self.assertEqual(
            self.client.get(Notification.objects.get(kind="subscription").link_url).context["page"].paginator.count,
            1201,
        )
        sub.refresh_from_db()
        self.assertIsNone(sub.failed_at)
        self.assertEqual(sub.last_success, now)
        self.assertEqual(dispatch_subscriptions(now=now), 0)
        for i in range(5):
            self.material(f"sample fresh {i}")
        now += timedelta(days=8)
        with patch("library.services.subscriptions.BATCH_SIZE", 1):
            self.assertEqual(dispatch_subscriptions(now=now), 1)
        sub.refresh_from_db()
        self.assertEqual(sub.backlog, 2)
        self.assertEqual(dispatch_subscriptions(now=now + timedelta(hours=1)), 1)
        self.assertEqual(SubscriptionHit.objects.count(), 1206)

    def test_evidence_coverage_and_adjacent(self):
        from library.models import MaterialTextChunk

        m = self.material()
        v = self.version(m)
        first = MaterialTextChunk.objects.get(version=v)
        MaterialTextChunk.objects.create(version=v, seq=first.seq + 1, content="later context")
        second = self.material("Pending")
        pending = self.version(second, text="")
        type(v).objects.filter(pk=pending.pk).update(status="processing")
        url = "/research/evidence/"
        page = self.client.get(url, {"question": "Tactile"})
        self.assertContains(page, "later context")
        self.assertEqual(page.context["coverage"]["pending"], 1)
        selected = self.client.get(url, {"question": "Tactile", "material": second.pk})
        self.assertNotContains(selected, "later context")
        self.assertContains(selected, "暂无可检索段落")
        export = self.client.post(url, {"question": "Tactile", "export": "1"})
        self.assertContains(page, f"片段 #{first.seq + 1}</a>")
        self.assertContains(export, f"片段 #{first.seq + 1}")
        self.assertContains(export, f"版本 ID {v.pk} · 段落索引 {first.seq}")

    def test_postgres_rank_vector_tracks_updates(self):
        from django.db import connection

        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL generated column")
        from io import StringIO

        from django.core.management import call_command

        from library.models import MaterialTextChunk
        from library.services.search.passages import search_passages_page

        def command(operation):
            call_command("passage_rank_vector", operation, stdout=StringIO())

        command("install")
        command("status")
        m = self.material("rank")
        v = self.version(m)
        chunk = MaterialTextChunk.objects.get(version=v)
        for tokens in ["tactile", "touch tactile tactile", "touch"]:
            MaterialTextChunk.objects.filter(pk=chunk.pk).update(search_tokens=tokens)
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT rank_vector = to_tsvector('simple',search_tokens), ts_rank_cd(to_tsvector('simple',search_tokens),to_tsquery('simple','tactile')) FROM library_materialtextchunk WHERE id=%s",
                    [chunk.pk],
                )
                equal, rank = cursor.fetchone()
            self.assertTrue(equal)
            results = search_passages_page("tactile", self.manager, material_id=m.pk)["items"]
            with self.settings(PASSAGE_RANK_VECTOR=True):
                self.assertEqual(results, search_passages_page("tactile", self.manager, material_id=m.pk)["items"])
            if "tactile" in tokens:
                self.assertEqual(results[0]["score"], round(float(rank), 4))
            else:
                self.assertFalse(results)

        # Django TestCase keeps foreign keys deferred until teardown. Flush before test-only DDL.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        command("remove")
        command("status")

    def test_search_window_scope_and_sparse_results(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.client.force_login(self.author)
        paper = self.material("触觉研究", description="pickup")
        self.material("无关")
        hidden = self.material("触觉研究 hidden")
        hidden.groups.clear()
        with CaptureQueriesContext(connection) as queries:
            simple = self.client.get("/", {"q": "pickup"})
        self.assertTrue(any("OVER ()" in query["sql"] for query in queries))
        self.assertEqual(simple.context["page_obj"].paginator.count, 1)
        response = self.client.get("/", {"q": "触觉研究", "group": self.group.pk})
        page = response.context["page_obj"]
        self.assertEqual(page.paginator.count, 1)
        self.assertEqual(page.object_list[0].pk, paper.pk)
        empty = self.client.get("/", {"q": "pickup", "after": "2099-01-01"})
        self.assertEqual(empty.context["page_obj"].paginator.count, 0)

    def test_archive_verification_filter_rechecks_all_inputs(self):
        from library.models import ExperimentRecord

        paper = self.material("needs replication")
        v = self.version(paper)
        artifact = self.material("private artifact")
        source = self.version(artifact)
        ExperimentRecord.objects.create(version=v, code=source, dataset=source, output=source, author=self.author)
        path = "/research/?status=verify"
        self.client.force_login(self.author)
        self.assertContains(self.client.get(path), "needs replication")
        artifact.groups.clear()
        self.assertNotContains(self.client.get(path), "needs replication")
        artifact.groups.add(self.group)
        self.version(paper, 2)
        self.assertNotContains(self.client.get(path), "needs replication")

    def test_meeting_task_user_queue_paginates(self):
        from library.models import MeetingTask, ReadingMeeting

        paper = self.material()
        meet = ReadingMeeting.objects.create(
            group=self.group,
            version=self.version(paper),
            date=timezone.localdate(),
            title="Meeting",
            organizer=self.manager,
            presenter=self.author,
            closed_at=timezone.now(),
        )
        for n in range(21):
            MeetingTask.objects.create(
                meeting=meet, description=f"action-{n}", deadline=timezone.localdate(), assignee=self.author
            )
        self.client.force_login(self.author)
        response = self.client.get("/workbench/")
        self.assertEqual(response.context["meeting_count"], 21)
        self.assertEqual(len(response.context["meeting_tasks"]), 5)
        page = self.client.get("/research/meetings/?status=mine&tasks_page=2")
        tasks = page.context["tasks_page"]
        self.assertEqual((tasks.number, tasks.paginator.count), (2, 21))
        self.assertEqual([task.description for task in tasks], ["action-20"])
        # Row IDs such as action-108 can share a prefix with a task description.
        self.assertContains(page, ">action-20</a>", count=1)
        self.assertNotContains(page, ">action-10</a>")

    def test_queue_neighbor_window(self):
        from django.db import connection
        from django.test import RequestFactory
        from django.test.utils import CaptureQueriesContext

        from library.services.review_queue import navigation

        today = timezone.localdate()
        items = [
            self.material(
                str(n),
                assigned_reviewer=self.manager,
                lifecycle_status="in_review",
                due_date=today + timedelta(days=n % 3) if n % 4 else None,
            )
            for n in range(44)
        ]
        Material.objects.filter(pk__in=[obj.pk for obj in items]).update(updated_at=items[0].updated_at)
        req = RequestFactory().get("/?focus=1&queue=reviews")
        req.user = self.manager
        ordered = list(Material.objects.order_by("due_date", "-updated_at", "-pk"))
        ordered.sort(key=lambda o: o.due_date is None)
        for i in (0, 1, 19, 20, 32, 33, 43):
            with CaptureQueriesContext(connection) as queries:
                nav = navigation(req, ordered[i])
            self.assertEqual(nav["position"], i + 1)
            self.assertEqual(nav["total"], 44)
            if i:
                self.assertIn(f"/{ordered[i - 1].pk}/", nav["previous"])
            if i + 1 < len(items):
                self.assertIn(f"/{ordered[i + 1].pk}/", nav["next"])
            self.assertFalse(
                any("ORDER BY" in q["sql"] and "LIMIT" not in q["sql"] and "OVER (" not in q["sql"] for q in queries)
            )

    def test_task_filters_notifications_and_calendar(self):
        from library.models import MeetingTask, Notification, ReadingMeeting

        m = self.material()
        meet = ReadingMeeting.objects.create(
            group=self.group,
            version=self.version(m),
            date=timezone.localdate(),
            title="Seminar",
            organizer=self.manager,
            presenter=self.author,
            closed_at=timezone.now(),
        )
        url = "/research/meetings/"
        today = timezone.localdate()
        for n in (-1, 0, 2, 9):
            self.client.post(
                url,
                {
                    "meeting": meet.pk,
                    "task_action": "create",
                    "assignee": self.author.pk,
                    "description": f"分析结果 {n}，提交报告",
                    "deadline": today + timedelta(days=n),
                },
            )
        self.assertEqual(Notification.objects.filter(recipient=self.author, kind="research").count(), 4)
        self.client.force_login(self.author)
        path = url + f"?status=mine&project={self.group.pk}"
        for due, n in (("late", -1), ("today", 0), ("soon", 2)):
            page = self.client.get(path + "&due=" + due)
            self.assertEqual(page.context["tasks_page"].paginator.count, 1)
            self.assertContains(page, f"分析结果 {n}，提交报告")
        task = MeetingTask.objects.first()
        calendar = self.client.get(path + "&export=ics")
        self.assertEqual(calendar["Content-Type"], "text/calendar; charset=utf-8")
        self.assertEqual(calendar.content.count(b"BEGIN:VEVENT"), 4)
        self.assertTrue(all(len(line) <= 75 for line in calendar.content.split(b"\r\n")))
        self.assertNotIn(task.description.encode(), calendar.content)
        self.assertEqual(self.client.get(path + "&q=提交&due=late").context["tasks_page"].paginator.count, 1)
        self.client.post(
            path,
            {"task_action": "finish", "snapshot": task.updated_at.isoformat(), "task": task.pk, "meeting": meet.pk},
        )
        self.assertEqual(self.client.get(path + "&export=ics").content.count(b"BEGIN:VEVENT"), 3)
        self.assertEqual(self.client.get(path + "&state=done").context["tasks_page"].paginator.count, 1)
        self.assertTrue(Notification.objects.filter(recipient=self.manager, kind="research").exists())
        self.group.members.remove(self.author)
        self.assertEqual(self.client.get(path + "&export=ics").status_code, 404)

    def test_handover_group_filter_and_task_summary(self):
        from library.models import MeetingTask, ReadingMeeting, ResearchHandover

        m = self.material("Scope")
        v = self.version(m)
        group2 = ArchiveGroup.objects.create(name="Other Lab")
        meet = ReadingMeeting.objects.create(
            group=self.group,
            version=v,
            date=timezone.localdate(),
            title="discussion",
            presenter=self.author,
            organizer=self.manager,
        )
        MeetingTask.objects.create(
            meeting=meet, assignee=self.author, description="pending", deadline=timezone.localdate()
        )
        for group in (self.group, group2):
            ResearchHandover.objects.create(
                group=group,
                owner=self.author,
                recipient=self.outside,
                manager=self.manager,
                manifest=[[m.pk, v.pk, m.lifecycle_status, None]],
            )
        path = f"/research/handover/?group={self.group.pk}"
        response = self.client.get(path)
        self.assertEqual(response.context["page"].paginator.count, 1)
        self.assertContains(response, "1 条未完成组会任务")
        m.lifecycle_status = "draft"
        m.save()
        self.assertContains(self.client.get(path), "状态已变")
        m.groups.clear()
        response = self.client.get(path)
        self.assertNotContains(response, "Scope")
        self.assertContains(response, "0 条未完成组会任务")

    def test_record_returns_to_filtered_page_after_save(self):
        m = self.material("A&B")
        v = self.version(m)
        for _ in range(20):
            self.material("A&B")
        query = "?q=A%26B&status=missing&collection=&page=2"
        path = f"/research/materials/{m.pk}/"
        self.assertContains(self.client.get("/research/" + query), (path + query).replace("&", "&amp;"))
        saved = self.client.post(
            path + query + "&next=elsewhere", {"action": "check", "version": v.pk, "kind": "final"}
        )
        self.assertEqual(saved.url, path + query + "#delivery")
        back = self.client.get(saved.url).context["back_to_records"]
        self.assertEqual(back, "/research/" + query + f"#record-{m.pk}")
