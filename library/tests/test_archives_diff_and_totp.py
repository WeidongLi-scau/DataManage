import io
import json
import tarfile
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    AuditLog,
    Folder,
    GroupMembership,
    Material,
    MaterialCollection,
    MaterialVersion,
    PersonalAccessToken,
    UserAccountState,
    UserTOTPDevice,
)
from library.permissions import (
    ROLE_CONTRIBUTOR,
    ROLE_EDITOR,
    ROLE_MANAGER,
    ROLE_VIEWER,
    _material_in_secret_group,
    _user_role_map_for_groups,
    accessible_collections,
    accessible_groups,
    accessible_materials,
    accessible_recycle_bin_folders,
    accessible_recycle_bin_materials,
    can_access_recycle_bin,
    can_annotate_material,
    can_apply_folder_template,
    can_assign_security_role,
    can_create_folder_in_group,
    can_cross_group_move,
    can_delete_material,
    can_edit_material,
    can_lock_object,
    can_manage_collection,
    can_manage_group_membership,
    can_manage_material,
    can_manage_system_ops,
    can_modify_material_content,
    can_publish_to_group,
    can_purge_recycle_bin,
    can_restore_deleted_material,
    can_transfer_group_ownership,
    can_view_audit_logs,
    can_write_folder,
    find_accessible_hash_matches,
    get_security_role,
    is_folder_tree_locked,
    locked_folder_tree_id_set,
    manageable_groups,
    managed_group_id_set,
    requires_public_exposure_confirmation,
    requires_public_upload_confirmation,
    sync_group_membership_from_m2ms,
    sync_group_membership_m2ms,
    sync_user_group_memberships,
    token_allowed_group_id_set,
    user_group_role,
    user_has_group_role,
    visible_collection_groups,
    visible_collection_id_set,
    visible_group_id_set,
    visible_material_collections,
    visible_material_groups,
)
from library.services import totp as totp_svc
from library.services.crypto import encrypt_secret
from library.services.material_ops import (
    BulkOrganizeNotFoundError,
    BulkOrganizePermissionError,
    BulkOrganizeValidationError,
    batch_transfer_material_ownership,
    manage_group_membership,
    set_object_lock,
)

User = get_user_model()


def _create_user(
    username: str,
    *,
    is_staff: bool = False,
    is_superuser: bool = False,
    is_active: bool = True,
    security_role: str = UserAccountState.SecurityRole.STANDARD,
):
    user = User.objects.create_user(
        username=username,
        password="Password123!",
        is_staff=is_staff,
        is_superuser=is_superuser,
        is_active=is_active,
    )
    UserAccountState.objects.create(
        user=user,
        must_change_password=False,
        security_role=security_role,
    )
    return user


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_tgz_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class ArchivesDiffAPITests(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.override = override_settings(
            MEDIA_ROOT=self.tmp_dir.name,
            MEILI_ENABLED=False,
            DEV_SYNC_FILE_PROCESSING=True,
        )
        self.override.enable()
        self.addCleanup(self.override.disable)

        self.member = _create_user("ad_member")
        self.outsider = _create_user("ad_outsider")
        self.ops_admin = _create_user("ad_ops", is_staff=True, security_role=UserAccountState.SecurityRole.OPS_ADMIN)
        self.group_a = ArchiveGroup.objects.create(name="AD Group A", is_active=True, is_public=False)
        self.group_b = ArchiveGroup.objects.create(name="AD Group B", is_active=True, is_public=False)
        self.group_secret = ArchiveGroup.objects.create(
            name="AD Secret",
            is_active=True,
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
        )
        GroupMembership.objects.create(group=self.group_a, user=self.member, role=GroupMembership.Role.EDITOR)
        GroupMembership.objects.create(group=self.group_b, user=self.member, role=GroupMembership.Role.EDITOR)

        _, self.member_tok = PersonalAccessToken.create_token(user=self.member, name="ad-m", scopes=["read"])
        _, self.scoped_b_tok = PersonalAccessToken.create_token(
            user=self.member,
            name="ad-scoped-b",
            scopes=["read"],
            allowed_groups=[self.group_b],
        )
        _, self.outsider_tok = PersonalAccessToken.create_token(user=self.outsider, name="ad-o", scopes=["read"])
        _, self.ops_tok = PersonalAccessToken.create_token(user=self.ops_admin, name="ad-ops", scopes=["read"])

    def _auth(self, raw_token: str) -> dict[str, str]:
        return {"HTTP_AUTHORIZATION": f"Bearer {raw_token}"}

    def _make_material(
        self,
        *,
        title: str,
        filename: str = "bundle.zip",
        content: bytes | None = None,
        extension: str = ".zip",
        content_type: str = "application/zip",
        group=None,
        with_file: bool = True,
    ) -> tuple[Material, MaterialVersion]:
        mat = Material.objects.create(title=title, uploaded_by=self.member)
        mat.groups.set([group or self.group_a])
        ver = MaterialVersion.objects.create(
            material=mat,
            version_number=1,
            original_file=(
                SimpleUploadedFile(filename, content or b"", content_type=content_type) if with_file else ""
            ),
            original_name=filename if with_file else "",
            extension=extension if with_file else "",
            content_type=content_type if with_file else "",
            file_size=len(content or b"") if with_file else 0,
            status=MaterialVersion.Status.READY,
            created_by=self.member,
        )
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        return mat, ver

    def test_zip_entries_acl_scoping_and_error_branches(self):
        zip_mat, _ = self._make_material(
            title="Valid Zip",
            content=_make_zip_bytes({"docs/readme.txt": b"hello zip"}),
        )
        tgz_mat, _ = self._make_material(
            title="Valid TGZ",
            filename="bundle.tar.gz",
            content=_make_tgz_bytes({"src/main.py": b"print(1)\n"}),
            extension=".tar.gz",
            content_type="application/gzip",
        )
        nofile_mat, _ = self._make_material(title="No File", with_file=False)
        pdf_mat, _ = self._make_material(
            title="Not Archive",
            filename="paper.pdf",
            content=b"%PDF-1.4\n%%EOF\n",
            extension=".pdf",
            content_type="application/pdf",
        )
        secret_mat, _ = self._make_material(
            title="Secret Zip",
            content=_make_zip_bytes({"s.txt": b"secret"}),
            group=self.group_secret,
        )

        # Missing, outsider, group-scoped mismatch, and restricted role on secret -> 404
        self.assertEqual(
            self.client.get("/api/v1/materials/999999/zip-entries/", **self._auth(self.member_tok)).status_code, 404
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{zip_mat.pk}/zip-entries/", **self._auth(self.outsider_tok)
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{zip_mat.pk}/zip-entries/", **self._auth(self.scoped_b_tok)
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/materials/{secret_mat.pk}/zip-entries/", **self._auth(self.ops_tok)).status_code,
            404,
        )

        # No attached file -> 400 VALIDATION_ERROR
        r_nofile = self.client.get(f"/api/v1/materials/{nofile_mat.pk}/zip-entries/", **self._auth(self.member_tok))
        self.assertEqual(r_nofile.status_code, 400)
        self.assertEqual(r_nofile.json()["error"]["code"], "VALIDATION_ERROR")

        # Non-archive file -> 400 VALIDATION_ERROR
        r_pdf = self.client.get(f"/api/v1/materials/{pdf_mat.pk}/zip-entries/", **self._auth(self.member_tok))
        self.assertEqual(r_pdf.status_code, 400)
        self.assertEqual(r_pdf.json()["error"]["code"], "VALIDATION_ERROR")

        # OSError from storage/archive reader -> 404 NOT_FOUND
        with patch("library.api.views_read.list_zip_entries", side_effect=OSError("missing disk file")):
            r_os = self.client.get(f"/api/v1/materials/{zip_mat.pk}/zip-entries/", **self._auth(self.member_tok))
        self.assertEqual(r_os.status_code, 404)
        self.assertEqual(r_os.json()["error"]["code"], "NOT_FOUND")

        # RuntimeError from non-zip archive inspector -> 400 VALIDATION_ERROR
        with patch("library.api.views_read.inspect_archive", side_effect=RuntimeError("tool missing")):
            r_rt = self.client.get(f"/api/v1/materials/{tgz_mat.pk}/zip-entries/", **self._auth(self.member_tok))
        self.assertEqual(r_rt.status_code, 400)
        self.assertEqual(r_rt.json()["error"]["code"], "VALIDATION_ERROR")

        # Success for zip & tar.gz
        r_ok = self.client.get(f"/api/v1/materials/{zip_mat.pk}/zip-entries/", **self._auth(self.member_tok))
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["entries"][0]["path"], "docs/readme.txt")

    def test_zip_entry_download_validation_security_and_error_branches(self):
        zip_mat, _ = self._make_material(
            title="DL Zip",
            content=_make_zip_bytes({"sub/note.txt": b"zip body", "web/index.html": b"<script>1</script>"}),
        )
        tgz_mat, _ = self._make_material(
            title="DL TGZ",
            filename="dl.tar.gz",
            content=_make_tgz_bytes({"sub/info.txt": b"tgz body"}),
            extension=".tar.gz",
            content_type="application/gzip",
        )
        nofile_mat, _ = self._make_material(title="DL NoFile", with_file=False)

        # 404 for unknown/outsider/scoped-out material
        self.assertEqual(
            self.client.get(
                "/api/v1/materials/999999/zip-entries/download/?path=sub/note.txt",
                **self._auth(self.member_tok),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{zip_mat.pk}/zip-entries/download/?path=sub/note.txt",
                **self._auth(self.scoped_b_tok),
            ).status_code,
            404,
        )

        # 400 for missing file, missing/blank path, NUL byte in path, invalid download bool, path traversal
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{nofile_mat.pk}/zip-entries/download/?path=a.txt",
                **self._auth(self.member_tok),
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{zip_mat.pk}/zip-entries/download/?path=%20%20",
                **self._auth(self.member_tok),
            ).status_code,
            400,
        )
        r_nul = self.client.get(
            f"/api/v1/materials/{zip_mat.pk}/zip-entries/download/?path=sub/note.txt%00.png",
            **self._auth(self.member_tok),
        )
        self.assertEqual(r_nul.status_code, 400)
        self.assertEqual(r_nul.json()["error"]["code"], "VALIDATION_ERROR")

        r_bad_bool = self.client.get(
            f"/api/v1/materials/{zip_mat.pk}/zip-entries/download/?path=sub/note.txt&download=maybe",
            **self._auth(self.member_tok),
        )
        self.assertEqual(r_bad_bool.status_code, 400)

        for bad_path in ("../etc/passwd", "sub\\note.txt", "/etc/passwd", "sub/"):
            r_bad = self.client.get(
                f"/api/v1/materials/{zip_mat.pk}/zip-entries/download/",
                {"path": bad_path},
                **self._auth(self.member_tok),
            )
            self.assertEqual(r_bad.status_code, 400, bad_path)

        # Missing entry -> 404
        r_miss = self.client.get(
            f"/api/v1/materials/{zip_mat.pk}/zip-entries/download/?path=sub/missing.txt",
            **self._auth(self.member_tok),
        )
        self.assertEqual(r_miss.status_code, 404)

        # OSError -> 404
        with patch("library.api.views_read.build_zip_member_response", side_effect=OSError("io error")):
            r_os = self.client.get(
                f"/api/v1/materials/{zip_mat.pk}/zip-entries/download/?path=sub/note.txt",
                **self._auth(self.member_tok),
            )
        self.assertEqual(r_os.status_code, 404)

        # Valid inline download=false sanitizes HTML to text/plain + sandbox CSP + AuditLog
        r_inline = self.client.get(
            f"/api/v1/materials/{zip_mat.pk}/zip-entries/download/?path=web/index.html&download=false",
            **self._auth(self.member_tok),
        )
        self.assertEqual(r_inline.status_code, 200)
        self.assertEqual(r_inline.content, b"<script>1</script>")
        self.assertIn("text/plain", r_inline["Content-Type"])
        self.assertIn("sandbox", r_inline["Content-Security-Policy"])
        self.assertEqual(r_inline["Cache-Control"], "private, no-store")
        self.assertEqual(r_inline["X-Content-Type-Options"], "nosniff")
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.member, action="material.zip.member_download", object_id=str(zip_mat.pk)
            ).exists()
        )

        # Valid non-zip download + missing member 404
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{tgz_mat.pk}/zip-entries/download/?path=sub/info.txt",
                **self._auth(self.member_tok),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                f"/api/v1/materials/{tgz_mat.pk}/zip-entries/download/?path=sub/nope.txt",
                **self._auth(self.member_tok),
            ).status_code,
            404,
        )

    def test_material_diff_validation_version_resolution_and_errors(self):
        mat, v1 = self._make_material(
            title="Diff Doc",
            filename="v1.txt",
            content=b"line1\nline2\n",
            extension=".txt",
            content_type="text/plain",
        )
        # Create other_mat after v2 so other_v1.pk cannot collide with mat's version_number (1 or 2)
        v2 = MaterialVersion.objects.create(
            material=mat,
            version_number=2,
            original_file=SimpleUploadedFile("v2.txt", b"line1\nline2-edited\nline3\n", content_type="text/plain"),
            original_name="v2.txt",
            extension=".txt",
            content_type="text/plain",
            file_size=25,
            status=MaterialVersion.Status.READY,
            created_by=self.member,
        )
        mat.current_version = v2
        mat.save(update_fields=["current_version"])
        _, other_v1 = self._make_material(
            title="Other Doc",
            filename="o1.txt",
            content=b"other\n",
            extension=".txt",
            content_type="text/plain",
        )

        # Missing / unauthorized / scoped-out -> 404
        self.assertEqual(
            self.client.get("/api/v1/materials/999999/diff/", **self._auth(self.member_tok)).status_code, 404
        )
        self.assertEqual(
            self.client.get(f"/api/v1/materials/{mat.pk}/diff/", **self._auth(self.outsider_tok)).status_code, 404
        )
        self.assertEqual(
            self.client.get(f"/api/v1/materials/{mat.pk}/diff/", **self._auth(self.scoped_b_tok)).status_code, 404
        )

        # Fewer than 2 versions with omitted v1/v2 -> 400
        one_ver_mat, _ = self._make_material(
            title="One Ver",
            filename="one.txt",
            content=b"single\n",
            extension=".txt",
            content_type="text/plain",
        )
        r_one_ver = self.client.get(f"/api/v1/materials/{one_ver_mat.pk}/diff/", **self._auth(self.member_tok))
        self.assertEqual(r_one_ver.status_code, 400)
        self.assertEqual(r_one_ver.json()["error"]["code"], "VALIDATION_ERROR")

        # Invalid query parameters -> 400
        for bad_qs in ("v1=abc&v2=2", "v1=1&v2=0", "v1=1&v2=2&context=99", "v1=1", "v2=2"):
            r_bad = self.client.get(f"/api/v1/materials/{mat.pk}/diff/?{bad_qs}", **self._auth(self.member_tok))
            self.assertEqual(r_bad.status_code, 400, bad_qs)

        # Default v1/v2 (uses last two versions) + explicit context
        r_default = self.client.get(f"/api/v1/materials/{mat.pk}/diff/?context=1", **self._auth(self.member_tok))
        self.assertEqual(r_default.status_code, 200)
        self.assertTrue(r_default.json()["comparable"])
        self.assertEqual(r_default.json()["stats"]["added_lines"], 2)

        # Resolve by version pk when > version_number
        r_by_pk = self.client.get(
            f"/api/v1/materials/{mat.pk}/diff/?v1={v1.pk}&v2={v2.pk}",
            **self._auth(self.member_tok),
        )
        self.assertEqual(r_by_pk.status_code, 200)

        # Nonexistent or cross-material version pk -> 404
        for bad_pair in (f"v1=999999&v2={v2.version_number}", f"v1={v1.version_number}&v2={other_v1.pk}"):
            r_miss = self.client.get(f"/api/v1/materials/{mat.pk}/diff/?{bad_pair}", **self._auth(self.member_tok))
            self.assertEqual(r_miss.status_code, 404, bad_pair)

        # Service ValidationError -> 400; OSError -> 404
        with patch("library.api.views_read.diff_material_versions", side_effect=ValidationError("bad versions")):
            r_val = self.client.get(f"/api/v1/materials/{mat.pk}/diff/", **self._auth(self.member_tok))
        self.assertEqual(r_val.status_code, 400)
        with patch("library.api.views_read.diff_material_versions", side_effect=OSError("missing file")):
            r_os = self.client.get(f"/api/v1/materials/{mat.pk}/diff/", **self._auth(self.member_tok))
        self.assertEqual(r_os.status_code, 404)


class RotateTotpKeysCommandTests(TestCase):
    def setUp(self):
        self.u_legacy = _create_user("totp_legacy")
        self.u_enc = _create_user("totp_enc")
        self.u_current = _create_user("totp_current")
        self.u_empty = _create_user("totp_empty")
        self.u_corrupt = _create_user("totp_corrupt")

    def test_missing_primary_key_raises_command_error(self):
        with patch(
            "library.management.commands.rotate_totp_keys.get_primary_totp_encryption_key",
            side_effect=ValueError("TOTP_ENCRYPTION_KEY or SECRET_KEY must be configured."),
        ):
            with self.assertRaises(CommandError):
                call_command("rotate_totp_keys")

    def test_rotate_dry_run_force_json_corrupt_and_non_secret_logging(self):
        secret_legacy = totp_svc.generate_totp_secret()
        secret_enc = totp_svc.generate_totp_secret()
        secret_cur = totp_svc.generate_totp_secret()

        with override_settings(TOTP_ENCRYPTION_KEY="old-key-2025"):
            legacy_cipher = totp_svc.encrypt_totp_secret(secret_legacy)
        enc_cipher = encrypt_secret(secret_enc, key="old-enc-key", purpose="totp")
        with override_settings(TOTP_ENCRYPTION_KEY="primary-key-2026"):
            cur_cipher = totp_svc.encrypt_totp_secret(secret_cur)

        corrupt_cipher = "v1:not-valid-base64-secret-payload"
        dev_legacy = UserTOTPDevice.objects.create(user=self.u_legacy, secret_encrypted=legacy_cipher)
        dev_enc = UserTOTPDevice.objects.create(user=self.u_enc, secret_encrypted=enc_cipher)
        dev_cur = UserTOTPDevice.objects.create(user=self.u_current, secret_encrypted=cur_cipher)
        dev_empty = UserTOTPDevice.objects.create(user=self.u_empty, secret_encrypted="")
        dev_corrupt = UserTOTPDevice.objects.create(user=self.u_corrupt, secret_encrypted=corrupt_cipher)

        with override_settings(
            TOTP_ENCRYPTION_KEY="primary-key-2026",
            TOTP_ENCRYPTION_FALLBACK_KEYS=("old-key-2025", "old-enc-key"),
            TOTP_ALLOW_SECRET_KEY_FALLBACK=False,
        ):
            # 1. Dry-run with --json: zero DB changes, zero AuditLog, stderr omits secret/key/cipher
            out, err = io.StringIO(), io.StringIO()
            call_command("rotate_totp_keys", "--dry-run", "--json", stdout=out, stderr=err)
            dry_stats = json.loads(out.getvalue())
            self.assertEqual(
                dry_stats,
                {"dry_run": True, "force": False, "total": 4, "rotated": 2, "skipped_current": 1, "failed": 1},
            )
            self.assertIn(f"pk={dev_corrupt.pk}", err.getvalue())
            for sensitive in (
                secret_legacy,
                secret_enc,
                secret_cur,
                corrupt_cipher,
                "primary-key-2026",
                "old-key-2025",
            ):
                self.assertNotIn(sensitive, err.getvalue())
                self.assertNotIn(sensitive, out.getvalue())
            self.assertEqual(AuditLog.objects.filter(action="system.totp_keys.rotate").count(), 0)
            dev_legacy.refresh_from_db()
            self.assertEqual(dev_legacy.secret_encrypted, legacy_cipher)

            # 2. Dry-run with --force: includes already-primary device in rotated count, still no writes
            out_f, err_f = io.StringIO(), io.StringIO()
            call_command("rotate_totp_keys", "--dry-run", "--force", "--json", stdout=out_f, stderr=err_f)
            self.assertEqual(json.loads(out_f.getvalue())["rotated"], 3)
            self.assertEqual(json.loads(out_f.getvalue())["skipped_current"], 0)
            dev_cur.refresh_from_db()
            self.assertEqual(dev_cur.secret_encrypted, cur_cipher)

            # 3. Live run: rotates legacy + enc:v1:, skips current & empty, records failed, writes AuditLog
            out_live, err_live = io.StringIO(), io.StringIO()
            call_command("rotate_totp_keys", stdout=out_live, stderr=err_live)
            self.assertIn("rotate_totp_keys [APPLIED]", out_live.getvalue())
            self.assertIn("rotated: 2", out_live.getvalue())
            self.assertIn("skipped_current: 1", out_live.getvalue())
            self.assertIn("failed: 1", out_live.getvalue())

            dev_legacy.refresh_from_db()
            dev_enc.refresh_from_db()
            dev_cur.refresh_from_db()
            dev_empty.refresh_from_db()
            dev_corrupt.refresh_from_db()

            self.assertTrue(totp_svc.is_totp_secret_encrypted_with_primary(dev_legacy.secret_encrypted))
            self.assertTrue(totp_svc.is_totp_secret_encrypted_with_primary(dev_enc.secret_encrypted))
            self.assertEqual(totp_svc.decrypt_totp_secret(dev_legacy.secret_encrypted), secret_legacy)
            self.assertEqual(totp_svc.decrypt_totp_secret(dev_enc.secret_encrypted), secret_enc)
            self.assertEqual(dev_cur.secret_encrypted, cur_cipher)
            self.assertEqual(dev_empty.secret_encrypted, "")
            self.assertEqual(dev_corrupt.secret_encrypted, corrupt_cipher)

            log = AuditLog.objects.filter(action="system.totp_keys.rotate").order_by("-pk").first()
            self.assertIsNotNone(log)
            self.assertEqual(
                log.details,
                {"total": 4, "rotated": 2, "skipped_current": 1, "failed": 1, "force": False},
            )

            # 4. Subsequent --force run re-encrypts current devices with fresh IVs
            dev_corrupt.delete()
            out_force, err_force = io.StringIO(), io.StringIO()
            call_command("rotate_totp_keys", "--force", "--json", stdout=out_force, stderr=err_force)
            self.assertEqual(json.loads(out_force.getvalue())["rotated"], 3)
            self.assertEqual(json.loads(out_force.getvalue())["failed"], 0)
            dev_cur.refresh_from_db()
            self.assertNotEqual(dev_cur.secret_encrypted, cur_cipher)
            self.assertEqual(totp_svc.decrypt_totp_secret(dev_cur.secret_encrypted), secret_cur)

            # 5. Clean no-op run (all current, 0 failed) creates no additional AuditLog
            before_logs = AuditLog.objects.filter(action="system.totp_keys.rotate").count()
            out_noop = io.StringIO()
            call_command("rotate_totp_keys", "--json", stdout=out_noop)
            self.assertEqual(json.loads(out_noop.getvalue())["rotated"], 0)
            self.assertEqual(AuditLog.objects.filter(action="system.totp_keys.rotate").count(), before_logs)


class GovernanceServiceEdgeTests(TestCase):
    def setUp(self):
        self.staff = _create_user("gov_staff", is_staff=True)
        self.manager = _create_user("gov_mgr")
        self.manager2 = _create_user("gov_mgr2")
        self.editor = _create_user("gov_editor")
        self.contrib = _create_user("gov_contrib")
        self.viewer = _create_user("gov_viewer")
        self.inactive = _create_user("gov_inactive", is_active=False)
        self.auditor = _create_user("gov_auditor", is_staff=True, security_role=UserAccountState.SecurityRole.AUDITOR)

        self.group_a = ArchiveGroup.objects.create(name="Gov Group A", is_active=True)
        self.group_b = ArchiveGroup.objects.create(name="Gov Group B", is_active=True)
        self.inactive_group = ArchiveGroup.objects.create(name="Gov Inactive", is_active=False)

        GroupMembership.objects.create(group=self.group_a, user=self.manager, role=ROLE_MANAGER)
        GroupMembership.objects.create(group=self.group_a, user=self.editor, role=ROLE_EDITOR)
        GroupMembership.objects.create(group=self.group_a, user=self.contrib, role=ROLE_CONTRIBUTOR)
        GroupMembership.objects.create(group=self.group_a, user=self.viewer, role=ROLE_VIEWER)
        GroupMembership.objects.create(group=self.group_b, user=self.editor, role=ROLE_EDITOR)

        self.folder_a = Folder.objects.create(group=self.group_a, name="FA", created_by=self.manager)
        self.folder_b = Folder.objects.create(group=self.group_b, name="FB", created_by=self.editor)

    def test_manage_group_membership_edge_and_legacy_paths(self):
        with self.assertRaises(BulkOrganizeNotFoundError):
            manage_group_membership(self.staff, self.inactive_group, self.contrib, ROLE_EDITOR)
        with self.assertRaises(BulkOrganizeNotFoundError):
            manage_group_membership(self.staff, self.group_a, User(username="unsaved"), ROLE_EDITOR)
        with self.assertRaises(BulkOrganizePermissionError):
            manage_group_membership(self.editor, self.group_a, self.contrib, ROLE_EDITOR)
        with self.assertRaises(BulkOrganizeValidationError):
            manage_group_membership(self.manager, self.group_a, self.contrib, "invalid_role")
        with self.assertRaises(BulkOrganizeValidationError):
            manage_group_membership(self.manager, self.group_a, self.inactive, ROLE_VIEWER)

        # Simulated race: group becomes inactive before select_for_update completes
        inactive_copy = ArchiveGroup.objects.get(pk=self.group_a.pk)
        inactive_copy.is_active = False
        with patch("library.services.material_ops.governance.ArchiveGroup.objects.select_for_update") as mock_sfu:
            mock_sfu.return_value.get.return_value = inactive_copy
            with self.assertRaises(BulkOrganizeNotFoundError):
                manage_group_membership(self.manager, self.group_a, self.contrib, ROLE_EDITOR)

        # Legacy M2M members/managers without GroupMembership rows
        legacy_group = ArchiveGroup.objects.create(name="Gov Legacy", is_active=True)
        legacy_group.managers.add(self.manager, self.manager2)
        legacy_group.members.add(self.contrib)
        res_demote_mgr = manage_group_membership(self.staff, legacy_group, self.manager, ROLE_EDITOR)
        self.assertEqual(res_demote_mgr["before_role"], ROLE_MANAGER)
        legacy_group.members.add(self.contrib)
        res_promote_contrib = manage_group_membership(self.staff, legacy_group, self.contrib, ROLE_EDITOR)
        self.assertEqual(res_promote_contrib["before_role"], ROLE_CONTRIBUTOR)
        res_add = manage_group_membership(self.staff, legacy_group, self.viewer, ROLE_VIEWER)
        self.assertIsNone(res_add["before_role"])

        # Cannot remove or demote last active manager (self.manager2 is now the only manager)
        GroupMembership.objects.create(group=legacy_group, user=self.manager2, role=ROLE_MANAGER)
        with self.assertRaises(BulkOrganizeValidationError):
            manage_group_membership(self.staff, legacy_group, self.manager2, None)

    def test_batch_transfer_material_ownership_edge_paths(self):
        with self.assertRaises(BulkOrganizeNotFoundError):
            batch_transfer_material_ownership(self.staff, self.inactive_group, self.contrib, self.editor)
        with self.assertRaises(BulkOrganizeValidationError):
            batch_transfer_material_ownership(self.staff, self.group_a, None, self.editor)
        with self.assertRaises(BulkOrganizeValidationError):
            batch_transfer_material_ownership(self.staff, self.group_a, self.contrib, self.inactive)
        with self.assertRaises(BulkOrganizePermissionError):
            batch_transfer_material_ownership(self.editor, self.group_a, self.contrib, self.manager)
        with self.assertRaises(BulkOrganizeValidationError):
            batch_transfer_material_ownership(self.manager, self.group_a, self.contrib, self.viewer)
        with self.assertRaises(BulkOrganizeValidationError):
            batch_transfer_material_ownership(self.manager, self.group_a, self.contrib, self.auditor)

        mat_no_ver = Material.objects.create(title="No Version", uploaded_by=self.contrib, folder=self.folder_a)
        mat_no_ver.groups.set([self.group_a])

        mat_shared = Material.objects.create(title="Shared A+B", uploaded_by=self.contrib, folder=self.folder_a)
        mat_shared.groups.set([self.group_a, self.group_b])

        mat_folder_b = Material.objects.create(title="Folder B", uploaded_by=self.contrib, folder=self.folder_b)
        mat_folder_b.groups.set([self.group_a])

        # Group-a manager cannot transfer mat_shared or mat_folder_b
        with self.assertRaises(BulkOrganizeNotFoundError):
            batch_transfer_material_ownership(
                self.manager,
                self.group_a,
                self.contrib,
                self.editor,
                material_ids=[mat_no_ver.pk, mat_shared.pk],
            )
        with self.assertRaises(BulkOrganizeNotFoundError):
            batch_transfer_material_ownership(
                self.manager,
                self.group_a,
                self.contrib,
                self.editor,
                material_ids=[mat_folder_b.pk],
            )

        res_ok = batch_transfer_material_ownership(
            self.manager,
            self.group_a,
            self.contrib,
            self.editor,
            material_ids=[mat_no_ver.pk],
        )
        self.assertEqual(res_ok["material_ids"], [mat_no_ver.pk])

        # Self-transfer (from_user == to_user) succeeds without duplicate notification
        res_self = batch_transfer_material_ownership(
            self.manager,
            self.group_a,
            self.editor,
            self.editor,
            material_ids=[mat_no_ver.pk],
        )
        self.assertEqual(res_self["transferred_count"], 1)

    def test_set_object_lock_branches(self):
        mat = Material.objects.create(title="Lockable", uploaded_by=self.contrib, folder=self.folder_a)
        mat.groups.set([self.group_a])

        with self.assertRaises(BulkOrganizePermissionError):
            set_object_lock(self.editor, mat, is_locked=True)

        # Material lock + idempotent lock + soft-deleted NotFound
        locked_mat = set_object_lock(self.manager, mat, is_locked=True)
        self.assertTrue(locked_mat.is_locked)
        same_mat = set_object_lock(self.manager, mat, is_locked=True)
        self.assertTrue(same_mat.is_locked)

        mat.deleted_at = timezone.now()
        mat.save(update_fields=["deleted_at"])
        with self.assertRaises(BulkOrganizeNotFoundError):
            set_object_lock(self.manager, mat, is_locked=False)

        # Folder lock + idempotent + soft-deleted NotFound
        locked_folder = set_object_lock(self.manager, self.folder_a, is_locked=True)
        self.assertTrue(locked_folder.is_locked)
        same_folder = set_object_lock(self.manager, self.folder_a, is_locked=True)
        self.assertTrue(same_folder.is_locked)

        self.folder_a.deleted_at = timezone.now()
        self.folder_a.save(update_fields=["deleted_at"])
        with self.assertRaises(BulkOrganizeNotFoundError):
            set_object_lock(self.manager, self.folder_a, is_locked=False)

        # ArchiveGroup passes can_lock_object for manager, hits unsupported in set_object_lock
        with self.assertRaises(BulkOrganizeValidationError):
            set_object_lock(self.manager, self.group_a, is_locked=True)


class PermissionsCoverageAndInvariantsTests(TestCase):
    def setUp(self):
        self.superuser = _create_user("perm_su", is_staff=True, is_superuser=True)
        self.staff = _create_user("perm_staff", is_staff=True)
        self.ops = _create_user("perm_ops", is_staff=True, security_role=UserAccountState.SecurityRole.OPS_ADMIN)
        self.auditor = _create_user("perm_auditor", is_staff=True, security_role=UserAccountState.SecurityRole.AUDITOR)
        self.manager = _create_user("perm_mgr")
        self.editor = _create_user("perm_ed")
        self.contrib = _create_user("perm_contrib")
        self.viewer = _create_user("perm_view")
        self.outsider = _create_user("perm_out")
        self.inactive = _create_user("perm_inact", is_active=False)

        self.g_priv = ArchiveGroup.objects.create(name="Perm Priv", is_active=True, is_public=False)
        self.g_pub = ArchiveGroup.objects.create(
            name="Perm Pub", is_active=True, is_public=True, allow_public_write=True
        )
        self.g_pub_ro = ArchiveGroup.objects.create(
            name="Perm Pub RO", is_active=True, is_public=True, allow_public_write=False
        )
        self.g_secret = ArchiveGroup.objects.create(
            name="Perm Secret",
            is_active=True,
            is_public=False,
            sensitivity=ArchiveGroup.Sensitivity.SECRET,
        )
        self.g_inactive = ArchiveGroup.objects.create(name="Perm Inactive", is_active=False)

        GroupMembership.objects.create(group=self.g_priv, user=self.manager, role=ROLE_MANAGER)
        GroupMembership.objects.create(group=self.g_priv, user=self.editor, role=ROLE_EDITOR)
        GroupMembership.objects.create(group=self.g_priv, user=self.contrib, role=ROLE_CONTRIBUTOR)
        GroupMembership.objects.create(group=self.g_priv, user=self.viewer, role=ROLE_VIEWER)
        GroupMembership.objects.create(group=self.g_secret, user=self.manager, role=ROLE_MANAGER)

        self.tok_empty = SimpleNamespace(is_group_scoped=True, configured_allowed_group_ids=lambda: set())
        self.tok_priv, _ = PersonalAccessToken.create_token(
            user=self.manager, name="priv-scope", scopes=["read", "write"], allowed_groups=[self.g_priv]
        )

    def test_role_helpers_and_folder_lock_tree(self):
        self.assertEqual(get_security_role(None), UserAccountState.SecurityRole.STANDARD)
        self.assertEqual(get_security_role(self.inactive), UserAccountState.SecurityRole.STANDARD)

        self.assertFalse(can_view_audit_logs(None))
        self.assertTrue(can_view_audit_logs(self.auditor))
        self.assertFalse(can_view_audit_logs(self.ops))
        self.assertTrue(can_view_audit_logs(self.staff))
        self.assertFalse(can_view_audit_logs(self.member if hasattr(self, "member") else self.outsider))

        self.assertFalse(can_manage_system_ops(None))
        self.assertFalse(can_manage_system_ops(self.auditor))
        self.assertTrue(can_manage_system_ops(self.ops))
        self.assertTrue(can_manage_system_ops(self.staff))
        self.assertFalse(can_manage_system_ops(self.outsider))

        self.assertFalse(can_assign_security_role(None))
        self.assertTrue(can_assign_security_role(self.superuser))
        self.assertFalse(can_assign_security_role(self.staff))

        # is_folder_tree_locked edge cases
        self.assertFalse(is_folder_tree_locked(None))
        f_root = Folder.objects.create(group=self.g_priv, name="Root", is_locked=True, created_by=self.manager)
        f_mid = Folder.objects.create(group=self.g_priv, parent=f_root, name="Mid", created_by=self.manager)
        f_leaf = Folder.objects.create(group=self.g_priv, parent=f_mid, name="Leaf", created_by=self.manager)
        f_open = Folder.objects.create(group=self.g_priv, name="Open", created_by=self.manager)

        # Prefetched parent via fields_cache + DB lookup + SimpleNamespace cycle/missing-group
        f_leaf_fresh = Folder.objects.get(pk=f_leaf.pk)
        self.assertTrue(is_folder_tree_locked(f_leaf_fresh))
        f_leaf_select = Folder.objects.select_related("parent").get(pk=f_leaf.pk)
        self.assertTrue(is_folder_tree_locked(f_leaf_select))
        self.assertFalse(is_folder_tree_locked(Folder.objects.get(pk=f_open.pk)))

        ns_parent = SimpleNamespace(pk=1, parent_id=2, is_locked=False, group_id=None)
        ns_child = SimpleNamespace(pk=2, parent_id=1, parent=ns_parent, is_locked=False, group_id=None)
        ns_parent.parent = ns_child
        self.assertFalse(is_folder_tree_locked(ns_child))

        ns_no_parent_cache = SimpleNamespace(
            pk=99, parent_id=None, is_locked=False, _state=SimpleNamespace(fields_cache={"parent": None})
        )
        self.assertFalse(is_folder_tree_locked(ns_no_parent_cache))

        # locked_folder_tree_id_set with empty input & partial ancestor list
        self.assertEqual(locked_folder_tree_id_set([]), set())
        self.assertEqual(locked_folder_tree_id_set([f_leaf_fresh, f_open]), {f_leaf.pk})

    def test_m2m_sync_and_group_role_resolution(self):
        self.assertEqual(token_allowed_group_id_set(self.staff, None), None)
        self.assertEqual(token_allowed_group_id_set(self.inactive, self.tok_priv), set())
        self.assertEqual(token_allowed_group_id_set(self.manager, self.tok_priv), {self.g_priv.pk})

        self.assertEqual(accessible_groups(self.inactive).count(), 0)
        self.assertEqual(accessible_groups(self.staff, token=self.tok_empty).count(), 0)

        self.assertIsNone(user_group_role(self.inactive, self.g_priv))
        self.assertIsNone(user_group_role(self.manager, self.g_inactive))
        self.assertIsNone(user_group_role(self.manager, self.g_pub, token=self.tok_priv))
        self.assertIsNone(user_group_role(self.auditor, self.g_secret))
        self.assertEqual(user_group_role(self.staff, self.g_priv), ROLE_MANAGER)
        self.assertFalse(user_has_group_role(self.outsider, self.g_priv, ROLE_VIEWER))
        self.assertTrue(user_has_group_role(self.editor, self.g_priv, ROLE_CONTRIBUTOR))

        # Legacy M2Ms on g_pub
        self.g_pub.managers.add(self.manager)
        self.g_pub.members.add(self.contrib, self.auditor)
        self.assertEqual(user_group_role(self.manager, self.g_pub), ROLE_MANAGER)
        self.assertEqual(user_group_role(self.contrib, self.g_pub), ROLE_CONTRIBUTOR)
        self.assertEqual(user_group_role(self.auditor, self.g_pub), ROLE_VIEWER)

        sync_group_membership_m2ms(None)
        sync_group_membership_from_m2ms(None)
        sync_group_membership_from_m2ms(self.g_pub)
        self.assertTrue(GroupMembership.objects.filter(group=self.g_pub, user=self.manager, role=ROLE_MANAGER).exists())

        # Promote/demote via reverse sync + empty sync deletes
        self.g_pub.managers.remove(self.manager)
        self.g_pub.members.add(self.manager)
        self.g_pub.managers.add(self.contrib)
        sync_group_membership_from_m2ms(self.g_pub)
        self.assertEqual(GroupMembership.objects.get(group=self.g_pub, user=self.manager).role, ROLE_CONTRIBUTOR)
        self.assertEqual(GroupMembership.objects.get(group=self.g_pub, user=self.contrib).role, ROLE_MANAGER)
        self.g_pub.managers.clear()
        self.g_pub.members.clear()
        sync_group_membership_from_m2ms(self.g_pub)
        self.assertFalse(GroupMembership.objects.filter(group=self.g_pub).exists())

        # sync_user_group_memberships: None user, restricted + secret ValidationError, normal add/remove
        sync_user_group_memberships(None, [self.g_priv])
        with self.assertRaises(ValidationError):
            sync_user_group_memberships(self.ops, [self.g_secret])
        sync_user_group_memberships(self.outsider, [])
        self.g_pub.managers.add(self.manager)
        self.g_pub.members.add(self.contrib)
        sync_user_group_memberships(self.outsider, [self.g_pub])
        self.assertTrue(GroupMembership.objects.filter(group=self.g_pub, user=self.outsider).exists())
        sync_user_group_memberships(self.outsider, [])
        self.assertFalse(GroupMembership.objects.filter(group=self.g_pub, user=self.outsider).exists())

    def test_material_folder_recycle_collection_and_hash_permissions(self):
        f_priv = Folder.objects.create(group=self.g_priv, name="FPriv", created_by=self.manager)
        f_locked = Folder.objects.create(group=self.g_priv, name="FLocked", is_locked=True, created_by=self.manager)
        f_deleted = Folder.objects.create(
            group=self.g_priv, name="FDel", deleted_at=timezone.now(), created_by=self.manager
        )
        f_inact = Folder.objects.create(group=self.g_inactive, name="FInact", created_by=self.manager)

        mat_priv = Material.objects.create(title="Mat Priv", uploaded_by=self.contrib, folder=f_priv)
        mat_priv.groups.set([self.g_priv])
        mat_secret = Material.objects.create(title="Mat Secret", uploaded_by=self.manager)
        mat_secret.groups.set([self.g_secret])
        mat_pub = Material.objects.create(title="Mat Pub", uploaded_by=self.outsider)
        mat_pub.groups.set([self.g_pub])
        mat_inact_grp = Material.objects.create(title="Mat Inact", uploaded_by=self.contrib, folder=f_inact)
        mat_inact_grp.groups.set([self.g_inactive])

        # _material_in_secret_group
        self.assertFalse(_material_in_secret_group(None))
        self.assertTrue(_material_in_secret_group(mat_secret))
        prefetched_secret = Material.objects.prefetch_related("groups").get(pk=mat_secret.pk)
        self.assertTrue(_material_in_secret_group(prefetched_secret))

        # accessible_materials branches
        self.assertEqual(accessible_materials(self.inactive).count(), 0)
        self.assertEqual(accessible_materials(self.staff, include_extracted_text=True, allowed_group_ids=[]).count(), 0)
        self.assertEqual(
            accessible_materials(self.manager, token=self.tok_priv, allowed_group_ids=[self.g_pub.pk]).count(), 0
        )
        self.assertEqual(
            accessible_materials(self.manager, token=self.tok_priv, allowed_group_ids=[self.g_priv.pk]).count(), 1
        )

        # can_publish_to_group / can_write_folder / can_create_folder_in_group
        self.assertFalse(can_publish_to_group(self.inactive, self.g_priv))
        self.assertFalse(can_publish_to_group(self.manager, self.g_pub, token=self.tok_priv))
        self.assertTrue(can_publish_to_group(self.outsider, self.g_pub))
        self.assertFalse(can_publish_to_group(self.outsider, self.g_pub_ro))

        self.assertFalse(can_write_folder(self.manager, None))
        self.assertFalse(can_write_folder(self.manager, f_deleted))
        self.assertFalse(can_write_folder(self.manager, f_inact))
        self.assertFalse(can_write_folder(self.ops, f_priv))
        self.assertFalse(
            can_write_folder(
                self.manager,
                Folder.objects.create(group=self.g_pub, name="FP", created_by=self.manager),
                token=self.tok_priv,
            )
        )
        self.assertTrue(can_write_folder(self.staff, f_priv))
        self.assertFalse(can_write_folder(self.editor, f_locked))
        self.assertTrue(can_write_folder(self.manager, f_locked))

        self.assertFalse(can_create_folder_in_group(self.inactive, self.g_priv))
        self.assertFalse(can_create_folder_in_group(self.manager, self.g_priv, parent=f_deleted))
        self.assertFalse(can_create_folder_in_group(self.manager, self.g_pub, token=self.tok_priv))
        self.assertTrue(can_create_folder_in_group(self.staff, self.g_priv))
        self.assertFalse(can_create_folder_in_group(self.editor, self.g_priv, parent=f_locked))

        # _user_role_map_for_groups & material permissions
        self.assertEqual(_user_role_map_for_groups(self.inactive, {self.g_priv.pk}), {})
        self.assertEqual(_user_role_map_for_groups(self.ops, {self.g_secret.pk}), {})
        self.assertEqual(_user_role_map_for_groups(self.staff, {self.g_priv.pk}), {self.g_priv.pk: ROLE_MANAGER})

        self.assertFalse(can_manage_material(self.inactive, mat_priv))
        self.assertFalse(can_manage_material(self.contrib, mat_inact_grp))
        self.assertTrue(can_manage_material(self.outsider, mat_pub))
        self.assertFalse(can_edit_material(self.inactive, mat_priv))
        self.assertFalse(can_edit_material(self.contrib, mat_inact_grp))
        self.assertTrue(can_edit_material(self.editor, mat_priv))
        self.assertFalse(can_delete_material(self.viewer, mat_priv))
        self.assertFalse(can_modify_material_content(self.ops, mat_priv))

        self.assertFalse(can_annotate_material(self.inactive, mat_priv))
        self.assertFalse(can_annotate_material(self.ops, mat_priv))
        self.assertFalse(can_annotate_material(self.contrib, mat_inact_grp))
        self.assertFalse(can_annotate_material(self.manager, mat_pub, token=self.tok_priv))
        self.assertTrue(can_annotate_material(self.staff, mat_priv))
        self.assertTrue(can_annotate_material(self.outsider, mat_pub))
        self.assertFalse(can_annotate_material(self.viewer, mat_priv))

        # can_lock_object, can_cross_group_move, can_transfer_group_ownership, can_apply_folder_template, manageable_groups
        self.assertFalse(can_lock_object(self.manager, None))
        self.assertTrue(can_lock_object(self.manager, self.g_priv))
        self.assertFalse(can_lock_object(self.manager, f_inact))
        self.assertFalse(
            can_lock_object(
                self.manager,
                Folder.objects.create(group=self.g_pub, name="FP2", created_by=self.manager),
                token=self.tok_priv,
            )
        )
        self.assertTrue(can_lock_object(self.manager, f_priv))
        self.assertFalse(can_lock_object(self.manager, mat_pub, token=self.tok_priv))
        self.assertTrue(can_lock_object(self.staff, mat_priv))
        self.assertFalse(can_lock_object(self.manager, "not-an-object"))

        self.assertFalse(can_manage_group_membership(self.inactive, self.g_priv))
        self.assertFalse(can_manage_group_membership(self.manager, self.g_pub, token=self.tok_priv))

        self.assertFalse(can_cross_group_move(self.inactive, self.g_priv, self.g_pub))
        self.assertFalse(can_cross_group_move(self.staff, self.g_priv, self.g_inactive))
        self.assertFalse(can_cross_group_move(self.ops, self.g_priv, self.g_pub))
        self.assertFalse(can_cross_group_move(self.manager, self.g_priv, self.g_pub, token=self.tok_priv))
        self.assertTrue(can_cross_group_move(self.staff, self.g_priv, self.g_pub))
        self.assertFalse(can_cross_group_move(self.manager, self.g_priv, self.g_pub))

        self.assertTrue(can_transfer_group_ownership(self.manager, self.g_priv))
        self.assertFalse(can_apply_folder_template(self.manager, self.g_priv, target_folder=f_deleted))
        self.assertEqual(manageable_groups(self.ops).count(), 0)
        self.assertEqual(manageable_groups(self.staff, token=self.tok_empty).count(), 0)

        # Recycle bin & restore
        self.assertTrue(can_access_recycle_bin(self.viewer))
        self.assertFalse(can_access_recycle_bin(self.inactive))
        self.assertTrue(can_purge_recycle_bin(self.staff))
        self.assertFalse(can_purge_recycle_bin(self.manager))

        mat_del_own = Material.objects.create(
            title="Del Own", uploaded_by=self.contrib, folder=f_priv, deleted_at=timezone.now()
        )
        mat_del_own.groups.set([self.g_priv])
        mat_del_locked_tree = Material.objects.create(
            title="Del LockedTree", uploaded_by=self.contrib, folder=f_locked, deleted_at=timezone.now()
        )
        mat_del_locked_tree.groups.set([self.g_priv])

        self.assertEqual(accessible_recycle_bin_materials(self.ops).count(), 0)
        self.assertEqual(accessible_recycle_bin_materials(self.staff).count(), 2)
        self.assertEqual(accessible_recycle_bin_materials(self.staff, token=self.tok_empty).count(), 0)
        self.assertEqual(accessible_recycle_bin_materials(self.manager, token=self.tok_priv).count(), 2)
        self.assertEqual(accessible_recycle_bin_materials(self.contrib, managed_group_ids=set()).count(), 1)
        self.assertEqual(accessible_recycle_bin_materials(self.contrib, managed_group_ids=None).count(), 2)

        self.assertEqual(accessible_recycle_bin_folders(self.ops).count(), 0)
        self.assertEqual(accessible_recycle_bin_folders(self.staff).count(), 1)
        self.assertEqual(accessible_recycle_bin_folders(self.contrib).count(), 0)
        self.assertEqual(accessible_recycle_bin_folders(self.manager).count(), 1)
        self.assertEqual(accessible_recycle_bin_folders(self.contrib, managed_group_ids=None).count(), 1)

        self.assertFalse(can_restore_deleted_material(self.manager, mat_priv))
        self.assertFalse(can_restore_deleted_material(self.ops, mat_del_own))
        self.assertFalse(can_restore_deleted_material(self.viewer, mat_del_own))
        self.assertTrue(can_restore_deleted_material(self.contrib, mat_del_own))
        self.assertTrue(can_restore_deleted_material(self.manager, mat_del_locked_tree))

        # Collections & visibility helpers
        col_personal = MaterialCollection.objects.create(name="Personal", created_by=self.outsider, is_active=True)
        col_group = MaterialCollection.objects.create(name="GroupCol", created_by=self.manager, is_active=True)
        col_group.groups.add(self.g_priv)
        col_inactive = MaterialCollection.objects.create(name="InactCol", created_by=self.manager, is_active=False)
        mat_priv.collections.add(col_personal, col_group, col_inactive)

        self.assertEqual(accessible_collections(self.inactive).count(), 0)
        self.assertEqual(accessible_collections(self.staff, token=self.tok_empty).count(), 0)
        self.assertEqual(accessible_collections(self.outsider, allowed_group_ids=[]).count(), 1)
        self.assertTrue(can_manage_collection(self.outsider, col_personal))
        self.assertFalse(can_manage_collection(self.ops, col_group))
        self.assertTrue(can_manage_collection(self.staff, col_group))
        self.assertTrue(can_manage_collection(self.manager, col_group))
        self.assertFalse(can_manage_collection(self.editor, col_group))
        prefetched_col = MaterialCollection.objects.prefetch_related("groups").get(pk=col_group.pk)
        self.assertTrue(can_manage_collection(self.manager, prefetched_col))

        self.assertEqual(visible_group_id_set(self.inactive), set())
        self.assertIsNone(visible_group_id_set(self.staff))
        self.assertEqual(visible_collection_id_set(self.inactive), set())
        self.assertIsNone(visible_collection_id_set(self.staff))
        self.assertIsNone(visible_collection_id_set(self.manager, allowed_group_ids=None))
        self.assertIn(col_group.pk, visible_collection_id_set(self.manager, allowed_group_ids=[self.g_priv.pk]))
        self.assertEqual(managed_group_id_set(self.ops), set())

        self.assertFalse(requires_public_upload_confirmation([self.g_pub], [self.g_pub]))
        self.assertTrue(requires_public_upload_confirmation([self.g_pub, self.g_priv], [self.g_pub]))
        self.assertTrue(requires_public_exposure_confirmation([self.g_priv], [self.g_pub]))
        self.assertEqual(visible_material_groups(self.manager, mat_priv), [self.g_priv])
        self.assertEqual(visible_material_collections(self.staff, mat_priv), [col_group])
        self.assertEqual(visible_material_collections(self.manager, mat_priv), [col_group])
        self.assertEqual(visible_collection_groups(self.staff, col_group), [self.g_priv])
        self.assertEqual(visible_collection_groups(self.manager, col_group), [self.g_priv])

        # find_accessible_hash_matches
        sha = "a" * 64
        v1 = MaterialVersion.objects.create(material=mat_priv, version_number=1, sha256=sha, created_by=self.contrib)
        MaterialVersion.objects.create(material=mat_priv, version_number=2, sha256=sha, created_by=self.contrib)
        mat_priv.current_version = v1
        mat_priv.save(update_fields=["current_version"])
        self.assertEqual(find_accessible_hash_matches(self.inactive, [sha]), {sha: []})
        res_hashes = find_accessible_hash_matches(
            self.manager,
            [123, "bad-hash", sha.upper(), sha],
            include_can_manage=True,
        )
        self.assertEqual(len(res_hashes[sha]), 1)
        self.assertTrue(res_hashes[sha][0]["can_manage"])
        res_no_mgr = find_accessible_hash_matches(self.contrib, [sha], include_can_manage=False)
        self.assertNotIn("can_manage", res_no_mgr[sha][0])
