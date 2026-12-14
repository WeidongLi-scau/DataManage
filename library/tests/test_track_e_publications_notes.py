from __future__ import annotations

import datetime
import io
import json
from pathlib import Path
import re
from unittest.mock import MagicMock, patch
import zipfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.api.serializers import serialize_citations
from library.models import (
    ArchiveGroup,
    CollectionItem,
    Folder,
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
    StarredMaterial,
    UserAccountState,
)
from library.services.exports import (
    build_collection_notes_markdown,
    build_collection_zip,
    build_folder_archive_zip,
    build_material_notes_markdown,
    preview_and_apply_bulk_metadata,
)
from library.services.material_query import (
    accessible_tag_counts,
    apply_material_list_filters,
    apply_material_list_sort,
    build_meili_material_filters,
    build_publication_queryset,
    compute_contextual_facets,
    resolve_starred_ids,
)
from library.services.search.hybrid import _extract_vectors_from_batch_response, fetch_embeddings_batch
from library.services.search.meili import search_document_for_material, update_index_settings
from library.services.watermark import EncryptedPdfWatermarkError, prune_watermark_disk_cache
from library.tests.test_track_d_frontend_reliability import _FAKE_DOM_PREAMBLE, _run_node_vm
from library.views.workspace import SAVED_FILTER_KEYS as PY_SAVED_FILTER_KEYS

REPO_ROOT = Path(__file__).resolve().parents[2]
SEARCH_FILTERS_JS = REPO_ROOT / "library" / "static" / "library" / "js" / "search-filters.js"
User = get_user_model()


def _make_user(username: str, *, security_role=UserAccountState.SecurityRole.STANDARD, is_staff=False):
    user = User.objects.create_user(username=username, password="pw", is_staff=is_staff)
    UserAccountState.objects.create(user=user, must_change_password=False, security_role=security_role)
    return user


@override_settings(MEILI_ENABLED=False)
class TrackEPublicationsFiltersAndSavedScopeTests(TestCase):
    def setUp(self):
        self.user = _make_user("pub_u1")
        self.outsider = _make_user("pub_u2")
        self.grp_open = ArchiveGroup.objects.create(name="Open Pubs", is_active=True, is_public=True)
        self.grp_priv = ArchiveGroup.objects.create(name="Secret Pubs", is_active=True, is_public=False)
        GroupMembership.objects.create(user=self.user, group=self.grp_open, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.outsider, group=self.grp_priv, role=GroupMembership.Role.CONTRIBUTOR)
        self.grp_open.members.add(self.user)
        self.grp_priv.members.add(self.outsider)

        self.folder_open = Folder.objects.create(group=self.grp_open, name="Pubs", created_by=self.user)
        self.folder_priv = Folder.objects.create(group=self.grp_priv, name="Priv", created_by=self.outsider)

        self.j_q1_a = Journal.objects.create(name="IEEE TPAMI", cas_partition="1区", ccf_rank="A")
        self.j_q2_b = Journal.objects.create(name="Pattern Recognition", cas_partition="Q2", ccf_rank="B")

        self.mat_a = Material.objects.create(
            title="Vision Transformer Survey",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder_open,
            uploaded_by=self.user,
        )
        self.mat_a.groups.add(self.grp_open)
        ver_a = MaterialVersion.objects.create(
            material=self.mat_a,
            version_number=1,
            original_file=SimpleUploadedFile("a.txt", b"vision transformer"),
            original_name="a.txt",
            extension=".txt",
            file_size=18,
            sha256="1" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.user,
        )
        self.mat_a.current_version = ver_a
        self.mat_a.save(update_fields=["current_version"])
        PublicationMetadata.objects.create(
            material=self.mat_a,
            authors="Alice Zhang; Bob Li",
            journal_name="IEEE TPAMI",
            journal=self.j_q1_a,
            publication_year=2024,
            publication_date=datetime.date(2024, 5, 1),
            doi="10.1109/TPAMI.2024.0001",
            volume="46",
            issue="5",
            pages="100-115",
        )

        self.mat_b = Material.objects.create(
            title="Classical Clustering Note",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder_open,
            uploaded_by=self.user,
        )
        self.mat_b.groups.add(self.grp_open)
        PublicationMetadata.objects.create(
            material=self.mat_b,
            authors="Carol Wang",
            journal_name="Pattern Recognition",
            journal=self.j_q2_b,
            publication_year=2019,
            doi="10.1016/j.patcog.2019.01",
        )

        # Private publication in non-member group (must be concealed)
        self.mat_priv = Material.objects.create(
            title="Classified Q1 A Paper",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder_priv,
            uploaded_by=self.outsider,
        )
        self.mat_priv.groups.add(self.grp_priv)
        PublicationMetadata.objects.create(
            material=self.mat_priv,
            authors="Secret Author",
            journal=self.j_q1_a,
            publication_year=2024,
        )

    def test_cas_ccf_year_range_pipeline_and_meili_schema(self):
        with (
            patch("library.services.search.meili.requests.patch") as mock_patch,
            patch("library.services.search.meili._wait_for_task"),
        ):
            mock_patch.return_value = MagicMock(status_code=202, ok=True, json=lambda: {"taskUid": 1}, text="")
            update_index_settings()
        sent_settings = mock_patch.call_args.kwargs["json"]
        self.assertIn("cas_partition", sent_settings["filterableAttributes"])
        self.assertIn("ccf_rank", sent_settings["filterableAttributes"])
        self.assertIn("effective_year", sent_settings["filterableAttributes"])

        meili_filters = build_meili_material_filters(cas_partition="Q1", ccf_rank="a", year_from=2023, year_to=2025)
        self.assertTrue(any("cas_partition" in f for f in meili_filters))
        self.assertTrue(any("ccf_rank" in f for f in meili_filters))
        self.assertIn("effective_year >= 2023", meili_filters)

        doc = search_document_for_material(self.mat_a)
        self.assertEqual(doc["cas_partition"], "1区")
        self.assertEqual(doc["ccf_rank"], "A")
        self.assertEqual(doc["effective_year"], 2024)

        # Service query: Q1 alias matches "1区", PAT token isolation hides mat_priv
        _, raw_pat = PersonalAccessToken.create_token(
            user=self.user,
            name="q-pat",
            scopes=["read"],
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        # Re-fetch token instance to pass token=
        pat_obj = PersonalAccessToken.objects.get(user=self.user, name="q-pat")
        pub_qs = build_publication_queryset(
            self.user,
            {"cas_partition": "Q1", "ccf_rank": "a", "year_from": "2023", "year_to": "2025"},
            token=pat_obj,
        )
        hit_ids = list(pub_qs.values_list("pk", flat=True))
        self.assertEqual(hit_ids, [self.mat_a.pk])

        # Web publications & home views with filters + summary chips
        self.client.force_login(self.user)
        pub_resp = self.client.get(reverse("publications"), {"cas_partition": "Q1", "year_from": "2023"})
        self.assertEqual(pub_resp.status_code, 200)
        self.assertContains(pub_resp, "Vision Transformer Survey")
        self.assertNotContains(pub_resp, "Classical Clustering Note")
        self.assertNotContains(pub_resp, "Classified Q1 A Paper")
        self.assertIn("partition_summary", pub_resp.context)
        self.assertIn("ccf_summary", pub_resp.context)

        home_resp = self.client.get(reverse("home"), {"ccf_rank": "B", "year_to": "2020"})
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, "Classical Clustering Note")
        self.assertNotContains(home_resp, "Vision Transformer Survey")

        compile_cfg_resp = self.client.get(
            reverse("publications_compile"),
            {"cas_partition": "1区", "ccf_rank": "A", "year_from": "2023", "year_to": "2025"},
        )
        self.assertEqual(compile_cfg_resp.status_code, 200)
        self.assertContains(compile_cfg_resp, "配置年度 / 基金科研成果汇编包")

        compile_resp = self.client.get(
            reverse("publications_compile"),
            {"cas_partition": "1区", "ccf_rank": "A", "year_from": "2023", "year_to": "2025", "download": "1"},
        )
        self.assertEqual(compile_resp.status_code, 200)
        compile_zip = b"".join(compile_resp.streaming_content)
        with zipfile.ZipFile(io.BytesIO(compile_zip)) as zf:
            summary_txt = (
                zf.read("SUMMARY.md").decode("utf-8")
                if "SUMMARY.md" in zf.namelist()
                else "\n".join(
                    zf.read(n).decode("utf-8", errors="ignore")
                    for n in zf.namelist()
                    if n.endswith((".md", ".bib", ".json"))
                )
            )
            self.assertIn("Vision Transformer Survey", summary_txt)
            self.assertNotIn("Classical Clustering Note", summary_txt)

        # Web resilience on invalid/oversized/unicode group & invalid ranges (must stay 200, no 500)
        bad_web = self.client.get(
            reverse("publications"),
            {"group": "文字" * 200, "cas_partition": "9区", "ccf_rank": "Z", "year_from": "2025", "year_to": "2020"},
        )
        self.assertEqual(bad_web.status_code, 200)

        # API validation (400) & inaccessible group concealment (404)
        self.client.logout()
        auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}
        r_bad_range = self.client.get(
            reverse("agent_api:publications_list"), {"year_from": "2025", "year_to": "2020"}, **auth
        )
        self.assertEqual(r_bad_range.status_code, 400)
        r_bad_part = self.client.get(reverse("agent_api:publications_list"), {"cas_partition": "Q9"}, **auth)
        self.assertEqual(r_bad_part.status_code, 400)
        r_priv_grp = self.client.get(reverse("agent_api:publications_list"), {"group": str(self.grp_priv.pk)}, **auth)
        self.assertEqual(r_priv_grp.status_code, 404)

    def test_saved_filter_scope_isolation_api_and_js_vm_parity(self):
        # Same name allowed in "home" vs "publications", duplicate within same scope raises IntegrityError
        sf_home = SavedFilter.objects.create(
            user=self.user, scope=SavedFilter.Scope.HOME, name="MyPreset", query_string="q=home"
        )
        sf_pub = SavedFilter.objects.create(
            user=self.user, scope=SavedFilter.Scope.PUBLICATIONS, name="MyPreset", query_string="ccf_rank=A"
        )
        self.assertNotEqual(sf_home.pk, sf_pub.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SavedFilter.objects.create(
                user=self.user, scope=SavedFilter.Scope.HOME, name="MyPreset", query_string="q=dup"
            )

        self.client.force_login(self.user)
        home_page = self.client.get(reverse("home"))
        self.assertEqual(home_page.status_code, 200)
        pub_page = self.client.get(reverse("publications"))
        self.assertEqual(pub_page.status_code, 200)
        self.assertContains(pub_page, "ccf_rank=A")

        # API ?scope= filtering & 400 on invalid scope
        _, raw_pat = PersonalAccessToken.create_token(
            user=self.user,
            name="sf-pat",
            scopes=["read", "write"],
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        self.client.logout()
        auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}

        r_list_pub = self.client.get(reverse("agent_api:saved_filters"), {"scope": "publications"}, **auth)
        self.assertEqual(r_list_pub.status_code, 200)
        items = r_list_pub.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["scope"], "publications")

        r_bad_scope = self.client.post(
            reverse("agent_api:saved_filters"),
            data=json.dumps({"name": "Bad", "scope": "unknown", "query_string": "q=x"}),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_bad_scope.status_code, 400)

        # SAVED_FILTER_KEYS JS <-> Python parity
        js_src = SEARCH_FILTERS_JS.read_text(encoding="utf-8")
        m = re.search(r"const SAVED_FILTER_KEYS = \[(.*?)\];", js_src, re.DOTALL)
        self.assertIsNotNone(m)
        js_keys = tuple(re.findall(r'"([^"]+)"', m.group(1)))
        self.assertEqual(js_keys, PY_SAVED_FILTER_KEYS)

        # Node VM check for scoped PRESET_KEY and guarded selectors on /publications/ (#pub-filter-q)
        vm_script = (
            _FAKE_DOM_PREAMBLE
            + r"""
const fs = require("node:fs");
const vm = require("node:vm");
const payload = JSON.parse(fs.readFileSync(0, "utf-8"));
const source = fs.readFileSync(payload.jsPath, "utf-8");

const docEl = new FakeElement("html");
docEl._isRoot = true;
const body = new FakeElement("body");
docEl.append(body);

const form = new FakeElement("form", { id: "pub-filter-form" });
form.setAttribute("data-saved-filter-source-form", "");
const qInput = new FakeElement("input", { id: "pub-filter-q", name: "q", value: "llm" });
form.append(qInput);

const disc = new FakeElement("details");
disc.setAttribute("data-save-filter-disclosure", "");
const saveForm = new FakeElement("form");
saveForm.setAttribute("data-save-filter-form", "");
const nameIn = new FakeElement("input", { id: "save-filter-name", value: "Q1-LLM" });
saveForm.append(nameIn);
disc.append(saveForm);

const presetBar = new FakeElement("div");
presetBar.setAttribute("data-saved-presets", "");
presetBar.dataset.serverSynced = "1";
presetBar.dataset.userId = "77";
presetBar.dataset.filterScope = "publications";
presetBar.dataset.baseUrl = "/publications/";
const presetList = new FakeElement("div");
presetList.setAttribute("data-preset-list", "");
const ssrChip = new FakeElement("span");
ssrChip.setAttribute("data-preset-chip", "");
ssrChip.dataset.filterId = "9";
ssrChip.dataset.label = "Q1-LLM";
ssrChip.dataset.query = "ccf_rank=A";
presetList.append(ssrChip);
presetBar.append(presetList);
body.append(form, disc, presetBar);

const storageMap = new Map();
const docListeners = {};
const document = {
  body,
  documentElement: docEl,
  createElement: (t) => new FakeElement(t),
  createTextNode: (t) => ({ nodeType: 3, textContent: String(t || "") }),
  querySelector: (sel) => docEl.querySelector(sel),
  querySelectorAll: (sel) => docEl.querySelectorAll(sel),
  getElementById: (id) => docEl.querySelector("#" + id),
  addEventListener: (t, f) => (docListeners[t] ||= []).push(f),
  dispatchEvent: (ev) => (docListeners[ev.type] || []).forEach((fn) => fn(ev)),
};
globalThis.__docRef = document;

const lsProxy = {
  getItem: (k) => storageMap.get(k) ?? null,
  setItem: (k, v) => storageMap.set(k, String(v)),
  removeItem: (k) => storageMap.delete(k),
};
const windowObj = {
  location: { href: "http://127.0.0.1/publications/?ccf_rank=A", search: "?ccf_rank=A", pathname: "/publications/" },
  localStorage: lsProxy,
  TeamInfoCore: { getCsrfToken: () => "csrf", showToast: () => {}, announce: () => {} },
  addEventListener: () => {},
};
const sandbox = {
  ..._SHARED_DOM_GLOBALS,
  window: windowObj,
  localStorage: lsProxy,
  document,
  URLSearchParams,
  URL,
  AbortController,
  Event: class { constructor(t) { this.type = t; } },
  setTimeout,
  clearTimeout,
  console,
};
vm.runInNewContext(source, sandbox);
(docListeners.DOMContentLoaded || []).forEach((fn) => fn());
saveForm.dispatchEvent({ type: "submit", bubbles: true });
console.log(JSON.stringify({ keys: Array.from(storageMap.keys()), chipCount: presetList.querySelectorAll(".preset-chip").length }));
"""
        )
        vm_res = _run_node_vm(vm_script, {"jsPath": str(SEARCH_FILTERS_JS)})
        self.assertIn("teaminfo:saved-filters:u77:publications", vm_res["keys"])
        self.assertEqual(vm_res["chipCount"], 1)
        self.assertIn("`${PRESET_KEY}:u${userId}:${filterScope}`", js_src)


@override_settings(MEILI_ENABLED=False)
class TrackENotesExportAndCitationsTests(TestCase):
    def setUp(self):
        self.author = _make_user("notes_author")
        self.peer = _make_user("notes_peer")
        self.outsider = _make_user("notes_outsider")

        self.grp_shared = ArchiveGroup.objects.create(name="Shared Notes Lab", is_active=True, is_public=False)
        self.grp_secret = ArchiveGroup.objects.create(
            name="Secret Notes Lab",
            is_active=True,
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
        )
        GroupMembership.objects.create(user=self.author, group=self.grp_shared, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.peer, group=self.grp_shared, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.author, group=self.grp_secret, role=GroupMembership.Role.CONTRIBUTOR)
        self.grp_shared.members.add(self.author, self.peer)
        self.grp_secret.members.add(self.author)

        self.f_shared = Folder.objects.create(group=self.grp_shared, name="SharedDir", created_by=self.author)
        self.f_secret = Folder.objects.create(group=self.grp_secret, name="SecretDir", created_by=self.author)

        self.mat_shared = Material.objects.create(
            title="Public Note Paper", folder=self.f_shared, uploaded_by=self.author
        )
        self.mat_shared.groups.add(self.grp_shared)
        v1 = MaterialVersion.objects.create(
            material=self.mat_shared,
            version_number=1,
            original_file=SimpleUploadedFile("shared.txt", b"shared file payload"),
            original_name="shared.txt",
            extension=".txt",
            file_size=19,
            sha256="a" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.author,
        )
        self.mat_shared.current_version = v1
        self.mat_shared.save(update_fields=["current_version"])
        self.journal = Journal.objects.create(name="NeurIPS", cas_partition="1区", ccf_rank="A")
        PublicationMetadata.objects.create(
            material=self.mat_shared,
            authors="Ada Lovelace; Alan Turing",
            journal_name="NeurIPS",
            journal=self.journal,
            publication_year=2024,
            doi="10.5555/neurips.2024.1",
            pages="1-12",
        )
        MaterialAnnotation.objects.create(
            material=self.mat_shared, author=self.author, body="Shared key takeaway", location_hint="第 2 页"
        )

        # Secret material that peer MUST NOT see anywhere (neither directly nor inside mixed collection)
        self.mat_secret = Material.objects.create(title="Secret Paper", folder=self.f_secret, uploaded_by=self.author)
        self.mat_secret.groups.add(self.grp_secret)
        v_sec = MaterialVersion.objects.create(
            material=self.mat_secret,
            version_number=1,
            original_file=SimpleUploadedFile("sec.txt", b"secret payload"),
            original_name="sec.txt",
            extension=".txt",
            file_size=14,
            sha256="b" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.author,
        )
        self.mat_secret.current_version = v_sec
        self.mat_secret.save(update_fields=["current_version"])
        MaterialAnnotation.objects.create(
            material=self.mat_secret, author=self.author, body="CLASSIFIED_ANNOTATION_LEAK"
        )

        # Mixed shared collection containing BOTH shared & secret material
        self.col_shared = MaterialCollection.objects.create(name="Reading List", created_by=self.author)
        self.col_shared.groups.add(self.grp_shared)
        CollectionItem.objects.create(
            collection=self.col_shared, material=self.mat_shared, position=1, curator_note="Visible curator note"
        )
        CollectionItem.objects.create(
            collection=self.col_shared, material=self.mat_secret, position=2, curator_note="SECRET_CURATOR_LEAK"
        )

        # Secret-only collection attached to mat_shared
        self.col_secret = MaterialCollection.objects.create(name="SECRET_COL_NAME", created_by=self.author)
        self.col_secret.groups.add(self.grp_secret)
        CollectionItem.objects.create(
            collection=self.col_secret, material=self.mat_shared, position=1, curator_note="SECRET_COL_CURATOR_NOTE"
        )

    def test_six_citation_formats_and_acl_filtered_notes_markdown(self):
        cites = serialize_citations(self.mat_shared)
        self.assertEqual(set(cites.keys()), {"bibtex", "gbt7714", "apa", "ieee", "ris", "csljson"})
        self.assertIn("TY  - ", cites["ris"])
        self.assertIsInstance(cites["csljson"], dict)

        # Peer exporting mat_shared notes gets shared annotation & Visible curator note, NEVER secret collection note
        md_peer = build_material_notes_markdown(self.mat_shared, self.peer)
        self.assertIn("Shared key takeaway", md_peer)
        self.assertIn("Visible curator note", md_peer)
        self.assertNotIn("SECRET_COL_NAME", md_peer)
        self.assertNotIn("SECRET_COL_CURATOR_NOTE", md_peer)

        # Peer exporting col_shared notes NEVER sees mat_secret or SECRET_CURATOR_LEAK
        col_md_peer = build_collection_notes_markdown(self.col_shared, self.peer)
        self.assertIn("Public Note Paper", col_md_peer)
        self.assertIn("Visible curator note", col_md_peer)
        self.assertNotIn("Secret Paper", col_md_peer)
        self.assertNotIn("CLASSIFIED_ANNOTATION_LEAK", col_md_peer)
        self.assertNotIn("SECRET_CURATOR_LEAK", col_md_peer)

    def test_notes_web_api_and_zip_include_notes_flag(self):
        self.client.force_login(self.peer)
        r_web = self.client.get(reverse("material_export_notes", args=[self.mat_shared.pk]))
        self.assertEqual(r_web.status_code, 200)
        self.assertIn("text/markdown", r_web["Content-Type"])
        self.assertIn(f"material-{self.mat_shared.pk}-notes.md", r_web["Content-Disposition"])
        self.assertIn("Shared key takeaway", r_web.content.decode("utf-8"))

        # Outsider gets 404 concealment
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse("material_export_notes", args=[self.mat_shared.pk])).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("collection_export_notes", args=[self.col_shared.pk])).status_code, 404
        )

        # API JSON / ?format=md / Accept: text/markdown / 400 invalid format / PAT group scope
        _, raw_pat = PersonalAccessToken.create_token(
            user=self.peer,
            name="notes-pat",
            scopes=["read"],
            allowed_groups=[self.grp_shared],
            expires_at=timezone.now() + timezone.timedelta(days=1),
        )
        self.client.logout()
        auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_pat}"}

        r_json = self.client.get(reverse("agent_api:material_notes", args=[self.mat_shared.pk]), **auth)
        self.assertEqual(r_json.status_code, 200)
        self.assertIn("Shared key takeaway", r_json.json()["markdown"])

        r_md = self.client.get(
            reverse("agent_api:collection_notes", args=[self.col_shared.pk]), {"format": "md"}, **auth
        )
        self.assertEqual(r_md.status_code, 200)
        self.assertIn("text/markdown", r_md["Content-Type"])
        self.assertNotIn("SECRET_CURATOR_LEAK", r_md.content.decode("utf-8"))

        r_accept = self.client.get(
            reverse("agent_api:material_notes", args=[self.mat_shared.pk]),
            HTTP_ACCEPT="text/markdown",
            **auth,
        )
        self.assertEqual(r_accept.status_code, 200)
        self.assertIn("text/markdown", r_accept["Content-Type"])

        r_bad_fmt = self.client.get(
            reverse("agent_api:material_notes", args=[self.mat_shared.pk]), {"format": "docx"}, **auth
        )
        self.assertEqual(r_bad_fmt.status_code, 400)

        r_sec_404 = self.client.get(reverse("agent_api:material_notes", args=[self.mat_secret.pk]), **auth)
        self.assertEqual(r_sec_404.status_code, 404)

        # ZIP export: default omits NOTES.md; include_notes=True adds NOTES.md & MANIFEST has_notes=True
        out_default, _ = build_collection_zip(self.col_shared, self.peer, include_notes=False)
        with zipfile.ZipFile(io.BytesIO(out_default.read())) as zf:
            names = zf.namelist()
            self.assertNotIn("NOTES.md", names)
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertFalse(manifest.get("has_notes", False))

        r_zip = self.client.get(
            reverse("agent_api:collection_export", args=[self.col_shared.pk]), {"include_notes": "1"}, **auth
        )
        self.assertEqual(r_zip.status_code, 200)
        zip_bytes = b"".join(r_zip.streaming_content)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = zf.namelist()
            self.assertIn("NOTES.md", names)
            notes_txt = zf.read("NOTES.md").decode("utf-8")
            self.assertIn("Shared key takeaway", notes_txt)
            self.assertNotIn("SECRET_CURATOR_LEAK", notes_txt)
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertTrue(manifest.get("has_notes"))

        # Web collection_export_notes 200 & collection_export?include_notes=1; API collection_notes JSON / 400 / 404
        self.client.force_login(self.peer)
        r_col_web = self.client.get(reverse("collection_export_notes", args=[self.col_shared.pk]))
        self.assertEqual(r_col_web.status_code, 200)
        self.assertIn(f"collection-{self.col_shared.pk}-notes.md", r_col_web["Content-Disposition"])
        self.assertIn("Public Note Paper", r_col_web.content.decode("utf-8"))

        r_col_zip_web = self.client.get(reverse("collection_export", args=[self.col_shared.pk]), {"include_notes": "1"})
        self.assertEqual(r_col_zip_web.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(b"".join(r_col_zip_web.streaming_content))) as zf:
            self.assertIn("NOTES.md", zf.namelist())

        self.client.logout()
        r_col_json = self.client.get(reverse("agent_api:collection_notes", args=[self.col_shared.pk]), **auth)
        self.assertEqual(r_col_json.status_code, 200)
        self.assertIn("Public Note Paper", r_col_json.json()["markdown"])
        self.assertEqual(
            self.client.get(
                reverse("agent_api:collection_notes", args=[self.col_shared.pk]), {"format": "invalid"}, **auth
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(reverse("agent_api:collection_notes", args=[self.col_secret.pk]), **auth).status_code, 404
        )

        # Web saved_filters POST/edit/delete across scopes + error paths
        self.client.force_login(self.author)
        r_sf_bad = self.client.post(
            reverse("saved_filters"),
            {"name": "BadScope", "scope": "invalid", "query_string": "q=abc"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_sf_bad.status_code, 400)
        r_sf_empty = self.client.post(
            reverse("saved_filters"),
            {"name": "EmptyQ", "scope": "publications", "query_string": ""},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_sf_empty.status_code, 400)
        r_sf_ok = self.client.post(
            reverse("saved_filters"),
            {"name": "QuickPub", "scope": "publications", "query_string": "ccf_rank=A", "mode": "quick"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_sf_ok.status_code, 201)
        sf_id = r_sf_ok.json()["filter"]["id"]
        # Re-posting same query in quick mode updates existing row (200)
        r_sf_same = self.client.post(
            reverse("saved_filters"),
            {"name": "QuickPub", "scope": "publications", "query_string": "ccf_rank=A", "mode": "quick"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_sf_same.status_code, 200)
        # Edit & delete via Web
        self.assertEqual(
            self.client.post(
                reverse("saved_filter_edit", args=[sf_id]),
                {"name": "RenamedPub"},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse("saved_filter_delete", args=[sf_id]),
                {},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            ).status_code,
            200,
        )

    def test_exports_bulk_metadata_preview_and_apply_and_query_sorts(self):
        cat = MaterialCategory.objects.create(name="ML Systems", is_active=True)
        cat_extra = MaterialCategory.objects.create(name="Datasets", is_active=True)
        journal_obj = Journal.objects.create(name="BulkTestJournal", is_active=True)
        secret_grp = ArchiveGroup.objects.create(name="BulkSecretGrp")
        secret_mat = Material.objects.create(
            title="Secret Hidden",
            record_type=Material.RecordType.MATERIAL,
            uploaded_by=self.outsider,
        )
        secret_mat.groups.add(secret_grp)

        doc_mat = Material.objects.create(
            title="Doc Item",
            description="Old desc",
            tags="alpha",
            record_type=Material.RecordType.MATERIAL,
            category=cat,
            document_date=datetime.date(2024, 1, 15),
            uploaded_by=self.author,
        )
        doc_mat.groups.add(self.grp_shared)

        pub_mat = Material.objects.create(
            title="Pub Editable",
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.author,
        )
        pub_mat.groups.add(self.grp_shared)
        PublicationMetadata.objects.create(material=pub_mat, authors="Init", publication_year=2023)

        # Dry-run across valid, error, acl_error, conflict, unchanged rows
        rows_dry = [
            {"material_id": "invalid-id"},
            {"material_id": str(secret_mat.pk), "title": "Leak"},
            {
                "material_id": str(doc_mat.pk),
                "expected_updated_at": "1999-01-01T00:00:00+00:00",
                "title": "Stale",
            },
            {
                "material_id": str(doc_mat.pk),
                "category": "MissingCat",
                "tags": "   ",
                "record_type": "no_such_type",
                "document_date": "bad-date",
                "lifecycle_status": "no_such_lc",
                "authors": "Not Allowed On Doc",
            },
            {
                "material_id": str(doc_mat.pk),
                "title": "Doc Item",
            },
            {
                "material_id": str(doc_mat.pk),
                "lifecycle_status": Material.LifecycleStatus.ARCHIVED,
            },
            {
                "material_id": str(pub_mat.pk),
                "authors": "Alice; Bob",
                "author_role": "bad_role",
                "publication_year": "1200",
                "publication_month": "19",
                "publication_date": "bad",
            },
            {
                "material_id": str(pub_mat.pk),
                "title": "Pub Editable Updated",
                "category": str(cat_extra.pk),
                "tags": "alpha, beta",
                "authors": "Alice, Bob",
                "author_role": "first",
                "corresponding_authors": "Alice",
                "publication_date": "2024-05-10",
                "journal_name": journal_obj.name,
                "volume": "12",
                "issue": "3",
                "pages": "10-22",
                "doi": "10.1000/updated.2024",
                "url": "https://example.org/updated",
            },
        ]
        dry_res = preview_and_apply_bulk_metadata(self.author, rows_dry, dry_run=True)
        self.assertGreaterEqual(dry_res["acl_error_count"], 2)
        self.assertGreaterEqual(dry_res["conflict_count"], 1)
        self.assertGreaterEqual(dry_res["error_count"], 2)
        self.assertGreaterEqual(dry_res["valid_count"], 2)

        # Confirm apply with __CLEAR__ on doc_mat + full update on pub_mat
        rows_apply = [
            {
                "material_id": str(doc_mat.pk),
                "description": "__CLEAR__",
                "category": "__CLEAR__",
                "tags": "__CLEAR__",
                "document_date": "__CLEAR__",
                "record_type": Material.RecordType.MATERIAL,
            },
            {
                "material_id": str(pub_mat.pk),
                "title": "Pub Editable Updated",
                "category": cat_extra.name,
                "authors": "Alice, Bob",
                "author_role": "first",
                "corresponding_authors": "Alice",
                "publication_date": "2024-05-10",
                "journal_name": journal_obj.name,
                "volume": "12",
                "issue": "3",
                "pages": "10-22",
                "doi": "10.1000/updated.2024",
                "url": "https://example.org/updated",
            },
        ]
        apply_res = preview_and_apply_bulk_metadata(self.author, rows_apply, dry_run=False, atomic_batch=True)
        self.assertEqual(apply_res["updated_count"], 2)
        doc_mat.refresh_from_db()
        pub_mat.refresh_from_db()
        self.assertEqual(doc_mat.description, "")
        self.assertIsNone(doc_mat.category_id)
        self.assertEqual(doc_mat.tags, "")
        self.assertIsNone(doc_mat.document_date)
        self.assertEqual(pub_mat.publication.doi, "10.1000/updated.2024")
        self.assertEqual(pub_mat.publication.publication_year, 2024)

        # Clear pub fields with __CLEAR__
        clear_pub_res = preview_and_apply_bulk_metadata(
            self.author,
            [
                {
                    "material_id": str(pub_mat.pk),
                    "authors": "__CLEAR__",
                    "author_role": "__CLEAR__",
                    "doi": "__CLEAR__",
                }
            ],
            dry_run=False,
        )
        self.assertEqual(clear_pub_res["updated_count"], 1)

        # material_query: apply_material_list_filters + apply_material_list_sort + build_publication_queryset q=
        StarredMaterial.objects.create(user=self.author, material=pub_mat)
        ver = MaterialVersion.objects.create(
            material=pub_mat,
            version_number=1,
            original_name="paper.pdf",
            file_size=4096,
            created_by=self.author,
        )
        pub_mat.current_version = ver
        pub_mat.save(update_fields=["current_version"])
        items = [doc_mat, pub_mat]
        self.assertEqual(len(apply_material_list_filters(items, user=self.author, starred_filter=True)), 1)
        self.assertEqual(len(apply_material_list_filters(items, user=self.author, starred_filter=False)), 1)
        for skey in (
            "document_date",
            "-document_date",
            "original_name",
            "-original_name",
            "file_size",
            "-file_size",
            "title",
            "-title",
        ):
            sorted_list = apply_material_list_sort(list(items), skey)
            self.assertEqual(len(sorted_list), 2)

        # build_publication_queryset q= with list results (>900 IDs chunking branch + empty list branch)
        big_ids = [pub_mat] + [pub_mat] * 905
        qs_chunked = build_publication_queryset(
            self.author,
            {"q": "Pub", "year": "2024"},
            search_fn=lambda *a, **kw: big_ids,
        )
        self.assertIn(pub_mat.pk, list(qs_chunked.values_list("pk", flat=True)))
        qs_empty = build_publication_queryset(
            self.author,
            {"q": "Nothing"},
            search_fn=lambda *a, **kw: [],
        )
        self.assertEqual(qs_empty.count(), 0)

        # accessible_tag_counts, compute_contextual_facets, resolve_starred_ids
        pub_mat.tags = "graph, ml"
        pub_mat.extra_metadata = {"semester": "2024 Fall"}
        pub_mat.record_type = Material.RecordType.TEACHING
        pub_mat.save(update_fields=["tags", "extra_metadata", "record_type"])
        tag_rows = accessible_tag_counts(self.author, query="gra", group_pk=self.grp_shared.pk)
        self.assertEqual(len(tag_rows), 1)
        facets = compute_contextual_facets(self.author, record_type=Material.RecordType.TEACHING)
        self.assertEqual(facets["contextual_key"], "semester")
        self.assertEqual(facets["contextual_options"][0]["value"], "2024 Fall")
        self.assertEqual(resolve_starred_ids(self.author, [pub_mat, doc_mat]), {pub_mat.pk})
        self.assertEqual(resolve_starred_ids(None, [pub_mat]), set())

    def test_folder_archive_zip_manifest_bib_watermark_skip_and_notes_metrics(self):
        # Folder archive with duplicate filenames, multi-root, manifest + bib + encrypted PDF skip
        sub_dir = Folder.objects.create(group=self.grp_shared, parent=self.f_shared, name="Sub", created_by=self.author)
        m1 = Material.objects.create(
            title="Zip First",
            folder=self.f_shared,
            record_type=Material.RecordType.PUBLICATION,
            uploaded_by=self.author,
        )
        m1.groups.add(self.grp_shared)
        v1 = MaterialVersion.objects.create(
            material=m1,
            version_number=1,
            original_file=SimpleUploadedFile("dup.txt", b"payload-1"),
            original_name="dup.txt",
            extension=".txt",
            file_size=9,
            sha256="1" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.author,
        )
        m1.current_version = v1
        m1.save(update_fields=["current_version"])
        journal_metric = Journal.objects.create(
            name="Top Metric J", cas_partition="1区", ccf_rank="A", impact_factor=9.5, is_active=True
        )
        PublicationMetadata.objects.create(
            material=m1,
            authors="Alice",
            author_role=PublicationMetadata.AuthorRole.CORRESPONDING,
            corresponding_authors="Alice",
            publication_date=datetime.date(2024, 6, 1),
            journal=journal_metric,
            doi="10.1000/zip.1",
            url="https://example.org/zip1",
        )
        col_note = MaterialCollection.objects.create(name="ZipCuratorCol", created_by=self.author)
        col_note.groups.add(self.grp_shared)
        CollectionItem.objects.create(collection=col_note, material=m1, position=0, curator_note="Review note")
        # Notes markdown includes journal metrics & curator notes & document_date material
        md_m1 = build_material_notes_markdown(m1, self.author)
        self.assertIn("中科院 1区", md_m1)
        self.assertIn("CCF A", md_m1)
        self.assertIn("Review note", md_m1)

        m_doc = Material.objects.create(
            title="Dated Material",
            folder=self.f_shared,
            document_date=datetime.date(2023, 8, 9),
            tags="zip, doc",
            uploaded_by=self.author,
        )
        m_doc.groups.add(self.grp_shared)
        self.assertIn("2023-08-09", build_material_notes_markdown(m_doc, user=self.author))

        # Second material in same folder with colliding filename + no-file material in sub_dir
        m2 = Material.objects.create(title="Zip Second", folder=self.f_shared, uploaded_by=self.author)
        m2.groups.add(self.grp_shared)
        v2 = MaterialVersion.objects.create(
            material=m2,
            version_number=1,
            original_file=SimpleUploadedFile("dup.txt", b"payload-2"),
            original_name="dup.txt",
            extension=".txt",
            file_size=9,
            sha256="2" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.author,
        )
        m2.current_version = v2
        m2.save(update_fields=["current_version"])

        m_empty = Material.objects.create(title="No File Item", folder=sub_dir, uploaded_by=self.author)
        m_empty.groups.add(self.grp_shared)

        out_fh, included = build_folder_archive_zip(
            self.author,
            self.f_shared,
            selected_roots=[self.f_shared, sub_dir],
            include_manifest=True,
            include_bib=True,
        )
        try:
            with zipfile.ZipFile(out_fh, "r") as zf:
                names = zf.namelist()
                self.assertIn("MANIFEST.json", names)
                self.assertIn("references.bib", names)
                self.assertGreaterEqual(len(included), 3)
        finally:
            out_fh.close()

        # Encrypted PDF watermark skip writes README_SKIPPED.txt & manifest skipped_files
        m_pdf = Material.objects.create(title="Encrypted PDF", folder=self.f_shared, uploaded_by=self.author)
        m_pdf.groups.add(self.grp_shared)
        vp = MaterialVersion.objects.create(
            material=m_pdf,
            version_number=1,
            original_file=SimpleUploadedFile("enc.pdf", b"%PDF-1.4\n%%EOF\n"),
            original_name="enc.pdf",
            extension=".pdf",
            file_size=15,
            sha256="3" * 64,
            status=MaterialVersion.Status.READY,
            created_by=self.author,
        )
        m_pdf.current_version = vp
        m_pdf.save(update_fields=["current_version"])
        with (
            patch("library.services.exports.is_watermark_required_for_material", return_value=True),
            patch(
                "library.services.exports.apply_pdf_watermark_to_file",
                side_effect=EncryptedPdfWatermarkError("encrypted"),
            ),
        ):
            out_skip, _ = build_folder_archive_zip(
                self.author,
                self.f_shared,
                include_manifest=True,
                include_bib=True,
            )
            try:
                with zipfile.ZipFile(out_skip, "r") as zf:
                    self.assertIn("README_SKIPPED.txt", zf.namelist())
                    manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
                    self.assertEqual(len(manifest["skipped_files"]), 1)
            finally:
                out_skip.close()

    def test_watermark_cache_pruning_and_hybrid_batch_embeddings(self):
        import os
        import tempfile
        import time

        # prune_watermark_disk_cache: stale .pdf.tmp, expired .pdf, LRU byte eviction
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            tmp_stale = cache_dir / ".wm_old.pdf.tmp"
            tmp_stale.write_bytes(b"stale-tmp")
            expired_pdf = cache_dir / "expired.pdf"
            expired_pdf.write_bytes(b"expired-bytes")
            old_pdf = cache_dir / "old_keep.pdf"
            old_pdf.write_bytes(b"a" * 30)
            new_pdf = cache_dir / "new_keep.pdf"
            new_pdf.write_bytes(b"b" * 20)

            now = time.time()
            os.utime(tmp_stale, (now - 1200, now - 1200))
            os.utime(expired_pdf, (now - 600, now - 600))
            os.utime(old_pdf, (now - 20, now - 20))
            os.utime(new_pdf, (now - 5, now - 5))

            with patch("library.services.watermark._watermark_cache_dir", return_value=cache_dir):
                res = prune_watermark_disk_cache(ttl_seconds=100, max_bytes=25)
            self.assertEqual(res["removed_files"], 3)
            self.assertFalse(tmp_stale.exists())
            self.assertFalse(expired_pdf.exists())
            self.assertFalse(old_pdf.exists())
            self.assertTrue(new_pdf.exists())

        # _extract_vectors_from_batch_response shapes + fetch_embeddings_batch
        self.assertEqual(
            _extract_vectors_from_batch_response(
                {"data": [{"index": 1, "embedding": [0.1, 0.2]}, {"index": 0, "embedding": [0.3, 0.4]}]},
                2,
                2,
            ),
            [[0.3, 0.4], [0.1, 0.2]],
        )
        self.assertEqual(
            _extract_vectors_from_batch_response({"embeddings": [[0.5, 0.6]]}, 1, 2),
            [[0.5, 0.6]],
        )
        self.assertEqual(_extract_vectors_from_batch_response([[0.7, 0.8]], 1, 2), [[0.7, 0.8]])
        self.assertIsNone(_extract_vectors_from_batch_response({"bad": True}, 1, 2))

        class _FakeResp:
            status = 200

            def __init__(self, payload: bytes):
                self._payload = payload

            def read(self, _n: int = -1):
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        batch_payload = json.dumps({"data": [{"index": 0, "embedding": [0.25, 0.75]}]}).encode("utf-8")
        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.example.invalid/v1/embeddings",
                EMBEDDING_API_KEY="k-test",
                EMBEDDING_MODEL="test-emb",
                EMBEDDING_DIMENSIONS=2,
                EMBEDDING_SEND_DIMENSIONS=True,
            ),
            patch("library.services.search.hybrid.is_embedding_circuit_open", return_value=False),
            patch("library.services.search.hybrid.urllib.request.urlopen", return_value=_FakeResp(batch_payload)),
        ):
            vecs = fetch_embeddings_batch(["hello", "  ", "hello"], use_cache=False)
            self.assertEqual(vecs, [[0.25, 0.75], None, [0.25, 0.75]])
