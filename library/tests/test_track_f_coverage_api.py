from datetime import date
import hashlib
import io
import json
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from pypdf import PdfWriter

from ..models import (
    ArchiveGroup,
    Folder,
    FolderTemplate,
    GroupMembership,
    Journal,
    Material,
    MaterialAnnotation,
    MaterialCategory,
    MaterialCollection,
    MaterialVersion,
    PersonalAccessToken,
    PublicationMetadata,
    SavedFilter,
    Tag,
    UserAccountState,
)
from ..permissions import ROLE_CONTRIBUTOR, ROLE_EDITOR, ROLE_MANAGER, ROLE_VIEWER

User = get_user_model()


def _make_pdf_bytes(title: str = "Sample Paper") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": title})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class TrackFCoverageAPIMixins:
    def _auth_headers(self, raw_token: str) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {raw_token}"}

    def _issue_token(
        self,
        user,
        *,
        name: str = "tok",
        scopes: tuple[str, ...] = ("read", "write", "delete"),
        group_ids: list[int] | None = None,
    ) -> str:
        allowed = list(ArchiveGroup.objects.filter(pk__in=group_ids)) if group_ids else None
        _pat, raw = PersonalAccessToken.create_token(
            user=user,
            name=name,
            scopes=list(scopes),
            allowed_groups=allowed,
        )
        return raw


class TrackFCoverageTagsFiltersGroupsAPITests(TrackFCoverageAPIMixins, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user(username="f7_api_staff", password="p", is_staff=True)
        cls.manager = User.objects.create_user(username="f7_api_mgr", password="p")
        cls.editor = User.objects.create_user(username="f7_api_edt", password="p")
        cls.outsider = User.objects.create_user(username="f7_api_out", password="p")
        cls.ops = User.objects.create_user(username="f7_api_ops", password="p", is_staff=True)
        GroupMembership.objects.create(
            user=cls.ops,
            group=ArchiveGroup.objects.create(
                name="OpsSys",
                is_public=False,
                sensitivity=ArchiveGroup.Sensitivity.SECRET,
            ),
            role=ROLE_VIEWER,
        )
        UserAccountState.objects.update_or_create(
            user=cls.ops,
            defaults={"security_role": UserAccountState.SecurityRole.OPS_ADMIN, "must_change_password": False},
        )

        cls.group = ArchiveGroup.objects.create(name="F7 Lab", is_public=False)
        cls.other_group = ArchiveGroup.objects.create(name="F7 Hidden", is_public=False)
        GroupMembership.objects.create(user=cls.manager, group=cls.group, role=ROLE_MANAGER)
        GroupMembership.objects.create(user=cls.editor, group=cls.group, role=ROLE_EDITOR)

        cls.mat1 = Material.objects.create(
            title="Mat Tags One",
            uploaded_by=cls.manager,
            category=MaterialCategory.objects.create(name="F7 Paper"),
        )
        cls.mat1.groups.add(cls.group)
        cls.tag_src = Tag.objects.create(name="ML-Old", slug="ml-old")
        cls.tag_dst = Tag.objects.create(name="Machine Learning", slug="machine-learning")
        cls.mat1.tag_items.add(cls.tag_src)
        cls.mat1.tags = "ML-Old"
        cls.mat1.save(update_fields=["tags"])

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.client = Client()
        self.staff_tok = self._issue_token(self.staff, name="staff")
        self.mgr_tok = self._issue_token(self.manager, name="mgr")
        self.edt_tok = self._issue_token(self.editor, name="edt")
        self.out_tok = self._issue_token(self.outsider, name="out")
        self.ops_tok = self._issue_token(self.ops, name="ops")

    def test_tags_list_and_merge_paths(self):
        url_list = reverse("agent_api:tags_list")
        self.assertEqual(
            self.client.get(f"{url_list}?limit=0", **self._auth_headers(self.mgr_tok)).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(f"{url_list}?limit=999", **self._auth_headers(self.mgr_tok)).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(f"{url_list}?group_id=bad", **self._auth_headers(self.mgr_tok)).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                f"{url_list}?group_id={self.other_group.pk}",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            404,
        )
        res_ok = self.client.get(
            f"{url_list}?q=ML&limit=10&group_id={self.group.pk}",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_ok.status_code, 200)
        self.assertTrue(any(item["name"] == "ML-Old" for item in res_ok.json()["items"]))

        url_merge = reverse("agent_api:tags_merge")
        # SoD ops_admin and non-manager forbidden
        self.assertEqual(
            self.client.post(
                url_merge,
                data=json.dumps({"source": "ML-Old", "target_name": "Machine Learning"}),
                content_type="application/json",
                **self._auth_headers(self.ops_tok),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                url_merge,
                data=json.dumps({"source": "ML-Old", "target_name": "Machine Learning"}),
                content_type="application/json",
                **self._auth_headers(self.edt_tok),
            ).status_code,
            403,
        )
        # Missing fields / missing source
        self.assertEqual(
            self.client.post(
                url_merge,
                data=json.dumps({"source": "", "target_name": "X"}),
                content_type="application/json",
                **self._auth_headers(self.staff_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                url_merge,
                data=json.dumps({"source": "DoesNotExist", "target_name": "Machine Learning"}),
                content_type="application/json",
                **self._auth_headers(self.staff_tok),
            ).status_code,
            404,
        )
        res_merge = self.client.post(
            url_merge,
            data=json.dumps({"source": "ML-Old", "target_name": "Machine Learning"}),
            content_type="application/json",
            **self._auth_headers(self.staff_tok),
        )
        self.assertEqual(res_merge.status_code, 200)
        self.assertTrue(self.mat1.tag_items.filter(pk=self.tag_dst.pk).exists())

    def test_saved_filters_crud_validation_and_optimistic_lock(self):
        url_col = reverse("agent_api:saved_filters")
        # Invalid name, scope, query_string, empty params
        for bad_payload in [
            {"name": "   ", "query_string": "q=ml"},
            {"name": "X" * 81, "query_string": "q=ml"},
            {"name": "Valid", "scope": "badscope", "query_string": "q=ml"},
            {"name": "Valid", "query_string": 123},
            {"name": "Valid", "query_params": "not-a-dict"},
            {"name": "Valid"},
            {"name": "Valid", "query_string": "   "},
        ]:
            res = self.client.post(
                url_col,
                data=json.dumps(bad_payload),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            )
            self.assertEqual(res.status_code, 400, bad_payload)

        res_create = self.client.post(
            url_col,
            data=json.dumps({"name": "F7  Saved", "scope": "publications", "query_params": {"q": "ai"}}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_create.status_code, 201)
        sf_data = res_create.json()
        sf_id = sf_data["id"]

        # Duplicate name within same scope -> 400
        self.assertEqual(
            self.client.post(
                url_col,
                data=json.dumps({"name": "F7 Saved", "scope": "publications", "query_string": "q=llm"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )

        # Create second filter in home scope so rename collision is testable
        sf2 = SavedFilter.objects.create(user=self.manager, scope="home", name="OtherHome", query_string="q=cv")
        url_detail = reverse("agent_api:saved_filter_detail", args=[sf_id])
        # Stale expected_updated_at -> 409
        self.assertEqual(
            self.client.patch(
                url_detail,
                data=json.dumps({"name": "New", "expected_updated_at": "2000-01-01T00:00:00+00:00"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            409,
        )
        # Missing / invalid fields on PATCH
        self.assertEqual(
            self.client.patch(
                url_detail,
                data=json.dumps({"expected_updated_at": sf_data["updated_at"]}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.patch(
                url_detail,
                data=json.dumps({"scope": "nope", "expected_updated_at": sf_data["updated_at"]}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        # Duplicate name collision when moving scope -> 400
        self.assertEqual(
            self.client.patch(
                url_detail,
                data=json.dumps(
                    {
                        "name": sf2.name,
                        "scope": "home",
                        "expected_updated_at": sf_data["updated_at"],
                    }
                ),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        # Valid PATCH -> 200
        res_patch = self.client.patch(
            url_detail,
            data=json.dumps(
                {
                    "name": "F7 Updated",
                    "scope": "home",
                    "query_string": "q=robotics",
                    "expected_updated_at": sf_data["updated_at"],
                }
            ),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_patch.status_code, 200)
        self.assertEqual(res_patch.json()["name"], "F7 Updated")
        self.assertEqual(res_patch.json()["scope"], "home")

        # Outsider gets 404 on PATCH and DELETE
        self.assertEqual(
            self.client.delete(url_detail, **self._auth_headers(self.out_tok)).status_code,
            404,
        )
        # Owner DELETE -> 200
        res_del = self.client.delete(url_detail, **self._auth_headers(self.mgr_tok))
        self.assertEqual(res_del.status_code, 200)
        self.assertTrue(res_del.json()["deleted"])

    def test_project_memberships_settings_transfer_and_templates(self):
        # Memberships GET/POST/DELETE + membership_detail PATCH/DELETE
        url_mem = reverse("agent_api:project_memberships", args=[self.group.pk])
        res_list = self.client.get(url_mem, **self._auth_headers(self.mgr_tok))
        self.assertEqual(res_list.status_code, 200)
        self.assertEqual(
            self.client.get(url_mem, **self._auth_headers(self.out_tok)).status_code,
            404,
        )
        # Validation errors on POST
        self.assertEqual(
            self.client.post(
                url_mem,
                data=json.dumps({"user_id": self.outsider.pk, "username": "dup", "role": "viewer"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                url_mem,
                data=json.dumps({"user_id": self.outsider.pk, "role": "superboss"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        # Add outsider as contributor
        res_add = self.client.post(
            url_mem,
            data=json.dumps({"username": self.outsider.username, "role": ROLE_CONTRIBUTOR}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_add.status_code, 200)
        # Update via membership_detail PATCH
        url_mem_det = reverse("agent_api:project_membership_detail", args=[self.group.pk, self.outsider.pk])
        self.assertEqual(
            self.client.patch(
                url_mem_det,
                data=json.dumps({"role": ROLE_EDITOR}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        # Project settings PATCH
        url_settings = reverse("agent_api:project_settings", args=[self.group.pk])
        self.assertEqual(
            self.client.patch(
                url_settings,
                data=json.dumps({}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        res_set = self.client.patch(
            url_settings,
            data=json.dumps({"allow_public_write": False, "description": "F7 updated desc"}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_set.status_code, 200)

        # Transfer ownership
        url_xfer = reverse("agent_api:project_transfer_ownership", args=[self.group.pk])
        self.assertEqual(
            self.client.post(
                url_xfer,
                data=json.dumps(
                    {
                        "from_user_id": self.manager.pk,
                        "to_user_id": self.outsider.pk,
                        "material_ids": [self.mat1.pk],
                    }
                ),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.mat1.refresh_from_db()
        self.assertEqual(self.mat1.uploaded_by_id, self.outsider.pk)

        # Remove via DELETE detail
        self.assertEqual(
            self.client.delete(url_mem_det, **self._auth_headers(self.mgr_tok)).status_code,
            200,
        )

        # Folder templates + apply template
        url_tpl = reverse("agent_api:folder_templates")
        # Non-staff cannot create global template
        self.assertEqual(
            self.client.post(
                url_tpl,
                data=json.dumps({"name": "Global", "structure_json": ["A"]}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            403,
        )
        # Empty structure_json -> 400
        self.assertEqual(
            self.client.post(
                url_tpl,
                data=json.dumps({"name": "G1", "group_id": self.group.pk, "structure_json": []}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        res_tpl = self.client.post(
            url_tpl,
            data=json.dumps(
                {
                    "name": "F7 Lab Layout",
                    "description": "Standard layout",
                    "group_id": self.group.pk,
                    "structure_json": [{"name": "Datasets", "children": ["Raw", "Clean"]}, "Notes"],
                }
            ),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_tpl.status_code, 201)
        tpl_id = res_tpl.json()["id"]
        # List templates
        self.assertEqual(
            self.client.get(f"{url_tpl}?group_id={self.group.pk}", **self._auth_headers(self.mgr_tok)).status_code,
            200,
        )
        # Duplicate template name -> 400 or 409
        res_dup_tpl = self.client.post(
            url_tpl,
            data=json.dumps({"name": "F7 Lab Layout", "group_id": self.group.pk, "structure_json": ["X"]}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertIn(res_dup_tpl.status_code, {400, 409})

        # Apply template
        url_apply = reverse("agent_api:project_apply_template", args=[self.group.pk])
        res_apply = self.client.post(
            url_apply,
            data=json.dumps({"template_id": tpl_id}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_apply.status_code, 200)
        self.assertTrue(Folder.objects.filter(group=self.group, name="Datasets", deleted_at__isnull=True).exists())
        # Inactive template -> 404
        FolderTemplate.objects.filter(pk=tpl_id).update(is_active=False)
        self.assertEqual(
            self.client.post(
                url_apply,
                data=json.dumps({"template_id": tpl_id}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            404,
        )


class TrackFCoverageCollectionsFoldersAnnotationsAPITests(TrackFCoverageAPIMixins, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user(username="f7_c_staff", password="p", is_staff=True)
        cls.mgr = User.objects.create_user(username="f7_c_mgr", password="p")
        cls.edt = User.objects.create_user(username="f7_c_edt", password="p")
        cls.viewer = User.objects.create_user(username="f7_c_view", password="p")
        cls.g1 = ArchiveGroup.objects.create(name="ColGrp1", is_public=False)
        cls.g2 = ArchiveGroup.objects.create(name="ColGrp2", is_public=False)
        GroupMembership.objects.create(user=cls.mgr, group=cls.g1, role=ROLE_MANAGER)
        GroupMembership.objects.create(user=cls.edt, group=cls.g1, role=ROLE_EDITOR)
        GroupMembership.objects.create(user=cls.viewer, group=cls.g1, role=ROLE_VIEWER)
        GroupMembership.objects.create(user=cls.mgr, group=cls.g2, role=ROLE_MANAGER)

        cls.f_root = Folder.objects.create(group=cls.g1, name="Root", normalized_name="root", created_by=cls.mgr)
        cls.f_locked = Folder.objects.create(
            group=cls.g1, name="Locked", normalized_name="locked", is_locked=True, created_by=cls.mgr
        )
        cls.cat = MaterialCategory.objects.create(name="F7 Report")
        cls.m1 = Material.objects.create(title="Col Mat 1", uploaded_by=cls.mgr, folder=cls.f_root, category=cls.cat)
        cls.m1.groups.add(cls.g1)
        cls.m2 = Material.objects.create(title="Col Mat 2", uploaded_by=cls.mgr, folder=cls.f_root, category=cls.cat)
        cls.m2.groups.add(cls.g1)
        cls.v1 = MaterialVersion.objects.create(
            material=cls.m1,
            version_number=1,
            original_name="col1.pdf",
            extension=".pdf",
            original_file=SimpleUploadedFile("col1.pdf", _make_pdf_bytes()),
            created_by=cls.mgr,
            status=MaterialVersion.Status.READY,
        )
        cls.m1.current_version = cls.v1
        cls.m1.save(update_fields=["current_version"])

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.client = Client()
        self.staff_tok = self._issue_token(self.staff, name="staff")
        self.mgr_tok = self._issue_token(self.mgr, name="mgr")
        self.edt_tok = self._issue_token(self.edt, name="edt")
        self.view_tok = self._issue_token(self.viewer, name="view")
        self.scoped_tok = self._issue_token(self.mgr, name="scoped", group_ids=[self.g1.pk])

    def test_collections_crud_items_reorder_and_export(self):
        url_cols = reverse("agent_api:collections_list")
        # Validation failures
        self.assertEqual(
            self.client.post(
                url_cols,
                data=json.dumps({"name": "X" * 161, "group_ids": [self.g1.pk]}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        # Scoped PAT omitting group_ids -> 403
        self.assertEqual(
            self.client.post(
                url_cols,
                data=json.dumps({"name": "MissingGroups"}),
                content_type="application/json",
                **self._auth_headers(self.scoped_tok),
            ).status_code,
            403,
        )
        # Unmanaged group -> 403
        self.assertEqual(
            self.client.post(
                url_cols,
                data=json.dumps({"name": "NoPerm", "group_ids": [self.g1.pk]}),
                content_type="application/json",
                **self._auth_headers(self.view_tok),
            ).status_code,
            403,
        )
        # Create valid collection
        res_c = self.client.post(
            url_cols,
            data=json.dumps({"name": "F7 Reading List", "description": "Curated", "group_ids": [self.g1.pk]}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_c.status_code, 201)
        col = res_c.json()
        cid = col["id"]

        # GET list
        self.assertEqual(self.client.get(url_cols, **self._auth_headers(self.mgr_tok)).status_code, 200)

        # PATCH collection validation + optimistic lock + valid update
        url_det = reverse("agent_api:collection_detail", args=[cid])
        self.assertEqual(
            self.client.patch(
                url_det,
                data=json.dumps({"name": "X", "expected_updated_at": "2000-01-01T00:00:00+00:00"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.patch(
                url_det,
                data=json.dumps({}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        res_patch = self.client.patch(
            url_det,
            data=json.dumps({"name": "F7 Updated List", "description": None}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_patch.status_code, 200)
        self.assertEqual(res_patch.json()["name"], "F7 Updated List")

        # Add items + negative validation + reorder
        url_items = reverse("agent_api:collection_items", args=[cid])
        self.assertEqual(
            self.client.post(
                url_items,
                data=json.dumps({"material_id": self.m1.pk, "position": -1}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                url_items,
                data=json.dumps({"material_id": self.m1.pk, "curator_note": "N" * 1001}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                url_items,
                data=json.dumps({"material_id": self.m1.pk, "position": 1, "curator_note": "First"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                url_items,
                data=json.dumps({"material_id": self.m2.pk, "position": 2}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        # Reorder with unknown ID -> 400
        self.assertEqual(
            self.client.post(
                url_items,
                data=json.dumps({"ordered_material_ids": [999999]}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        res_reord = self.client.post(
            url_items,
            data=json.dumps({"ordered_material_ids": [self.m2.pk]}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_reord.status_code, 200)
        self.assertEqual(res_reord.json()["reordered_count"], 2)

        # Collection export JSON & bibtex
        url_exp = reverse("agent_api:collection_export", args=[cid])
        self.assertEqual(
            self.client.get(f"{url_exp}?format=bibtex", **self._auth_headers(self.mgr_tok)).status_code,
            200,
        )

        # Remove item + delete collection
        url_item_det = reverse("agent_api:collection_item_detail", args=[cid, self.m2.pk])
        self.assertEqual(self.client.delete(url_item_det, **self._auth_headers(self.mgr_tok)).status_code, 200)
        self.assertEqual(self.client.delete(url_det, **self._auth_headers(self.mgr_tok)).status_code, 200)
        self.assertFalse(MaterialCollection.objects.get(pk=cid).is_active)

    def test_annotations_nesting_optimistic_lock_and_folders_crud(self):
        # Annotations
        url_annots = reverse("agent_api:material_annotations", args=[self.m1.pk])
        # Empty / invalid location_hint -> 400
        self.assertEqual(
            self.client.post(
                url_annots,
                data=json.dumps({"body": "   "}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                url_annots,
                data=json.dumps({"body": "OK", "location_hint": 123}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        res_a1 = self.client.post(
            url_annots,
            data=json.dumps({"body": "Top note", "location_hint": "p.1", "version_id": self.v1.pk}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_a1.status_code, 201)
        a1_data = res_a1.json()
        res_reply = self.client.post(
            url_annots,
            data=json.dumps({"body": "Reply 1", "parent_id": a1_data["id"]}),
            content_type="application/json",
            **self._auth_headers(self.edt_tok),
        )
        self.assertEqual(res_reply.status_code, 201)
        # Nesting >1 level rejected
        self.assertEqual(
            self.client.post(
                url_annots,
                data=json.dumps({"body": "Nested", "parent_id": res_reply.json()["id"]}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )

        # Update annotation: wrong author 403, stale lock 409, empty update 400, valid 200
        url_adet = reverse("agent_api:annotation_detail", args=[a1_data["id"]])
        self.assertEqual(
            self.client.patch(
                url_adet,
                data=json.dumps({"body": "Hijack"}),
                content_type="application/json",
                **self._auth_headers(self.edt_tok),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(
                url_adet,
                data=json.dumps({"body": "Edited", "expected_updated_at": "2000-01-01T00:00:00+00:00"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.patch(
                url_adet,
                data=json.dumps({"expected_updated_at": a1_data["updated_at"]}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        res_apatch = self.client.patch(
            url_adet,
            data=json.dumps(
                {
                    "body": "Top note v2",
                    "location_hint": None,
                    "version_id": self.v1.pk,
                    "expected_updated_at": a1_data["updated_at"],
                }
            ),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_apatch.status_code, 200)
        self.assertEqual(res_apatch.json()["body"], "Top note v2")

        # Resolve + DELETE
        self.assertEqual(
            self.client.post(
                reverse("agent_api:annotation_resolve", args=[a1_data["id"]]),
                data=json.dumps({"is_resolved": True}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(self.client.delete(url_adet, **self._auth_headers(self.mgr_tok)).status_code, 200)
        self.assertFalse(MaterialAnnotation.objects.filter(pk=a1_data["id"]).exists())

        # Folders CRUD + cross-group move guards
        url_f = reverse("agent_api:project_folders", args=[self.g1.pk])
        # Locked parent -> 403 for editor
        self.assertEqual(
            self.client.post(
                url_f,
                data=json.dumps({"name": "SubLocked", "parent_id": self.f_locked.pk}),
                content_type="application/json",
                **self._auth_headers(self.edt_tok),
            ).status_code,
            403,
        )
        res_f = self.client.post(
            url_f,
            data=json.dumps({"name": "F7Sub", "description": "sub", "parent_id": self.f_root.pk}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_f.status_code, 201)
        f_data = res_f.json()
        url_fdet = reverse("agent_api:folder_detail", args=[f_data["id"]])
        # Self-parent -> 400
        self.assertEqual(
            self.client.patch(
                url_fdet,
                data=json.dumps({"parent_id": f_data["id"], "expected_updated_at": f_data["updated_at"]}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        # Cross-group move blocked for non-staff -> 403, allowed for staff with confirmation
        g2_folder = Folder.objects.create(group=self.g2, name="Dest", normalized_name="dest", created_by=self.mgr)
        self.assertEqual(
            self.client.patch(
                url_fdet,
                data=json.dumps({"parent_id": g2_folder.pk, "expected_updated_at": f_data["updated_at"]}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            403,
        )
        # Staff without authorization_confirmed -> 400
        self.assertEqual(
            self.client.patch(
                url_fdet,
                data=json.dumps({"parent_id": g2_folder.pk, "expected_updated_at": f_data["updated_at"]}),
                content_type="application/json",
                **self._auth_headers(self.staff_tok),
            ).status_code,
            400,
        )
        res_fmove = self.client.patch(
            url_fdet,
            data=json.dumps(
                {
                    "name": "F7Moved",
                    "parent_id": g2_folder.pk,
                    "authorization_confirmed": True,
                    "expected_updated_at": f_data["updated_at"],
                }
            ),
            content_type="application/json",
            **self._auth_headers(self.staff_tok),
        )
        self.assertEqual(res_fmove.status_code, 200)


class TrackFCoveragePublicationsAndMaterialsAPITests(TrackFCoverageAPIMixins, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user(username="f7_p_staff", password="p", is_staff=True)
        cls.mgr = User.objects.create_user(username="f7_p_mgr", password="p")
        cls.viewer = User.objects.create_user(username="f7_p_view", password="p")
        cls.grp = ArchiveGroup.objects.create(name="PubGrp", is_public=False)
        GroupMembership.objects.create(user=cls.mgr, group=cls.grp, role=ROLE_MANAGER)
        GroupMembership.objects.create(user=cls.viewer, group=cls.grp, role=ROLE_VIEWER)
        cls.cat = MaterialCategory.objects.create(name="F7 PubCat")
        cls.journal = Journal.objects.create(name="ICML", cas_partition="1区", ccf_rank="A")

        cls.pub_mat = Material.objects.create(
            title="Deep RL 2024",
            uploaded_by=cls.mgr,
            category=cls.cat,
            tags="rl,2024",
            record_type=Material.RecordType.PUBLICATION,
            lifecycle_status=Material.LifecycleStatus.DRAFT,
        )
        cls.pub_mat.groups.add(cls.grp)
        PublicationMetadata.objects.create(
            material=cls.pub_mat,
            authors="Alice, Bob",
            journal=cls.journal,
            journal_name="ICML",
            publication_date=date(2024, 6, 1),
            publication_year=2024,
            doi="10.1000/f7pub",
        )
        cls.match_target = Material.objects.create(
            title="NoFile Paper",
            uploaded_by=cls.mgr,
            category=cls.cat,
            record_type=Material.RecordType.PUBLICATION,
        )
        cls.match_target.groups.add(cls.grp)
        PublicationMetadata.objects.create(
            material=cls.match_target,
            authors="Carol",
            journal_name="NeurIPS",
            doi="10.1000/f7match",
        )

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.client = Client()
        self.staff_tok = self._issue_token(self.staff, name="staff")
        self.mgr_tok = self._issue_token(self.mgr, name="mgr")
        self.view_tok = self._issue_token(self.viewer, name="view")

    def test_publications_import_bib_and_read_endpoints(self):
        url_imp = reverse("agent_api:publications_import_bib")
        # Validation failures
        for payload in [
            {"bibtex": "", "group_ids": [self.grp.pk]},
            {"bibtex": "x\x00y", "group_ids": [self.grp.pk]},
            {"bibtex": "@article{a, title={T}}", "group_ids": [self.grp.pk], "author_role": "badrole"},
            {"bibtex": "@article{a, title={T}}", "group_ids": [self.grp.pk], "corresponding_authors": "x" * 501},
            {"bibtex": "@article{a, title={T}}", "group_ids": [self.grp.pk], "journal_abbreviation": "x" * 121},
        ]:
            res = self.client.post(
                url_imp,
                data=json.dumps(payload),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            )
            self.assertEqual(res.status_code, 400, payload)

        # Dry run + actual import via multipart
        bib = "@article{f7k2025, title={F7 Bib Paper}, author={Alice Smith}, journal={Nature}, year={2025}, doi={10.1000/f7bib1}}"
        res_dry = self.client.post(
            url_imp,
            data={
                "bibtex": bib,
                "group_ids": str(self.grp.pk),
                "category_id": str(self.cat.pk),
                "dry_run": "true",
                "author_role": "first",
                "entry_overrides": json.dumps([{"author_role": "first", "journal_abbreviation": "Nat."}]),
            },
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_dry.status_code, 200)
        self.assertTrue(res_dry.json()["dry_run"])

        res_imp = self.client.post(
            url_imp,
            data={
                "bibtex": bib,
                "group_ids": str(self.grp.pk),
                "category_id": str(self.cat.pk),
                "dry_run": "false",
            },
            **self._auth_headers(self.mgr_tok),
        )
        self.assertIn(res_imp.status_code, {200, 201})

        # Publications compile + list read filters
        url_list = reverse("agent_api:publications_list")
        self.assertEqual(
            self.client.get(
                f"{url_list}?cas_partition=1区&ccf_rank=A&year_from=2020&year_to=2025&author=Alice&venue=ICML",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                f"{url_list}?year_from=2025&year_to=2020",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        url_comp = reverse("agent_api:publications_compile")
        self.assertEqual(
            self.client.get(
                f"{url_comp}?ids={self.pub_mat.pk}&format=bibtex",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                f"{url_comp}?ids={self.pub_mat.pk}&format=gbt7714",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                f"{url_comp}?ids={self.pub_mat.pk}&format=apa",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )

    def test_publications_match_pdfs_api_edge_cases(self):
        url_match = reverse("agent_api:publications_match_pdfs")
        # JSON without staging_token -> 400
        self.assertEqual(
            self.client.post(
                url_match,
                data=json.dumps({"dry_run": True}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        # Invalid matches override JSON
        pdf = SimpleUploadedFile(
            "10.1000_f7match.pdf", _make_pdf_bytes("10.1000/f7match"), content_type="application/pdf"
        )
        self.assertEqual(
            self.client.post(
                url_match,
                data={"files": pdf, "matches": "{badjson", "dry_run": "true"},
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        # Valid dry_run staging + confirm via JSON staging_token + dict matches override
        pdf2 = SimpleUploadedFile(
            "paper.pdf", _make_pdf_bytes("NoFile Paper 10.1000/f7match"), content_type="application/pdf"
        )
        res_dry = self.client.post(
            url_match,
            data={"files": pdf2, "dry_run": "true"},
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_dry.status_code, 200)
        staging_token = res_dry.json()["staging_token"]
        self.assertTrue(staging_token)

        with patch("library.api.views_write.publications_match._call_enqueue_processing", return_value=None):
            res_apply = self.client.post(
                url_match,
                data=json.dumps(
                    {
                        "staging_token": staging_token,
                        "matches": {"0": self.match_target.pk},
                        "dry_run": False,
                    }
                ),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            )
        self.assertEqual(res_apply.status_code, 200)
        self.match_target.refresh_from_db()
        self.assertIsNotNone(self.match_target.current_version_id)

    def test_materials_governance_lock_lifecycle_and_chunked_api_errors(self):
        # Lock / lifecycle / review
        url_lock = reverse("agent_api:material_lock", args=[self.pub_mat.pk])
        self.assertEqual(
            self.client.post(
                url_lock,
                data=json.dumps({"is_locked": "notabool"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                url_lock,
                data=json.dumps({"is_locked": True}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                url_lock,
                data=json.dumps({"is_locked": False}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )

        self.pub_mat.refresh_from_db()
        url_life = reverse("agent_api:material_lifecycle", args=[self.pub_mat.pk])
        self.assertEqual(
            self.client.post(
                url_life,
                data=json.dumps(
                    {
                        "lifecycle_status": "in_review",
                        "expected_updated_at": self.pub_mat.updated_at.isoformat(),
                    }
                ),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.pub_mat.refresh_from_db()
        url_rev = reverse("agent_api:material_review", args=[self.pub_mat.pk])
        self.assertEqual(
            self.client.post(
                url_rev,
                data=json.dumps(
                    {
                        "due_date": "2026-12-31",
                        "due_note": "Year-end review",
                        "expected_updated_at": self.pub_mat.updated_at.isoformat(),
                    }
                ),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )

        # Chunked upload init validation + init + status & abort via API
        url_init = reverse("agent_api:chunked_upload_init")
        self.assertEqual(
            self.client.post(
                url_init,
                data=json.dumps({"filename": "", "total_size": 12}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                url_init,
                data=json.dumps({"filename": "bad.pdf", "total_size": -1}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        res_init = self.client.post(
            url_init,
            data=json.dumps(
                {
                    "filename": "f7chunk.pdf",
                    "total_size": 12,
                    "group_ids": [self.grp.pk],
                }
            ),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_init.status_code, 201)
        upload_id = res_init.json()["upload_id"]
        url_status = reverse("agent_api:chunked_upload_status", args=[upload_id])
        self.assertEqual(self.client.get(url_status, **self._auth_headers(self.mgr_tok)).status_code, 200)
        url_abort = reverse("agent_api:chunked_upload_abort", args=[upload_id])
        self.assertEqual(self.client.post(url_abort, **self._auth_headers(self.mgr_tok)).status_code, 200)
        # Re-aborting aborted session still handles cleanly
        self.assertIn(self.client.post(url_abort, **self._auth_headers(self.mgr_tok)).status_code, {200, 409})

    def test_chunked_full_cycle_bulk_lifecycle_batch_organize_and_check_hash(self):
        import hashlib

        payload_bytes = _make_pdf_bytes("Chunked API Cycle")
        mid = len(payload_bytes) // 2
        part0, part1 = payload_bytes[:mid], payload_bytes[mid:]
        full_sha = hashlib.sha256(payload_bytes).hexdigest()

        # Full chunked init -> part (raw binary + multipart) -> complete
        res_init = self.client.post(
            reverse("agent_api:chunked_upload_init"),
            data=json.dumps(
                {
                    "filename": "cycle.pdf",
                    "total_size": len(payload_bytes),
                    "chunk_size": mid,
                    "expected_sha256": full_sha,
                    "group_ids": [self.grp.pk],
                    "category_id": self.cat.pk,
                    "tags": "chunk,api",
                    "change_note": "chunked v1",
                    "version_label": "v1",
                }
            ),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_init.status_code, 201)
        uid = res_init.json()["upload_id"]

        # Bad chunk sha256 -> 400
        self.assertEqual(
            self.client.put(
                reverse("agent_api:chunked_upload_part", args=[uid, 0]),
                data=part0,
                content_type="application/octet-stream",
                HTTP_X_CHUNK_SHA256="0" * 64,
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        # Valid chunk 0 (raw binary PUT) & chunk 1 (multipart POST)
        self.assertEqual(
            self.client.put(
                reverse("agent_api:chunked_upload_part", args=[uid, 0]),
                data=part0,
                content_type="application/octet-stream",
                HTTP_X_CHUNK_SHA256=hashlib.sha256(part0).hexdigest(),
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:chunked_upload_part", args=[uid, 1]),
                data={"chunk": SimpleUploadedFile("c1.bin", part1), "chunk_sha256": hashlib.sha256(part1).hexdigest()},
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        with patch("library.api.views_write.materials._call_enqueue_processing", return_value=None):
            res_done = self.client.post(
                reverse("agent_api:chunked_upload_complete", args=[uid]),
                data=json.dumps({"expected_sha256": full_sha}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            )
        self.assertIn(res_done.status_code, {200, 201})
        created_id = res_done.json()["material_id"]

        # check-hash endpoint (hit + miss + validation error)
        url_hash = reverse("agent_api:materials_check_hash")
        self.assertEqual(
            self.client.post(
                url_hash,
                data=json.dumps({"sha256": "bad"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            400,
        )
        res_hash = self.client.post(
            url_hash,
            data=json.dumps({"sha256": full_sha}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_hash.status_code, 200)
        self.assertTrue(res_hash.json()["has_duplicates"])

        # bulk lifecycle + batch organize
        res_bl = self.client.post(
            reverse("agent_api:materials_bulk_lifecycle"),
            data=json.dumps({"material_ids": [created_id], "lifecycle_status": "approved"}),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_bl.status_code, 200)

        mat_obj = Material.objects.get(pk=created_id)
        res_bo = self.client.post(
            reverse("agent_api:materials_batch_organize"),
            data=json.dumps(
                {
                    "items": [{"material_id": created_id, "expected_updated_at": mat_obj.updated_at.isoformat()}],
                    "operations": {"add_tags": ["organized"]},
                }
            ),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_bo.status_code, 200)

    def test_material_adopt_patch_replace_star_notifications_and_bulk_metadata(self):
        # material_detail PATCH (title, tags, description, extra_metadata, optimistic lock 409)
        self.pub_mat.refresh_from_db()
        url_det = reverse("agent_api:material_detail", args=[self.pub_mat.pk])
        self.assertEqual(
            self.client.patch(
                url_det,
                data=json.dumps({"title": "Stale", "expected_updated_at": "2000-01-01T00:00:00+00:00"}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            409,
        )
        res_patch = self.client.patch(
            url_det,
            data=json.dumps(
                {
                    "title": "Deep RL 2024 Revised",
                    "description": "Updated abstract",
                    "tags": ["rl", "updated"],
                    "expected_updated_at": self.pub_mat.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_patch.status_code, 200)

        # material_star + workspace_starred + workspace_recent + notifications
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_star", args=[self.pub_mat.pk]),
                data=json.dumps({"starred": True}),
                content_type="application/json",
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("agent_api:workspace_starred"), **self._auth_headers(self.mgr_tok)).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("agent_api:workspace_recent"), **self._auth_headers(self.mgr_tok)).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("agent_api:notifications_list"), **self._auth_headers(self.mgr_tok)).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:notification_mark_all_read"),
                **self._auth_headers(self.mgr_tok),
            ).status_code,
            200,
        )

        # material_replace + material_adopt_metadata
        self.pub_mat.refresh_from_db()
        with patch("library.api.views_write.materials._call_enqueue_processing", return_value=None):
            res_rep = self.client.post(
                reverse("agent_api:material_replace", args=[self.pub_mat.pk]),
                data={
                    "file": SimpleUploadedFile("r2.pdf", _make_pdf_bytes("R2"), content_type="application/pdf"),
                    "change_note": "API replace",
                    "expected_updated_at": self.pub_mat.updated_at.isoformat(),
                },
                **self._auth_headers(self.mgr_tok),
            )
        self.assertIn(res_rep.status_code, {200, 201})
        ver = MaterialVersion.objects.filter(material=self.pub_mat).order_by("-version_number").first()
        ver.suggested_metadata = {"title": "Suggested Deep RL", "keywords": "rl2,opt", "doi": "10.1000/f7new"}
        ver.save(update_fields=["suggested_metadata"])
        self.pub_mat.refresh_from_db()
        res_ad = self.client.post(
            reverse("agent_api:material_adopt_metadata", args=[self.pub_mat.pk]),
            data=json.dumps(
                {
                    "mode": "selected",
                    "fields": ["title", "keywords", "doi"],
                    "overwrite": True,
                    "expected_updated_at": self.pub_mat.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_ad.status_code, 200)

        # materials_bulk_metadata CSV upload
        csv_f = SimpleUploadedFile(
            "bulk.csv",
            f"id,title,tags\n{self.pub_mat.pk},Bulk API Title,alpha;beta\n".encode(),
            content_type="text/csv",
        )
        res_bm = self.client.post(
            reverse("agent_api:materials_bulk_metadata"),
            data={"file": csv_f, "dry_run": "false"},
            **self._auth_headers(self.mgr_tok),
        )
        self.assertEqual(res_bm.status_code, 200)


class TrackF7ApiBranchExpansionTests(TestCase):
    def setUp(self):
        self.mgr = User.objects.create_user(username="f7_api_mgr", password="pass-user-123")
        self.contrib = User.objects.create_user(username="f7_api_contrib", password="pass-user-123")
        self.outsider = User.objects.create_user(username="f7_api_outsider", password="pass-user-123")
        self.grp = ArchiveGroup.objects.create(name="F7ApiGrp1", is_public=False)
        self.grp2 = ArchiveGroup.objects.create(name="F7ApiGrp2", is_public=False)
        self.grp_pub = ArchiveGroup.objects.create(name="F7ApiPub", is_public=True, allow_public_write=False)
        GroupMembership.objects.create(group=self.grp, user=self.mgr, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.grp2, user=self.mgr, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.grp_pub, user=self.mgr, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(group=self.grp, user=self.contrib, role=GroupMembership.Role.CONTRIBUTOR)
        _, self.mgr_tok = PersonalAccessToken.create_token(
            user=self.mgr, name="f7-mgr", scopes=["read", "write", "delete"]
        )
        _, self.contrib_tok = PersonalAccessToken.create_token(
            user=self.contrib, name="f7-contrib", scopes=["read", "write"]
        )
        from django.core.cache import cache

        cache.clear()

    def _auth(self, tok: str) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {tok}"}

    def test_materials_upload_api_json_dry_run_multipart_dedup_and_validation(self):
        # 1. JSON dry_run=true valid vs invalid false
        res_dry = self.client.post(
            reverse("agent_api:materials_upload"),
            data=json.dumps(
                {
                    "dry_run": True,
                    "group_ids": [self.grp.pk],
                    "title": "F7 API Dry Run",
                    "files": [{"filename": "paper.pdf", "size": 120, "sha256": "a" * 64}],
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_dry.status_code, 200)

        res_bad_json = self.client.post(
            reverse("agent_api:materials_upload"),
            data=json.dumps({"dry_run": False, "group_ids": [self.grp.pk]}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_bad_json.status_code, 400)

        # 2. Multipart upload with metadata + file_manifests
        payload = b"%PDF-1.4\nf7 api upload test bytes\n"
        sha = hashlib.sha256(payload).hexdigest()
        f1 = SimpleUploadedFile("f7_api.pdf", payload, content_type="application/pdf")
        with (
            tempfile.TemporaryDirectory(prefix="teaminfo-f7-api-") as tmpd,
            override_settings(MEDIA_ROOT=tmpd),
        ):
            res_up = self.client.post(
                reverse("agent_api:materials_upload"),
                data={
                    "group_ids": str(self.grp.pk),
                    "metadata": json.dumps({"title": "F7 API Uploaded", "tags": "api;f7"}),
                    "file_manifests": json.dumps([{"filename": "f7_api.pdf", "size": len(payload), "sha256": sha}]),
                    "files": f1,
                },
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_up.status_code, 201)
            created_id = res_up.json()["items"][0]["id"]

            # 3. Duplicate upload -> 409 HASH_DUPLICATE
            f2 = SimpleUploadedFile("f7_api_dup.pdf", payload, content_type="application/pdf")
            res_dup = self.client.post(
                reverse("agent_api:materials_upload"),
                data={"group_ids": str(self.grp.pk), "files": f2},
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_dup.status_code, 409)
            self.assertEqual(res_dup.json()["error"]["code"], "HASH_DUPLICATE")

            # 4. material_replace appends v2 with notes + public upload confirm_public=false check
            created_mat = Material.objects.get(pk=created_id)
            f3 = SimpleUploadedFile("f7_api_v2.pdf", b"%PDF-1.4\nv2 bytes\n", content_type="application/pdf")
            res_nv = self.client.post(
                reverse("agent_api:material_replace", args=[created_id]),
                data={
                    "file": f3,
                    "change_note": "v2 api replace",
                    "version_label": "v2.0",
                    "expected_updated_at": created_mat.updated_at.isoformat(),
                },
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_nv.status_code, 200)
            res_pub_req = self.client.post(
                reverse("agent_api:materials_upload"),
                data={"group_ids": str(self.grp_pub.pk), "files": SimpleUploadedFile("p.txt", b"pub text\n")},
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_pub_req.status_code, 400)

            # 5. allow_duplicate=true creates separate material
            f4 = SimpleUploadedFile("f7_api_sep.pdf", payload, content_type="application/pdf")
            res_sep = self.client.post(
                reverse("agent_api:materials_upload"),
                data={
                    "group_ids": str(self.grp.pk),
                    "allow_duplicate": "true",
                    "files": f4,
                },
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_sep.status_code, 201)

    def test_governance_archive_ops_adopt_conflicts_folders_and_groups_errors(self):
        import io
        import tarfile
        import zipfile

        # Build .zip and .tar.gz materials for extract_zip & convert_to_zip
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("hello.txt", "hello from zip\n")
            zf.writestr("sub/nested.md", "# Nested\n")
        zbytes = zbuf.getvalue()

        tbuf = io.BytesIO()
        with tarfile.open(fileobj=tbuf, mode="w:gz") as tf:
            bdata = b"tar content\n"
            ti = tarfile.TarInfo("doc.txt")
            ti.size = len(bdata)
            tf.addfile(ti, io.BytesIO(bdata))
        tbytes = tbuf.getvalue()

        with (
            tempfile.TemporaryDirectory(prefix="teaminfo-f7-api2-") as tmpd,
            override_settings(MEDIA_ROOT=tmpd),
        ):
            folder = Folder.objects.create(group=self.grp, name="ExtractRoot", created_by=self.mgr)
            mat_zip = Material.objects.create(
                title="ZipMat", uploaded_by=self.mgr, folder=folder, record_type=Material.RecordType.THESIS
            )
            mat_zip.groups.add(self.grp)
            ver_zip = MaterialVersion.objects.create(
                material=mat_zip,
                version_number=1,
                original_name="pack.zip",
                extension=".zip",
                file_size=len(zbytes),
                sha256=hashlib.sha256(zbytes).hexdigest(),
                content_type="application/zip",
                created_by=self.mgr,
                status=MaterialVersion.Status.READY,
                suggested_metadata={"title": "ZipMat", "year": "2024"},
            )
            ver_zip.original_file.save("pack.zip", SimpleUploadedFile("pack.zip", zbytes), save=True)
            mat_zip.current_version = ver_zip
            mat_zip.save(update_fields=["current_version"])

            mat_tar = Material.objects.create(
                title="TarMat", uploaded_by=self.mgr, record_type=Material.RecordType.PROJECT
            )
            mat_tar.groups.add(self.grp)
            ver_tar = MaterialVersion.objects.create(
                material=mat_tar,
                version_number=1,
                original_name="pack.tar.gz",
                extension=".tar.gz",
                file_size=len(tbytes),
                sha256=hashlib.sha256(tbytes).hexdigest(),
                content_type="application/gzip",
                created_by=self.mgr,
                status=MaterialVersion.Status.READY,
                suggested_metadata={"title": "TarMat", "year": "2025"},
            )
            ver_tar.original_file.save("pack.tar.gz", SimpleUploadedFile("pack.tar.gz", tbytes), save=True)
            mat_tar.current_version = ver_tar
            mat_tar.save(update_fields=["current_version"])

            # 1. material_adopt_metadata for THESIS & PROJECT year + duplicate_conflict on PUBLICATION
            for m_obj in (mat_zip, mat_tar):
                m_obj.refresh_from_db()
                res_ad = self.client.post(
                    reverse("agent_api:material_adopt_metadata", args=[m_obj.pk]),
                    data=json.dumps(
                        {
                            "mode": "selected",
                            "fields": ["year"],
                            "expected_updated_at": m_obj.updated_at.isoformat(),
                        }
                    ),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                )
                self.assertEqual(res_ad.status_code, 200)

            pub_a = Material.objects.create(
                title="Pub Existing", uploaded_by=self.mgr, record_type=Material.RecordType.PUBLICATION
            )
            pub_a.groups.add(self.grp)
            PublicationMetadata.objects.create(material=pub_a, doi="10.1234/f7-dup", publication_year=2024)

            pub_b = Material.objects.create(
                title="Pub Candidate", uploaded_by=self.mgr, record_type=Material.RecordType.PUBLICATION
            )
            pub_b.groups.add(self.grp)
            ver_pb = MaterialVersion.objects.create(
                material=pub_b,
                version_number=1,
                original_name="pb.pdf",
                extension=".pdf",
                file_size=10,
                sha256="b" * 64,
                created_by=self.mgr,
                status=MaterialVersion.Status.READY,
                suggested_metadata={"doi": "10.1234/f7-dup"},
            )
            pub_b.current_version = ver_pb
            pub_b.save(update_fields=["current_version"])
            res_conf = self.client.post(
                reverse("agent_api:material_adopt_metadata", args=[pub_b.pk]),
                data=json.dumps(
                    {
                        "mode": "selected",
                        "fields": ["doi"],
                        "expected_updated_at": pub_b.updated_at.isoformat(),
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_conf.status_code, 409)
            self.assertTrue(res_conf.json()["error"]["details"]["duplicate_conflict"])

            # 2. material_extract_zip & material_convert_to_zip
            mat_zip.refresh_from_db()
            res_ext = self.client.post(
                reverse("agent_api:material_extract_zip", args=[mat_zip.pk]),
                data=json.dumps({"target_folder_id": folder.pk}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_ext.status_code, 201)

            mat_tar.refresh_from_db()
            res_conv = self.client.post(
                reverse("agent_api:material_convert_to_zip", args=[mat_tar.pk]),
                data=json.dumps({"expected_updated_at": mat_tar.updated_at.isoformat()}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_conv.status_code, 200)
            self.assertEqual(res_conv.json()["version_number"], 2)

            # 3. material_cross_group_move conflict + move to grp2
            mat_tar.refresh_from_db()
            res_cgm_409 = self.client.post(
                reverse("agent_api:material_cross_group_move", args=[mat_tar.pk]),
                data=json.dumps({"target_group_id": self.grp2.pk, "expected_updated_at": "1999-01-01T00:00:00Z"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_cgm_409.status_code, 409)

            res_cgm_ok = self.client.post(
                reverse("agent_api:material_cross_group_move", args=[mat_tar.pk]),
                data=json.dumps(
                    {
                        "target_group_id": self.grp2.pk,
                        "expected_updated_at": mat_tar.updated_at.isoformat(),
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_cgm_ok.status_code, 200)

            # 4. folder_lock + folder_detail DELETE + folder_restore
            res_lk = self.client.post(
                reverse("agent_api:folder_lock", args=[folder.pk]),
                data=json.dumps({"is_locked": True}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_lk.status_code, 200)
            self.assertTrue(res_lk.json()["is_locked"])

            # Contributor cannot delete locked folder -> 403; manager unlocks -> delete -> restore
            res_del_locked = self.client.delete(
                reverse("agent_api:folder_detail", args=[folder.pk]),
                **self._auth(self.contrib_tok),
            )
            self.assertEqual(res_del_locked.status_code, 403)

            self.client.post(
                reverse("agent_api:folder_lock", args=[folder.pk]),
                data=json.dumps({"is_locked": False}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            res_del_ok = self.client.delete(
                reverse("agent_api:folder_detail", args=[folder.pk]),
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_del_ok.status_code, 200)

            res_rest = self.client.post(
                reverse("agent_api:folder_restore", args=[folder.pk]),
                data=json.dumps({}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_rest.status_code, 200)

            # 5. Groups validation errors
            res_gs_err = self.client.patch(
                reverse("agent_api:project_settings", args=[self.grp.pk]),
                data=json.dumps({"description": "x" * 600}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_gs_err.status_code, 400)

            res_to_err = self.client.post(
                reverse("agent_api:project_transfer_ownership", args=[self.grp.pk]),
                data=json.dumps({"from_username": "no_such_user", "to_username": self.mgr.username}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_to_err.status_code, 404)

            res_ft_err = self.client.post(
                reverse("agent_api:folder_templates"),
                data=json.dumps({"name": "", "nodes": []}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_ft_err.status_code, 400)

            res_gm_404 = self.client.post(
                reverse("agent_api:project_memberships", args=[self.grp.pk]),
                data=json.dumps({"username": "nonexistent_f7_user", "role": "viewer"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_gm_404.status_code, 404)

            # Confirm cross-group move to public group with confirm_public=True + PATCH folder rename
            mat_tar.refresh_from_db()
            res_pub_move = self.client.post(
                reverse("agent_api:material_cross_group_move", args=[mat_tar.pk]),
                data=json.dumps(
                    {
                        "target_group_id": self.grp_pub.pk,
                        "confirm_public": True,
                        "expected_updated_at": mat_tar.updated_at.isoformat(),
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_pub_move.status_code, 200)

            folder.refresh_from_db()
            res_fpatch = self.client.patch(
                reverse("agent_api:folder_detail", args=[folder.pk]),
                data=json.dumps(
                    {
                        "name": "ExtractRootRenamed",
                        "parent_id": None,
                        "expected_updated_at": folder.updated_at.isoformat(),
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_fpatch.status_code, 200)

    def test_api_core_material_update_delete_publications_and_collections_branches(self):
        cat = MaterialCategory.objects.create(name="F7Cat")
        col = MaterialCollection.objects.create(name="F7Col", created_by=self.mgr)
        col.groups.add(self.grp)
        mat = Material.objects.create(title="CoreMat", uploaded_by=self.mgr, category=cat)
        mat.groups.add(self.grp)

        # 1. PATCH material_detail: validation errors + optimistic lock + full metadata update
        res_409 = self.client.patch(
            reverse("agent_api:material_detail", args=[mat.pk]),
            data=json.dumps({"title": "X", "expected_updated_at": "1999-01-01T00:00:00Z"}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_409.status_code, 409)

        res_bad_cat = self.client.patch(
            reverse("agent_api:material_detail", args=[mat.pk]),
            data=json.dumps({"category_id": 999999, "expected_updated_at": mat.updated_at.isoformat()}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_bad_cat.status_code, 400)

        res_patch = self.client.patch(
            reverse("agent_api:material_detail", args=[mat.pk]),
            data=json.dumps(
                {
                    "title": "CoreMat Updated",
                    "description": "new desc",
                    "tags": "tagA;tagB",
                    "category_id": None,
                    "group_ids": [self.grp.pk, self.grp2.pk],
                    "collection_ids": [col.pk],
                    "document_date": "2025-05-01",
                    "extra_metadata": {"source_note": "f7 api note"},
                    "expected_updated_at": mat.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_patch.status_code, 200)

        # 2. DELETE + material_restore
        self.assertEqual(
            self.client.delete(
                reverse("agent_api:material_detail", args=[mat.pk]), **self._auth(self.mgr_tok)
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_restore", args=[mat.pk]),
                data=json.dumps({}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )

        # 3. collections CRUD + collection_items + collection_item_detail
        res_col_patch = self.client.patch(
            reverse("agent_api:collection_detail", args=[col.pk]),
            data=json.dumps(
                {"name": "F7ColRenamed", "description": "updated", "expected_updated_at": col.updated_at.isoformat()}
            ),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_col_patch.status_code, 200)
        self.assertEqual(
            self.client.delete(
                reverse("agent_api:collection_item_detail", args=[col.pk, mat.pk]),
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:collection_items", args=[col.pk]),
                data=json.dumps({"material_id": mat.pk}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                reverse("agent_api:collection_detail", args=[col.pk]), **self._auth(self.mgr_tok)
            ).status_code,
            200,
        )

        # 4. publications_import_bib multipart .bib + .pdf & bad extension 400
        bib_f = SimpleUploadedFile(
            "refs.bib",
            b"@article{f7api,\n  title={API Multipart Bib},\n  author={Doe, Jane},\n  year={2025},\n  doi={10.1234/f7-api-bib}\n}\n",
            content_type="text/x-bibtex",
        )
        bad_att = SimpleUploadedFile("bad.txt", b"not pdf", content_type="text/plain")
        res_bad_att = self.client.post(
            reverse("agent_api:publications_import_bib"),
            data={"bib_file": bib_f, "files": [bad_att], "group_ids": json.dumps([self.grp.pk])},
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_bad_att.status_code, 400)

        bib_f2 = SimpleUploadedFile(
            "refs.bib",
            b"@article{f7api2,\n  title={API Multipart Bib 2},\n  author={Doe, Jane},\n  year={2025}\n}\n",
            content_type="text/x-bibtex",
        )
        pdf_att = SimpleUploadedFile("f7api2.pdf", b"%PDF-1.4\n%f7\n", content_type="application/pdf")
        with (
            tempfile.TemporaryDirectory(prefix="teaminfo-f7-abib-") as tmpd,
            override_settings(MEDIA_ROOT=tmpd),
        ):
            res_bib_ok = self.client.post(
                reverse("agent_api:publications_import_bib"),
                data={
                    "bib_file": bib_f2,
                    "files": [pdf_att],
                    "group_ids": json.dumps([self.grp.pk]),
                    "dry_run": "false",
                },
                **self._auth(self.mgr_tok),
            )
        self.assertIn(res_bib_ok.status_code, (200, 201))

        # 5. publications_list filters
        self.assertEqual(
            self.client.get(
                reverse("agent_api:publications_list"),
                {"year_from": "2020", "year_to": "2026", "cas_partition": "1区", "ccf_rank": "A"},
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )

    def test_api_adopt_full_fields_bulk_json_organize_review_replace_and_chunked(self):
        # 1. material_adopt_metadata full publication fields + blank_only + confirm_duplicate=true
        pub_m = Material.objects.create(
            title="Adopt Target",
            uploaded_by=self.mgr,
            record_type=Material.RecordType.PUBLICATION,
        )
        pub_m.groups.add(self.grp)
        ver_m = MaterialVersion.objects.create(
            material=pub_m,
            version_number=1,
            original_name="p.pdf",
            extension=".pdf",
            file_size=12,
            sha256="d" * 64,
            created_by=self.mgr,
            status=MaterialVersion.Status.READY,
            suggested_metadata={
                "title": "Adopted Title Full",
                "authors": "Zhang, Wei",
                "journal_name": "NeurIPS",
                "volume": "37",
                "issue": "1",
                "pages": "100-110",
                "doi": "10.5555/full.adopt",
                "arxiv_id": "2401.99999",
                "keywords": "rl;llm",
                "abstract": "Full abstract text",
                "year": "2024",
            },
        )
        pub_m.current_version = ver_m
        pub_m.save(update_fields=["current_version"])
        res_ad = self.client.post(
            reverse("agent_api:material_adopt_metadata", args=[pub_m.pk]),
            data=json.dumps(
                {
                    "mode": "selected",
                    "overwrite": True,
                    "confirm_duplicate": True,
                    "expected_updated_at": pub_m.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_ad.status_code, 200)

        # 2. materials_bulk_metadata JSON rows dry_run=true -> dry_run=false
        pub_m.refresh_from_db()
        res_bm_json = self.client.post(
            reverse("agent_api:materials_bulk_metadata"),
            data=json.dumps(
                {
                    "dry_run": False,
                    "atomic_batch": True,
                    "rows": [
                        {
                            "material_id": pub_m.pk,
                            "title": "Bulk JSON Title",
                            "tags": "bulk;json",
                            "expected_updated_at": pub_m.updated_at.isoformat(),
                        }
                    ],
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_bm_json.status_code, 200)

        # 3. material_review + materials_batch_organize
        pub_m.refresh_from_db()
        res_rev = self.client.post(
            reverse("agent_api:material_review", args=[pub_m.pk]),
            data=json.dumps(
                {
                    "assigned_reviewer_id": self.contrib.pk,
                    "due_date": "2026-12-31",
                    "due_note": "Check refs",
                    "expected_updated_at": pub_m.updated_at.isoformat(),
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_rev.status_code, 200)

        fld = Folder.objects.create(group=self.grp, name="OrgApiFld", created_by=self.mgr)
        pub_m.refresh_from_db()
        res_org = self.client.post(
            reverse("agent_api:materials_batch_organize"),
            data=json.dumps(
                {
                    "items": [{"material_id": pub_m.pk, "expected_updated_at": pub_m.updated_at.isoformat()}],
                    "operations": {"folder_id": fld.pk, "add_tags": ["batch_org"]},
                }
            ),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_org.status_code, 200)

        # 4. material_replace error paths (missing file 400, 409 lock)
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_replace", args=[pub_m.pk]),
                data={},
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_replace", args=[pub_m.pk]),
                data={
                    "file": SimpleUploadedFile("r.pdf", b"%PDF-1.4\nx\n", content_type="application/pdf"),
                    "expected_updated_at": "1999-01-01T00:00:00Z",
                },
                **self._auth(self.mgr_tok),
            ).status_code,
            409,
        )

        # 5. Chunked upload API init -> chunk bad sha 400 -> chunk ok -> status -> complete -> abort session
        chunk_bytes = b"%PDF-1.4\nf7 api chunked bytes\n"
        chunk_sha = hashlib.sha256(chunk_bytes).hexdigest()
        with (
            tempfile.TemporaryDirectory(prefix="teaminfo-f7-achunk-") as tmpd,
            override_settings(MEDIA_ROOT=tmpd),
        ):
            res_ci = self.client.post(
                reverse("agent_api:chunked_upload_init"),
                data=json.dumps(
                    {
                        "group_id": self.grp.pk,
                        "filename": "api_chunk.pdf",
                        "total_size": len(chunk_bytes),
                        "expected_sha256": chunk_sha,
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_ci.status_code, 201)
            uid = res_ci.json()["upload_id"]

            # Bad sha rejected
            self.assertEqual(
                self.client.put(
                    reverse("agent_api:chunked_upload_part", args=[uid, 0]),
                    data=chunk_bytes,
                    content_type="application/octet-stream",
                    HTTP_X_CHUNK_SHA256="0" * 64,
                    **self._auth(self.mgr_tok),
                ).status_code,
                400,
            )
            # Good chunk + status + complete
            self.assertEqual(
                self.client.put(
                    reverse("agent_api:chunked_upload_part", args=[uid, 0]),
                    data=chunk_bytes,
                    content_type="application/octet-stream",
                    HTTP_X_CHUNK_SHA256=chunk_sha,
                    **self._auth(self.mgr_tok),
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.get(
                    reverse("agent_api:chunked_upload_status", args=[uid]), **self._auth(self.mgr_tok)
                ).status_code,
                200,
            )
            with patch("library.services.tasks.enqueue_process_version"):
                res_cc = self.client.post(
                    reverse("agent_api:chunked_upload_complete", args=[uid]),
                    data=json.dumps({"expected_sha256": chunk_sha}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                )
            self.assertEqual(res_cc.status_code, 200)

            # Second session abort
            res_ci2 = self.client.post(
                reverse("agent_api:chunked_upload_init"),
                data=json.dumps({"group_id": self.grp.pk, "filename": "abort.pdf", "total_size": 10}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_ci2.status_code, 201)
            uid2 = res_ci2.json()["upload_id"]
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:chunked_upload_abort", args=[uid2]),
                    data=json.dumps({}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                200,
            )

    def test_api_groups_folders_governance_bulk_and_core_validation_paths(self):
        # 1. groups.py: project_memberships DELETE ?user_id=, detail PATCH/DELETE, template create + apply, settings PATCH
        res_mem_add = self.client.post(
            reverse("agent_api:project_memberships", args=[self.grp.pk]),
            data=json.dumps({"username": self.outsider.username, "role": "viewer"}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_mem_add.status_code, 200)
        res_mem_patch = self.client.patch(
            reverse("agent_api:project_membership_detail", args=[self.grp.pk, self.outsider.pk]),
            data=json.dumps({"role": "editor"}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_mem_patch.status_code, 200)
        res_mem_bad_role = self.client.patch(
            reverse("agent_api:project_membership_detail", args=[self.grp.pk, self.outsider.pk]),
            data=json.dumps({"role": "superuser"}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_mem_bad_role.status_code, 400)
        res_mem_del = self.client.delete(
            reverse("agent_api:project_memberships", args=[self.grp.pk]) + f"?user_id={self.outsider.pk}",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_mem_del.status_code, 200)

        staff_u = User.objects.create_user(username="f7_api_tpl_staff", password="pass-user-123", is_staff=True)
        _, staff_tok = PersonalAccessToken.create_token(user=staff_u, name="f7-staff-tpl", scopes=["read", "write"])
        res_tpl = self.client.post(
            reverse("agent_api:folder_templates"),
            data=json.dumps(
                {
                    "name": "F7ApiTpl",
                    "description": "tpl desc",
                    "structure_json": [{"name": "Refs", "children": [{"name": "PDFs"}]}],
                }
            ),
            content_type="application/json",
            **self._auth(staff_tok),
        )
        self.assertEqual(res_tpl.status_code, 201)
        tpl_id = res_tpl.json()["id"]
        res_apply = self.client.post(
            reverse("agent_api:project_apply_template", args=[self.grp.pk]),
            data=json.dumps({"template_id": tpl_id}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_apply.status_code, 200)

        res_set_ok = self.client.patch(
            reverse("agent_api:project_settings", args=[self.grp.pk]),
            data=json.dumps({"description": "Updated grp desc", "allow_public_write": False}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_set_ok.status_code, 200)

        # 2. folders.py validation & conflict branches
        fld = Folder.objects.create(group=self.grp, name="F7FldApi", created_by=self.mgr)
        self.assertEqual(
            self.client.post(
                reverse("agent_api:project_folders", args=[self.grp.pk]),
                data=json.dumps({"name": "F7FldApi"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:folder_lock", args=[fld.pk]),
                data=json.dumps({"is_locked": "not_bool"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:folder_lock", args=[fld.pk]),
                data=json.dumps({"is_locked": True, "expected_updated_at": "1999-01-01T00:00:00Z"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:folder_restore", args=[fld.pk]),
                data=json.dumps({}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            404,
        )

        # 3. governance.py: materials_bulk_metadata JSON rows, materials_bulk_lifecycle, material_review, material_adopt_metadata fields
        m_gov = Material.objects.create(
            title="GovApiMat",
            uploaded_by=self.mgr,
            record_type=Material.RecordType.PUBLICATION,
        )
        m_gov.groups.add(self.grp)
        v_gov = MaterialVersion.objects.create(
            material=m_gov,
            version_number=1,
            original_name="gov.pdf",
            extension=".pdf",
            file_size=10,
            sha256="d" * 64,
            created_by=self.mgr,
            status=MaterialVersion.Status.READY,
            suggested_metadata={
                "authors": "Alice; Bob",
                "journal": "Nature",
                "volume": "12",
                "issue": "3",
                "pages": "10-20",
                "keywords": "ml;nlp",
                "abstract": "Short abstract.",
                "year": "2024",
            },
        )
        m_gov.current_version = v_gov
        m_gov.save(update_fields=["current_version"])

        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_adopt_metadata", args=[m_gov.pk]),
                data=json.dumps(
                    {
                        "mode": "selected",
                        "fields": ["authors", "journal", "volume", "issue", "pages", "keywords", "abstract", "year"],
                        "overwrite": True,
                        "expected_updated_at": m_gov.updated_at.isoformat(),
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        m_gov.refresh_from_db()
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_review", args=[m_gov.pk]),
                data=json.dumps({"due_date": "bad-date"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_review", args=[m_gov.pk]),
                data=json.dumps(
                    {
                        "assigned_reviewer_id": self.contrib.pk,
                        "due_date": "2026-12-31",
                        "due_note": "Check tables",
                        "expected_updated_at": m_gov.updated_at.isoformat(),
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        m_gov.refresh_from_db()
        self.assertEqual(
            self.client.post(
                reverse("agent_api:materials_bulk_metadata"),
                data=json.dumps({"rows": []}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:materials_bulk_metadata"),
                data=json.dumps(
                    {
                        "dry_run": False,
                        "atomic_batch": True,
                        "rows": [{"material_id": m_gov.pk, "title": "GovApiMat JSON Bulk", "tags": "bulk"}],
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:materials_bulk_lifecycle"),
                data=json.dumps({"material_ids": [m_gov.pk], "lifecycle_status": "bogus"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:materials_bulk_lifecycle"),
                data=json.dumps({"material_ids": [m_gov.pk], "lifecycle_status": Material.LifecycleStatus.IN_REVIEW}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        # Forbidden group add on core PATCH -> 403
        grp_hidden = ArchiveGroup.objects.create(name="HiddenApiGrp", is_public=False)
        m_gov.refresh_from_db()
        self.assertIn(
            self.client.patch(
                reverse("agent_api:material_detail", args=[m_gov.pk]),
                data=json.dumps(
                    {"group_ids": [self.grp.pk, grp_hidden.pk], "expected_updated_at": m_gov.updated_at.isoformat()}
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            (403, 404),
        )

    def test_groups_folders_collections_annotations_and_publications_edge_paths(self):
        from django.utils import timezone

        from library.models import (
            ArchiveGroup,
            Folder,
            Material,
            MaterialAnnotation,
            MaterialCollection,
            MaterialVersion,
        )

        # 1. groups.py: project_memberships add/patch/delete + validation + folder_templates CRUD
        self.assertEqual(
            self.client.post(
                reverse("agent_api:project_memberships", args=[self.grp.pk]),
                data=json.dumps({"username": "no_such_user_xyz", "role": "viewer"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:project_memberships", args=[self.grp.pk]),
                data=json.dumps({"user_id": self.contrib.pk, "role": "bogus"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:project_memberships", args=[self.grp.pk]),
                data=json.dumps({"user_id": self.contrib.pk, "role": "contributor"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(
                reverse("agent_api:project_membership_detail", args=[self.grp.pk, self.contrib.pk]),
                data=json.dumps({"role": "bad_role"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.patch(
                reverse("agent_api:project_membership_detail", args=[self.grp.pk, self.contrib.pk]),
                data=json.dumps({"role": "viewer"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                f"{reverse('agent_api:project_memberships', args=[self.grp.pk])}?user_id={self.contrib.pk}",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        # Re-add contrib so subsequent tests have contributor membership intact
        from library.models import GroupMembership

        GroupMembership.objects.update_or_create(
            group=self.grp, user=self.contrib, defaults={"role": GroupMembership.Role.CONTRIBUTOR}
        )

        # non-manager forbidden on folder_templates / memberships
        self.assertEqual(
            self.client.post(
                reverse("agent_api:project_memberships", args=[self.grp.pk]),
                data=json.dumps({"user_id": self.outsider.pk, "role": "viewer"}),
                content_type="application/json",
                **self._auth(self.contrib_tok),
            ).status_code,
            403,
        )

        # 2. folders.py: create/patch/delete/lock/restore edge errors
        f1 = Folder.objects.create(group=self.grp, name="F7ApiFolder1")
        f2 = Folder.objects.create(group=self.grp, parent=f1, name="F7ApiChild")
        self.assertEqual(
            self.client.post(
                reverse("agent_api:project_folders", args=[self.grp.pk]),
                data=json.dumps({"name": "bad/slash"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:project_folders", args=[self.grp.pk]),
                data=json.dumps({"name": "F7ApiFolder1"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        # Delete non-empty f1 cascade soft-deletes; restore f1
        self.assertEqual(
            self.client.delete(
                reverse("agent_api:folder_detail", args=[f1.pk]), **self._auth(self.mgr_tok)
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:folder_restore", args=[f1.pk]),
                data=json.dumps({}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:folder_lock", args=[f2.pk]),
                data=json.dumps({"locked": "not-bool"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.delete(
                reverse("agent_api:folder_detail", args=[f2.pk]), **self._auth(self.mgr_tok)
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent_api:folder_restore", args=[f2.pk]),
                data=json.dumps({}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )

        # 3. collections.py: list/create/detail/patch/items/delete
        res_col = self.client.post(
            reverse("agent_api:collections_list"),
            data=json.dumps({"name": "F7ApiCol", "is_personal": True}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_col.status_code, 201)
        col_id = res_col.json()["id"]
        self.assertEqual(
            self.client.get(
                reverse("agent_api:collection_detail", args=[col_id]), **self._auth(self.mgr_tok)
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(
                reverse("agent_api:collection_detail", args=[col_id]),
                data=json.dumps({"name": "F7ApiColRenamed"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        m_col = Material.objects.create(title="F7ColMat", uploaded_by=self.mgr)
        m_col.groups.add(self.grp)
        self.assertIn(
            self.client.post(
                reverse("agent_api:collection_items", args=[col_id]),
                data=json.dumps({"material_id": m_col.pk}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            (200, 201),
        )
        self.assertEqual(
            self.client.delete(
                reverse("agent_api:collection_item_detail", args=[col_id, m_col.pk]),
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                reverse("agent_api:collection_detail", args=[col_id]),
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(MaterialCollection.objects.filter(pk=col_id, is_active=False).count(), 1)

        # 4. annotations.py: create validation, edit, resolve, delete & ACL
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_annotations", args=[m_col.pk]),
                data=json.dumps({"body": "   "}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        res_ann = self.client.post(
            reverse("agent_api:material_annotations", args=[m_col.pk]),
            data=json.dumps({"body": "First note", "page_number": 1}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_ann.status_code, 201)
        ann_json = res_ann.json()
        ann_id = ann_json["id"]
        ann_obj = MaterialAnnotation.objects.get(pk=ann_id)
        self.assertEqual(
            self.client.patch(
                reverse("agent_api:annotation_detail", args=[ann_id]),
                data=json.dumps(
                    {
                        "body": "Updated note",
                        "expected_updated_at": ann_obj.updated_at.isoformat(),
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                reverse("agent_api:annotation_detail", args=[ann_id]),
                **self._auth(self.contrib_tok),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                reverse("agent_api:annotation_detail", args=[ann_id]),
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        self.assertFalse(MaterialAnnotation.objects.filter(pk=ann_id).exists())

        # 5. publications.py + governance.py: publications list/compile & recycle_bin
        m_pub = Material.objects.create(
            title="F7ApiPub",
            uploaded_by=self.mgr,
            record_type=Material.RecordType.PUBLICATION,
        )
        m_pub.groups.add(self.grp)
        MaterialVersion.objects.create(
            material=m_pub,
            version_number=1,
            original_name="pub.txt",
            extension=".txt",
            file_size=4,
            sha256="p" * 64,
            created_by=self.mgr,
            status=MaterialVersion.Status.READY,
        )
        self.assertEqual(
            self.client.get(
                reverse("agent_api:publications_list"),
                {"group": str(self.grp.pk), "cas_partition": "bogus"},
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                reverse("agent_api:publications_compile"),
                {"group": str(self.grp.pk), "format": "md"},
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        m_del = Material.objects.create(
            title="F7RecMat", uploaded_by=self.mgr, deleted_at=timezone.now(), deleted_by=self.mgr
        )
        m_del.groups.add(self.grp)
        self.assertEqual(
            self.client.post(
                reverse("agent_api:material_restore", args=[m_del.pk]),
                data=json.dumps({}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            200,
        )
        # Private group concealment
        hidden_g = ArchiveGroup.objects.create(name="F7HiddenApiGrp", is_public=False)
        self.assertEqual(
            self.client.get(
                reverse("agent_api:publications_list"),
                {"group": str(hidden_g.pk)},
                **self._auth(self.mgr_tok),
            ).status_code,
            404,
        )

    def test_api_upload_adopt_replace_groups_and_folders_deep_branches(self):
        import tempfile
        from unittest.mock import patch

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from library.models import (
            ArchiveGroup,
            Folder,
            Material,
            MaterialCategory,
            MaterialCollection,
            MaterialVersion,
            PersonalAccessToken,
        )
        from library.services.uploads import ContentSecurityBlockedError

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-api2-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            # 1. upload.py validation & auto-group inference
            u_single = User.objects.create_user(username="f7_single_up", password="pass-user-123")
            g_single = ArchiveGroup.objects.create(name="F7SinglePrivate", is_public=False)
            GroupMembership.objects.create(group=g_single, user=u_single, role=GroupMembership.Role.CONTRIBUTOR)
            _, tok_single = PersonalAccessToken.create_token(
                user=u_single, name="f7-single", scopes=["read", "write"], allowed_groups=[g_single]
            )

            # Single creatable private group omitted -> auto-selected!
            with patch("library.api.views_write.materials.upload._call_enqueue_processing"):
                res_auto = self.client.post(
                    reverse("agent_api:materials_upload"),
                    {
                        "file": SimpleUploadedFile("auto_grp.txt", b"auto group bytes", content_type="text/plain"),
                        "title": "AutoGroupUpload",
                    },
                    **self._auth(tok_single),
                )
            self.assertEqual(res_auto.status_code, 201)

            # Collection from different group -> 400; invalid category/record_type/title/description/doc_date -> 400
            col_other = MaterialCollection.objects.create(name="OtherGrpCol", created_by=self.mgr)
            col_other.groups.add(self.grp)
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:materials_upload"),
                    data=json.dumps(
                        {
                            "dry_run": True,
                            "group_ids": [self.grp2.pk],
                            "collection_ids": [col_other.pk],
                            "files": [{"filename": "a.txt", "size": 5}],
                        }
                    ),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                400,
            )
            cat_inact = MaterialCategory.objects.create(name="InactCatApi", is_active=False)
            for bad_payload in (
                {
                    "dry_run": True,
                    "group_ids": [self.grp.pk],
                    "category_id": cat_inact.pk,
                    "files": [{"filename": "a.txt", "size": 5}],
                },
                {
                    "dry_run": True,
                    "group_ids": [self.grp.pk],
                    "record_type": "invalid_rt",
                    "files": [{"filename": "a.txt", "size": 5}],
                },
                {
                    "dry_run": True,
                    "group_ids": [self.grp.pk],
                    "title": "x" * 256,
                    "files": [{"filename": "a.txt", "size": 5}],
                },
                {
                    "dry_run": True,
                    "group_ids": [self.grp.pk],
                    "description": 123,
                    "files": [{"filename": "a.txt", "size": 5}],
                },
                {
                    "dry_run": True,
                    "group_ids": [self.grp.pk],
                    "document_date": 20250101,
                    "files": [{"filename": "a.txt", "size": 5}],
                },
            ):
                self.assertEqual(
                    self.client.post(
                        reverse("agent_api:materials_upload"),
                        data=json.dumps(bad_payload),
                        content_type="application/json",
                        **self._auth(self.mgr_tok),
                    ).status_code,
                    400,
                )

            # 2. material_replace: ContentSecurityBlockedError 400, stale expected_updated_at 409, warning security_flags
            m_rep = Material.objects.create(title="ApiRepDeep", uploaded_by=self.mgr)
            m_rep.groups.add(self.grp)
            v_rep = MaterialVersion.objects.create(
                material=m_rep,
                version_number=1,
                original_name="r1.txt",
                extension=".txt",
                file_size=3,
                sha256="r" * 64,
                created_by=self.mgr,
                status=MaterialVersion.Status.READY,
            )
            m_rep.current_version = v_rep
            m_rep.save(update_fields=["current_version"])
            with patch(
                "library.api.views_write.materials.upload.scan_upload_content_security",
                side_effect=ContentSecurityBlockedError(
                    flags={"risk_level": "blocked", "reasons": ["clamav_infected"]},
                    message="blocked test",
                ),
            ):
                self.assertEqual(
                    self.client.post(
                        reverse("agent_api:material_replace", args=[m_rep.pk]),
                        {
                            "file": SimpleUploadedFile("bad.txt", b"evil", content_type="text/plain"),
                            "expected_updated_at": m_rep.updated_at.isoformat(),
                        },
                        **self._auth(self.mgr_tok),
                    ).status_code,
                    400,
                )
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:material_replace", args=[m_rep.pk]),
                    {
                        "file": SimpleUploadedFile("r2.txt", b"ok bytes", content_type="text/plain"),
                        "expected_updated_at": "1",
                    },
                    **self._auth(self.mgr_tok),
                ).status_code,
                409,
            )
            with (
                patch(
                    "library.api.views_write.materials.upload.scan_upload_content_security",
                    return_value={"risk_level": "warning", "reasons": ["macro"]},
                ),
                patch("library.api.views_write.materials.upload._call_enqueue_processing"),
            ):
                res_warn = self.client.post(
                    reverse("agent_api:material_replace", args=[m_rep.pk]),
                    {
                        "file": SimpleUploadedFile("r2.txt", b"ok bytes", content_type="text/plain"),
                        "expected_updated_at": m_rep.updated_at.isoformat(),
                        "change_note": "warn replace",
                    },
                    **self._auth(self.mgr_tok),
                )
            self.assertEqual(res_warn.status_code, 200)

            # 3. material_adopt_metadata across THESIS, PROJECT, MATERIAL, PUBLICATION (covering L695-795)
            for rtype, fname in (
                (Material.RecordType.THESIS, "thesis_draft.pdf"),
                (Material.RecordType.PROJECT, "proj_draft.pdf"),
                (Material.RecordType.MATERIAL, "plain_draft.pdf"),
                (Material.RecordType.PUBLICATION, "pub_draft.pdf"),
            ):
                m_ad = Material.objects.create(title=fname, uploaded_by=self.mgr, record_type=rtype)
                m_ad.groups.add(self.grp)
                v_ad = MaterialVersion.objects.create(
                    material=m_ad,
                    version_number=1,
                    original_name=fname,
                    extension=".pdf",
                    file_size=10,
                    sha256="z" * 64,
                    created_by=self.mgr,
                    status=MaterialVersion.Status.READY,
                    suggested_metadata={
                        "title": f"Adopted {rtype}",
                        "description": f"Desc {rtype}",
                        "keywords": ["ml", "ir"],
                        "document_date": "2025-02-03",
                        "author": "Bob Smith",
                        "doi": "10.1000/adopt-1",
                        "arxiv_id": "2501.00001",
                        "year": "2025",
                    },
                )
                m_ad.current_version = v_ad
                m_ad.save(update_fields=["current_version"])
                m_ad.refresh_from_db()
                self.assertEqual(
                    self.client.post(
                        reverse("agent_api:material_adopt_metadata", args=[m_ad.pk]),
                        data=json.dumps(
                            {
                                "mode": "selected",
                                "fields": [
                                    "title",
                                    "description",
                                    "keywords",
                                    "document_date",
                                    "author",
                                    "doi",
                                    "arxiv_id",
                                    "year",
                                ],
                                "overwrite": True,
                                "confirm_duplicate": True,
                                "expected_updated_at": m_ad.updated_at.isoformat(),
                            }
                        ),
                        content_type="application/json",
                        **self._auth(self.mgr_tok),
                    ).status_code,
                    200,
                )

            # 4. groups.py & folders.py error paths
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:project_memberships", args=[self.grp.pk]),
                    data=json.dumps({"user_id": self.contrib.pk, "role": "invalid_role"}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                400,
            )
            # Removing last active manager -> 400
            self.assertEqual(
                self.client.delete(
                    f"{reverse('agent_api:project_memberships', args=[self.grp.pk])}?user_id={self.mgr.pk}",
                    **self._auth(self.mgr_tok),
                ).status_code,
                400,
            )
            # DELETE via ?username= on nonexistent user -> 404
            self.assertEqual(
                self.client.delete(
                    f"{reverse('agent_api:project_memberships', args=[self.grp.pk])}?username=no_such_user_f7",
                    **self._auth(self.mgr_tok),
                ).status_code,
                404,
            )
            # Folders: create, patch rename, lock, delete blocked while locked -> 403/400/409, unlock + delete + restore
            fld_api_res = self.client.post(
                reverse("agent_api:project_folders", args=[self.grp.pk]),
                data=json.dumps({"name": "F7ApiDir"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(fld_api_res.status_code, 201)
            fid = fld_api_res.json()["id"]
            fld_obj = Folder.objects.get(pk=fid)
            self.assertEqual(
                self.client.patch(
                    reverse("agent_api:folder_detail", args=[fid]),
                    data=json.dumps({"name": "F7ApiDirRenamed", "expected_updated_at": fld_obj.updated_at.isoformat()}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:folder_lock", args=[fid]),
                    data=json.dumps({"is_locked": True}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:folder_lock", args=[fid]),
                    data=json.dumps({"is_locked": False}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.delete(
                    reverse("agent_api:folder_detail", args=[fid]),
                    **self._auth(self.mgr_tok),
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:folder_restore", args=[fid]),
                    data=json.dumps({}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                200,
            )
            Folder.objects.filter(pk=fid).exists()

    def test_api_governance_extract_lifecycle_and_groups_templates_validation(self):
        import io
        import tempfile
        from unittest.mock import patch
        import zipfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from library.models import (
            ArchiveGroup,
            Folder,
            FolderTemplate,
            Material,
            MaterialCategory,
            MaterialVersion,
        )

        with tempfile.TemporaryDirectory(prefix="teaminfo-f7-api3-") as tmpd, override_settings(MEDIA_ROOT=tmpd):
            # 1. governance.py: material_lifecycle stale 409 & validation + material_extract_zip errors + material_convert_to_zip 409/400
            fld_g = Folder.objects.create(group=self.grp, name="GovDirApi")
            fld_g2 = Folder.objects.create(group=self.grp2, name="GovDirApi2")
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("doc.txt", "hello zip")
            m_zip = Material.objects.create(title="GovZipApi", uploaded_by=self.mgr, folder=fld_g)
            m_zip.groups.add(self.grp, self.grp2)
            v_zip = MaterialVersion.objects.create(
                material=m_zip,
                version_number=1,
                original_name="gov.zip",
                extension=".zip",
                file_size=len(zbuf.getvalue()),
                sha256="g" * 64,
                content_type="application/zip",
                created_by=self.mgr,
                status=MaterialVersion.Status.READY,
            )
            v_zip.original_file.save("gov.zip", SimpleUploadedFile("gov.zip", zbuf.getvalue()), save=True)
            m_zip.current_version = v_zip
            m_zip.save(update_fields=["current_version"])

            self.assertEqual(
                self.client.post(
                    reverse("agent_api:material_lifecycle", args=[m_zip.pk]),
                    data=json.dumps(
                        {"lifecycle_status": Material.LifecycleStatus.APPROVED, "expected_updated_at": "1"}
                    ),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                409,
            )
            cat_inact = MaterialCategory.objects.create(name="GovInactCat", is_active=False)
            for bad_ex in (
                {"target_folder_id": "bad"},
                {"target_folder_id": 999999},
                {"target_folder_id": fld_g.pk, "group_id": self.grp2.pk},
                {"tags": 123},
                {"category_id": cat_inact.pk},
                {"record_type": "bogus_rt"},
            ):
                expected = 404 if bad_ex.get("target_folder_id") == 999999 else 400
                self.assertEqual(
                    self.client.post(
                        reverse("agent_api:material_extract_zip", args=[m_zip.pk]),
                        data=json.dumps(bad_ex),
                        content_type="application/json",
                        **self._auth(self.mgr_tok),
                    ).status_code,
                    expected,
                )

            # material_extract_zip on multi-group material without folder & omitting group_id -> 400
            m_zip.folder = None
            m_zip.save(update_fields=["folder"])
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:material_extract_zip", args=[m_zip.pk]),
                    data=json.dumps({}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                400,
            )
            self.assertEqual(fld_g2.group_id, self.grp2.pk)

            # material_convert_to_zip 409 stale (on .rar) + 400 already zip
            m_rar = Material.objects.create(title="GovRarApi", uploaded_by=self.mgr)
            m_rar.groups.add(self.grp)
            v_rar = MaterialVersion.objects.create(
                material=m_rar,
                version_number=1,
                original_name="gov.rar",
                extension=".rar",
                file_size=12,
                sha256="q" * 64,
                created_by=self.mgr,
                status=MaterialVersion.Status.READY,
            )
            v_rar.original_file.save("gov.rar", SimpleUploadedFile("gov.rar", b"Rar!\x1a\x07\x01\x00test"), save=True)
            m_rar.current_version = v_rar
            m_rar.save(update_fields=["current_version"])
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:material_convert_to_zip", args=[m_rar.pk]),
                    data=json.dumps({"expected_updated_at": "1"}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                409,
            )
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:material_convert_to_zip", args=[m_zip.pk]),
                    data=json.dumps({"expected_updated_at": m_zip.updated_at.isoformat()}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                400,
            )

            # 2. groups.py: project_memberships GET legacy M2M fallback + folder_templates validation & apply parent_folder_id
            u_legacy_mem = User.objects.create_user(username="f7_legacy_mem", password="pass-user-123")
            u_legacy_mgr = User.objects.create_user(username="f7_legacy_mgr", password="pass-user-123")
            g_leg = ArchiveGroup.objects.create(name="F7LegacyM2MGrp", is_public=False)
            g_leg.managers.add(self.mgr, u_legacy_mgr)
            g_leg.members.add(u_legacy_mem)
            res_mem_list = self.client.get(
                reverse("agent_api:project_memberships", args=[g_leg.pk]),
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(res_mem_list.status_code, 200)
            usernames = {row["username"] for row in res_mem_list.json()["items"]}
            self.assertIn("f7_legacy_mem", usernames)
            self.assertIn("f7_legacy_mgr", usernames)

            # folder_templates validation errors + duplicate 409 + apply with parent_folder_id
            for bad_tpl in (
                {"name": "T1", "group_id": self.grp.pk, "structure_json": "not-list"},
                {"name": "T2", "group_id": self.grp.pk, "structure_json": [{"name": "A"}, {"name": "A"}]},
                {"name": "T3", "group_id": self.grp.pk, "structure_json": [123]},
            ):
                self.assertEqual(
                    self.client.post(
                        reverse("agent_api:folder_templates"),
                        data=json.dumps(bad_tpl),
                        content_type="application/json",
                        **self._auth(self.mgr_tok),
                    ).status_code,
                    400,
                )
            tpl_ok = self.client.post(
                reverse("agent_api:folder_templates"),
                data=json.dumps(
                    {
                        "name": "F7ValidTpl",
                        "group_id": self.grp.pk,
                        "structure_json": [{"name": "RootNode", "description": "desc", "children": ["LeafNode"]}],
                    }
                ),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            )
            self.assertEqual(tpl_ok.status_code, 201)
            tid = tpl_ok.json()["id"]
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:folder_templates"),
                    data=json.dumps({"name": "F7ValidTpl", "group_id": self.grp.pk, "structure_json": ["Again"]}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                400,
            )
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:project_apply_template", args=[self.grp.pk]),
                    data=json.dumps({"template_id": tid, "parent_folder_id": 999999}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:project_apply_template", args=[self.grp.pk]),
                    data=json.dumps({"template_id": tid, "parent_folder_id": fld_g.pk}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                200,
            )
            FolderTemplate.objects.filter(pk=tid).exists()
            with patch("library.api.views_write.materials.upload._call_enqueue_processing"):
                pass

    def test_api_governance_lifecycle_errors_and_annotations_limits(self):
        from unittest.mock import patch

        from library.models import ArchiveGroup, Folder, Material, MaterialAnnotation
        from library.services.material_ops.organize import (
            BulkOrganizeConflictError,
            BulkOrganizeNotFoundError,
            BulkOrganizePermissionError,
            BulkOrganizeValidationError,
        )

        fld = Folder.objects.create(group=self.grp, name="Gov3Dir")
        m_zip = Material.objects.create(title="Gov3Mat", uploaded_by=self.mgr, folder=fld)
        m_zip.groups.add(self.grp, self.grp2)
        for exc_cls, st in (
            (BulkOrganizeConflictError("conflict", []), 409),
            (BulkOrganizePermissionError("perm"), 403),
            (BulkOrganizeNotFoundError("nf"), 404),
            (BulkOrganizeValidationError("val"), 400),
        ):
            with patch(
                "library.api.views_write.materials.governance.transition_material_lifecycle",
                side_effect=exc_cls,
            ):
                self.assertEqual(
                    self.client.post(
                        reverse("agent_api:material_lifecycle", args=[m_zip.pk]),
                        data=json.dumps(
                            {
                                "lifecycle_status": Material.LifecycleStatus.APPROVED,
                                "expected_updated_at": m_zip.updated_at.isoformat(),
                            }
                        ),
                        content_type="application/json",
                        **self._auth(self.mgr_tok),
                    ).status_code,
                    st,
                )

        m_other = Material.objects.create(title="OtherAnnMat3", uploaded_by=self.mgr)
        m_other.groups.add(self.grp)
        ann_other = MaterialAnnotation.objects.create(material=m_other, author=self.mgr, body="other")
        for ann_payload, expected_st in (
            ({"body": "x", "location_hint": 123}, 400),
            ({"body": "x", "location_hint": "h" * 200}, 400),
            ({"body": "x" * 20000}, 400),
            ({"body": "reply", "parent_id": ann_other.pk}, 404),
        ):
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:material_annotations", args=[m_zip.pk]),
                    data=json.dumps(ann_payload),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                expected_st,
            )
        self.assertEqual(
            self.client.patch(
                reverse("agent_api:annotation_detail", args=[ann_other.pk]),
                data=json.dumps({"body": "stale", "expected_updated_at": "1"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            409,
        )
        ArchiveGroup.objects.filter(pk=self.grp.pk).exists()

    def test_api_publications_bib_validation_and_collection_items_edges(self):
        from library.models import (
            ArchiveGroup,
            Folder,
            GroupMembership,
            MaterialCategory,
            MaterialCollection,
            PersonalAccessToken,
        )

        # 1. publications_import_bib: single private creatable group auto-inference + folder/collection/category/override errors
        u_one = User.objects.create_user(username="f7_bib_one", password="pass-user-123")
        g_one = ArchiveGroup.objects.create(name="F7BibOneGrp", is_public=False)
        GroupMembership.objects.create(group=g_one, user=u_one, role=GroupMembership.Role.MANAGER)
        _, tok_one = PersonalAccessToken.create_token(
            user=u_one, name="f7-bib-one", scopes=["read", "write"], allowed_groups=[g_one]
        )
        bib_raw = "@article{b1, title={Auto Group Bib}, author={Alice}, year={2025}}"
        res_bib_auto = self.client.post(
            reverse("agent_api:publications_import_bib"),
            data=json.dumps({"bibtex": bib_raw}),
            content_type="application/json",
            **self._auth(tok_one),
        )
        self.assertEqual(res_bib_auto.status_code, 201)

        fld_g1 = Folder.objects.create(group=self.grp, name="BibApiDir")
        col_g1 = MaterialCollection.objects.create(name="BibApiCol", created_by=self.mgr)
        col_g1.groups.add(self.grp)
        cat_inact = MaterialCategory.objects.create(name="BibInactCat", is_active=False)
        for bad_bib in (
            {"bibtex": bib_raw, "group_ids": [self.grp2.pk], "folder_id": fld_g1.pk},
            {"bibtex": bib_raw, "group_ids": [self.grp.pk], "category_id": cat_inact.pk},
            {"bibtex": bib_raw, "group_ids": [self.grp2.pk], "collection_ids": [col_g1.pk]},
            {"bibtex": bib_raw, "group_ids": [self.grp.pk], "entry_overrides": "not-list"},
            {"bibtex": bib_raw, "group_ids": [999999]},
        ):
            expected = 404 if bad_bib.get("group_ids") == [999999] else 400
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:publications_import_bib"),
                    data=json.dumps(bad_bib),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                expected,
            )

    def test_api_groups_members_templates_and_bib_extra_errors(self):
        from library.models import ArchiveGroup, Folder, FolderTemplate, GroupMembership

        # _resolve_target_user error matrix + role update/removal edges via project members endpoints
        for payload, st in (
            ({"user_id": self.mgr.pk, "username": self.mgr.username, "role": GroupMembership.Role.EDITOR}, 400),
            ({"role": GroupMembership.Role.EDITOR}, 400),
            ({"user_id": "bad", "role": GroupMembership.Role.EDITOR}, 400),
            ({"user_id": 999999, "role": GroupMembership.Role.EDITOR}, 404),
            ({"username": "no_such_user_f7", "role": GroupMembership.Role.EDITOR}, 404),
        ):
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:project_memberships", args=[self.grp.pk]),
                    data=json.dumps(payload),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                st,
            )

        # Folder template over-depth & malformed node validation & invalid parent_folder_id on apply-template
        deep_node = {"name": "L1", "children": []}
        cur = deep_node
        for i in range(2, 35):
            nxt = {"name": f"L{i}", "children": []}
            cur["children"].append(nxt)
            cur = nxt
        for bad_tpl_struct in (
            [deep_node],
            [{"name": 123}],
            [{"name": "Dup"}, {"name": "dup"}],
            [123],
        ):
            self.assertEqual(
                self.client.post(
                    reverse("agent_api:folder_templates"),
                    data=json.dumps({"group_id": self.grp.pk, "name": "TooDeepTpl", "structure_json": bad_tpl_struct}),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                400,
            )
        tpl = FolderTemplate.objects.create(group=self.grp, name="ValidTplF7", structure_json=[{"name": "SubF7"}])
        self.assertEqual(
            self.client.post(
                reverse("agent_api:project_apply_template", args=[self.grp.pk]),
                data=json.dumps({"template_id": tpl.pk, "parent_folder_id": "bad-int"}),
                content_type="application/json",
                **self._auth(self.mgr_tok),
            ).status_code,
            400,
        )
        # Apply valid template under an existing folder
        fld = Folder.objects.create(group=self.grp, name="TplRootF7")
        res_apply = self.client.post(
            reverse("agent_api:project_apply_template", args=[self.grp.pk]),
            data=json.dumps({"template_id": tpl.pk, "parent_folder_id": fld.pk}),
            content_type="application/json",
            **self._auth(self.mgr_tok),
        )
        self.assertEqual(res_apply.status_code, 200)
        self.assertTrue(Folder.objects.filter(group=self.grp, parent=fld, name="SubF7").exists())

        # publications_import_bib additional invalid field formats
        bib_raw = "@article{b2, title={Extra Bad Bib}, author={Bob}, year={2025}}"
        g_view = ArchiveGroup.objects.create(name="F7BibViewerGrp", is_public=False)
        GroupMembership.objects.create(group=g_view, user=self.mgr, role=GroupMembership.Role.VIEWER)
        for bad_bib in (
            {"bibtex_raw": bib_raw, "group_ids": ["bad"]},
            {"bibtex_raw": bib_raw, "group_ids": [g_view.pk]},
            {"bibtex_raw": bib_raw, "group_ids": [self.grp.pk], "folder_id": "bad"},
            {"bibtex_raw": bib_raw, "group_ids": [self.grp.pk], "collection_ids": ["bad"]},
            {"bibtex_raw": bib_raw, "group_ids": [self.grp.pk], "entry_overrides": [{"index": "x"}]},
        ):
            self.assertIn(
                self.client.post(
                    reverse("agent_api:publications_import_bib"),
                    data=json.dumps(bad_bib),
                    content_type="application/json",
                    **self._auth(self.mgr_tok),
                ).status_code,
                {400, 403},
            )
