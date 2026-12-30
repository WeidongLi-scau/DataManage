"""Opaque-box Chromium Playwright, Strict CSP, axe-core, No-JS, and live CLI sync E2E tests for Stage B2."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

from tests.e2e.a11y_axe import (
    AXE_MIN_JS_PATH,
    assert_no_a11y_violations,
    audit_routes_matrix,
)
from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
    make_pdf_bytes,
)
from tests.e2e.playwright_runner import run_playwright_script

ensure_e2e_django()


def _make_zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


class B2WorkflowsE2ETests(unittest.TestCase):
    """End-to-end verification of Stage B2 roles, locks, tags, facets, diff, collections, threads, ZIP, and CLI sync."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from django.core.files.uploadedfile import SimpleUploadedFile

        from library.models import (
            CollectionItem,
            Folder,
            FolderTemplate,
            GroupMembership,
            Material,
            MaterialCollection,
            MaterialVersion,
            PersonalAccessToken,
            PublicationMetadata,
            sync_material_tag_items,
        )
        from library.permissions import sync_group_membership_m2ms
        from library.services.uploads import checksum

        cls.server = LiveE2EServer(isolated=True).start()
        cls.mgr = SeedFactory.create_user(
            "b2_e2e_mgr",
            password=DEFAULT_E2E_PASSWORD,
            first_name="管",
            last_name="主",
            must_change_password=False,
        )
        cls.peer = SeedFactory.create_user(
            "b2_e2e_peer",
            password=DEFAULT_E2E_PASSWORD,
            first_name="协",
            last_name="成",
            must_change_password=False,
        )
        cls.group = SeedFactory.create_group("B2 E2E Knowledge Group")
        GroupMembership.objects.create(user=cls.mgr, group=cls.group, role=GroupMembership.Role.MANAGER)
        GroupMembership.objects.create(user=cls.peer, group=cls.group, role=GroupMembership.Role.CONTRIBUTOR)
        sync_group_membership_m2ms(cls.group)

        cls.folder = Folder.objects.create(group=cls.group, name="B2MainDir", created_by=cls.mgr)
        cls.sync_folder = Folder.objects.create(group=cls.group, name="B2SyncRoot", created_by=cls.mgr)

        cls.template = FolderTemplate.objects.create(
            name="B2 E2E Scaffold",
            description="Standard experiment template",
            group=cls.group,
            structure_json=[{"name": "Datasets"}, {"name": "Scripts"}],
            created_by=cls.mgr,
        )

        # Text material with 2 versions for diff, lifecycle, lock, and threaded annotations
        v1_bytes = b"alpha line\nbeta line\n"
        v2_bytes = b"alpha line\nbeta line edited\ngamma line\n"
        cls.mat_text, cls.ver_text_1 = SeedFactory.create_material_with_version(
            title="B2 E2E Diff & Lifecycle Note",
            uploaded_by=cls.mgr,
            groups=[cls.group],
            folder=cls.folder,
            tags="DiffTag, B2Tag",
            file_name="notes.txt",
            file_bytes=v1_bytes,
            extracted_text=v1_bytes.decode("utf-8"),
        )
        v2_upload = SimpleUploadedFile("notes_v2.txt", v2_bytes, content_type="text/plain")
        cls.ver_text_2 = MaterialVersion.objects.create(
            material=cls.mat_text,
            version_number=2,
            original_file=v2_upload,
            original_name="notes_v2.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=len(v2_bytes),
            sha256=checksum(SimpleUploadedFile("h.txt", v2_bytes)),
            extracted_text=v2_bytes.decode("utf-8"),
            status=MaterialVersion.Status.READY,
            created_by=cls.mgr,
        )
        cls.mat_text.current_version = cls.ver_text_2
        cls.mat_text.save(update_fields=["current_version"])

        # Patent material for contextual facets
        cls.mat_patent, _ = SeedFactory.create_material_with_version(
            title="B2 E2E Facet Patent",
            uploaded_by=cls.mgr,
            groups=[cls.group],
            folder=cls.folder,
            tags="FacetTag",
            record_type=Material.RecordType.PATENT,
            file_name="patent.pdf",
            file_bytes=make_pdf_bytes("B2 Patent PDF"),
        )
        cls.mat_patent.extra_metadata = {"legal_status": "pending", "patent_number": "CN2026E2E"}
        cls.mat_patent.save(update_fields=["extra_metadata"])
        sync_material_tag_items(cls.mat_patent)
        # Publication material for archival references.bib export
        cls.mat_pub, _ = SeedFactory.create_material_with_version(
            title="B2 E2E Archival Paper",
            uploaded_by=cls.mgr,
            groups=[cls.group],
            folder=cls.folder,
            tags="PubTag",
            record_type=Material.RecordType.PUBLICATION,
            file_name="archival_paper.pdf",
            file_bytes=make_pdf_bytes("B2 Archival Paper"),
        )
        PublicationMetadata.objects.create(
            material=cls.mat_pub,
            authors="Zhu Guan; Cheng Xie",
            journal_name="IEEE TWC",
            publication_year=2026,
        )

        # ZIP material with safe + active-web entry for entry preview / download safety
        zip_bytes = _make_zip_bytes(
            [
                ("docs/intro.txt", b"ZIP readme intro"),
                ("web/sample.html", b"<script>alert(1)</script><p>safe check</p>"),
            ]
        )
        cls.mat_zip, _ = SeedFactory.create_material_with_version(
            title="B2 E2E Safe Archive",
            uploaded_by=cls.mgr,
            groups=[cls.group],
            folder=cls.folder,
            tags="ZipTag",
            file_name="b2_bundle.zip",
            file_bytes=zip_bytes,
        )

        # Personal private collection seeded for a11y + No-JS add/reorder
        cls.personal_col = MaterialCollection.objects.create(
            name="B2 Mgr Reading List",
            description="Personal private curated reading order",
            created_by=cls.mgr,
        )
        CollectionItem.objects.create(
            collection=cls.personal_col,
            material=cls.mat_patent,
            position=1,
            curator_note="Seeded priority 1",
            added_by=cls.mgr,
        )

        _, cls.mgr_pat = PersonalAccessToken.create_token(
            user=cls.mgr, name="B2E2ESyncPAT", scopes=["read", "write", "delete"]
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    def test_b2_routes_axe_strict_csp_and_overflow_matrix(self) -> None:
        reports = audit_routes_matrix(
            base_url=self.server.base_url,
            routes=[
                {"path": f"/projects/{self.group.pk}/members/", "label": "b2-group-members"},
                {"path": "/manage/tags/", "label": "b2-manage-tags"},
                {"path": "/manage/folder-templates/", "label": "b2-manage-folder-templates"},
                {"path": "/collections/", "label": "b2-collections-index"},
                {"path": f"/collections/{self.personal_col.pk}/", "label": "b2-collection-detail"},
                {
                    "path": f"/materials/{self.mat_text.pk}/?v1={self.ver_text_1.pk}&v2={self.ver_text_2.pk}",
                    "label": "b2-detail-diff",
                },
                {"path": "/?record_type=patent", "label": "b2-home-contextual-facets"},
            ],
            credentials=(self.mgr.username, DEFAULT_E2E_PASSWORD),
            bypass_csp=False,
            check_overflow=True,
            use_storage_state=True,
            test_case=self,
        )
        assert_no_a11y_violations(reports, check_overflow=True, test_case=self)

    def test_b2_playwright_js_and_nojs_workflows(self) -> None:
        from library.models import CollectionItem, Folder, GroupMembership, MaterialAnnotation

        script = r"""
const errors = [];

// 1) No-JS progressive enhancement flows
const noJsCtx = await browser.newContext({ viewport: { width: 1280, height: 800 }, javaScriptEnabled: false });
const noJsPage = await noJsCtx.newPage();
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/login/`, { selector: "#id_username" });
await noJsPage.fill("#id_username", payload.mgrUsername);
await noJsPage.fill("#id_password", payload.password);
await Promise.all([noJsPage.waitForNavigation({ waitUntil: "load" }), noJsPage.click('button[type="submit"]')]);

// 1a) No-JS role change on group_members.html (peer: contributor -> editor)
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/projects/${payload.groupId}/members/`);
await noJsPage.selectOption(`#role-select-${payload.peerId}`, "editor");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click(`#role-select-${payload.peerId} ~ button[type="submit"]`),
]);

// 1b) No-JS lifecycle transition + lock toggle + version diff GET + threaded annotation reply & resolve on detail.html
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/materials/${payload.textMatId}/`);
await noJsPage.selectOption("#detail-lifecycle-select", "final");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.lifecycle-form button[type="submit"]'),
]);
if ((await noJsPage.locator(".lifecycle-badge.is-final").count()) < 1) {
  throw new Error("No-JS lifecycle transition did not update badge to final");
}

await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.lock-toggle-form button[type="submit"]'),
]);
if ((await noJsPage.locator(".lock-badge").count()) < 1) {
  throw new Error("No-JS material lock toggle did not show .lock-badge");
}

// Submit version diff GET form
await noJsPage.selectOption("#diff-v1-select", String(payload.v1Id));
await noJsPage.selectOption("#diff-v2-select", String(payload.v2Id));
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.version-diff-form button[type="submit"]'),
]);
if ((await noJsPage.locator(".diff-table").count()) < 1) {
  throw new Error("No-JS version diff form did not render .diff-table");
}

// Create root annotation with location_hint, reply to it, then resolve it
await noJsPage.fill("#ann-location-input", "Sec 3.2");
await noJsPage.fill("#ann-body-input", "Check eq 4");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.annotation-create-form button[type="submit"]'),
]);
await noJsPage.waitForSelector(".annotation-reply-disclosure");
await noJsPage.click(".annotation-reply-disclosure summary");
await noJsPage.fill('.annotation-reply-disclosure textarea[name="body"]', "Confirmed eq 4");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('.annotation-reply-disclosure button[type="submit"]'),
]);
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form[action*="/resolve/"] button[type="submit"]'),
]);
if ((await noJsPage.locator(".resolved-badge").count()) < 1) {
  throw new Error("No-JS annotation resolve toggle did not show .resolved-badge");
}

// 1c) No-JS reading list item add & reorder on collection_detail.html
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/collections/${payload.colId}/`);
await noJsPage.selectOption("#add-item-material", String(payload.textMatId));
await noJsPage.fill("#add-item-position", "3");
await noJsPage.fill("#add-item-note", "NoJS initial note");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form.manage-form button[type="submit"]'),
]);
await noJsPage.fill(`#item-pos-${payload.textMatId}`, "1");
await noJsPage.fill(`#item-note-${payload.textMatId}`, "NoJS reordered note");
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click(`#item-pos-${payload.textMatId} ~ button[type="submit"]`),
]);

// 1d) No-JS ZIP entry table & safe HTML preview header check + folder lock toggle + archival download
await helpers.gotoReady(noJsPage, `${payload.baseUrl}/materials/${payload.zipMatId}/`);
if ((await noJsPage.locator(".zip-preview-table").count()) < 1) {
  throw new Error("ZIP detail page missing .zip-preview-table");
}
const htmlEntryHref = await noJsPage.locator('.zip-preview-table a[href*="sample.html"]').first().getAttribute("href");
if (!htmlEntryHref) {
  throw new Error("ZIP preview missing sample.html link");
}
const entryResp = await noJsCtx.request.get(`${payload.baseUrl}${htmlEntryHref}`);
if (entryResp.status() !== 200 || !(entryResp.headers()["content-type"] || "").includes("text/plain")) {
  throw new Error(`Unexpected ZIP HTML entry response: ${entryResp.status()} ${entryResp.headers()["content-type"]}`);
}
if ((entryResp.headers()["x-content-type-options"] || "").toLowerCase() !== "nosniff") {
  throw new Error("ZIP HTML entry missing X-Content-Type-Options: nosniff");
}

await helpers.gotoReady(noJsPage, `${payload.baseUrl}/projects/${payload.groupId}/files/${payload.folderId}/`);
await noJsPage.locator(".folder-options > summary").click();
await Promise.all([
  noJsPage.waitForNavigation({ waitUntil: "load" }),
  noJsPage.click('form[action*="/lock/"] button[type="submit"]'),
]);
const archiveResp = await noJsCtx.request.get(
  `${payload.baseUrl}/folders/${payload.folderId}/download/?include_manifest=1&include_bib=1`
);
if (archiveResp.status() !== 200 || !(archiveResp.headers()["content-type"] || "").includes("zip")) {
  throw new Error(`Unexpected archival download response: ${archiveResp.status()}`);
}
await noJsCtx.close();

// 2) JS-enabled Chromium contextual facet bar & dynamic record_type refresh
const jsCtx = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  storageState: helpers.storageState || payload.storageState,
});
const jsPage = await jsCtx.newPage();
jsPage.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));
jsPage.on("console", (m) => { if (m.type() === "error") errors.push(`console.error: ${m.text()}`); });

await helpers.gotoReady(jsPage, `${payload.baseUrl}/?record_type=patent`);
await jsPage.waitForSelector("[data-contextual-facets-bar]:not([hidden])");
const facetSelectVisible = await jsPage.locator("#search-contextual-facet").isVisible();
if (!facetSelectVisible) {
  throw new Error("Contextual facet select not visible for record_type=patent");
}
const tagSuggestResp = await jsCtx.request.get(`${payload.baseUrl}/tags/suggest/?q=Facet`);
const tagSuggestJson = await tagSuggestResp.json();
if (!tagSuggestJson.ok || !tagSuggestJson.tags.some((t) => t.name === "FacetTag")) {
  throw new Error(`Unexpected /tags/suggest/ response: ${JSON.stringify(tagSuggestJson)}`);
}
await jsCtx.close();

if (errors.length) {
  throw new Error(`Console/page errors: ${errors.join(" | ")}`);
}
return { ok: true };
"""
        res = run_playwright_script(
            self,
            script,
            {
                "baseUrl": self.server.base_url,
                "mgrUsername": self.mgr.username,
                "password": DEFAULT_E2E_PASSWORD,
                "groupId": self.group.pk,
                "peerId": self.peer.pk,
                "folderId": self.folder.pk,
                "textMatId": self.mat_text.pk,
                "zipMatId": self.mat_zip.pk,
                "v1Id": self.ver_text_1.pk,
                "v2Id": self.ver_text_2.pk,
                "colId": self.personal_col.pk,
                "axePath": str(AXE_MIN_JS_PATH),
            },
            include_axe=True,
            credentials=(self.mgr.username, DEFAULT_E2E_PASSWORD),
            use_storage_state=True,
            timeout=180.0,
        )
        self.assertTrue(res.get("ok"))

        self.assertEqual(
            GroupMembership.objects.get(user=self.peer, group=self.group).role,
            GroupMembership.Role.EDITOR,
        )
        self.mat_text.refresh_from_db()
        self.assertEqual(self.mat_text.lifecycle_status, "final")
        self.assertTrue(self.mat_text.is_locked)
        self.folder.refresh_from_db()
        self.assertTrue(self.folder.is_locked)

        root_ann = MaterialAnnotation.objects.get(material=self.mat_text, body="Check eq 4")
        self.assertEqual(root_ann.location_hint, "Sec 3.2")
        self.assertTrue(root_ann.is_resolved)
        self.assertTrue(MaterialAnnotation.objects.filter(parent=root_ann, body="Confirmed eq 4").exists())

        ci = CollectionItem.objects.get(collection=self.personal_col, material=self.mat_text)
        self.assertEqual(ci.position, 1)
        self.assertEqual(ci.curator_note, "NoJS reordered note")

        # Clean up folder lock for any subsequent checks
        Folder.objects.filter(pk=self.folder.pk).update(is_locked=False)

    def test_b2_live_wsgi_cli_sync_push_and_pull(self) -> None:
        cli_path = Path(__file__).resolve().parents[2] / "skills" / "teaminfo-library" / "scripts" / "teaminfo_cli.py"

        def _run_cli(*args: str) -> dict:
            env = {
                **os.environ,
                "TEAMINFO_URL": self.server.base_url,
                "TEAMINFO_TOKEN": self.mgr_pat,
            }
            proc = subprocess.run(
                [sys.executable, str(cli_path), *args, "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            return json.loads(proc.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            push_dir = Path(tmp) / "push_src"
            push_dir.mkdir()
            (push_dir / ".teaminfoignore").write_text("*.ignored\n", encoding="utf-8")
            (push_dir / "skip.ignored").write_text("ignored file", encoding="utf-8")
            (push_dir / "sync_a.txt").write_text("sync alpha v1", encoding="utf-8")
            (push_dir / "nested").mkdir()
            (push_dir / "nested" / "sync_b.txt").write_text("sync beta v1", encoding="utf-8")

            # 1) Initial sync push
            out1 = _run_cli("sync", "push", str(push_dir), "--folder", str(self.sync_folder.pk))
            data1 = out1.get("result") or out1
            self.assertEqual(sorted(item["path"] for item in data1["uploaded"]), ["nested/sync_b.txt", "sync_a.txt"])
            self.assertEqual(data1["skipped"], [])

            # 2) Idempotent second push -> skips unchanged SHA-256
            out2 = _run_cli("sync", "push", str(push_dir), "--folder", str(self.sync_folder.pk))
            data2 = out2.get("result") or out2
            self.assertEqual(data2["uploaded"], [])
            self.assertEqual(sorted(item["path"] for item in data2["skipped"]), ["nested/sync_b.txt", "sync_a.txt"])

            # 3) Modify sync_a.txt locally -> replaces as v2
            (push_dir / "sync_a.txt").write_text("sync alpha v2 updated", encoding="utf-8")
            out3 = _run_cli("sync", "push", str(push_dir), "--folder", str(self.sync_folder.pk))
            data3 = out3.get("result") or out3
            self.assertEqual([item["path"] for item in data3["replaced"]], ["sync_a.txt"])

            # 4) Pull into clean directory and verify v2 content + subfolder tree
            pull_dir = Path(tmp) / "pull_dst"
            out_pull = _run_cli("sync", "pull", str(self.sync_folder.pk), str(pull_dir))
            pull_data = out_pull.get("result") or out_pull
            self.assertEqual(
                sorted(item["path"] for item in pull_data["downloaded"]), ["nested/sync_b.txt", "sync_a.txt"]
            )
            self.assertEqual((pull_dir / "sync_a.txt").read_text(encoding="utf-8"), "sync alpha v2 updated")
            self.assertEqual((pull_dir / "nested" / "sync_b.txt").read_text(encoding="utf-8"), "sync beta v1")
            self.assertFalse((pull_dir / "skip.ignored").exists())

            # 5) Re-pull skips unchanged SHA-256
            out_pull2 = _run_cli("sync", "pull", str(self.sync_folder.pk), str(pull_dir))
            pull_data2 = out_pull2.get("result") or out_pull2
            self.assertEqual(pull_data2["downloaded"], [])
            self.assertEqual(
                sorted(item["path"] for item in pull_data2["skipped"]), ["nested/sync_b.txt", "sync_a.txt"]
            )


if __name__ == "__main__":
    unittest.main()
