import datetime
import hashlib
import hmac
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.api.openapi import build_openapi_schema
from library.models import (
    ArchiveGroup,
    CollectionItem,
    Folder,
    FolderTemplate,
    GroupMembership,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialCollection,
    MaterialRelation,
    MaterialTextChunk,
    MaterialVersion,
    Notification,
    NotificationWebhook,
    PersonalAccessToken,
    SearchSynonym,
)
from library.services import folders as folder_service
from library.services import graph as graph_service
from library.services import material_ops
from library.services import notifications as notif_service
from library.services import uploads as uploads_service
from library.services.search import hybrid as hybrid_search
from library.services.search import lexical as lexical_search
from library.services.search import passages as passage_search

User = get_user_model()

_MCP_SPEC = importlib.util.spec_from_file_location(
    "teaminfo_skill_mcp",
    Path(__file__).resolve().parents[2] / "skills" / "teaminfo-library" / "scripts" / "teaminfo_mcp.py",
)
skill_mcp = importlib.util.module_from_spec(_MCP_SPEC)
assert _MCP_SPEC is not None and _MCP_SPEC.loader is not None
_MCP_SPEC.loader.exec_module(skill_mcp)


class TrackC3BaseMixin:
    def _setup_c3_fixtures(self):
        cache.clear()
        self.admin = User.objects.create_user(
            username="c3_admin", password="pass-c3-user", is_staff=True, email="admin@example.com"
        )
        self.manager = User.objects.create_user(username="c3_mgr", password="pass-c3-user", email="mgr@example.com")
        self.reviewer = User.objects.create_user(username="c3_rev", password="pass-c3-user", email="rev@example.com")
        self.member = User.objects.create_user(username="c3_mem", password="pass-c3-user", email="mem@example.com")
        self.outsider = User.objects.create_user(username="c3_out", password="pass-c3-user", email="out@example.com")

        self.group_a = ArchiveGroup.objects.create(name="GroupA_C3", is_public=False)
        self.group_b = ArchiveGroup.objects.create(name="GroupB_C3", is_public=False)
        GroupMembership.objects.create(user=self.manager, group=self.group_a, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=self.reviewer, group=self.group_a, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(user=self.member, group=self.group_a, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.outsider, group=self.group_b, role=GroupMembership.Role.MANAGER)

        self.folder_a = Folder.objects.create(group=self.group_a, name="RootA", created_by=self.manager)
        self.folder_b = Folder.objects.create(group=self.group_b, name="RootB", created_by=self.outsider)
        self.category = MaterialCategory.objects.create(name="Papers", sort_order=1)

        _, self.mgr_token = PersonalAccessToken.create_token(
            user=self.manager, name="c3-mgr-pat", scopes=["read", "write", "delete"]
        )
        _, self.rev_token = PersonalAccessToken.create_token(
            user=self.reviewer, name="c3-rev-pat", scopes=["read", "write"]
        )
        _, self.out_token = PersonalAccessToken.create_token(
            user=self.outsider, name="c3-out-pat", scopes=["read", "write"]
        )

    def _create_material(
        self,
        *,
        user,
        group,
        folder=None,
        title="Material",
        filename="doc.txt",
        content=b"sample body text",
        record_type=Material.RecordType.MATERIAL,
        tags="",
        lifecycle_status=Material.LifecycleStatus.APPROVED,
    ) -> tuple[Material, MaterialVersion]:
        mat = Material.objects.create(
            title=title,
            folder=folder,
            category=self.category,
            tags=tags,
            record_type=record_type,
            lifecycle_status=lifecycle_status,
            uploaded_by=user,
        )
        mat.groups.add(group)
        uploaded = SimpleUploadedFile(filename, content, content_type="text/plain")
        ver = uploads_service.create_version(material=mat, uploaded_file=uploaded, user=user, version_number=1)
        ver.extracted_text = content.decode("utf-8", errors="replace")
        ver.status = MaterialVersion.Status.READY
        ver.save(update_fields=["extracted_text", "status"])
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver


class TestC3NotificationsWebhooksAndWorkbench(TrackC3BaseMixin, TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name)
        self._override.enable()
        self._setup_c3_fixtures()

    def tearDown(self):
        self._override.disable()
        self._tmpdir.cleanup()

    def test_all_six_notification_triggers_acl_revocation_and_mark_read(self):
        mat, ver = self._create_material(
            user=self.member,
            group=self.group_a,
            folder=self.folder_a,
            title="Neural Compression Report",
            content=b"Quantization details",
            lifecycle_status=Material.LifecycleStatus.DRAFT,
        )

        # 1 & 2. @mention + annotation reply
        self.client.force_login(self.manager)
        ann_resp = self.client.post(
            reverse("material_annotation_create", args=[mat.pk]),
            {"version_id": ver.pk, "body": f"Please inspect @{self.reviewer.username} and @{self.outsider.username}"},
        )
        self.assertEqual(ann_resp.status_code, 302)
        self.assertTrue(
            Notification.objects.filter(recipient=self.reviewer, kind=Notification.Kind.MENTION, material=mat).exists()
        )
        # Outsider has no access to group_a -> must NOT receive mention notification
        self.assertFalse(Notification.objects.filter(recipient=self.outsider, material=mat).exists())

        parent_ann = MaterialAnnotation.objects.filter(material=mat).first()
        self.client.force_login(self.reviewer)
        self.client.post(
            reverse("material_annotation_create", args=[mat.pk]),
            {"version_id": ver.pk, "parent_id": parent_ann.pk, "body": "Reviewed reply!"},
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.manager, kind=Notification.Kind.ANNOTATION_REPLY, material=mat
            ).exists()
        )

        # 3. Review assigned
        self.client.force_login(self.manager)
        self.client.post(
            reverse("material_detail", args=[mat.pk]),
            {
                "action": "review_metadata",
                "assigned_reviewer": str(self.reviewer.pk),
                "due_date": (timezone.localdate() + datetime.timedelta(days=3)).isoformat(),
                "due_note": "Check tables",
            },
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.reviewer, kind=Notification.Kind.REVIEW_ASSIGNED, material=mat
            ).exists()
        )

        # 4. Lifecycle change
        material_ops.transition_material_lifecycle(self.manager, mat, Material.LifecycleStatus.IN_REVIEW)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.member, kind=Notification.Kind.LIFECYCLE_CHANGED, material=mat
            ).exists()
        )

        # 5. Ownership transfer
        material_ops.batch_transfer_material_ownership(self.manager, self.group_a, self.member, self.reviewer)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.reviewer, kind=Notification.Kind.OWNERSHIP_TRANSFERRED, group=self.group_a
            ).exists()
        )

        # 6. Processing failed
        mat.refresh_from_db()
        notif_service.notify_processing_failed(mat, ver, "Corrupt file")
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.reviewer, kind=Notification.Kind.PROCESSING_FAILED, material=mat
            ).exists()
        )

        # Reviewer lists & marks read via API and Web
        api_list = self.client.get(
            reverse("agent_api:notifications_list"),
            HTTP_AUTHORIZATION=f"Bearer {self.rev_token}",
        )
        self.assertEqual(api_list.status_code, 200)
        rev_items = api_list.json()["items"]
        self.assertGreaterEqual(len(rev_items), 2)
        first_id = rev_items[0]["id"]

        mark_one = self.client.post(
            reverse("agent_api:notification_mark_read", args=[first_id]),
            HTTP_AUTHORIZATION=f"Bearer {self.rev_token}",
        )
        self.assertEqual(mark_one.status_code, 200)
        self.assertTrue(mark_one.json()["notification"]["is_read"])

        # Post-revocation ACL concealment & 404
        GroupMembership.objects.filter(user=self.reviewer, group=self.group_a).delete()
        self.assertEqual(notif_service.accessible_notifications(self.reviewer).filter(material=mat).count(), 0)
        revoked_mark = self.client.post(
            reverse("agent_api:notification_mark_read", args=[first_id]),
            HTTP_AUTHORIZATION=f"Bearer {self.rev_token}",
        )
        self.assertEqual(revoked_mark.status_code, 404)

        self.client.force_login(self.reviewer)
        self.assertEqual(self.client.post(reverse("notification_mark_read", args=[first_id])).status_code, 404)

        # Manager mark-all-read via Web
        self.client.force_login(self.manager)
        read_all_resp = self.client.post(reverse("notification_mark_all_read"))
        self.assertEqual(read_all_resp.status_code, 302)
        self.assertEqual(notif_service.unread_notification_count(self.manager), 0)

    def test_webhook_ssrf_providers_hmac_and_email_rq_retry_fallback(self):
        # SSRF blocks
        for bad_url in (
            "http://127.0.0.1:8000/hook",
            "https://localhost/hook",
            "http://169.254.169.254/latest/meta-data/",
            "https://10.0.0.5/hook",
            "https://internal-service/hook",
            "ftp://example.com/hook",
        ):
            with self.assertRaises(notif_service.WebhookSSRFError):
                notif_service.validate_webhook_url(bad_url)

        mat, _ = self._create_material(
            user=self.manager, group=self.group_a, folder=self.folder_a, title="Webhook Test"
        )
        notif = notif_service.create_notification(
            recipient=self.reviewer,
            actor=self.manager,
            material=mat,
            kind=Notification.Kind.REVIEW_ASSIGNED,
            title="Review Needed",
            body="Please check",
            link_url=f"/materials/{mat.pk}/",
        )

        # 4 provider payload formats
        for provider, expected_key in (
            (NotificationWebhook.Provider.GENERIC_JSON, "event"),
            (NotificationWebhook.Provider.WECOM, "markdown"),
            (NotificationWebhook.Provider.FEISHU, "msg_type"),
            (NotificationWebhook.Provider.DINGTALK, "markdown"),
        ):
            wh = NotificationWebhook(
                name=f"wh-{provider}", provider=provider, url="https://93.184.216.34/hook", secret="sec123"
            )
            payload = notif_service.format_webhook_payload(wh, notif)
            self.assertIn(expected_key, payload)

        # HMAC signature verification & requests.post dispatch + SMTP email dispatch
        NotificationWebhook.objects.create(
            name="Live Signed",
            provider=NotificationWebhook.Provider.GENERIC_JSON,
            url="https://93.184.216.34/hook",
            secret="top-secret-hmac",
            group=self.group_a,
            created_by=self.manager,
        )
        with (
            override_settings(NOTIFICATION_WEBHOOK_ENABLED=True, NOTIFICATION_EMAIL_ENABLED=True),
            mock.patch("library.services.notifications.requests.post") as m_post,
            mock.patch("library.services.notifications.send_mail", return_value=1) as m_mail,
        ):
            m_post.return_value = mock.Mock(raise_for_status=mock.Mock())
            res = notif_service.dispatch_notification_task(notif.pk)
            self.assertEqual(res["dispatched"], 1)
            self.assertTrue(res["email_sent"])
            m_post.assert_called_once()
            sent_data = m_post.call_args.kwargs["data"]
            sent_sig = m_post.call_args.kwargs["headers"]["X-TeamInfo-Signature"]
            expected_sig = "sha256=" + hmac.new(b"top-secret-hmac", sent_data, hashlib.sha256).hexdigest()
            self.assertEqual(sent_sig, expected_sig)
            m_mail.assert_called_once()

        # Async RQ enqueue passes Retry(max=3, interval=[10, 60, 300]) via notifications queue
        mock_notif_q = mock.MagicMock()
        with (
            override_settings(NOTIFICATION_WEBHOOK_ENABLED=True, DEV_SYNC_FILE_PROCESSING=False),
            mock.patch("django_rq.get_queue", return_value=mock_notif_q) as m_get_q,
        ):
            notif_service.enqueue_notification_dispatch(notif.pk)
            m_get_q.assert_called_once_with("notifications")
            mock_notif_q.enqueue.assert_called_once()
            retry_obj = mock_notif_q.enqueue.call_args.kwargs["retry"]
            self.assertEqual(retry_obj.max, 3)
            self.assertEqual(retry_obj.intervals, [10, 60, 300])

    def test_workbench_aggregation_and_pat_panel_last_used_ip_and_expiring_warning(self):
        due_soon = timezone.localdate() + datetime.timedelta(days=5)
        mat_rev, _ = self._create_material(
            user=self.member,
            group=self.group_a,
            folder=self.folder_a,
            title="Pending My Review",
            lifecycle_status=Material.LifecycleStatus.IN_REVIEW,
        )
        mat_rev.assigned_reviewer = self.reviewer
        mat_rev.due_date = due_soon
        mat_rev.due_note = "Check equations"
        mat_rev.save(update_fields=["assigned_reviewer", "due_date", "due_note"])

        mat_draft, _ = self._create_material(
            user=self.reviewer,
            group=self.group_a,
            folder=self.folder_a,
            title="My Draft Paper",
            lifecycle_status=Material.LifecycleStatus.DRAFT,
        )

        # Expiring PAT + last_used_ip
        exp_tok, _ = PersonalAccessToken.create_token(
            user=self.reviewer,
            name="expiring-soon-pat",
            scopes=["read"],
            expires_at=timezone.now() + datetime.timedelta(days=3),
        )
        exp_tok.last_used_at = timezone.now()
        exp_tok.last_used_ip = "203.0.113.42"
        exp_tok.save(update_fields=["last_used_at", "last_used_ip"])

        self.client.force_login(self.reviewer)
        wb_resp = self.client.get(reverse("workbench"))
        self.assertEqual(wb_resp.status_code, 200)
        self.assertContains(wb_resp, "Pending My Review")
        self.assertContains(wb_resp, "My Draft Paper")
        self.assertContains(wb_resp, "expiring-soon-pat")

        skill_resp = self.client.get(reverse("agent_skill"))
        self.assertEqual(skill_resp.status_code, 200)
        self.assertContains(skill_resp, "203.0.113.42")
        self.assertContains(skill_resp, "即将过期")


class TestC3WorkflowsTemplatesAndSearch(TrackC3BaseMixin, TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name, MEILI_ENABLED=False)
        self._override.enable()
        self._setup_c3_fixtures()

    def tearDown(self):
        self._override.disable()
        self._tmpdir.cleanup()

    def test_group_default_lifecycle_review_bulk_lifecycle_and_template_deliverables(self):
        # ArchiveGroup.default_lifecycle_status applied on upload
        self.group_a.default_lifecycle_status = Material.LifecycleStatus.DRAFT
        self.group_a.save(update_fields=["default_lifecycle_status"])

        self.client.force_login(self.member)
        up_file = SimpleUploadedFile("auto_draft.txt", b"Draft upload body", content_type="text/plain")
        up_resp = self.client.post(
            reverse("upload"),
            {
                "groups": [str(self.group_a.pk)],
                "folder": str(self.folder_a.pk),
                "record_type": Material.RecordType.MATERIAL,
                "files": [up_file],
            },
        )
        self.assertEqual(up_resp.status_code, 302)
        uploaded_mat = Material.objects.get(title="auto_draft")
        self.assertEqual(uploaded_mat.lifecycle_status, Material.LifecycleStatus.DRAFT)

        # Reviewer metadata via API + 409 lock + transitions in_review -> approved/final/draft
        detail = self.client.get(
            reverse("agent_api:material_detail", args=[uploaded_mat.pk]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        ).json()
        stale_rev = self.client.post(
            reverse("agent_api:material_review", args=[uploaded_mat.pk]),
            data=json.dumps({"expected_updated_at": "1999-01-01T00:00:00Z", "due_note": "stale"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(stale_rev.status_code, 409)

        due_day = (timezone.localdate() + datetime.timedelta(days=7)).isoformat()
        ok_rev = self.client.post(
            reverse("agent_api:material_review", args=[uploaded_mat.pk]),
            data=json.dumps(
                {
                    "expected_updated_at": detail["version_token"],
                    "assigned_reviewer": self.reviewer.pk,
                    "due_date": due_day,
                    "due_note": "Final check",
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(ok_rev.status_code, 200)
        uploaded_mat.refresh_from_db()
        self.assertEqual(uploaded_mat.assigned_reviewer_id, self.reviewer.pk)
        self.assertEqual(uploaded_mat.due_note, "Final check")

        for nxt in (
            Material.LifecycleStatus.IN_REVIEW,
            Material.LifecycleStatus.APPROVED,
            Material.LifecycleStatus.FINAL,
            Material.LifecycleStatus.DRAFT,
        ):
            material_ops.transition_material_lifecycle(self.manager, uploaded_mat, nxt)
            uploaded_mat.refresh_from_db()
            self.assertEqual(uploaded_mat.lifecycle_status, nxt)

        # Bulk lifecycle update via Web + API
        mat2, _ = self._create_material(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Bulk Lifecycle Item",
            lifecycle_status=Material.LifecycleStatus.DRAFT,
        )
        self.client.force_login(self.manager)
        bulk_web = self.client.post(
            reverse("bulk_materials"),
            {
                "action": "lifecycle",
                "target": Material.LifecycleStatus.APPROVED,
                "confirmed": "yes",
                "materials": [str(uploaded_mat.pk), str(mat2.pk)],
            },
        )
        self.assertEqual(bulk_web.status_code, 302)
        uploaded_mat.refresh_from_db()
        mat2.refresh_from_db()
        self.assertEqual(uploaded_mat.lifecycle_status, Material.LifecycleStatus.APPROVED)
        self.assertEqual(mat2.lifecycle_status, Material.LifecycleStatus.APPROVED)

        bulk_api = self.client.post(
            reverse("agent_api:materials_bulk_lifecycle"),
            data=json.dumps(
                {
                    "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                    "material_ids": [uploaded_mat.pk, mat2.pk],
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(bulk_api.status_code, 200)
        mat2.refresh_from_db()
        self.assertEqual(mat2.lifecycle_status, Material.LifecycleStatus.IN_REVIEW)

        # FolderTemplate required deliverables progress + SET_NULL safety on template deletion
        tpl = FolderTemplate.objects.create(
            name="Deliverables Spec",
            group=self.group_a,
            structure_json=[
                {"name": "01_Spec", "required": True},
                {"name": "02_Dataset", "required": True},
                {"name": "03_Optional", "required": False},
            ],
            created_by=self.manager,
        )
        res = folder_service.apply_folder_template(self.manager, self.group_a, tpl)
        self.assertGreaterEqual(res["created_count"], 3)
        spec_folder = Folder.objects.get(group=self.group_a, parent__isnull=True, name="01_Spec")
        self._create_material(user=self.manager, group=self.group_a, folder=spec_folder, title="Delivered Spec")

        checklist = folder_service.compute_deliverable_checklist(self.manager, self.group_a)
        self.assertEqual(checklist["total_required"], 2)
        self.assertEqual(checklist["completed_required"], 1)
        self.assertEqual(checklist["percent"], 50)

        browse_resp = self.client.get(reverse("folder_root", args=[self.group_a.pk]))
        self.assertContains(browse_resp, "deliverable-checklist-bar")

        tpl_pk = tpl.pk
        tpl.delete()
        spec_folder.refresh_from_db()
        self.assertIsNone(spec_folder.template_id)
        self.assertFalse(FolderTemplate.objects.filter(pk=tpl_pk).exists())

    def test_synonyms_hybrid_fallback_similar_picker_passages_and_relation_graph_acl(self):
        # 1. /manage/synonyms/ (staff-only) + SQL synonym expansion + configure_search
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse("manage_synonyms")).status_code, 404)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("manage_synonyms")).status_code, 404)

        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(reverse("manage_synonyms"), {"action": "seed"}).status_code, 302)
        self.assertTrue(SearchSynonym.objects.filter(term="注意力机制").exists())

        save_syn = self.client.post(
            reverse("manage_synonyms"),
            {"action": "save", "term": "量子计算", "synonyms": "quantum computing, qc", "is_active": "1"},
        )
        self.assertEqual(save_syn.status_code, 302)
        self.assertTrue(SearchSynonym.objects.filter(term="量子计算").exists())
        self.client.force_login(self.manager)

        mat_qc, _ = self._create_material(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Quantum Computing Survey",
            content=b"Quantum computing hardware overview",
            tags="quantum",
        )
        mat_secret, _ = self._create_material(
            user=self.outsider,
            group=self.group_b,
            folder=self.folder_b,
            title="Quantum Computing Secret",
            content=b"Private group B quantum computing",
        )

        # SQL fallback search expands "量子计算" -> "quantum computing" while concealing Group B
        results = list(lexical_search.search_materials(self.manager, "量子计算"))
        self.assertIn(mat_qc, results)
        self.assertNotIn(mat_secret, results)

        with (
            mock.patch("library.management.commands.configure_search.ensure_index") as m_ens,
            mock.patch("library.management.commands.configure_search.update_index_settings", return_value=42) as m_upd,
            mock.patch("library.management.commands.configure_search._wait_for_task") as m_wait,
        ):
            out = io.StringIO()
            call_command("configure_search", stdout=out)
            m_ens.assert_called_once()
            m_upd.assert_called_once()
            m_wait.assert_called_once_with(42)
            self.assertIn("搜索索引已配置", out.getvalue())

        # 2. Hybrid semantic search & graceful timeout fallback
        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_DIMENSIONS=4,
            ),
            mock.patch("library.services.search.hybrid.urllib.request.urlopen", side_effect=TimeoutError("timed out")),
        ):
            self.assertIsNone(hybrid_search.fetch_embedding("quantum query"))
            self.assertEqual(hybrid_search.build_hybrid_search_params("quantum query"), {})

        # 3. Similar materials ACL
        mat_rel, _ = self._create_material(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Quantum Hardware Notes",
            content=b"Quantum hardware qubits overview",
            tags="quantum",
        )
        sim_resp = self.client.get(
            reverse("agent_api:material_similar", args=[mat_qc.pk]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(sim_resp.status_code, 200)
        sim_ids = [item["id"] for item in sim_resp.json()["items"]]
        self.assertIn(mat_rel.pk, sim_ids)
        self.assertNotIn(mat_secret.pk, sim_ids)

        # 4. Collection candidate picker (web + API + no-JS fallback)
        col = MaterialCollection.objects.create(name="C3 Reading", created_by=self.manager)
        col.groups.add(self.group_a)
        CollectionItem.objects.create(collection=col, material=mat_qc, added_by=self.manager)

        cand_api = self.client.get(
            reverse("agent_api:collection_candidate_materials", args=[col.pk]) + "?q=Hardware",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(cand_api.status_code, 200)
        cand_ids = [item["id"] for item in cand_api.json()["items"]]
        self.assertIn(mat_rel.pk, cand_ids)
        self.assertNotIn(mat_qc.pk, cand_ids)
        self.assertNotIn(mat_secret.pk, cand_ids)

        col_html = self.client.get(reverse("collection_detail", args=[col.pk]))
        self.assertContains(col_html, "data-collection-fallback-form")

        # 5. MaterialTextChunk page_number/char_start/char_end & /api/v1/search/passages/ + MCP spec
        p_mat, p_ver = self._create_material(
            user=self.manager,
            group=self.group_a,
            folder=self.folder_a,
            title="Paged Paper",
            content=b"Page one intro.\fPage two unique marker zeta991.\fPage three outro.",
        )
        passage_search.sync_version_text_chunks(p_ver)
        chunks = list(MaterialTextChunk.objects.filter(version=p_ver).order_by("seq"))
        self.assertTrue(
            any(c.page_number is not None and c.char_start is not None and c.char_end is not None for c in chunks)
        )

        passages_resp = self.client.get(
            reverse("agent_api:search_passages") + "?q=zeta991",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(passages_resp.status_code, 200)
        p_items = passages_resp.json()["items"]
        self.assertEqual(len(p_items), 1)
        self.assertEqual(p_items[0]["material_id"], p_mat.pk)
        self.assertIn("zeta991", p_items[0]["snippet"])

        # Outsider sees 0 passages from Group A
        out_passages = self.client.get(
            reverse("agent_api:search_passages") + "?q=zeta991",
            HTTP_AUTHORIZATION=f"Bearer {self.out_token}",
        )
        self.assertEqual(out_passages.status_code, 200)
        self.assertEqual(out_passages.json()["items"], [])

        # MCP & OpenAPI include passage search
        self.assertIn("teaminfo_search_passages", skill_mcp.TOOL_SPECS)
        self.assertIn("/api/v1/search/passages/", build_openapi_schema()["paths"])

        # 6. MaterialRelation (cites/extends/rebuttal/supersedes) + 1-2 hop SVG relation graph ACL concealment
        MaterialRelation.objects.create(
            from_material=mat_qc,
            to_material=mat_rel,
            relation_type=MaterialRelation.RelationType.CITES,
            created_by=self.manager,
        )
        MaterialRelation.objects.create(
            from_material=mat_rel,
            to_material=p_mat,
            relation_type=MaterialRelation.RelationType.EXTENDS,
            created_by=self.manager,
        )
        MaterialRelation.objects.create(
            from_material=mat_rel,
            to_material=mat_secret,
            relation_type=MaterialRelation.RelationType.REBUTTAL,
            created_by=self.admin,
        )
        graph_2 = graph_service.build_material_relation_graph(mat_qc, self.manager, hops=2)
        node_ids = {n["id"] for n in graph_2["nodes"]}
        self.assertEqual(node_ids, {mat_qc.pk, mat_rel.pk, p_mat.pk})
        self.assertNotIn(mat_secret.pk, node_ids)

        graph_api = self.client.get(
            reverse("agent_api:material_graph", args=[mat_qc.pk]) + "?hops=2",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(graph_api.status_code, 200)
        self.assertNotIn(mat_secret.pk, {n["id"] for n in graph_api.json()["nodes"]})

        detail_graph = self.client.get(reverse("material_detail", args=[mat_qc.pk]) + "?graph_hops=2")
        self.assertContains(detail_graph, "relation-graph-svg")
        self.assertNotContains(detail_graph, "Quantum Computing Secret")


class C3CoverageExpansionTests(TrackC3BaseMixin, TestCase):
    def setUp(self):
        self._setup_c3_fixtures()

    def test_web_notifications_and_manage_webhooks_views(self):
        # Create unread notifications for member + unrelated admin notification
        n1 = Notification.objects.create(
            recipient=self.member,
            actor=self.manager,
            group=self.group_a,
            kind=Notification.Kind.MENTION,
            title="Web Notif 1",
            body="Body 1",
            link_url="/",
        )
        n2 = Notification.objects.create(
            recipient=self.member,
            actor=self.manager,
            group=self.group_a,
            kind=Notification.Kind.REVIEW_ASSIGNED,
            title="Web Notif 2",
            body="Body 2",
            link_url="/",
        )
        n_other = Notification.objects.create(
            recipient=self.admin,
            kind=Notification.Kind.MENTION,
            title="Other User Notif",
        )

        self.client.force_login(self.member)
        r_list = self.client.get(reverse("notifications") + "?unread=1")
        self.assertEqual(r_list.status_code, 200)
        self.assertContains(r_list, "Web Notif 1")

        # Non-manager blocked from /manage/webhooks/
        self.assertEqual(self.client.get(reverse("manage_webhooks")).status_code, 404)

        # Cannot mark someone else's notification read
        self.assertEqual(self.client.post(reverse("notification_mark_read", args=[n_other.pk])).status_code, 404)

        # Mark one via JSON AJAX, then mark remaining via HTML mark-all, then empty mark-all
        r_json = self.client.post(
            reverse("notification_mark_read", args=[n1.pk]),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(r_json.status_code, 200)
        self.assertTrue(r_json.json()["ok"])
        n1.refresh_from_db()
        self.assertTrue(n1.is_read)

        r_all = self.client.post(reverse("notification_mark_all_read"))
        self.assertEqual(r_all.status_code, 302)
        n2.refresh_from_db()
        self.assertTrue(n2.is_read)

        r_all_empty = self.client.post(reverse("notification_mark_all_read"))
        self.assertEqual(r_all_empty.status_code, 302)

        # Manager webhook CRUD + validation + SSRF rejection + toggle + delete
        self.client.force_login(self.manager)
        wh_url = reverse("manage_webhooks")
        self.assertEqual(self.client.get(wh_url + "?q=test").status_code, 200)

        # Validation errors: empty name, invalid provider, SSRF loopback IP, missing group for non-admin
        r_bad = self.client.post(
            wh_url,
            {
                "action": "create",
                "name": "",
                "provider": "invalid_provider",
                "url": "http://127.0.0.1/hook",
                "group_id": "",
            },
        )
        self.assertEqual(r_bad.status_code, 200)
        self.assertEqual(NotificationWebhook.objects.count(), 0)

        # Out-of-scope group -> 404
        r_foreign = self.client.post(
            wh_url,
            {
                "action": "create",
                "name": "Foreign Hook",
                "provider": NotificationWebhook.Provider.GENERIC_JSON,
                "url": "https://hooks.example.com/ok",
                "group_id": str(self.group_b.pk),
            },
        )
        self.assertEqual(r_foreign.status_code, 404)

        with override_settings(
            NOTIFICATION_WEBHOOK_ALLOW_PRIVATE_URLS=True,
            NOTIFICATION_WEBHOOK_STRICT_DNS=False,
        ):
            r_ok = self.client.post(
                wh_url,
                {
                    "action": "create",
                    "name": "Valid Hook",
                    "provider": NotificationWebhook.Provider.WECOM,
                    "url": "https://hooks.example.com/wecom",
                    "secret": "whsec_123",
                    "group_id": str(self.group_a.pk),
                    "event_types": [Notification.Kind.MENTION],
                    "is_active": "on",
                },
            )
            self.assertEqual(r_ok.status_code, 302)

        hook = NotificationWebhook.objects.get(name="Valid Hook")
        self.assertEqual(self.client.get(wh_url + "?q=Valid").status_code, 200)
        r_tog = self.client.post(wh_url, {"action": "toggle", "webhook_id": str(hook.pk)})
        self.assertEqual(r_tog.status_code, 302)
        hook.refresh_from_db()
        self.assertFalse(hook.is_active)

        r_del = self.client.post(wh_url, {"action": "delete", "webhook_id": str(hook.pk)})
        self.assertEqual(r_del.status_code, 302)
        self.assertFalse(NotificationWebhook.objects.filter(pk=hook.pk).exists())

    def test_notification_service_ssrf_providers_email_and_triggers(self):
        from django.core import mail

        mat = Material.objects.create(title="Notif Mat", uploaded_by=self.member, folder=self.folder_a)
        mat.groups.add(self.group_a)

        self.assertEqual(notif_service.parse_mentioned_usernames("@c3_mgr, @c3_mgr!"), ["c3_mgr"])
        self.assertEqual(notif_service.parse_mentioned_usernames(""), [])

        # All SSRF edge cases
        for bad in (
            "",
            "https://example.com/" + "a" * 500,
            "ftp://example.com/hook",
            "https://user:pass@example.com/hook",
            "https://localhost/hook",
            "https://svc.internal/hook",
            "https://127.0.0.1/hook",
            "https://[::ffff:127.0.0.1]/hook",
            "https://intranet/hook",
        ):
            with self.assertRaises(notif_service.WebhookSSRFError):
                notif_service.validate_webhook_url(bad, allow_private=False)

        with (
            override_settings(NOTIFICATION_WEBHOOK_STRICT_DNS=True),
            mock.patch("library.services.notifications.socket.getaddrinfo", side_effect=OSError("should not happen")),
        ):
            pass
        import socket as std_socket

        with (
            override_settings(NOTIFICATION_WEBHOOK_STRICT_DNS=True),
            mock.patch("library.services.notifications.socket.getaddrinfo", side_effect=std_socket.gaierror("nx")),
        ):
            with self.assertRaises(notif_service.WebhookSSRFError):
                notif_service.validate_webhook_url("https://nonexistent.example.com/hook", allow_private=False)

        with mock.patch(
            "library.services.notifications.socket.getaddrinfo",
            return_value=[(std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("10.0.0.8", 443))],
        ):
            with self.assertRaises(notif_service.WebhookSSRFError):
                notif_service.validate_webhook_url("https://rebind.example.com/hook", allow_private=False)

        # Trigger helpers + provider payloads + dispatch_notification_task (success, failure, email)
        mat.assigned_reviewer = self.manager
        mat.save(update_fields=["assigned_reviewer"])
        with self.captureOnCommitCallbacks(execute=True):
            n_rev = notif_service.notify_review_assigned(mat, self.manager, actor=self.admin)
            n_lc = notif_service.notify_lifecycle_changed(
                mat, Material.LifecycleStatus.DRAFT, Material.LifecycleStatus.IN_REVIEW, actor=self.admin
            )
            n_own = notif_service.notify_ownership_transferred(mat, self.member, self.manager, actor=self.admin)
            ver = MaterialVersion.objects.create(
                material=mat,
                version_number=1,
                original_name="f.txt",
                extension=".txt",
                file_size=1,
                sha256="f" * 64,
                created_by=self.member,
            )
            n_fail = notif_service.notify_processing_failed(mat, ver, "boom")
        self.assertIsNotNone(n_rev)
        self.assertTrue(n_lc)
        self.assertTrue(n_own)
        self.assertTrue(n_fail)

        sig = notif_service.compute_webhook_signature("sec", b"{}")
        self.assertTrue(sig.startswith("sha256="))

        for prov in (
            NotificationWebhook.Provider.WECOM,
            NotificationWebhook.Provider.FEISHU,
            NotificationWebhook.Provider.DINGTALK,
            NotificationWebhook.Provider.GENERIC_JSON,
        ):
            hk = NotificationWebhook(name=prov, provider=prov, url="https://example.com/hook", secret="sec")
            payload = notif_service.format_webhook_payload(hk, n_rev)
            self.assertIsInstance(payload, dict)

        hook_ok = NotificationWebhook.objects.create(
            name="Dispatch Hook",
            provider=NotificationWebhook.Provider.FEISHU,
            url="https://hooks.example.com/feishu",
            secret="s3cr3t",
            group=self.group_a,
            created_by=self.manager,
            is_active=True,
        )
        ok_resp = mock.MagicMock()
        ok_resp.raise_for_status.return_value = None
        with (
            override_settings(
                NOTIFICATION_WEBHOOK_ENABLED=True,
                NOTIFICATION_EMAIL_ENABLED=True,
                NOTIFICATION_WEBHOOK_ALLOW_PRIVATE_URLS=True,
                NOTIFICATION_WEBHOOK_STRICT_DNS=False,
            ),
            mock.patch("library.services.notifications.requests.post", return_value=ok_resp),
        ):
            res_ok = notif_service.dispatch_notification_task(n_rev.pk)
        self.assertEqual(res_ok["dispatched"], 1)
        self.assertTrue(res_ok["email_sent"])
        self.assertGreaterEqual(len(mail.outbox), 1)

        with (
            override_settings(
                NOTIFICATION_WEBHOOK_ENABLED=True,
                NOTIFICATION_WEBHOOK_ALLOW_PRIVATE_URLS=True,
                NOTIFICATION_WEBHOOK_STRICT_DNS=False,
            ),
            mock.patch("library.services.notifications.requests.post", side_effect=RuntimeError("conn err")),
        ):
            res_err = notif_service.dispatch_notification_task(n_rev.pk)
        self.assertEqual(res_err["errors"], 1)
        hook_ok.refresh_from_db()
        self.assertIn("RuntimeError", hook_ok.last_error)

        self.assertEqual(notif_service.dispatch_notification_task(999999)["skipped"], "not_found")

        # Async enqueue retry branch
        mock_notif_q2 = mock.MagicMock()
        with (
            override_settings(
                NOTIFICATION_WEBHOOK_ENABLED=True,
                DEV_SYNC_FILE_PROCESSING=False,
            ),
            mock.patch("django_rq.get_queue", return_value=mock_notif_q2) as mock_get_q2,
        ):
            notif_service.enqueue_notification_dispatch(n_rev.pk)
        mock_get_q2.assert_called_once_with("notifications")
        mock_notif_q2.enqueue.assert_called_once()

    def test_hybrid_semantic_search_all_formats_and_fallbacks(self):
        from urllib.error import URLError

        mat = Material.objects.create(
            title="Hybrid Mat",
            tags="llm, retrieval",
            description="Semantic indexing test",
            uploaded_by=self.manager,
            record_type=Material.RecordType.PUBLICATION,
        )
        from library.models import PublicationMetadata

        PublicationMetadata.objects.create(
            material=mat, authors="A. Turing", journal_name="Mind", publication_year=1950
        )
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name="p.pdf",
            extension=".pdf",
            extracted_text="Embedding body text",
            file_size=10,
            sha256="e" * 64,
            created_by=self.manager,
        )
        emb_text = hybrid_search.build_embedding_text_for_material(mat, ver)
        self.assertIn("A. Turing", emb_text)
        self.assertIn("Embedding body text", emb_text)

        self.assertEqual(hybrid_search._extract_vector_from_response({"data": [{"embedding": [0.1, 0.2]}]}), [0.1, 0.2])
        self.assertEqual(hybrid_search._extract_vector_from_response({"embedding": [1, 2]}), [1.0, 2.0])
        self.assertEqual(hybrid_search._extract_vector_from_response({"embeddings": [[0.5, 0.6]]}), [0.5, 0.6])
        self.assertEqual(hybrid_search._extract_vector_from_response([[0.3, 0.4]]), [0.3, 0.4])
        self.assertIsNone(hybrid_search._extract_vector_from_response({"embedding": [True, 1]}))
        self.assertIsNone(hybrid_search._extract_vector_from_response({"embedding": [float("nan")]}))
        self.assertIsNone(hybrid_search._extract_vector_from_response({}))

        class _EmbResp:
            def __init__(self, status: int, body: bytes):
                self.status = status
                self._body = body

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with override_settings(
            SEMANTIC_SEARCH_ENABLED=True,
            EMBEDDING_API_URL="http://ollama.local:11434/api/embeddings",
            EMBEDDING_DIMENSIONS=3,
            EMBEDDING_MODEL="nomic-embed-text",
            EMBEDDING_API_KEY="key1",
        ):
            cfg = hybrid_search.build_meili_embedders_config()
            self.assertEqual(cfg["default"]["dimensions"], 3)

            with mock.patch(
                "library.services.search.hybrid.urllib.request.urlopen",
                return_value=_EmbResp(200, json.dumps({"embedding": [0.1, 0.2, 0.3]}).encode()),
            ):
                params = hybrid_search.build_hybrid_search_params("query", semantic_ratio=0.7)
            self.assertEqual(params["hybrid"]["semanticRatio"], 0.7)

            # Dimension mismatch & HTTP >= 400 & URLError fallbacks
            with mock.patch(
                "library.services.search.hybrid.urllib.request.urlopen",
                return_value=_EmbResp(200, json.dumps({"embedding": [0.1, 0.2]}).encode()),
            ):
                self.assertEqual(hybrid_search.build_hybrid_search_params("query"), {})
            with mock.patch(
                "library.services.search.hybrid.urllib.request.urlopen",
                return_value=_EmbResp(500, b"{}"),
            ):
                self.assertIsNone(hybrid_search.fetch_embedding("query"))
            with mock.patch(
                "library.services.search.hybrid.urllib.request.urlopen",
                side_effect=URLError("offline"),
            ):
                self.assertIsNone(hybrid_search.fetch_embedding("query"))

    def test_agent_write_governance_groups_and_collections_api_paths(self):
        # Lock, lifecycle, adopt-metadata across record types, project memberships, collections CRUD
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.mgr_token}", "content_type": "application/json"}
        mat = Material.objects.create(
            title="paper.pdf",
            uploaded_by=self.manager,
            folder=self.folder_a,
            record_type=Material.RecordType.PUBLICATION,
        )
        mat.groups.add(self.group_a)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name="paper.pdf",
            extension=".pdf",
            file_size=100,
            sha256="d" * 64,
            status=MaterialVersion.Status.READY,
            suggested_metadata={
                "title": "Suggested Paper Title",
                "description": "Suggested abstract",
                "keywords": "ai, systems",
                "author": "Grace Hopper",
                "doi": "10.1000/c3cov",
                "arxiv_id": "2501.00001",
                "year": "2025",
            },
            created_by=self.manager,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])

        # Lock + unlock + bad lock value
        r_bad_lock = self.client.post(
            reverse("agent_api:material_lock", args=[mat.pk]),
            data=json.dumps({"is_locked": "not-bool"}),
            **headers,
        )
        self.assertEqual(r_bad_lock.status_code, 400)
        r_lock = self.client.post(
            reverse("agent_api:material_lock", args=[mat.pk]),
            data=json.dumps({"is_locked": True}),
            **headers,
        )
        self.assertEqual(r_lock.status_code, 200)
        self.assertTrue(r_lock.json()["is_locked"])
        r_unlock = self.client.post(
            reverse("agent_api:material_lock", args=[mat.pk]),
            data=json.dumps({"is_locked": False}),
            **headers,
        )
        self.assertEqual(r_unlock.status_code, 200)

        # Lifecycle transition + 409 conflict
        mat.refresh_from_db()
        r_lc = self.client.post(
            reverse("agent_api:material_lifecycle", args=[mat.pk]),
            data=json.dumps(
                {
                    "lifecycle_status": Material.LifecycleStatus.IN_REVIEW,
                    "expected_updated_at": mat.updated_at.isoformat(),
                }
            ),
            **headers,
        )
        self.assertEqual(r_lc.status_code, 200)
        r_lc_conflict = self.client.post(
            reverse("agent_api:material_lifecycle", args=[mat.pk]),
            data=json.dumps(
                {
                    "lifecycle_status": Material.LifecycleStatus.APPROVED,
                    "expected_updated_at": "2000-01-01T00:00:00+00:00",
                }
            ),
            **headers,
        )
        self.assertEqual(r_lc_conflict.status_code, 409)

        # Adopt metadata on PUBLICATION
        mat.refresh_from_db()
        r_adopt = self.client.post(
            reverse("agent_api:material_adopt_metadata", args=[mat.pk]),
            data=json.dumps(
                {
                    "mode": "selected",
                    "fields": ["title", "description", "keywords", "author", "doi", "arxiv_id", "year"],
                    "expected_updated_at": mat.updated_at.isoformat(),
                }
            ),
            **headers,
        )
        self.assertEqual(r_adopt.status_code, 200)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "Suggested Paper Title")
        self.assertEqual(mat.publication.doi, "10.1000/c3cov")

        # Project memberships list + upsert + delete + folder-templates
        r_mems = self.client.get(
            reverse("agent_api:project_memberships", args=[self.group_a.pk]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(r_mems.status_code, 200)
        r_ups = self.client.post(
            reverse("agent_api:project_memberships", args=[self.group_a.pk]),
            data=json.dumps({"username": self.member.username, "role": "editor"}),
            **headers,
        )
        self.assertEqual(r_ups.status_code, 200)
        r_del_mem = self.client.delete(
            reverse("agent_api:project_membership_detail", args=[self.group_a.pk, self.member.pk]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(r_del_mem.status_code, 200)

        r_tpl = self.client.post(
            reverse("agent_api:folder_templates"),
            data=json.dumps(
                {
                    "name": "API Template",
                    "group_id": self.group_a.pk,
                    "structure_json": [{"name": "Experiments", "children": ["Raw"]}],
                }
            ),
            **headers,
        )
        self.assertEqual(r_tpl.status_code, 201)

        # Collections CRUD + items + curator_note
        r_col = self.client.post(
            reverse("agent_api:collections_list"),
            data=json.dumps({"name": "API Col", "group_ids": [self.group_a.pk]}),
            **headers,
        )
        self.assertEqual(r_col.status_code, 201)
        col_id = r_col.json()["id"]
        r_add_item = self.client.post(
            reverse("agent_api:collection_items", args=[col_id]),
            data=json.dumps({"material_id": mat.pk, "curator_note": "Must read"}),
            **headers,
        )
        self.assertIn(r_add_item.status_code, (200, 201))
        r_patch_col = self.client.patch(
            reverse("agent_api:collection_detail", args=[col_id]),
            data=json.dumps({"name": "API Col Renamed", "description": "Updated"}),
            **headers,
        )
        self.assertEqual(r_patch_col.status_code, 200)
        r_del_item = self.client.delete(
            reverse("agent_api:collection_item_detail", args=[col_id, mat.pk]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(r_del_item.status_code, 200)
        r_del_col = self.client.delete(
            reverse("agent_api:collection_detail", args=[col_id]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(r_del_col.status_code, 200)

    def test_agent_api_review_bulk_lifecycle_relations_and_project_templates_transfer(self):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.mgr_token}", "content_type": "application/json"}
        mat1 = Material.objects.create(title="Rel One", uploaded_by=self.manager, folder=self.folder_a)
        mat1.groups.add(self.group_a)
        mat2 = Material.objects.create(title="Rel Two", uploaded_by=self.manager, folder=self.folder_a)
        mat2.groups.add(self.group_a)

        # Review assignment API (expects user ID; bad string -> 400)
        r_rev = self.client.post(
            reverse("agent_api:material_review", args=[mat1.pk]),
            data=json.dumps(
                {
                    "due_date": "2026-12-31",
                    "due_note": "Check tables",
                    "assigned_reviewer": self.member.pk,
                }
            ),
            **headers,
        )
        self.assertEqual(r_rev.status_code, 200)
        mat1.refresh_from_db()
        self.assertEqual(mat1.assigned_reviewer_id, self.member.pk)

        # Bulk lifecycle API
        r_bulk_lc = self.client.post(
            reverse("agent_api:materials_bulk_lifecycle"),
            data=json.dumps(
                {
                    "material_ids": [mat1.pk, mat2.pk],
                    "lifecycle_status": Material.LifecycleStatus.APPROVED,
                }
            ),
            **headers,
        )
        self.assertEqual(r_bulk_lc.status_code, 200)

        # Relations API: create, self-loop 400, list, delete
        rel_url = reverse("agent_api:material_relations", args=[mat1.pk])
        r_self = self.client.post(
            rel_url,
            data=json.dumps({"target_material_id": mat1.pk, "relation_type": "cites"}),
            **headers,
        )
        self.assertEqual(r_self.status_code, 400)
        r_rel_ok = self.client.post(
            rel_url,
            data=json.dumps({"target_material_id": mat2.pk, "relation_type": "cites"}),
            **headers,
        )
        self.assertIn(r_rel_ok.status_code, (200, 201))
        rel_list = self.client.get(rel_url, HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}")
        self.assertEqual(rel_list.status_code, 200)
        rel_id = r_rel_ok.json().get("id") or MaterialRelation.objects.get(from_material=mat1, to_material=mat2).pk
        r_rel_del = self.client.delete(
            reverse("agent_api:material_relation_detail", args=[mat1.pk, rel_id]),
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(r_rel_del.status_code, 200)

        # Apply template + transfer ownership on group
        tpl = FolderTemplate.objects.create(
            name="C3 Apply Tpl",
            group=self.group_a,
            structure_json=[{"name": "AppliedRoot", "children": ["SubA"]}],
            created_by=self.manager,
        )
        r_app = self.client.post(
            reverse("agent_api:project_apply_template", args=[self.group_a.pk]),
            data=json.dumps({"template_id": tpl.pk}),
            **headers,
        )
        self.assertEqual(r_app.status_code, 200)

        # Transfer ownership from manager -> member via manager/admin token
        mat_xfer = Material.objects.create(title="Xfer Mat", uploaded_by=self.manager, folder=self.folder_a)
        mat_xfer.groups.add(self.group_a)
        r_xfer = self.client.post(
            reverse("agent_api:project_transfer_ownership", args=[self.group_a.pk]),
            data=json.dumps({"from_username": self.manager.username, "to_username": self.member.username}),
            **headers,
        )
        self.assertIn(r_xfer.status_code, (200, 403))

    def test_workspace_saved_filters_onboarding_and_material_ops_guards(self):
        from library.models import SavedFilter

        mat = Material.objects.create(title="Ops Guard Mat", uploaded_by=self.manager, folder=self.folder_a)
        mat.groups.add(self.group_a)

        self.client.force_login(self.member)
        self.assertEqual(self.client.get(reverse("workspace_starred")).status_code, 200)
        self.assertEqual(self.client.get(reverse("workspace_recent")).status_code, 200)
        self.assertEqual(self.client.get(reverse("workspace_quick_search") + "?q=Ops").status_code, 200)
        self.assertEqual(self.client.post(reverse("account_onboarding_dismiss")).status_code, 302)

        # Saved filter create -> edit -> delete via web views
        self.assertEqual(
            self.client.post(
                reverse("saved_filters"),
                data=json.dumps({"name": "Cov Filter", "query_string": ""}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("saved_filters"),
                {"name": "Cov Filter", "query_string": "q=Ops&tags=ai"},
            ).status_code,
            302,
        )
        sf = SavedFilter.objects.get(user=self.member, name="Cov Filter")
        self.assertEqual(self.client.get(reverse("saved_filters")).status_code, 200)
        self.assertEqual(
            self.client.post(
                reverse("saved_filter_edit", args=[sf.pk]),
                {"name": "Cov Filter Edited", "query_string": "q=Ops2"},
            ).status_code,
            302,
        )
        sf.refresh_from_db()
        self.assertEqual(sf.name, "Cov Filter Edited")
        self.assertEqual(self.client.post(reverse("saved_filter_delete", args=[sf.pk])).status_code, 302)
        self.assertFalse(SavedFilter.objects.filter(pk=sf.pk).exists())

        # material_ops guards: non-manager lock denied, locked material lifecycle blocked, bulk_update_lifecycle guards
        with self.assertRaises(material_ops.BulkOrganizePermissionError):
            material_ops.set_object_lock(self.member, mat, is_locked=True)

        locked_mat = material_ops.set_object_lock(self.manager, mat, is_locked=True)
        self.assertTrue(locked_mat.is_locked)
        with self.assertRaises(material_ops.BulkOrganizePermissionError):
            material_ops.transition_material_lifecycle(self.member, locked_mat, Material.LifecycleStatus.APPROVED)

        with self.assertRaises(material_ops.BulkOrganizeValidationError):
            material_ops.bulk_update_lifecycle(self.manager, [], Material.LifecycleStatus.APPROVED)
        with self.assertRaises(material_ops.BulkOrganizeValidationError):
            material_ops.bulk_update_lifecycle(self.manager, [mat.pk], "invalid_status")

        # cross_group_move_material validation / permission / success
        with self.assertRaises(material_ops.BulkOrganizePermissionError):
            material_ops.cross_group_move_material(self.manager, mat, self.group_b)
        with self.assertRaises(material_ops.BulkOrganizeValidationError):
            material_ops.cross_group_move_material(self.admin, mat, self.group_b, target_folder=self.folder_a)
        material_ops.set_object_lock(self.admin, mat, is_locked=False)
        mat.refresh_from_db()
        moved = material_ops.cross_group_move_material(self.admin, mat, self.group_b)
        self.assertIsInstance(moved, dict)
        mat.refresh_from_db()
        self.assertIn(self.group_b.pk, set(mat.groups.values_list("pk", flat=True)))

    def test_agent_api_bulk_metadata_convert_zip_and_cross_group_move(self):
        import tarfile

        _, adm_tok = PersonalAccessToken.create_token(user=self.admin, name="C3AdmWrite", scopes=["read", "write"])
        adm_headers = {"HTTP_AUTHORIZATION": f"Bearer {adm_tok}", "content_type": "application/json"}

        mat = Material.objects.create(title="API Bulk Mat", uploaded_by=self.admin, folder=self.folder_a)
        mat.groups.add(self.group_a)

        # JSON bulk-metadata dry_run + apply + invalid rows + conflict 409
        bulk_url = reverse("agent_api:materials_bulk_metadata")
        self.assertEqual(
            self.client.post(bulk_url, data=json.dumps({"rows": []}), **adm_headers).status_code,
            400,
        )
        r_dry = self.client.post(
            bulk_url,
            data=json.dumps({"dry_run": True, "rows": [{"material_id": mat.pk, "title": "Bulk Renamed"}]}),
            **adm_headers,
        )
        self.assertEqual(r_dry.status_code, 200)
        r_app = self.client.post(
            bulk_url,
            data=json.dumps({"dry_run": False, "rows": [{"material_id": mat.pk, "title": "Bulk Renamed"}]}),
            **adm_headers,
        )
        self.assertEqual(r_app.status_code, 200)
        mat.refresh_from_db()
        self.assertEqual(mat.title, "Bulk Renamed")

        r_conf = self.client.post(
            bulk_url,
            data=json.dumps(
                {
                    "dry_run": False,
                    "rows": [
                        {
                            "material_id": mat.pk,
                            "title": "Stale",
                            "expected_updated_at": "1999-01-01T00:00:00+00:00",
                        }
                    ],
                }
            ),
            **adm_headers,
        )
        self.assertEqual(r_conf.status_code, 409)

        # Multipart CSV bulk-metadata upload
        r_mp = self.client.post(
            bulk_url,
            {
                "dry_run": "false",
                "metadata_file": SimpleUploadedFile(
                    "bulk.csv",
                    f"material_id,title\n{mat.pk},Multipart Renamed\n".encode(),
                    content_type="text/csv",
                ),
            },
            HTTP_AUTHORIZATION=f"Bearer {adm_tok}",
        )
        self.assertEqual(r_mp.status_code, 200)

        # Convert .tar.gz material to .zip via API + 409 conflict
        tgz_buf = io.BytesIO()
        with tarfile.open(fileobj=tgz_buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("doc.txt")
            data = b"api convert content"
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        ver_tgz = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=SimpleUploadedFile("api.tar.gz", tgz_buf.getvalue(), content_type="application/gzip"),
            original_name="api.tar.gz",
            extension=".tar.gz",
            file_size=len(tgz_buf.getvalue()),
            sha256="b" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.admin,
        )
        mat.current_version = ver_tgz
        mat.save(update_fields=["current_version"])
        mat.refresh_from_db()
        conv_url = reverse("agent_api:material_convert_to_zip", args=[mat.pk])
        self.assertEqual(
            self.client.post(
                conv_url,
                data=json.dumps({"expected_updated_at": "1999-01-01T00:00:00+00:00"}),
                **adm_headers,
            ).status_code,
            409,
        )
        r_conv = self.client.post(
            conv_url,
            data=json.dumps({"expected_updated_at": mat.updated_at.isoformat()}),
            **adm_headers,
        )
        self.assertEqual(r_conv.status_code, 200)
        self.assertTrue(r_conv.json()["filename"].endswith(".zip"))

        # Extract the newly converted ZIP via API & cross-group-move via API
        r_ext = self.client.post(
            reverse("agent_api:material_extract_zip", args=[mat.pk]),
            data=json.dumps({"folder_id": self.folder_a.pk}),
            **adm_headers,
        )
        self.assertIn(r_ext.status_code, (200, 201))

        mat.refresh_from_db()
        r_cgm = self.client.post(
            reverse("agent_api:material_cross_group_move", args=[mat.pk]),
            data=json.dumps(
                {
                    "target_group_id": self.group_b.pk,
                    "expected_updated_at": mat.updated_at.isoformat(),
                }
            ),
            **adm_headers,
        )
        self.assertEqual(r_cgm.status_code, 200)

    def test_meili_settings_health_stats_and_delete_documents_paths(self):
        from library.services.search import meili as meili_svc

        meili_svc.reset_meili_circuit()
        fake_ok = mock.MagicMock(ok=True, status_code=200)
        fake_ok.json.return_value = {"taskUid": 1, "status": "succeeded", "numberOfDocuments": 5}
        with (
            override_settings(
                MEILI_ENABLED=True,
                MEILI_URL="http://meili.local:7700",
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="http://emb.local/v1",
            ),
            mock.patch("library.services.search.meili.requests.get", return_value=fake_ok),
            mock.patch("library.services.search.meili.requests.put", return_value=fake_ok),
            mock.patch("library.services.search.meili.requests.patch", return_value=fake_ok),
            mock.patch("library.services.search.meili.requests.post", return_value=fake_ok),
        ):
            self.assertTrue(meili_svc.check_search_health())
            self.assertIsNotNone(meili_svc.get_index_stats())
            meili_svc.update_index_settings()
            meili_svc.delete_materials_from_index([1, 2])
        meili_svc.reset_meili_circuit()

    def test_passages_multiterm_windows_synonym_phrases_and_project_settings_templates_api(self):
        # 1. passages.py multi-term window extraction & multi-word synonym expansion
        mat = Material.objects.create(title="Passage Multi Mat", uploaded_by=self.manager, folder=self.folder_a)
        mat.groups.add(self.group_a)
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_name="multi.txt",
            extension=".txt",
            extracted_text="Intro text before attention mechanism and transformer encoder.",
            file_size=60,
            sha256="9" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.manager,
        )
        wins = passage_search.fetch_extracted_text_windows([ver.pk], "attention transformer")
        self.assertIn(ver.pk, wins)
        self.assertIn("attention", wins[ver.pk].lower())

        clauses = passage_search.expand_query_clauses_with_synonyms(
            "large language model benchmark",
            {"large language model": ["LLM", "大模型"]},
        )
        self.assertTrue(any("LLM" in c for c in clauses))

        # 2. groups.py API: project_settings, folder_templates validation errors, admin ownership transfer
        _, adm_tok = PersonalAccessToken.create_token(user=self.admin, name="C3GrpAdm", scopes=["read", "write"])
        adm_headers = {"HTTP_AUTHORIZATION": f"Bearer {adm_tok}", "content_type": "application/json"}
        mgr_headers = {"HTTP_AUTHORIZATION": f"Bearer {self.mgr_token}", "content_type": "application/json"}

        r_ft_list = self.client.get(
            reverse("agent_api:folder_templates") + f"?group_id={self.group_a.pk}",
            HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
        )
        self.assertEqual(r_ft_list.status_code, 200)
        self.assertEqual(
            self.client.get(
                reverse("agent_api:folder_templates") + "?group_id=999999",
                HTTP_AUTHORIZATION=f"Bearer {self.mgr_token}",
            ).status_code,
            404,
        )

        # Validation branches in _folder_templates_create_view
        ft_url = reverse("agent_api:folder_templates")
        for bad_ft in (
            {"name": "", "group_id": self.group_a.pk, "structure_json": ["A"]},
            {"name": "x" * 121, "group_id": self.group_a.pk, "structure_json": ["A"]},
            {"name": "BadDesc", "description": 123, "group_id": self.group_a.pk, "structure_json": ["A"]},
            {"name": "DupSib", "group_id": self.group_a.pk, "structure_json": ["A", "a"]},
            {"name": "Empty", "group_id": self.group_a.pk, "structure_json": []},
        ):
            self.assertEqual(self.client.post(ft_url, data=json.dumps(bad_ft), **mgr_headers).status_code, 400)
        # Non-staff manager cannot create global template (403)
        self.assertEqual(
            self.client.post(
                ft_url, data=json.dumps({"name": "GlobalAttempt", "structure_json": ["A"]}), **mgr_headers
            ).status_code,
            403,
        )

        # project_settings PATCH & admin transfer-ownership
        r_set = self.client.patch(
            reverse("agent_api:project_settings", args=[self.group_a.pk]),
            data=json.dumps({"description": "Updated group desc", "default_lifecycle_status": "in_review"}),
            **adm_headers,
        )
        self.assertEqual(r_set.status_code, 200)
        mat_own = Material.objects.create(title="Own API Mat", uploaded_by=self.manager, folder=self.folder_a)
        mat_own.groups.add(self.group_a)
        r_own = self.client.post(
            reverse("agent_api:project_transfer_ownership", args=[self.group_a.pk]),
            data=json.dumps(
                {
                    "from_username": self.manager.username,
                    "to_username": self.member.username,
                    "material_ids": [mat_own.pk],
                }
            ),
            **adm_headers,
        )
        self.assertEqual(r_own.status_code, 200)
        mat_own.refresh_from_db()
        self.assertEqual(mat_own.uploaded_by_id, self.member.pk)

    def test_api_common_merge_tags_and_parse_publication_dict_branches(self):
        from library.api.views_write._common import _merge_tags, _parse_publication_dict
        from library.models import Journal

        merged, err = _merge_tags("a, b", add_raw="c", remove_raw="b")
        self.assertIsNone(err)
        self.assertEqual(merged, "a, c")
        set_res, err_s = _merge_tags("a", set_raw=["x", "y"])
        self.assertIsNone(err_s)
        self.assertEqual(set_res, "x, y")
        _, err_len = _merge_tags(", ".join(f"tag{i}" for i in range(70)), add_raw="overflow_tag_1234567890")
        self.assertIsNotNone(err_len)

        jrn = Journal.objects.create(name="CommonJ", is_active=True)
        ok_pub, err_pub = _parse_publication_dict(
            {
                "authors": "A. Turing",
                "author_role": "first",
                "corresponding_authors": "A. Turing",
                "journal_id": jrn.pk,
                "publication_date": "2026-01-02",
                "publication_year": 2026,
                "publication_month": 1,
                "doi": "10.1000/com",
                "url": "https://example.com",
            }
        )
        self.assertIsNone(err_pub)
        self.assertEqual(ok_pub["journal_name"], "CommonJ")

        for bad_pub in (
            "not-dict",
            {"authors": 123},
            {"volume": "x" * 81},
            {"author_role": "bad_role"},
            {"journal_id": 999999},
            {"publication_date": 123},
            {"publication_date": "bad-date"},
            {"publication_year": 1400},
            {"publication_month": 13},
            {"url": "not a valid url with spaces"},
        ):
            _, p_err = _parse_publication_dict(bad_pub)
            self.assertIsNotNone(p_err)

    def test_api_common_parsers_and_tags_validation(self):
        from django.http import QueryDict

        from library.api.views_write._common import (
            _normalize_tags_input,
            _parse_int_list,
            _parse_int_value,
            _parse_multipart_int_list,
        )

        self.assertEqual(_parse_int_value("42", field_name="x")[0], 42)
        self.assertIsNotNone(_parse_int_value(True, field_name="x")[1])
        self.assertIsNotNone(_parse_int_value("0", field_name="x", min_value=1)[1])

        self.assertEqual(_parse_int_list(None, field_name="ids")[0], [])
        self.assertEqual(_parse_int_list([1, "2", 1], field_name="ids")[0], [1, 2])
        self.assertIsNotNone(_parse_int_list("not-list", field_name="ids")[1])
        self.assertIsNotNone(_parse_int_list(["abc"], field_name="ids")[1])

        qd_ok = QueryDict("ids=%5B1%2C2%5D&ids=3%2C4")
        self.assertEqual(_parse_multipart_int_list(qd_ok, "ids")[0], [1, 2, 3, 4])
        self.assertEqual(_parse_multipart_int_list(QueryDict(""), "ids")[0], [])
        self.assertIsNotNone(_parse_multipart_int_list(QueryDict("ids=%5Bbad"), "ids")[1])
        self.assertIsNotNone(_parse_multipart_int_list(QueryDict("ids=%5B%5D&ids=%7B%7D"), "ids")[1])

        self.assertEqual(_normalize_tags_input(None)[0], "")
        self.assertEqual(_normalize_tags_input(["llm", "rag", "ml"])[0], "llm, rag, ml")
        self.assertEqual(_normalize_tags_input("ml, vision")[0], "ml, vision")
        self.assertIsNotNone(_normalize_tags_input([123])[1])
        self.assertIsNotNone(_normalize_tags_input(123)[1])
        self.assertIsNotNone(_normalize_tags_input("t" * 505)[1])

    def test_citation_formatters_all_entry_types_and_edge_cases(self):
        from datetime import date

        from library.models import Journal, Material, PublicationMetadata
        from library.services.exports import (
            bibliography,
            format_citation_apa,
            format_citation_csljson,
            format_citation_gbt7714,
            format_citation_ieee,
            format_citation_ris,
        )

        journal = Journal.objects.create(
            name="Journal of Testing",
            abbreviation="J. Test.",
            issn="1234-5678",
            cas_partition="Q1",
            ccf_rank="A",
        )
        many_authors = "; ".join(
            [
                "Jean-Luc Picard",
                "Ludwig van der Waals",
                "Doe, Jane A.",
                "张三",
            ]
            + [f"Author{i}, First{i}" for i in range(18)]
        )
        mat_conf = Material.objects.create(
            title="Conf Paper Title.",
            record_type=Material.RecordType.PUBLICATION,
            description="Abstract line\nsecond line",
            tags="llm, testing",
            uploaded_by=self.manager,
        )
        mat_conf.groups.add(self.group_a)
        PublicationMetadata.objects.create(
            material=mat_conf,
            entry_type="inproceedings",
            citation_key="picard 2025,test",
            authors=many_authors,
            journal=journal,
            journal_name="Journal of Testing",
            booktitle="Proc. Test Conf.",
            publisher="IEEE Press",
            publication_year=2025,
            publication_month=5,
            publication_date=date(2025, 5, 10),
            volume="10",
            issue="2",
            pages="100--110",
            doi="10.1000/test.1",
            url="https://example.org/paper1",
        )
        mat_conf.refresh_from_db()

        bib = bibliography(mat_conf)
        self.assertIn("@inproceedings{", bib)
        self.assertIn("booktitle = {Proc. Test Conf.}", bib)
        gbt = format_citation_gbt7714(mat_conf)
        self.assertIn("[C]", gbt)
        self.assertIn("等", gbt)
        apa = format_citation_apa(mat_conf)
        self.assertIn("... ", apa)
        self.assertIn("https://doi.org/10.1000/test.1", apa)
        ris = format_citation_ris(mat_conf)
        self.assertIn("TY  - CONF", ris)
        self.assertIn("SP  - 100", ris)
        self.assertIn("EP  - 110", ris)
        self.assertIn("SN  - 1234-5678", ris)
        csl = format_citation_csljson(mat_conf)
        self.assertEqual(csl["type"], "paper-conference")
        self.assertEqual(csl["ISSN"], "1234-5678")
        ieee = format_citation_ieee(mat_conf, index=1)
        self.assertIn("[1]", ieee)
        self.assertIn("等", ieee)

        mat_thesis = Material.objects.create(
            title="English Thesis Study",
            record_type=Material.RecordType.THESIS,
            uploaded_by=self.manager,
        )
        PublicationMetadata.objects.create(
            material=mat_thesis,
            entry_type="phdthesis",
            authors="Alice Smith; Bob Jones; Carol White; Dave Black",
            publisher="Test University",
            publication_year=2024,
            pages="42",
            url="https://example.org/thesis",
        )
        mat_thesis.refresh_from_db()
        self.assertIn("school = {Test University}", bibliography(mat_thesis))
        self.assertIn("et al.", format_citation_gbt7714(mat_thesis))
        self.assertIn("https://example.org/thesis", format_citation_apa(mat_thesis))
        self.assertIn("SP  - 42", format_citation_ris(mat_thesis))
        self.assertEqual(format_citation_csljson(mat_thesis)["type"], "thesis")
        self.assertIn("and", format_citation_ieee(mat_thesis))

        mat_report = Material.objects.create(
            title="Solo Tech Report",
            record_type=Material.RecordType.PROJECT,
            uploaded_by=self.manager,
        )
        PublicationMetadata.objects.create(
            material=mat_report,
            entry_type="techreport",
            authors="SingleName",
            publisher="Lab",
            publication_year=2023,
            volume="3",
            issue="1",
        )
        mat_report.refresh_from_db()
        self.assertIn("institution = {Lab}", bibliography(mat_report))
        self.assertIn("(n.d.)", format_citation_apa(Material(title="NoPub")))
        self.assertIn("TY  - RPRT", format_citation_ris(mat_report))
        self.assertEqual(format_citation_csljson(mat_report)["type"], "report")
        self.assertIn("SingleName", format_citation_ieee(mat_report))
