import ast
from datetime import timedelta
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import tempfile
import zipfile

from django.contrib import admin as django_admin
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.admin import ArchiveGroupAdmin, GroupMembershipAdmin
from library.forms import ArchiveGroupForm, ManagedUserEditForm
from library.models import (
    ArchiveGroup,
    AuditLog,
    CollectionItem,
    Folder,
    FolderTemplate,
    GroupMembership,
    Material,
    MaterialCollection,
    PersonalAccessToken,
    PublicationMetadata,
    SavedFilter,
    UserAccountState,
)
from library.services import exports
from library.services.audit import AUDIT_ACTION_GROUPS, AUDIT_ACTION_LABELS, describe_audit_action
from library.services.material_ops import BulkOrganizeValidationError, upsert_collection_item
from library.services.storage_governance import estimate_orphan_storage, run_storage_gc
from library.services.validation import COLLECTION_CURATOR_NOTE_MAX_LENGTH
from library.views.workspace import SAVED_FILTER_KEYS

User = get_user_model()
REPO_ROOT = Path(__file__).resolve().parent.parent.parent


class GroupMembershipSyncAndAccessRevocationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser(username="c0_admin", password="Password123!", email="a@test.local")
        UserAccountState.objects.create(user=self.admin, must_change_password=False)

        self.member = User.objects.create_user(username="c0_member", password="Password123!")
        UserAccountState.objects.create(user=self.member, must_change_password=False)

        self.retained_mgr = User.objects.create_user(username="c0_mgr", password="Password123!")
        UserAccountState.objects.create(user=self.retained_mgr, must_change_password=False)

        self.priv_group_a = ArchiveGroup.objects.create(name="C0 Private A", is_public=False, is_active=True)
        self.priv_group_b = ArchiveGroup.objects.create(name="C0 Private B", is_public=False, is_active=True)

        GroupMembership.objects.create(group=self.priv_group_a, user=self.member, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(group=self.priv_group_b, user=self.member, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(
            group=self.priv_group_a, user=self.retained_mgr, role=GroupMembership.Role.MANAGER
        )
        GroupMembership.objects.create(
            group=self.priv_group_b, user=self.retained_mgr, role=GroupMembership.Role.MANAGER
        )
        self.priv_group_a.members.add(self.member, self.retained_mgr)
        self.priv_group_a.managers.add(self.retained_mgr)
        self.priv_group_b.members.add(self.member, self.retained_mgr)
        self.priv_group_b.managers.add(self.retained_mgr)

        self.folder_a = Folder.objects.create(group=self.priv_group_a, name="SecretFolderA")
        self.mat_a = Material.objects.create(
            title="Secret Material A",
            folder=self.folder_a,
            uploaded_by=self.retained_mgr,
        )
        self.mat_a.groups.add(self.priv_group_a)
        self.member_pat, self.member_raw = PersonalAccessToken.create_token(
            user=self.member, name="C0MemberPAT", scopes=["read"]
        )

    def test_managed_user_edit_form_uncheck_revokes_membership_and_preserves_retained_roles(self):
        # Verify initial access works on web + API
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse("material_detail", args=[self.mat_a.pk])).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("folder_browse", args=[self.priv_group_a.pk, self.folder_a.pk])).status_code, 200
        )
        api_url = reverse("agent_api:material_detail", args=[self.mat_a.pk])
        self.assertEqual(
            self.client.get(api_url, HTTP_AUTHORIZATION=f"Bearer {self.member_raw}").status_code,
            200,
        )

        # Uncheck priv_group_a while retaining priv_group_b via ManagedUserEditForm
        all_priv = ArchiveGroup.objects.filter(is_public=False, is_active=True)
        form = ManagedUserEditForm(
            data={
                "username": self.member.username,
                "first_name": "",
                "last_name": "",
                "email": "",
                "is_active": "on",
                "archive_groups": [str(self.priv_group_b.pk)],
            },
            instance=self.member,
            group_queryset=all_priv,
            group_choices=all_priv,
            actor=self.admin,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        # GroupMembership & M2Ms updated; EDITOR role on priv_group_b preserved
        self.assertFalse(GroupMembership.objects.filter(group=self.priv_group_a, user=self.member).exists())
        self.assertFalse(self.priv_group_a.members.filter(pk=self.member.pk).exists())
        self.assertFalse(self.priv_group_a.managers.filter(pk=self.member.pk).exists())
        retained_gm = GroupMembership.objects.get(group=self.priv_group_b, user=self.member)
        self.assertEqual(retained_gm.role, GroupMembership.Role.EDITOR)

        # Access is immediately revoked (404 on web detail, folder browse, and API)
        self.assertEqual(self.client.get(reverse("material_detail", args=[self.mat_a.pk])).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("folder_browse", args=[self.priv_group_a.pk, self.folder_a.pk])).status_code, 404
        )
        self.assertEqual(
            self.client.get(api_url, HTTP_AUTHORIZATION=f"Bearer {self.member_raw}").status_code,
            404,
        )

    def test_manage_users_create_and_edit_sync_memberships_and_revoke_access(self):
        self.client.force_login(self.admin)
        # Create new user via manage_users with priv_group_a
        create_resp = self.client.post(
            reverse("manage_users"),
            {
                "username": "c0_new_user",
                "first_name": "New",
                "last_name": "Member",
                "email": "new@test.local",
                "is_active": "on",
                "archive_groups": [str(self.priv_group_a.pk)],
            },
        )
        self.assertEqual(create_resp.status_code, 200)
        new_user = User.objects.get(username="c0_new_user")
        UserAccountState.objects.filter(user=new_user).update(must_change_password=False)
        self.assertTrue(GroupMembership.objects.filter(group=self.priv_group_a, user=new_user).exists())
        self.assertTrue(self.priv_group_a.members.filter(pk=new_user.pk).exists())

        # New user can access mat_a
        self.client.force_login(new_user)
        self.assertEqual(self.client.get(reverse("material_detail", args=[self.mat_a.pk])).status_code, 200)

        # Admin edits new_user via manage_users to remove priv_group_a
        self.client.force_login(self.admin)
        edit_resp = self.client.post(
            reverse("edit_managed_user", args=[new_user.pk]),
            {
                "username": new_user.username,
                "first_name": "New",
                "last_name": "Member",
                "email": "new@test.local",
                "is_active": "on",
                "archive_groups": [],
            },
        )
        self.assertRedirects(edit_resp, reverse("manage_users"))
        self.assertFalse(GroupMembership.objects.filter(group=self.priv_group_a, user=new_user).exists())
        self.assertFalse(self.priv_group_a.members.filter(pk=new_user.pk).exists())

        self.client.force_login(new_user)
        self.assertEqual(self.client.get(reverse("material_detail", args=[self.mat_a.pk])).status_code, 404)

    def test_archive_group_form_and_manage_groups_block_removing_last_manager(self):
        # Also verify detection when legacy M2M is empty and manager exists via GroupMembership
        self.priv_group_a.managers.clear()
        form = ArchiveGroupForm(
            data={
                "name": self.priv_group_a.name,
                "description": "",
                "members": [str(self.member.pk)],
                "managers": [],
                "is_active": "on",
            },
            instance=self.priv_group_a,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("managers", form.errors)

        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse("edit_managed_group", args=[self.priv_group_a.pk]),
            {
                "name": self.priv_group_a.name,
                "description": "",
                "members": [str(self.member.pk)],
                "managers": [],
                "is_active": "on",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            GroupMembership.objects.filter(
                group=self.priv_group_a, user=self.retained_mgr, role=GroupMembership.Role.MANAGER
            ).exists()
        )

    def test_admin_save_related_and_group_membership_admin_sync(self):
        rf = RequestFactory()
        req = rf.post("/admin/")
        req.user = self.admin

        grp_admin = ArchiveGroupAdmin(ArchiveGroup, django_admin.site)
        extra_user = User.objects.create_user(username="c0_admin_sync", password="Password123!")
        self.priv_group_a.members.add(extra_user)

        class _DummyForm:
            def __init__(self, instance):
                self.instance = instance
                self.cleaned_data = {"members": instance.members.all(), "managers": instance.managers.all()}

            def save_m2m(self):
                return None

        grp_admin.save_related(req, _DummyForm(self.priv_group_a), [], change=True)
        self.assertTrue(GroupMembership.objects.filter(group=self.priv_group_a, user=extra_user).exists())

        gm_admin = GroupMembershipAdmin(GroupMembership, django_admin.site)
        gm = GroupMembership.objects.get(group=self.priv_group_a, user=extra_user)
        gm.role = GroupMembership.Role.MANAGER
        gm_admin.save_model(req, gm, form=None, change=True)
        self.assertTrue(self.priv_group_a.managers.filter(pk=extra_user.pk).exists())
        self.assertTrue(AuditLog.objects.filter(action="group.membership.update", object_id=str(gm.pk)).exists())

        gm_pk = gm.pk
        gm_admin.delete_model(req, gm)
        self.assertFalse(self.priv_group_a.managers.filter(pk=extra_user.pk).exists())
        self.assertFalse(self.priv_group_a.members.filter(pk=extra_user.pk).exists())
        self.assertTrue(AuditLog.objects.filter(action="group.membership.update", object_id=str(gm_pk)).exists())

        gm2 = GroupMembership.objects.create(
            group=self.priv_group_a, user=extra_user, role=GroupMembership.Role.CONTRIBUTOR
        )
        self.priv_group_a.members.add(extra_user)
        gm_admin.delete_queryset(req, GroupMembership.objects.filter(pk=gm2.pk))
        self.assertFalse(self.priv_group_a.members.filter(pk=extra_user.pk).exists())


class GroupBrowseRouteRemovalAndRootWorkflowsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="c0_root_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="C0 Root Group", is_public=False, is_active=True)
        GroupMembership.objects.create(group=self.group, user=self.user, role=GroupMembership.Role.MANAGER)
        self.group.members.add(self.user)
        self.group.managers.add(self.user)

    def test_no_group_browse_references_in_library_or_templates(self):
        offenders = []
        for root_name in ("library", "templates"):
            base_dir = REPO_ROOT / root_name
            for path in sorted(base_dir.rglob("*")):
                if not path.is_file() or "tests" in path.parts or "migrations" in path.parts:
                    continue
                if path.suffix not in {".py", ".html", ".js"}:
                    continue
                if "group_browse" in path.read_text(encoding="utf-8"):
                    offenders.append(str(path.relative_to(REPO_ROOT)))
        self.assertEqual(offenders, [])

    def test_root_level_apply_folder_template_redirects_without_no_reverse_match(self):
        tmpl = FolderTemplate.objects.create(
            name="C0 Root Template",
            group=self.group,
            structure_json=[{"name": "01_Raw"}, {"name": "02_Papers"}],
            created_by=self.user,
        )
        self.client.force_login(self.user)
        resp = self.client.post(
            reverse("apply_group_folder_template", args=[self.group.pk]),
            {"template_id": str(tmpl.pk)},
        )
        self.assertRedirects(resp, reverse("folder_root", args=[self.group.pk]))
        self.assertTrue(Folder.objects.filter(group=self.group, parent__isnull=True, name="01_Raw").exists())
        self.assertTrue(Folder.objects.filter(group=self.group, parent__isnull=True, name="02_Papers").exists())

    def test_root_level_flat_zip_upload_extract_redirects_to_folder_root(self):
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("readme.txt", b"hello root zip")
        zip_file = SimpleUploadedFile("flat_root.zip", buf.getvalue(), content_type="application/zip")

        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(
                MEDIA_ROOT=tmp_media,
                DEV_SYNC_FILE_PROCESSING=True,
                MEILI_ENABLED=False,
            ):
                self.client.force_login(self.user)
                resp = self.client.post(
                    reverse("upload"),
                    {
                        "groups": [str(self.group.pk)],
                        "record_type": Material.RecordType.MATERIAL,
                        "extract_zip": "on",
                        "files": zip_file,
                    },
                )
                self.assertRedirects(resp, reverse("folder_root", args=[self.group.pk]))
                self.assertTrue(Material.objects.filter(title="readme", folder__isnull=True).exists())


class AuditRegistryAndAuthDenialTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="c0_api_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.read_token, self.read_raw = PersonalAccessToken.create_token(
            user=self.user, name="C0Read", scopes=["read"]
        )

    def test_ast_all_audit_actions_registered_in_groups_and_labels(self):
        all_group_actions = {action for actions in AUDIT_ACTION_GROUPS.values() for action in actions}
        all_label_actions = set(AUDIT_ACTION_LABELS.keys())
        self.assertEqual(all_group_actions, all_label_actions)

        expected_c0_actions = {
            "material.zip.member_download",
            "material.zip.member_preview",
            "material.cross_group_move",
            "material.lifecycle.update",
            "material.lifecycle.api",
            "material.ownership.transfer",
            "material.tag.merge",
            "material.tag.rename",
            "material.zip.extract",
            "folder.template.apply",
            "folder.template.create",
            "folder_template.create",
            "folder_template.update",
            "folder_template.delete",
            "tag.merge",
            "tag.rename",
            "collection.delete",
            "group.settings.update",
            "group.membership.update",
            "group.membership.upsert",
            "group.membership.remove",
            "group.ownership.transfer",
            "group.public_write.update",
            "folder.lock.update",
            "folder.lock",
            "folder.unlock",
            "material.lock.update",
            "material.lock",
            "material.unlock",
            "api.auth.denied",
            "api.scope.denied",
            "material.annotation.resolve",
            "material.annotation.reopen",
            "collection.item.upsert",
            "collection.item.remove",
            "collection.items.reorder",
        }
        self.assertTrue(expected_c0_actions.issubset(all_group_actions))
        for action in expected_c0_actions:
            group_label, action_label = describe_audit_action(action)
            self.assertNotEqual(group_label, "其他", action)
            self.assertNotEqual(action_label, action, action)

        def _extract_strs(expr):
            if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                return [expr.value]
            if isinstance(expr, ast.IfExp):
                return _extract_strs(expr.body) + _extract_strs(expr.orelse)
            return []

        found_actions = set()
        for py_path in sorted((REPO_ROOT / "library").rglob("*.py")):
            if "tests" in py_path.parts or "migrations" in py_path.parts:
                continue
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                func_name = (
                    func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
                )
                if (
                    isinstance(func, ast.Call)
                    and isinstance(func.func, ast.Name)
                    and func.func.id == "_pkg_attr"
                    and func.args
                    and isinstance(func.args[0], ast.Constant)
                    and func.args[0].value == "audit_agent_api"
                ):
                    if len(node.args) >= 2:
                        found_actions.update(_extract_strs(node.args[1]))
                    for kw in node.keywords:
                        if kw.arg == "action":
                            found_actions.update(_extract_strs(kw.value))
                    continue
                if func_name in {"audit_agent_api", "audit_fn", "_audit", "_audit_api_denied"}:
                    if len(node.args) >= 2:
                        found_actions.update(_extract_strs(node.args[1]))
                    for kw in node.keywords:
                        if kw.arg == "action":
                            found_actions.update(_extract_strs(kw.value))
                elif func_name in {"_call_audit", "_call_public_audit"}:
                    if len(node.args) >= 3:
                        found_actions.update(_extract_strs(node.args[2]))
                    for kw in node.keywords:
                        if kw.arg == "action":
                            found_actions.update(_extract_strs(kw.value))
                elif (
                    func_name == "create"
                    and isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Attribute)
                    and func.value.attr == "objects"
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "AuditLog"
                ):
                    for kw in node.keywords:
                        if kw.arg == "action":
                            found_actions.update(_extract_strs(kw.value))

        self.assertGreater(len(found_actions), 50)
        self.assertEqual(sorted(found_actions - all_group_actions), [])
        self.assertEqual(sorted(found_actions - all_label_actions), [])

    def test_api_auth_and_scope_denial_audits_actor_attribution_burst_and_secret_scrubbing(self):
        me_url = reverse("agent_api:me")
        write_url = reverse("agent_api:collections_list")

        # 1. Pre-verify_token rejections -> actor=None
        invalid_secret_token = f"{self.read_token.prefix}_" + ("X" * 40)
        resp_missing = self.client.get(me_url)
        self.assertEqual(resp_missing.status_code, 401)
        log_missing = AuditLog.objects.filter(action="api.auth.denied").order_by("-pk").first()
        self.assertIsNone(log_missing.actor)
        self.assertEqual(log_missing.details.get("reason"), "missing_bearer_token")

        resp_query = self.client.get(f"{me_url}?token={self.read_raw}", HTTP_AUTHORIZATION=f"Bearer {self.read_raw}")
        self.assertEqual(resp_query.status_code, 401)
        log_query = AuditLog.objects.filter(action="api.auth.denied").order_by("-pk").first()
        self.assertIsNone(log_query.actor)
        self.assertEqual(log_query.details.get("reason"), "query_token_forbidden")
        self.assertNotIn(self.read_raw, str(log_query.details))

        resp_bad = self.client.get(me_url, HTTP_AUTHORIZATION=f"Bearer {invalid_secret_token}")
        self.assertEqual(resp_bad.status_code, 401)
        log_bad = AuditLog.objects.filter(action="api.auth.denied").order_by("-pk").first()
        self.assertIsNone(log_bad.actor)
        self.assertEqual(log_bad.details.get("reason"), "invalid_token")
        self.assertNotIn(invalid_secret_token, str(log_bad.details))

        # 2. Post-verify_token rejections -> actor=token.user
        revoked_tok, revoked_raw = PersonalAccessToken.create_token(user=self.user, name="C0Revoked", scopes=["read"])
        revoked_tok.revoke()
        resp_rev = self.client.get(me_url, HTTP_AUTHORIZATION=f"Bearer {revoked_raw}")
        self.assertEqual(resp_rev.status_code, 401)
        log_rev = AuditLog.objects.filter(action="api.auth.denied").order_by("-pk").first()
        self.assertEqual(log_rev.actor_id, self.user.pk)
        self.assertEqual(log_rev.details.get("reason"), "token_revoked")
        self.assertNotIn(revoked_raw, str(log_rev.details))

        # 3. Scope denial -> api.scope.denied with actor=token.user
        resp_scope = self.client.post(
            write_url,
            data=json.dumps({"name": "ShouldFail"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.read_raw}",
        )
        self.assertEqual(resp_scope.status_code, 403)
        log_scope = AuditLog.objects.filter(action="api.scope.denied").order_by("-pk").first()
        self.assertIsNotNone(log_scope)
        self.assertEqual(log_scope.actor_id, self.user.pk)
        self.assertEqual(log_scope.details.get("reason"), "scope_insufficient")
        self.assertEqual(log_scope.details.get("required_scope"), "write")
        self.assertNotIn(self.read_raw, str(log_scope.details))

        # 4. AuditLog burst rate limiting caps audit log rows while still returning 401
        cache.clear()
        before_burst = AuditLog.objects.filter(action="api.auth.denied").count()
        with override_settings(API_AUTH_AUDIT_BURST=2, API_AUTH_AUDIT_WINDOW_SECONDS=60, AGENT_API_IP_FAIL_LIMIT=50):
            for _ in range(5):
                r = self.client.get(me_url)
                self.assertEqual(r.status_code, 401)
        after_burst = AuditLog.objects.filter(action="api.auth.denied").count()
        self.assertEqual(after_burst - before_burst, 2)


class PendingUploadsGarbageCollectionTests(TestCase):
    def test_pending_uploads_orphan_estimation_and_gc_storage(self):
        with tempfile.TemporaryDirectory() as tmp_media:
            media_root = Path(tmp_media)
            pending_dir = media_root / "_pending_uploads"
            pending_dir.mkdir(parents=True, exist_ok=True)

            expired_file = pending_dir / "expired_blob.bin"
            expired_file.write_bytes(b"old-pending-bytes")
            old_ts = (timezone.now() - timedelta(hours=48)).timestamp()
            os.utime(expired_file, (old_ts, old_ts))

            fresh_file = pending_dir / "fresh_blob.bin"
            fresh_file.write_bytes(b"fresh-pending-bytes")

            with override_settings(MEDIA_ROOT=tmp_media, PENDING_UPLOAD_TTL_SECONDS=3600):
                est = estimate_orphan_storage(grace_hours=24)
                self.assertEqual(est["orphan_pending_upload_count"], 1)
                self.assertEqual(est["orphan_pending_upload_bytes"], len(b"old-pending-bytes"))
                self.assertGreaterEqual(est["orphan_file_count"], 1)

                dry_stats = run_storage_gc(dry_run=True, grace_hours=24)
                self.assertEqual(dry_stats["orphan_pending_uploads_deleted"], 1)
                self.assertTrue(expired_file.exists())
                self.assertTrue(fresh_file.exists())

                out = StringIO()
                call_command("gc_storage", "--grace-hours", "24", stdout=out)
                output_text = out.getvalue()
                self.assertIn("orphan_pending_uploads_deleted: 1", output_text)
                self.assertFalse(expired_file.exists())
                self.assertTrue(fresh_file.exists())


class CollectionCuratorNoteLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="c0_col_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="C0 Col Group", is_public=False, is_active=True)
        GroupMembership.objects.create(group=self.group, user=self.user, role=GroupMembership.Role.MANAGER)
        self.group.members.add(self.user)
        self.group.managers.add(self.user)

        self.material = Material.objects.create(title="C0 Col Material", uploaded_by=self.user)
        self.material.groups.add(self.group)
        self.collection = MaterialCollection.objects.create(
            name="C0 Collection",
            created_by=self.user,
        )
        self.collection.groups.add(self.group)
        _, self.write_raw = PersonalAccessToken.create_token(user=self.user, name="C0ColPAT", scopes=["read", "write"])

    def test_curator_note_1000_char_limit_across_model_service_web_and_api(self):
        self.assertEqual(COLLECTION_CURATOR_NOTE_MAX_LENGTH, 1000)
        self.assertEqual(CollectionItem._meta.get_field("curator_note").max_length, 1000)

        note_1000 = "N" * 1000
        note_1001 = "N" * 1001

        # Service layer accepts 1000 and rejects 1001
        item = upsert_collection_item(self.collection, self.material, added_by=self.user, curator_note=note_1000)
        self.assertEqual(len(item.curator_note), 1000)
        with self.assertRaises(BulkOrganizeValidationError):
            upsert_collection_item(self.collection, self.material, added_by=self.user, curator_note=note_1001)

        # Web views preserve full 1000 chars (not truncated at 300)
        self.client.force_login(self.user)
        web_col_resp = self.client.post(
            reverse("collection_detail", args=[self.collection.pk]),
            {
                "action": "update_item",
                "material_id": str(self.material.pk),
                "curator_note": note_1001,
            },
        )
        self.assertEqual(web_col_resp.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(len(item.curator_note), 1000)

        mat_note = "M" * 950
        web_mat_resp = self.client.post(
            reverse("material_add_to_collection", args=[self.material.pk]),
            {
                "collection_id": str(self.collection.pk),
                "curator_note": mat_note,
            },
        )
        self.assertEqual(web_mat_resp.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.curator_note, mat_note)

        # API accepts 1000 and rejects 1001 with 400 VALIDATION_ERROR
        api_items_url = reverse("agent_api:collection_items", args=[self.collection.pk])
        ok_api = self.client.post(
            api_items_url,
            data=json.dumps({"material_id": self.material.pk, "curator_note": note_1000}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.write_raw}",
        )
        self.assertIn(ok_api.status_code, (200, 201))
        item.refresh_from_db()
        self.assertEqual(len(item.curator_note), 1000)

        bad_api = self.client.post(
            api_items_url,
            data=json.dumps({"material_id": self.material.pk, "curator_note": note_1001}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.write_raw}",
        )
        self.assertEqual(bad_api.status_code, 400)
        self.assertEqual(bad_api.json()["error"]["code"], "VALIDATION_ERROR")


class SavedFilterParityAndRoundtripTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="c0_filter_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)

    def test_saved_filter_keys_exact_js_vs_python_parity(self):
        js_text = (REPO_ROOT / "library/static/library/js/search-filters.js").read_text(encoding="utf-8")
        match = re.search(r"const\s+SAVED_FILTER_KEYS\s*=\s*(\[[^\]]+\])\s*;", js_text, re.DOTALL)
        self.assertIsNotNone(match, "Could not locate SAVED_FILTER_KEYS array in search-filters.js")
        array_json = re.sub(r",\s*\]", "]", match.group(1))
        js_keys = tuple(json.loads(array_json))
        self.assertEqual(js_keys, SAVED_FILTER_KEYS)

    def test_saved_filter_roundtrip_preserves_new_filter_and_facet_keys(self):
        self.client.force_login(self.user)
        query_pairs = (
            "q=tactile&lifecycle_status=approved&cas_partition=Q1&ccf_rank=A"
            "&legal_status=granted&project_stage=ongoing&degree_level=phd&semester=2025-spring"
            "&recursive=1&starred=1&has_file=1&status=ready&type=pdf&tags=robotics,tactile&view=cards"
        )
        save_resp = self.client.post(
            reverse("saved_filters"),
            data=json.dumps({"name": "C0 Full Preset", "query_string": query_pairs}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(save_resp.status_code, 201)
        payload = save_resp.json()["filter"]
        expected = {
            "q": "tactile",
            "lifecycle_status": "approved",
            "cas_partition": "Q1",
            "ccf_rank": "A",
            "legal_status": "granted",
            "project_stage": "ongoing",
            "degree_level": "phd",
            "semester": "2025-spring",
            "recursive": "1",
            "starred": "1",
            "has_file": "1",
            "status": "ready",
            "type": "pdf",
            "tags": "robotics,tactile",
            "view": "cards",
        }
        for key, val in expected.items():
            self.assertEqual(payload["query_params"].get(key), val, key)

        sf = SavedFilter.objects.get(pk=payload["id"])
        self.assertEqual(sf.query_params, payload["query_params"])

        list_resp = self.client.get(reverse("saved_filters"), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(list_resp.status_code, 200)
        listed = list_resp.json()["filters"]
        self.assertEqual(listed[0]["query_params"], payload["query_params"])


class AcademicCitationAndBibImportBackfillTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="c0_bib_user", password="Password123!")
        UserAccountState.objects.create(user=self.user, must_change_password=False)
        self.group = ArchiveGroup.objects.create(name="C0 Bib Group", is_public=False, is_active=True)
        GroupMembership.objects.create(group=self.group, user=self.user, role=GroupMembership.Role.MANAGER)
        self.group.members.add(self.user)
        self.group.managers.add(self.user)

    def test_bibliography_and_gbt7714_and_apa_citations(self):
        # 1. @inproceedings with >3 English authors (should use "et al." in GB/T 7714 and APA initials)
        conf_mat = Material.objects.create(
            title="Visuo-Tactile Manipulation",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.user,
        )
        PublicationMetadata.objects.create(
            material=conf_mat,
            entry_type="inproceedings",
            citation_key="peng2025visuo",
            authors="Chaoda Peng and Erik D. Goodman and Guido van Rossum and Ada Lovelace",
            booktitle="Proceedings of ICRA 2025",
            publisher="IEEE",
            publication_year=2025,
            pages="100--108",
            doi="10.1109/ICRA.2025.001",
        )
        bib_conf = exports.bibliography(conf_mat)
        self.assertTrue(bib_conf.startswith("@inproceedings{peng2025visuo,"))
        self.assertIn("booktitle = {Proceedings of ICRA 2025}", bib_conf)
        self.assertIn("publisher = {IEEE}", bib_conf)

        gbt_conf = exports.format_citation_gbt7714(conf_mat)
        self.assertIn("[C].", gbt_conf)
        self.assertIn(", et al.", gbt_conf)
        self.assertNotIn(", 等", gbt_conf)
        self.assertIn("Proceedings of ICRA 2025", gbt_conf)

        apa_conf = exports.format_citation_apa(conf_mat)
        self.assertIn("Peng, C.", apa_conf)
        self.assertIn("Goodman, E. D.", apa_conf)
        self.assertIn("van Rossum, G.", apa_conf)
        self.assertIn("& Lovelace, A.", apa_conf)

        # 2. @phdthesis
        thesis_mat = Material.objects.create(
            title="机器人触觉感知研究",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.user,
        )
        PublicationMetadata.objects.create(
            material=thesis_mat,
            entry_type="phdthesis",
            citation_key="zhang2024tactile",
            authors="张伟, 李敏, 王强, 赵敏",
            publisher="清华大学",
            publication_year=2024,
        )
        bib_thesis = exports.bibliography(thesis_mat)
        self.assertTrue(bib_thesis.startswith("@phdthesis{zhang2024tactile,"))
        self.assertIn("school = {清华大学}", bib_thesis)
        gbt_thesis = exports.format_citation_gbt7714(thesis_mat)
        self.assertIn("[D].", gbt_thesis)
        self.assertIn(", 等.", gbt_thesis)

        # 3. @article
        art_mat = Material.objects.create(
            title="Soft Robotics Survey",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.user,
        )
        PublicationMetadata.objects.create(
            material=art_mat,
            entry_type="article",
            citation_key="smith2023soft",
            authors="Alice Smith",
            journal_name="IEEE Transactions on Robotics",
            publication_year=2023,
            volume="39",
            issue="2",
            pages="12-20",
        )
        bib_art = exports.bibliography(art_mat)
        self.assertTrue(bib_art.startswith("@article{smith2023soft,"))
        self.assertIn("journal = {IEEE Transactions on Robotics}", bib_art)
        self.assertIn("[J].", exports.format_citation_gbt7714(art_mat))
        self.assertIn("Smith, A. (2023).", exports.format_citation_apa(art_mat))

    def test_bib_import_backfills_description_tags_and_publication_fields(self):
        bibtex_raw = (
            "@inproceedings{peng2026tactile,\n"
            "  title = {Dexterous Tactile Policy},\n"
            "  author = {Chaoda Peng and Ada Lovelace},\n"
            "  booktitle = {CoRL 2026},\n"
            "  publisher = {PMLR},\n"
            "  year = {2026},\n"
            "  abstract = {We propose a tactile control policy.},\n"
            "  keywords = {tactile, robotics, CoRL}\n"
            "}"
        )
        self.client.force_login(self.user)
        with override_settings(MEILI_ENABLED=False):
            resp = self.client.post(
                reverse("publications_import_bib"),
                {
                    "step": "confirm",
                    "groups": [str(self.group.pk)],
                    "entry_indices": ["0"],
                    "selected_entries": ["0"],
                    "entry_0_title": "Dexterous Tactile Policy",
                    "entry_0_authors": "Chaoda Peng and Ada Lovelace",
                    "entry_0_journal_name": "CoRL 2026",
                    "entry_0_publication_year": "2026",
                    "entry_0_bibtex_raw": bibtex_raw,
                },
            )
        self.assertEqual(resp.status_code, 302)
        mat = Material.objects.get(title="Dexterous Tactile Policy")
        self.assertEqual(mat.description, "We propose a tactile control policy.")
        self.assertIn("tactile", mat.tags)
        self.assertIn("robotics", mat.tags)
        pub = mat.publication
        self.assertEqual(pub.entry_type, "inproceedings")
        self.assertEqual(pub.citation_key, "peng2026tactile")
        self.assertEqual(pub.booktitle, "CoRL 2026")
        self.assertEqual(pub.publisher, "PMLR")
