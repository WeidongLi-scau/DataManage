from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from library.models import ArchiveGroup, AuditLog, Material, Notification, UserAccountState
from library.services.material_ops import BulkOrganizeConflictError
from library.services.material_ops.lifecycle import _save_review_metadata

User = get_user_model()


class ReviewDispatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.lead = User.objects.create_user("lead")
        cls.a = User.objects.create_user("a")
        cls.b = User.objects.create_user("b")
        cls.other = User.objects.create_user("outsider")
        cls.group = ArchiveGroup.objects.create(name="主项目")
        cls.group.managers.add(cls.lead)
        cls.group.members.add(cls.a, cls.b)
        cls.private = ArchiveGroup.objects.create(name="隐藏项目")
        cls.today = timezone.localdate()
        cls.url = f"/workbench/dispatch/?project={cls.group.pk}"

    def setUp(self):
        self.client.force_login(self.lead)
        self.first = self.item("first")
        self.second = self.item("second", due_date=self.today + timedelta(days=1))

    def item(self, title, **values):
        obj = Material.objects.create(
            title=title, **({"uploaded_by": self.lead, "lifecycle_status": "in_review"} | values)
        )
        obj.groups.add(self.group)
        return obj

    def selection(self, **kwargs):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return (
            dict(
                action="preview",
                ticket=response.context["ticket"],
                deadline=str(self.today + timedelta(days=7)),
                **{f"reviewer_{self.first.pk}": self.a.pk, f"reviewer_{self.second.pk}": self.b.pk},
            )
            | kwargs
        )

    def plan(self, **overrides):
        response = self.client.post(self.url, self.selection(**overrides))
        self.assertContains(response, "确认指派")
        return {"action": "confirm", "ticket": response.context["ticket"]}

    def assert_unchanged(self):
        self.assertFalse(Material.objects.filter(assigned_reviewer__isnull=False).exists())
        self.assertFalse(AuditLog.objects.filter(action="material.reviewer.assign").exists())
        self.assertFalse(Notification.objects.filter(kind="review_assigned").exists())

    def test_commit_only_on_preview_confirmation(self):
        payload = self.plan()
        self.assert_unchanged()
        response = self.client.post(self.url, payload)
        self.assertRedirects(response, self.url)
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual(
            (self.first.assigned_reviewer_id, self.first.due_date), (self.a.pk, self.today + timedelta(days=7))
        )
        self.assertEqual(
            (self.second.assigned_reviewer_id, self.second.due_date), (self.b.pk, self.today + timedelta(days=1))
        )
        self.assertEqual(self.client.post(self.url, payload).status_code, 409)
        self.assertEqual(AuditLog.objects.filter(action="material.reviewer.assign").count(), 2)
        self.assertEqual(Notification.objects.filter(kind=Notification.Kind.REVIEW_ASSIGNED).count(), 2)

    def test_preview_counts_only_selected_final_dates_and_keeps_overdue(self):
        self.second.due_date = self.today - timedelta(days=2)
        self.second.save()
        skipped = self.item("未选择")
        for fields, expected in (
            ({"deadline": ""}, (2, 1, 1, 1, 1)),
            ({"deadline": "", f"reviewer_{self.second.pk}": ""}, (1, 0, 1, 2, 0)),
            ({}, (2, 2, 0, 1, 1)),
            ({"replace": "yes"}, (2, 2, 0, 1, 0)),
        ):
            with self.subTest(fields=fields):
                preview = self.client.post(self.url, self.selection(**fields))
                self.assertContains(preview, "可导出")
                summary = preview.context["batch"]
                self.assertEqual(
                    tuple(summary[k] for k in ("selected", "dated", "undated", "skipped", "overdue")), expected
                )
                self.assertEqual(summary["selected"], summary["dated"] + summary["undated"])
                edit = self.client.post(self.url, {"action": "edit", "ticket": preview.context["ticket"]})
                self.assertEqual(edit.context["batch"], summary)
                self.assertIsNone(next(r.selected for r in edit.context["rows"] if r.item == skipped))
                self.assert_unchanged()

    def test_next_project_uses_live_queue_without_exposing_unmanaged_projects(self):
        self.private.managers.add(self.lead)
        self.private.members.add(self.a)
        shared = self.item("shared")
        shared.groups.add(self.private)
        next_item = self.item("next")
        next_item.groups.set([self.private])
        plan = self.plan(**{f"reviewer_{shared.pk}": self.a.pk})
        response = self.client.post(self.url, plan, follow=True)
        self.assertContains(response, "本项目剩余 0 份")
        self.assertContains(response, "下一个项目")
        self.assertEqual(response.context["next_project"].pending, 1)
        self.assertEqual(response.context["next_project"].pk, self.private.pk)
        self.private.managers.remove(self.lead)
        self.assertNotContains(self.client.get(self.url), self.private.name)

    def test_shared_and_undated_picks_match_agenda_calendar_for_reviewer(self):
        self.private.managers.add(self.lead)
        self.private.members.add(self.a)
        self.second.groups.add(self.private)
        preview = self.client.post(self.url, self.selection(deadline="", **{f"reviewer_{self.second.pk}": self.a.pk}))
        result = preview.context["batch"]
        self.assertEqual((result["selected"], result["dated"], result["undated"]), (2, 1, 1))
        self.assertEqual(
            self.client.post(self.url, dict(action="confirm", ticket=preview.context["ticket"])).status_code, 302
        )
        self.client.force_login(self.a)
        agenda = self.client.get("/workbench/agenda/?source=review")
        self.assertEqual(agenda.context["page"].paginator.count, result["selected"])
        self.assertEqual(agenda.context["undated"], result["undated"])
        calendar = self.client.get("/workbench/agenda/?source=review&export=ics").content
        self.assertEqual(calendar.count(b"BEGIN:VEVENT"), result["dated"])
        self.assertIn(f"/materials/{self.second.pk}/".encode(), calendar)
        self.assertNotIn(b"agenda=", calendar)

    def test_actor_account_checked_after_waiting_for_batch_lock(self):
        from library.services import review_dispatch as dispatch

        items = [self.first, self.second]
        expected = dispatch.snapshot(items)
        plan = dict(picks={str(self.first.pk): self.a.pk}, deadline="", replace=False)
        lock = dispatch._lock_batch

        def wait_for_role_change(snapshot):
            lock(snapshot)
            UserAccountState.objects.update_or_create(user=self.lead, defaults={"security_role": "auditor"})

        with (
            patch.object(dispatch, "_lock_batch", side_effect=wait_for_role_change),
            self.assertRaises(dispatch.PlanChanged),
        ):
            dispatch.apply_plan(self.lead, self.group, expected, plan, self.today, None)
        self.assert_unchanged()

    def test_confirmation_query_growth_and_side_effects(self):
        from django.db import connection, transaction
        from django.test.utils import CaptureQueriesContext

        from library.models import MaterialVersion

        for i in range(23):
            self.item(f"batch {i}")
        Material.objects.update(due_date=None)
        version = MaterialVersion.objects.create(material=self.first, created_by=self.lead, version_number=1)
        Material.objects.filter(pk=self.first.pk).update(current_version=version)
        self.client.get(self.url)
        for n in (1, 5, 25):
            with self.subTest(size=n), transaction.atomic():
                page = self.client.get(self.url)
                selected = page.context["rows"][:n]
                preview = self.client.post(
                    self.url,
                    {
                        "action": "preview",
                        "ticket": page.context["ticket"],
                        "deadline": str(self.today),
                        **{f"reviewer_{r.item.pk}": r.suggested for r in selected},
                    },
                )
                with (
                    patch("library.views.review_dispatch._call_enqueue_index_materials") as index,
                    patch("library.services.notifications.enqueue_notification_dispatch") as send,
                    self.captureOnCommitCallbacks(execute=True),
                    CaptureQueriesContext(connection) as queries,
                ):
                    result = self.client.post(self.url, {"action": "confirm", "ticket": preview.context["ticket"]})
                    self.assertEqual(result.status_code, 302)
                    index.assert_not_called()
                    send.assert_not_called()
                self.assertEqual(AuditLog.objects.filter(action="material.reviewer.assign").count(), n)
                self.assertEqual(AuditLog.objects.filter(action="material.update").count(), n)
                self.assertEqual(Notification.objects.filter(kind="review_assigned").count(), n)
                self.assertEqual(send.call_count, n)
                index.assert_called_once()
                self.assertEqual(
                    Material.objects.filter(assigned_reviewer__isnull=False, due_date=self.today).count(), n
                )
                self.assertCountEqual(
                    [k for call in index.call_args_list for k in call.args[0]], [r.item.pk for r in selected]
                )
                self.assertCountEqual(
                    [k for call in index.call_args_list for k in call.kwargs["version_ids"]],
                    [version.pk] if n == 25 else [],
                )
                reads = sum(q["sql"].startswith("SELECT") for q in queries)
                self.assertLessEqual(reads, 30)
                self.assertLessEqual(len(queries), 34 + 4 * n)
                transaction.set_rollback(True)

    def test_override_skip_and_edit(self):
        plan = self.plan(**{f"reviewer_{self.first.pk}": "", "replace": "yes"})
        edit = self.client.post(self.url, plan | {"action": "edit"})
        self.assertContains(edit, "预览分配")
        self.assert_unchanged()
        self.client.post(self.url, plan)
        self.second.refresh_from_db()
        self.first.refresh_from_db()
        self.assertEqual(self.second.due_date, self.today + timedelta(days=7))
        self.assertIsNone(self.first.assigned_reviewer)

    def test_invalid_selection_and_deadline(self):
        data = self.selection()
        for change in [
            {f"reviewer_{self.first.pk}": self.other.pk},
            {f"reviewer_{self.first.pk}": self.lead.pk},
            {f"reviewer_{self.first.pk}": [self.a.pk, self.b.pk]},
            {"deadline": [str(self.today), str(self.today + timedelta(days=1))]},
            {"replace": ["yes", "no"]},
            {"action": "confirm"},
            {"ticket": "broken"},
        ]:
            self.assertEqual(self.client.post(self.url, data | change).status_code, 409)
        for deadline in ["bad-date", str(self.today - timedelta(days=1))]:
            self.assertContains(self.client.post(self.url, data | {"deadline": deadline}), "截止日期", status_code=400)
        self.assert_unchanged()

    def test_reviewer_disabled_or_restricted_between_preview_and_commit(self):
        plan = self.plan()
        User.objects.filter(pk=self.b.pk).update(is_active=False)
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        User.objects.filter(pk=self.b.pk).update(is_active=True, is_staff=True)
        UserAccountState.objects.update_or_create(
            user=self.b, defaults={"security_role": UserAccountState.SecurityRole.OPS_ADMIN}
        )
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        self.assert_unchanged()

    def test_assignment_to_manager_skips_self_notification_and_preserves_notes(self):
        self.first.uploaded_by = self.a
        self.first.due_note = "原期限说明"
        self.first.save()
        self.second.due_note = "请核对附表"
        self.second.save()
        plan = self.plan(**{f"reviewer_{self.first.pk}": self.lead.pk})
        self.assertEqual(self.client.post(self.url, plan).status_code, 302)
        self.first.refresh_from_db()
        self.assertEqual(self.first.assigned_reviewer_id, self.lead.pk)
        self.assertEqual(self.first.due_note, "原期限说明")
        notice = Notification.objects.get(kind="review_assigned")
        self.assertEqual((notice.recipient, notice.material, notice.group), (self.b, self.second, self.group))
        self.assertEqual(notice.metadata, {"due_note": "请核对附表", "due_date": self.second.due_date.isoformat()})

    def test_shared_material_requires_current_access_to_every_private_project(self):
        self.private.managers.add(self.lead)
        self.private.members.add(self.a)
        self.first.groups.add(self.private)
        plan = self.plan()
        self.private.members.remove(self.a)
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        self.assert_unchanged()
        self.private.members.add(self.a)
        self.private.managers.remove(self.lead)
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        self.assert_unchanged()

    def test_locked_folder_outside_project_requires_management_by_actor(self):
        from library.models import Folder

        self.private.managers.add(self.a)
        self.group.managers.add(self.a)
        self.first.folder = Folder.objects.create(group=self.private, name="外部目录", is_locked=True)
        self.first.save()
        plan = self.plan()
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        self.assert_unchanged()

    def test_actor_and_project_bound_to_preview(self):
        plan = self.plan()
        self.private.managers.add(self.lead)
        self.assertEqual(self.client.post(f"/workbench/dispatch/?project={self.private.pk}", plan).status_code, 409)
        self.group.managers.add(self.other)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        self.assert_unchanged()

    def test_access_change_and_stale_material(self):
        plan = self.plan()
        self.group.members.remove(self.a)
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        self.group.members.add(self.a)
        self.first.title = "changed"
        self.first.save()
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        self.group.managers.clear()
        self.assertEqual(self.client.post(self.url, plan).status_code, 404)
        self.assert_unchanged()

    def test_atomic_rollback_on_second_write_conflict(self):
        plan = self.plan()
        calls = []

        def conflict(*args, **kwargs):
            calls.append(args[1].pk)
            if len(calls) == 2:
                raise BulkOrganizeConflictError([])
            return _save_review_metadata(*args, **kwargs)

        with (
            patch("library.services.review_dispatch._save_review_metadata", side_effect=conflict),
            self.captureOnCommitCallbacks() as callbacks,
        ):
            response = self.client.post(self.url, plan)
        self.assertEqual(callbacks, [])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(len(calls), 2)
        self.assert_unchanged()

    def test_scope_eligibility_and_queue_links(self):
        shared = self.item("shared")
        shared.groups.add(self.private)
        self.item("assigned", assigned_reviewer=self.a)
        self.item("done", lifecycle_status="approved")
        self.item("removed", deleted_at=timezone.now())
        self.assertContains(self.client.get("/workbench/"), "审阅调度")
        response = self.client.get(self.url)
        self.assertEqual(response.context["page"].paginator.count, 2)
        self.assertNotContains(response, "shared")
        self.assertNotContains(response, self.private.name)
        self.assertEqual(self.client.get(f"/workbench/dispatch/?project={self.private.pk}").status_code, 404)
        self.assertEqual(self.client.get(self.url + "&due=none").context["page"].paginator.count, 1)
        self.assertEqual(self.client.get(self.url + "&q=second").context["page"].paginator.count, 1)
        self.private.managers.add(self.lead)
        self.private.members.add(self.b)
        page = self.client.get(self.url)
        row = next(r for r in page.context["rows"] if r.item == shared)
        self.assertEqual([p.pk for p in row.options], [self.b.pk])
        self.client.force_login(self.a)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertNotContains(self.client.get("/workbench/"), "审阅调度")

    def test_public_project_keeps_candidates_local_and_active(self):
        self.group.is_public = True
        self.group.save()
        self.a.is_active = False
        self.a.save()
        UserAccountState.objects.update_or_create(
            user=self.b, defaults={"security_role": UserAccountState.SecurityRole.AUDITOR}
        )
        response = self.client.get(self.url)
        self.assertContains(response, "暂无合适的审阅人")
        self.assertNotContains(response, "outsider")
        self.assertNotContains(response, "预览分配")

    def test_locked_ancestor_requires_reviewer_with_management_rights(self):
        from library.models import Folder, GroupMembership

        parent = Folder.objects.create(group=self.group, name="locked", is_locked=True)
        folder = Folder.objects.create(group=self.group, name="child", parent=parent)
        self.first.folder = folder
        self.first.save()
        self.group.managers.add(self.a, self.b)
        GroupMembership.objects.create(group=self.group, user=self.b, role=GroupMembership.Role.VIEWER)
        page = self.client.get(self.url)
        row = next(r for r in page.context["rows"] if r.item == self.first)
        self.assertEqual([p.pk for p in row.options], [self.a.pk])
        self.assertContains(page, "已锁定")
        plan = self.plan()
        self.group.managers.remove(self.a)
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        self.assert_unchanged()

    def test_default_project_pagination_and_query_budget(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.private.managers.add(self.lead)
        self.client.get(self.url)
        with CaptureQueriesContext(connection) as small:
            response = self.client.get(self.url)
        self.assertEqual(response.context["group"], self.group)
        for index in range(26):
            self.item(f"extra-{index}")
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(self.url)
        self.assertLessEqual(len(large), len(small) + 1)
        self.assertEqual(len(response.context["rows"]), 25)
        self.assertEqual(self.client.get("/workbench/dispatch/").context["group"], self.group)
        page = self.client.get(self.url + "&q=extra&page=2")
        self.assertEqual(len(page.context["rows"]), 1)
        self.assertContains(page, "q=extra&amp;page=1")
        self.assertEqual(self.client.get(self.url + "&due=late").context["page"].paginator.count, 0)

    def test_expired_preview_and_new_assignment(self):
        from time import time

        selection = self.selection()
        with patch("django.core.signing.time.time", return_value=time() + 1900):
            self.assertEqual(self.client.post(self.url, selection).status_code, 409)
        plan = self.plan()
        Material.objects.filter(pk=self.first.pk).update(assigned_reviewer=self.b)
        self.assertEqual(self.client.post(self.url, plan).status_code, 409)
        self.second.refresh_from_db()
        self.assertIsNone(self.second.assigned_reviewer_id)

    def test_restricted_administrator_never_sees_dispatch(self):
        self.other.is_staff = True
        self.other.save()
        UserAccountState.objects.update_or_create(
            user=self.other,
            defaults={"security_role": UserAccountState.SecurityRole.OPS_ADMIN, "must_change_password": False},
        )
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertNotContains(self.client.get("/workbench/"), "审阅调度")


class DispatchConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_only_one_confirmation_can_claim_the_same_batch(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        from library.services import review_dispatch as dispatch

        lead = User.objects.create_user("dispatch_lead")
        reviewer = User.objects.create_user("dispatch_reviewer")
        group = ArchiveGroup.objects.create(name="并发调度")
        group.managers.add(lead)
        group.members.add(reviewer)
        items = []
        for index in range(2):
            item = Material.objects.create(title=f"并发 {index}", uploaded_by=lead, lifecycle_status="in_review")
            item.groups.add(group)
            items.append(item)
        snapshot = dispatch.snapshot(items)
        plan = {"picks": {str(item.pk): reviewer.pk for item in items}, "deadline": "", "replace": False}
        gate = Barrier(2)

        def confirm():
            try:
                actor = User.objects.get(pk=lead.pk)
                project = ArchiveGroup.objects.get(pk=group.pk)
                gate.wait(timeout=15)
                return dispatch.apply_plan(actor, project, snapshot, plan, timezone.localdate(), lambda *a, **kw: None)
            except dispatch.PlanChanged:
                return "conflict"
            finally:
                connections.close_all()

        with patch("library.services.notifications.enqueue_notification_dispatch"), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(confirm) for _ in range(2)]
            self.assertCountEqual([f.result(timeout=30) for f in futures], [2, "conflict"])
        self.assertEqual(AuditLog.objects.filter(action="material.reviewer.assign").count(), 2)
        self.assertEqual(Notification.objects.filter(kind=Notification.Kind.REVIEW_ASSIGNED).count(), 2)
        self.assertEqual(Material.objects.filter(assigned_reviewer=reviewer).count(), 2)
