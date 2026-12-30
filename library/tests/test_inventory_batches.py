"""Selection, writes and query cost for multiple pages of a project inventory."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from library.models import ArchiveGroup, AuditLog, Folder, GroupMembership, Material, MaterialVersion, Notification
from library.services.material_ops import version_token_for_datetime


class InventoryBatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("calibration_team")
        cls.group = ArchiveGroup.objects.create(name="激光标定")
        cls.group.members.add(cls.user)
        cls.parent = Folder.objects.create(group=cls.group, name="数据")
        cls.source = Folder.objects.create(group=cls.group, parent=cls.parent, name="实测")
        cls.target = Folder.objects.create(group=cls.group, name="已核验")
        cls.items = Material.objects.bulk_create(
            [Material(title=f"标定 {i:03}", folder=cls.source, uploaded_by=cls.user) for i in range(1, 53)]
        )
        cls.group.materials.add(*cls.items)
        versions = MaterialVersion.objects.bulk_create(
            [
                MaterialVersion(
                    material=m,
                    created_by=cls.user,
                    version_number=1,
                    original_name=f"sensor-{m.pk}.csv",
                    original_file="data.csv",
                )
                for m in cls.items
            ]
        )
        for m, v in zip(cls.items, versions, strict=True):
            m.current_version = v
        Material.objects.bulk_update(cls.items, ["current_version"])
        cls.files = reverse("project_files", args=[cls.group.pk])
        cls.move = reverse("move_materials")

    def setUp(self):
        self.client.force_login(self.user)

    def selection(self, *items, confirm=False):
        data = {"project_files_group": self.group.pk, "materials": [m.pk for m in items]}
        data.update({f"expected_updated_at_{m.pk}": version_token_for_datetime(m.updated_at) for m in items})
        if confirm:
            data.update(confirmed="yes", folder=self.target.pk)
        return data

    def test_preview_counts_exclude_files_already_at_destination(self):
        a, b = self.items[:2]
        Material.objects.filter(pk=a.pk).update(folder=self.target)
        response = self.client.post(self.move, self.selection(a, b))
        self.assertContains(response, "预计移动 1 份，原位保留 1 份", count=2)
        self.assertContains(response, "预计移动 2 份，原位保留 0 份", count=1)
        self.assertEqual(Material.objects.filter(folder=self.target).count(), 1)

    def test_same_destination_is_not_a_move(self):
        item = self.items[0]
        Material.objects.filter(pk=item.pk).update(folder=self.target)
        data = self.selection(item, confirm=True)
        with self.captureOnCommitCallbacks() as callbacks:
            result = self.client.post(self.move, data, follow=True)
        self.assertEqual(callbacks, [])
        self.assertContains(result, "无需移动")
        self.assertTrue(Material.objects.filter(pk=item.pk, updated_at=item.updated_at).exists())
        self.assertFalse(AuditLog.objects.filter(action="material.folder.move").exists())
        ajax = self.client.post(self.move, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(ajax.json()["moved_count"], 0)
        self.assertEqual(ajax.json()["expected_updated_at"], data[f"expected_updated_at_{item.pk}"])

    def test_mixed_batch_only_indexes_and_records_changed_rows(self):
        a, b = self.items[:2]
        Material.objects.filter(pk=a.pk).update(folder=self.target)
        with patch("library.views.directories._call_enqueue_index_materials") as index:
            with self.captureOnCommitCallbacks(execute=True):
                result = self.client.post(self.move, self.selection(a, b, confirm=True), follow=True)
            index.assert_called_once_with([b.pk], version_ids=[b.current_version_id])
        self.assertContains(result, "已移动 1 份")
        self.assertContains(result, "1 份已在目标")
        self.assertTrue(Material.objects.filter(pk=a.pk, updated_at=a.updated_at).exists())
        self.assertEqual(Material.objects.filter(folder=self.target).count(), 2)
        self.assertEqual(AuditLog.objects.get(action="material.folder.move").object_id, str(b.pk))
        self.assertFalse(Notification.objects.exists())

    def test_stale_item_already_in_destination_still_blocks_whole_batch(self):
        a, b = self.items[:2]
        Material.objects.filter(pk=a.pk).update(folder=self.target, updated_at=timezone.now())
        with self.captureOnCommitCallbacks() as callbacks:
            response = self.client.post(self.move, self.selection(a, b, confirm=True))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(callbacks, [])
        self.assertTrue(Material.objects.filter(pk=b.pk, folder=self.source, updated_at=b.updated_at).exists())

    def test_source_ancestor_and_extra_group_roles_rechecked_when_writing(self):
        from library.permissions import can_write_folder

        other = ArchiveGroup.objects.create(name="共享项目")
        other.materials.add(self.items[0])
        data = self.selection(*self.items[:2], confirm=True)

        def add_lock(user, target):
            Folder.objects.filter(pk=self.parent.pk).update(is_locked=True)
            return can_write_folder(user, target)

        def restrict(user, target):
            GroupMembership.objects.update_or_create(
                group=other, user=user, defaults={"role": GroupMembership.Role.VIEWER}
            )
            return can_write_folder(user, target)

        for side_effect in (add_lock, restrict):
            Folder.objects.filter(pk=self.parent.pk).update(is_locked=False)
            with patch("library.views.directories.can_write_folder", side_effect):
                self.assertEqual(self.client.post(self.move, data).status_code, 404)
            self.assertEqual(Material.objects.filter(folder=self.target).count(), 0)
            self.assertFalse(AuditLog.objects.filter(action="material.folder.move").exists())

    def test_permission_reads_are_batched_in_preview_and_locked_write(self):
        def read_count(items, confirm):
            with CaptureQueriesContext(connection) as captured:
                result = self.client.post(self.move, self.selection(*items, confirm=confirm))
            self.assertEqual(result.status_code, 302 if confirm else 200)
            self.assertFalse(any("extracted_text" in entry["sql"] for entry in captured))
            return sum(entry["sql"].startswith("SELECT") for entry in captured)

        for confirm in (False, True):
            with self.subTest(confirm=confirm):
                single = read_count(self.items[:1], confirm)
                batch = read_count(self.items[1:26], confirm)
                self.assertLessEqual(batch, single + 1)

    def turn(self, page, number, *chosen):
        selected = {**page.context.get("other_selections", {}), **{m.pk: m.expected_updated_token for m in chosen}}
        data = {
            "project_files_group": self.group.pk,
            "files_origin": page.context["files_origin"],
            "turn_page": number,
            "materials": list(selected),
        }
        data.update({f"expected_updated_at_{key}": value for key, value in selected.items()})
        response = self.client.post(self.files, data)
        self.assertEqual(response.status_code, 200)
        return response

    def test_retains_exact_choices_without_writes_and_replaces_page_on_return(self):
        first = self.client.get(self.files, {"q": "标定", "sort": "title"})
        a = list(first.context["page_obj"])[-1]
        second = self.turn(first, 2, a)
        self.assertEqual(second.context["page_obj"].number, 2)
        self.assertContains(second, "其他页已选 1 份")
        b = second.context["page_obj"][0]
        back = self.turn(second, 1, b)
        self.assertTrue(list(back.context["page_obj"])[-1].selected_for_move)
        third = self.turn(back, 3)
        self.assertEqual(third.context["other_selections"], {b.pk: b.expected_updated_token})
        self.assertEqual(third.context["filters"], {"q": "标定", "sort": "title"})
        self.assertNotContains(self.client.get(self.files), "其他页已选")
        self.assertFalse(AuditLog.objects.filter(action="material.folder.move").exists())
        self.assertEqual(Material.objects.filter(folder=self.source).count(), 52)

    def test_paging_does_not_refresh_a_selected_snapshot(self):
        first = self.client.get(self.files, {"sort": "title"})
        a = first.context["page_obj"][1]
        second = self.turn(first, 2, a)
        Material.objects.filter(pk=a.pk).update(updated_at=timezone.now())
        back = self.turn(second, 1)
        chosen = back.context["page_obj"][1]
        self.assertTrue(chosen.selected_for_move)
        self.assertEqual(chosen.expected_updated_token, a.expected_updated_token)
        self.assertContains(back, f'name="expected_updated_at_{a.pk}" value="{a.expected_updated_token}"')
        data = self.selection(chosen, confirm=True)
        data[f"expected_updated_at_{a.pk}"] = chosen.expected_updated_token
        self.assertEqual(self.client.post(self.move, data).status_code, 409)
        self.assertFalse(Material.objects.filter(folder=self.target).exists())

    def test_paging_disallows_invalid_origin_and_revoked_rows(self):
        first = self.client.get(self.files, {"sort": "title"})
        a = first.context["page_obj"][0]
        data = self.selection(a) | {"turn_page": 2, "files_origin": first.context["files_origin"]}
        self.assertEqual(self.client.post(self.files, data | {"files_origin": "invalid"}).status_code, 404)
        other = get_user_model().objects.create_user("another")
        self.group.managers.add(other)
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.files, data).status_code, 404)
        self.client.force_login(self.user)
        Material.objects.filter(pk=a.pk).update(is_locked=True)
        self.assertEqual(self.client.post(self.files, data).status_code, 404)
        self.assertFalse(AuditLog.objects.filter(action="material.folder.move").exists())

    def test_overflow_keeps_selection_editable_instead_of_submitting_a_subset(self):
        more = Material.objects.bulk_create(
            [Material(title=f"标定 {i:03}", folder=self.source, uploaded_by=self.user) for i in range(53, 202)]
        )
        self.group.materials.add(*more)
        page = self.client.get(self.files, {"sort": "title"})
        for number in range(2, 10):
            page = self.turn(page, number, *list(page.context["page_obj"]))
        self.assertEqual(len(page.context["other_selections"]), 200)
        data = self.selection(*self.items, *more) | {"files_origin": page.context["files_origin"]}
        for url, extra in [(self.move, {}), (self.files, {"turn_page": 8})]:
            response = self.client.post(url, data | extra)
            self.assertContains(response, "最多选择 200 份", status_code=400)
            self.assertTrue(response.context["page_obj"][0].selected_for_move)
            self.assertEqual(response.context["page_obj"].number, 9)
        self.assertFalse(Material.objects.filter(folder=self.target).exists())

    def test_other_page_snapshots_have_constant_reads_in_nested_folders(self):
        first = self.client.get(self.files, {"sort": "title"})

        def read_count(size):
            with CaptureQueriesContext(connection) as queries:
                response = self.turn(first, 2, *list(first.context["page_obj"])[:size])
            self.assertEqual(len(response.context["other_selections"]), size)
            self.assertNotIn("extracted_text", " ".join(q["sql"] for q in queries))
            return len(queries)

        single = read_count(1)
        self.assertLessEqual(read_count(25), single + 1)

    def test_empty_filter_after_selection_keeps_cancel_and_resume(self):
        first = self.client.get(self.files, {"folder": self.source.pk, "sort": "title"})
        a = first.context["page_obj"][0]
        Material.objects.filter(folder=self.source).update(folder=self.target, updated_at=timezone.now())
        empty = self.turn(first, 2, a)
        token = empty.context["files_origin"]
        expected = f"{self.files}?folder={self.source.pk}&sort=title&page=1"
        with self.subTest("resume"):
            response = self.client.get(self.files, {"resume": token})
            self.assertRedirects(response, expected)
        preview = self.client.post(self.move, self.selection(a) | {"files_origin": token})
        self.assertTrue(preview.context["resume_url"])
        self.assertRedirects(self.client.get(preview.context["resume_url"]), expected)
        self.assertContains(empty, "当前筛选结果已为空")
        Material.objects.filter(pk=a.pk).update(folder=self.source)
        restored = self.client.get(preview.context["resume_url"])
        self.assertRedirects(restored, f"{expected}#file-{a.pk}")
        self.assertFalse(AuditLog.objects.filter(action="material.folder.move").exists())
