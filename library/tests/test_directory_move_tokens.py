from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from ..models import ArchiveGroup, AuditLog, Folder, Material
from ..services.material_ops import version_token_for_datetime


@override_settings(MEILI_ENABLED=False)
class DirectoryMoveTokenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("move-owner", is_staff=True)
        cls.group = ArchiveGroup.objects.create(name="移动项目")
        cls.source = Folder.objects.create(group=cls.group, name="原位置")
        cls.target = Folder.objects.create(group=cls.group, name="归档")
        cls.items = []
        for name in ("第一份", "第二份"):
            item = Material.objects.create(title=name, folder=cls.source, uploaded_by=cls.user)
            item.groups.add(cls.group)
            cls.items.append(item)
        cls.url = reverse("move_materials")

    def setUp(self):
        self.client.force_login(self.user)
        self.first, self.second = self.items
        self.selection = {"materials": [item.pk for item in self.items]}
        self.tokens = {
            f"expected_updated_at_{item.pk}": version_token_for_datetime(item.updated_at) for item in self.items
        }
        self.move = {**self.selection, **self.tokens, "folder": self.target.pk, "confirmed": "yes"}

    def assert_no_move(self):
        self.assertEqual(Material.objects.filter(folder=self.source).count(), 2)
        self.assertFalse(
            AuditLog.objects.filter(action__in=["material.folder.move", "material.cross_group_move"]).exists()
        )

    def test_confirmation_preserves_selection_snapshot_and_requires_review_after_conflict(self):
        self.second.title = "同事已更新的标题"
        self.second.save(update_fields=["title", "updated_at"])
        preview = self.client.post(self.url, {**self.selection, **self.tokens})
        for key, value in self.tokens.items():
            self.assertContains(preview, f'name="{key}" value="{value}"')
        with self.captureOnCommitCallbacks() as callbacks:
            conflict = self.client.post(self.url, self.move)
        self.assertEqual(callbacks, [])
        self.assert_no_move()
        self.assertContains(conflict, "本次未移动任何资料", status_code=409)
        self.assertContains(conflict, self.second.title, status_code=409)
        self.assertContains(conflict, "移动项目 / 原位置", status_code=409)
        self.assertEqual(conflict.context["selected_folder_id"], self.target.pk)
        key = f"expected_updated_at_{self.second.pk}"
        latest = version_token_for_datetime(self.second.updated_at)
        self.assertContains(conflict, f'name="{key}" value="{latest}"', status_code=409)
        retry = self.client.post(self.url, {**self.move, key: latest})
        self.assertRedirects(
            retry, reverse("folder_browse", args=[self.group.pk, self.target.pk]), fetch_redirect_response=False
        )
        self.assertEqual(Material.objects.filter(folder=self.target).count(), 2)

    def test_missing_or_blank_item_token_rejects_entire_selection(self):
        key = f"expected_updated_at_{self.second.pk}"
        for invalid in (None, "", " ", "outdated"):
            data = {**self.move, "force_overwrite": "1"}
            if invalid is None:
                del data[key]
            else:
                data[key] = invalid
            with self.subTest(invalid=invalid):
                response = self.client.post(self.url, data, HTTP_ACCEPT="application/json")
                self.assertEqual(response.status_code, 409)
                self.assertTrue(response.json()["conflict"])
                self.assert_no_move()

    def test_recheck_under_lock_precedes_cross_project_writes(self):
        other = ArchiveGroup.objects.create(name="其他项目")
        other_folder = Folder.objects.create(group=other, name="其他位置")
        move = {**self.move, "folder": other_folder.pk, "authorization_confirmed": "yes"}
        from ..views._helpers import selected_materials

        def select_then_edit(request):
            items = selected_materials(request)
            Material.objects.filter(pk=self.second.pk).update(updated_at=self.second.updated_at + timedelta(seconds=1))
            return items

        with (
            patch("library.views.directories.selected_materials", select_then_edit),
            patch("library.views.directories.cross_group_move_material") as cross_move,
        ):
            response = self.client.post(self.url, move)
        self.assertEqual(response.status_code, 409)
        cross_move.assert_not_called()
        self.assert_no_move()
        self.assertNotContains(response, 'name="authorization_confirmed" value="yes" checked', status_code=409)

    def test_unselected_stale_tokens_ignored_and_legacy_preview_gets_new_snapshot(self):
        preview = self.client.post(self.url, self.selection)
        for key, value in self.tokens.items():
            self.assertContains(preview, f'name="{key}" value="{value}"')
        move = {**self.move, "materials": [self.first.pk], f"expected_updated_at_{self.second.pk}": "stale"}
        self.assertEqual(self.client.post(self.url, move).status_code, 302)
        self.assertTrue(Material.objects.filter(pk=self.second.pk, folder=self.source).exists())

    def test_inventory_targets_are_writable_project_folders_and_scope_survives_confirmation(self):
        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])
        self.group.members.add(self.user)
        locked = Folder.objects.create(group=self.group, name="冻结", is_locked=True)
        Folder.objects.create(group=self.group, name="继承锁定", parent=locked)
        other = ArchiveGroup.objects.create(name="另一项目")
        other.members.add(self.user)
        unrelated = Folder.objects.create(group=other, name="外部位置")
        scope = {"project_files_group": self.group.pk}
        preview = self.client.post(self.url, {**scope, **self.selection, **self.tokens})
        self.assertContains(preview, f'name="project_files_group" value="{self.group.pk}"')
        self.assertContains(preview, reverse("project_files", args=[self.group.pk]))
        self.assertNotContains(preview, 'name="shared_group_mode"')
        self.assertNotContains(preview, unrelated.name)
        self.assertNotContains(preview, "继承锁定")
        self.assertNotContains(preview, locked.name)
        self.assertContains(preview, self.target.name)
        invalid = self.client.post(self.url, {**self.move, **scope, "folder": unrelated.pk})
        self.assertEqual(invalid.status_code, 404)
        self.assert_no_move()
        valid = self.client.post(self.url, {**self.move, **scope})
        self.assertEqual(valid.status_code, 302)
        self.assertEqual(Material.objects.filter(folder=self.target).count(), 2)

    def test_public_confirmation_resubmission_cannot_silently_move_updated_item(self):
        public = ArchiveGroup.objects.create(name="公开组", is_public=True)
        target = Folder.objects.create(group=public, name="对外公开")
        data = {**self.move, "folder": target.pk, "authorization_confirmed": "yes"}
        response = self.client.post(self.url, data)
        self.assertContains(response, 'id="id_confirm_public"')
        for key, value in self.tokens.items():
            self.assertContains(response, f'name="{key}" value="{value}"')
        self.first.save(update_fields=["updated_at"])
        conflict = self.client.post(self.url, {**data, "confirm_public": "yes"})
        self.assertEqual(conflict.status_code, 409)
        self.assert_no_move()
        self.assertFalse(Material.objects.filter(groups=public).exists())

    def test_single_drag_uses_legacy_token_and_returns_committed_version(self):
        other = ArchiveGroup.objects.create(name="其他项目")
        target = Folder.objects.create(group=other, name="其他位置")
        data = {
            "materials": [self.first.pk],
            "folder": target.pk,
            "confirmed": "yes",
            "authorization_confirmed": "yes",
            "expected_updated_at": "stale",
        }
        conflict = self.client.post(self.url, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(conflict.status_code, 409)
        self.assert_no_move()
        data["expected_updated_at"] = conflict.json()["expected_updated_at"]
        response = self.client.post(self.url, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual(self.first.folder_id, target.pk)
        self.assertEqual(response.json()["expected_updated_at"], version_token_for_datetime(self.first.updated_at))
