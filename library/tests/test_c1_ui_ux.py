from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from library.models import (
    ArchiveGroup,
    Folder,
    FolderTemplate,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialVersion,
    UserAccountState,
)

User = get_user_model()


class C1ServerAndNoJsContractsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username="c1_admin", password="Password123!", email="a@c1.local")
        UserAccountState.objects.create(user=self.admin, must_change_password=False, onboarding_dismissed=True)

        self.manager = User.objects.create_user(username="c1_mgr", password="Password123!")
        UserAccountState.objects.create(user=self.manager, must_change_password=False, onboarding_dismissed=False)

        self.member = User.objects.create_user(username="c1_mem", password="Password123!")
        UserAccountState.objects.create(user=self.member, must_change_password=False, onboarding_dismissed=True)

        self.group = ArchiveGroup.objects.create(name="C1 Managed Group", is_public=False, is_active=True)
        GroupMembership.objects.create(group=self.group, user=self.manager, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.group, user=self.member, role=GroupMembership.Role.CONTRIBUTOR)
        self.group.managers.add(self.manager)
        self.group.members.add(self.member)

        self.folder = Folder.objects.create(group=self.group, name="C1 Root Folder", created_by=self.manager)
        self.material = Material.objects.create(
            title="C1 Test Paper",
            tags="tactile, robotics",
            folder=self.folder,
            uploaded_by=self.manager,
            record_type=Material.RecordType.PUBLICATION,
        )
        self.material.groups.add(self.group)
        ver = MaterialVersion.objects.create(
            material=self.material,
            version_number=1,
            original_name="c1_paper.txt",
            extension=".txt",
            file_size=12,
            status=MaterialVersion.Status.READY,
            created_by=self.manager,
        )
        self.material.current_version = ver
        self.material.save(update_fields=["current_version"])

    def test_onboarding_card_renders_and_dismiss_persists(self):
        self.client.force_login(self.manager)
        home_before = self.client.get(reverse("home"))
        self.assertEqual(home_before.status_code, 200)
        self.assertIn("data-onboarding-card", home_before.content.decode())

        dismiss_resp = self.client.post(
            reverse("account_onboarding_dismiss"),
            {"next": reverse("home")},
        )
        self.assertRedirects(dismiss_resp, reverse("home"))
        state = UserAccountState.objects.get(user=self.manager)
        self.assertTrue(state.onboarding_dismissed)

        home_after = self.client.get(reverse("home"))
        self.assertNotIn("data-onboarding-card", home_after.content.decode())

    def test_non_staff_group_manager_can_access_manage_home_tags_templates_but_not_groups(self):
        FolderTemplate.objects.create(
            name="C1 Mgr Template",
            group=self.group,
            structure_json=[{"name": "Docs"}],
            created_by=self.manager,
        )
        self.client.force_login(self.manager)

        manage_home = self.client.get(reverse("management_home"))
        self.assertEqual(manage_home.status_code, 200)
        home_html = manage_home.content.decode()
        self.assertIn(reverse("manage_tags"), home_html)
        self.assertIn(reverse("manage_folder_templates"), home_html)
        self.assertNotIn(reverse("manage_groups"), home_html)

        tags_resp = self.client.get(reverse("manage_tags"))
        self.assertEqual(tags_resp.status_code, 200)
        self.assertIn(f'href="{reverse("management_home")}"', tags_resp.content.decode())

        tmpl_resp = self.client.get(reverse("manage_folder_templates"))
        self.assertEqual(tmpl_resp.status_code, 200)
        self.assertIn(f'href="{reverse("management_home")}"', tmpl_resp.content.decode())

        self.assertEqual(self.client.get(reverse("manage_groups")).status_code, 404)

        # Plain non-manager contributor gets 404 on /manage/
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse("management_home")).status_code, 404)

    def test_home_view_toggle_facet_stack_zero_result_relax_and_advanced_details_closed(self):
        self.client.force_login(self.manager)

        table_resp = self.client.get(reverse("home"), {"view": "table", "lifecycle_status": "approved"})
        self.assertEqual(table_resp.status_code, 200)
        table_html = table_resp.content.decode()
        self.assertIn('id="material-results-table"', table_html)
        # lifecycle_status lives outside <details class="advanced-filters">, so <details> stays closed
        self.assertRegex(table_html, r'<details class="advanced-filters"(?!\s+open)[^>]*>')

        card_resp = self.client.get(reverse("home"), {"view": "card"})
        self.assertEqual(card_resp.status_code, 200)
        self.assertIn('id="material-results-list"', card_resp.content.decode())

        empty_resp = self.client.get(reverse("home"), {"q": "NoSuchC1Token999", "tag": "tactile"})
        self.assertEqual(empty_resp.status_code, 200)
        empty_html = empty_resp.content.decode()
        self.assertIn('class="empty-relax-row"', empty_html)
        self.assertIn(reverse("recycle_bin"), empty_html)

    def test_detail_inline_quick_edit_409_conflict_and_unresolved_ann_filter(self):
        MaterialAnnotation.objects.create(
            material=self.material,
            version=self.material.current_version,
            author=self.manager,
            body="Unresolved C1 Note",
            is_resolved=False,
        )
        MaterialAnnotation.objects.create(
            material=self.material,
            version=self.material.current_version,
            author=self.manager,
            body="Resolved C1 Note",
            is_resolved=True,
        )

        self.client.force_login(self.manager)
        filtered = self.client.get(reverse("material_detail", args=[self.material.pk]), {"ann_filter": "unresolved"})
        self.assertEqual(filtered.status_code, 200)
        filtered_html = filtered.content.decode()
        self.assertIn("Unresolved C1 Note", filtered_html)
        self.assertNotIn("Resolved C1 Note", filtered_html)

        stale_token = "1999-01-01T00:00:00+00:00"
        conflict_resp = self.client.post(
            reverse("material_detail", args=[self.material.pk]),
            {
                "action": "quick_edit",
                "title": "Should Conflict",
                "description": "desc",
                "tags": "tactile",
                "expected_updated_at": stale_token,
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(conflict_resp.status_code, 409)
        self.assertFalse(conflict_resp.json().get("ok"))

        import re

        token_match = re.search(r'name="expected_updated_at"\s+value="([^"]+)"', filtered_html)
        self.assertIsNotNone(token_match)
        fresh_token = token_match.group(1)
        ok_resp = self.client.post(
            reverse("material_detail", args=[self.material.pk]),
            {
                "action": "quick_edit",
                "title": "C1 Quick Edited Title",
                "description": "Updated inline desc",
                "tags": "tactile, edited",
                "expected_updated_at": fresh_token,
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(ok_resp.status_code, 200)
        self.material.refresh_from_db()
        self.assertEqual(self.material.title, "C1 Quick Edited Title")
