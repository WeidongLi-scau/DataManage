"""Opaque-box E2E tests for F7: Admin Management Center, /system/, and /health/."""

from __future__ import annotations

import re
import unittest

from tests.e2e.harness import (
    DEFAULT_E2E_PASSWORD,
    IsolatedSubprocessServer,
    LiveE2EServer,
    SeedFactory,
    ensure_e2e_django,
)

ensure_e2e_django()


class F7AdminSystemTests(unittest.TestCase):
    """Category-partition (Tier 1) and boundary/error-path (Tier 2) E2E tests for F7."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server = LiveE2EServer(isolated=True).start()
        cls.superuser = SeedFactory.create_user(
            "f7_superuser",
            password=DEFAULT_E2E_PASSWORD,
            is_superuser=True,
            first_name="超",
            last_name="王",
            must_change_password=False,
        )
        cls.staff = SeedFactory.create_user(
            "f7_staff",
            password=DEFAULT_E2E_PASSWORD,
            is_staff=True,
            first_name="管",
            last_name="李",
            must_change_password=False,
        )
        cls.member = SeedFactory.create_user(
            "f7_member",
            password=DEFAULT_E2E_PASSWORD,
            first_name="明",
            last_name="张",
            must_change_password=False,
        )
        cls.base_group = SeedFactory.create_group(
            "F7 基础项目组",
            members=[cls.staff, cls.member],
            managers=[cls.staff],
            with_default_folder=True,
            created_by=cls.staff,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Tier 1: Category-Partition Tests (>= 5)
    # ------------------------------------------------------------------

    def test_tier1_manage_overview_active_counts(self) -> None:
        from django.contrib.auth import get_user_model

        from library.models import ArchiveGroup, Journal, MaterialCategory, MaterialCollection

        user_model = get_user_model()
        SeedFactory.create_user("f7_active_u", is_active=True, must_change_password=False)
        SeedFactory.create_user("f7_inactive_u", is_active=False, must_change_password=False)
        active_g = SeedFactory.create_group("F7 Active Count Group", is_active=True)
        SeedFactory.create_group("F7 Inactive Count Group", is_active=False)
        SeedFactory.create_collection("F7 Active Col", groups=[active_g], created_by=self.staff, is_active=True)
        SeedFactory.create_collection("F7 Inactive Col", groups=[active_g], created_by=self.staff, is_active=False)
        SeedFactory.create_category("F7 Active Cat", is_active=True)
        SeedFactory.create_category("F7 Inactive Cat", is_active=False)
        SeedFactory.create_journal("F7 Active Journal", is_active=True)
        SeedFactory.create_journal("F7 Inactive Journal", is_active=False)

        expected = {
            "启用成员": user_model.objects.filter(is_active=True).count(),
            "项目/课题组": ArchiveGroup.objects.filter(is_active=True).count(),
            "专题合集": MaterialCollection.objects.filter(is_active=True).count(),
            "分类": MaterialCategory.objects.filter(is_active=True).count(),
            "期刊目录": Journal.objects.filter(is_active=True).count(),
        }
        # Confirm inactive rows exist so counts strictly exclude inactive records
        self.assertGreater(user_model.objects.count(), expected["启用成员"])
        self.assertGreater(ArchiveGroup.objects.count(), expected["项目/课题组"])

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            resp = client.get("/manage/")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("no-store", resp.headers.get("Cache-Control", "").lower())
            for label, count in expected.items():
                self.assertRegex(
                    resp.text,
                    rf"{re.escape(label)}[^\d]*<strong>{count}</strong>",
                    f"Active count mismatch for {label}",
                )
        finally:
            client.close()

    def test_tier1_manage_users_create_password_nostore_audit_and_edit(self) -> None:
        from django.contrib.auth import get_user_model

        from library.models import AuditLog, UserAccountState

        user_model = get_user_model()
        staff_client = self.server.make_client()
        new_client = self.server.make_client()
        try:
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            create_resp = staff_client.post(
                "/manage/users/",
                data={
                    "username": "f7_new_researcher",
                    "archive_groups": [str(self.base_group.pk)],
                },
                csrf_from="/manage/users/",
            )
            self.assertEqual(create_resp.status_code, 200)
            self.assertIn("no-store", create_resp.headers.get("Cache-Control", "").lower())
            self.assertIn('id="initial-credentials"', create_resp.text)

            pw_match = re.search(
                r'<textarea id="initial-credentials"[^>]*>.*?初始密码：([^\r\n<]+)',
                create_resp.text,
                re.DOTALL,
            )
            self.assertIsNotNone(pw_match, "Generated initial password missing from #initial-credentials")
            initial_password = pw_match.group(1).strip()
            self.assertGreaterEqual(len(initial_password), 24)

            new_user = user_model.objects.get(username="f7_new_researcher")
            self.assertTrue(UserAccountState.objects.get(user=new_user).must_change_password)
            self.assertIn(self.base_group, new_user.archive_groups.all())

            # Password must NOT appear in AuditLog or subsequent GET pages
            audit = AuditLog.objects.get(action="account.create", object_id=str(new_user.pk))
            self.assertNotIn(initial_password, repr(audit.details))
            self.assertNotIn(initial_password, staff_client.get("/manage/users/").text)
            self.assertNotIn(initial_password, staff_client.get(f"/manage/users/{new_user.pk}/").text)

            # New user can log in with initial password and hits forced password change
            login_resp = new_client.login("f7_new_researcher", initial_password, allow_redirects=False)
            self.assertEqual(login_resp.status_code, 302)
            self.assertEqual(login_resp.headers.get("Location"), "/password/change/")

            # Edit user profile via /manage/users/<id>/
            edit_resp = staff_client.post(
                f"/manage/users/{new_user.pk}/",
                data={
                    "username": "f7_new_researcher",
                    "last_name": "刘",
                    "first_name": "洋",
                    "email": "liuyang@example.org",
                    "is_active": "on",
                    "archive_groups": [str(self.base_group.pk)],
                },
                allow_redirects=False,
                csrf_from=f"/manage/users/{new_user.pk}/",
            )
            self.assertEqual(edit_resp.status_code, 302)
            self.assertEqual(edit_resp.headers.get("Location"), "/manage/users/")
            new_user.refresh_from_db()
            self.assertEqual(new_user.last_name, "刘")
            self.assertEqual(new_user.first_name, "洋")
            self.assertEqual(new_user.email, "liuyang@example.org")
        finally:
            staff_client.close()
            new_client.close()

    def test_tier1_manage_groups_create_and_edit(self) -> None:
        from library.models import ArchiveGroup

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            create_resp = client.post(
                "/manage/groups/",
                data={
                    "name": "F7 新建课题组",
                    "description": "Initial group desc",
                    "members": [str(self.member.pk), str(self.staff.pk)],
                    "managers": [str(self.member.pk)],
                    "is_active": "on",
                },
                allow_redirects=False,
                csrf_from="/manage/groups/",
            )
            self.assertEqual(create_resp.status_code, 302)
            self.assertEqual(create_resp.headers.get("Location"), "/manage/groups/")

            group = ArchiveGroup.objects.get(name="F7 新建课题组")
            self.assertEqual(group.description, "Initial group desc")
            self.assertIn(self.member, group.managers.all())
            self.assertIn(self.staff, group.members.all())

            edit_resp = client.post(
                f"/manage/groups/{group.pk}/",
                data={
                    "name": "F7 新建课题组-更新",
                    "description": "Updated group desc",
                    "members": [str(self.member.pk)],
                    "managers": [str(self.member.pk)],
                    "is_active": "on",
                },
                allow_redirects=False,
                csrf_from=f"/manage/groups/{group.pk}/",
            )
            self.assertEqual(edit_resp.status_code, 302)
            group.refresh_from_db()
            self.assertEqual(group.name, "F7 新建课题组-更新")
            self.assertEqual(group.description, "Updated group desc")
            self.assertEqual(list(group.managers.values_list("pk", flat=True)), [self.member.pk])
            self.assertEqual(list(group.members.values_list("pk", flat=True)), [])
        finally:
            client.close()

    def test_tier1_manage_categories_journals_and_collections_crud(self) -> None:
        from library.models import Journal, MaterialCategory, MaterialCollection

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Categories CRUD
            self.assertEqual(
                client.post(
                    "/manage/categories/",
                    data={"name": "F7 测试分类", "is_active": "on"},
                    allow_redirects=False,
                    csrf_from="/manage/categories/",
                ).status_code,
                302,
            )
            cat = MaterialCategory.objects.get(name="F7 测试分类")
            self.assertEqual(
                client.post(
                    f"/manage/categories/{cat.pk}/",
                    data={"name": "F7 测试分类-已改", "is_active": "on"},
                    allow_redirects=False,
                    csrf_from=f"/manage/categories/{cat.pk}/",
                ).status_code,
                302,
            )
            cat.refresh_from_db()
            self.assertEqual(cat.name, "F7 测试分类-已改")

            # Journals CRUD
            self.assertEqual(
                client.post(
                    "/manage/journals/",
                    data={
                        "name": "Journal of E2E Testing",
                        "abbreviation": "JE2E",
                        "is_active": "on",
                    },
                    allow_redirects=False,
                    csrf_from="/manage/journals/",
                ).status_code,
                302,
            )
            journal = Journal.objects.get(name="Journal of E2E Testing")
            self.assertEqual(journal.abbreviation, "JE2E")
            self.assertEqual(
                client.post(
                    f"/manage/journals/{journal.pk}/",
                    data={
                        "name": "Journal of E2E Testing",
                        "abbreviation": "J. E2E Test.",
                        "is_active": "on",
                    },
                    allow_redirects=False,
                    csrf_from=f"/manage/journals/{journal.pk}/",
                ).status_code,
                302,
            )
            journal.refresh_from_db()
            self.assertEqual(journal.abbreviation, "J. E2E Test.")

            # Collections CRUD
            self.assertEqual(
                client.post(
                    "/manage/collections/",
                    data={
                        "name": "F7 测试集合",
                        "description": "Col desc",
                        "groups": [str(self.base_group.pk)],
                        "is_active": "on",
                    },
                    allow_redirects=False,
                    csrf_from="/manage/collections/",
                ).status_code,
                302,
            )
            col = MaterialCollection.objects.get(name="F7 测试集合")
            self.assertEqual(
                client.post(
                    f"/manage/collections/{col.pk}/",
                    data={
                        "name": "F7 测试集合-已改",
                        "description": "Col updated",
                        "groups": [str(self.base_group.pk)],
                        "is_active": "on",
                    },
                    allow_redirects=False,
                    csrf_from=f"/manage/collections/{col.pk}/",
                ).status_code,
                302,
            )
            col.refresh_from_db()
            self.assertEqual(col.name, "F7 测试集合-已改")
        finally:
            client.close()

    def test_tier1_system_diagnostics_neutral_sync_and_health_200(self) -> None:
        anon = self.server.make_client()
        staff_client = self.server.make_client()
        try:
            health = anon.get("/health/")
            self.assertEqual(health.status_code, 200)
            self.assertIn("application/json", health.headers.get("Content-Type", ""))
            self.assertEqual(health.json(), {"status": "ok", "database": "ok"})

            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            sys_resp = staff_client.get("/system/")
            self.assertEqual(sys_resp.status_code, 200)
            self.assertIn("no-store", sys_resp.headers.get("Cache-Control", "").lower())
            self.assertIn("status-word neutral", sys_resp.text)
            self.assertIn("未启用（使用数据库检索）", sys_resp.text)
            self.assertIn("同步处理模式", sys_resp.text)
        finally:
            anon.close()
            staff_client.close()

    # ------------------------------------------------------------------
    # Tier 2: Boundary Value & Error Paths (>= 5)
    # ------------------------------------------------------------------

    def test_tier2_duplicate_case_insensitive_username_and_be02_superuser_guard(self) -> None:
        from django.contrib.auth import get_user_model

        user_model = get_user_model()
        SeedFactory.create_user("CaseDupUser", must_change_password=False)

        staff_client = self.server.make_client()
        su_client = self.server.make_client()
        try:
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            dup = staff_client.post(
                "/manage/users/",
                data={"username": "casedupuser"},
                csrf_from="/manage/users/",
            )
            self.assertEqual(dup.status_code, 200)
            self.assertIn("该用户名已存在，请使用其他用户名。", dup.text)
            self.assertEqual(user_model.objects.filter(username__iexact="CaseDupUser").count(), 1)

            # BE-02: staff gets 404 on superuser edit, superuser gets 200
            self.assertEqual(staff_client.get(f"/manage/users/{self.superuser.pk}/").status_code, 404)
            su_client.login(self.superuser.username, DEFAULT_E2E_PASSWORD, expect_success=True)
            self.assertEqual(su_client.get(f"/manage/users/{self.superuser.pk}/").status_code, 200)
        finally:
            staff_client.close()
            su_client.close()

    def test_tier2_group_manager_option1_allowed_and_public_group_metadata_editable(self) -> None:
        from library.models import ArchiveGroup

        pub_group = SeedFactory.seed_public_group("F7 公共资料")
        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Option 1: manager does not need to be duplicated in members
            mgr_only_group = client.post(
                "/manage/groups/",
                data={
                    "name": "F7 Option1 Manager Group",
                    "members": [],
                    "managers": [str(self.member.pk)],
                    "is_active": "on",
                },
                allow_redirects=False,
                csrf_from="/manage/groups/",
            )
            self.assertEqual(mgr_only_group.status_code, 302)
            created_group = ArchiveGroup.objects.get(name="F7 Option1 Manager Group")
            self.assertFalse(created_group.members.filter(pk=self.member.pk).exists())
            self.assertTrue(created_group.managers.filter(pk=self.member.pk).exists())

            # Public group allows editing name/description while keeping members/managers/is_active/is_public protected
            pub_get = client.get(f"/manage/groups/{pub_group.pk}/")
            self.assertEqual(pub_get.status_code, 200)
            self.assertIn(
                "公共资料组对所有启用成员默认开放，成员关系与启用状态由系统维护；可在此切换“公开组写入策略”或修改名称与说明。",
                pub_get.text,
            )
            self.assertIn('class="manage-form"', pub_get.text)

            pub_post = client.post(
                f"/manage/groups/{pub_group.pk}/",
                data={
                    "name": "Renamed Public",
                    "description": "Updated public desc",
                    "members": [str(self.member.pk)],
                    "managers": [str(self.member.pk)],
                    "is_active": "",
                },
                allow_redirects=False,
                csrf_from=f"/manage/groups/{pub_group.pk}/",
            )
            self.assertEqual(pub_post.status_code, 302)
            self.assertEqual(pub_post.headers.get("Location"), "/manage/groups/")
            pub_group.refresh_from_db()
            self.assertEqual(pub_group.name, "Renamed Public")
            self.assertEqual(pub_group.description, "Updated public desc")
            self.assertTrue(pub_group.is_public)
            self.assertTrue(pub_group.is_active)
            self.assertEqual(pub_group.members.count(), 0)
            self.assertEqual(pub_group.managers.count(), 0)
            self.assertIn("项目/课题分组已保存。", client.get("/manage/groups/").text)
        finally:
            client.close()

    def test_tier2_duplicate_normalized_journal_and_exact_category_rejected(self) -> None:
        from library.models import Journal, MaterialCategory

        SeedFactory.create_journal("Nature Communications")
        SeedFactory.create_category("F7 唯一分类")

        client = self.server.make_client()
        try:
            client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            dup_journal = client.post(
                "/manage/journals/",
                data={
                    "name": "  nature   COMMUNICATIONS  ",
                    "abbreviation": "Nat. Commun.",
                    "is_active": "on",
                },
                csrf_from="/manage/journals/",
            )
            self.assertEqual(dup_journal.status_code, 200)
            self.assertIn(
                "目录中已有相同名称的期刊，请选择现有条目或调整名称。",
                dup_journal.text,
            )
            self.assertEqual(Journal.objects.filter(normalized_name="nature communications").count(), 1)

            dup_cat = client.post(
                "/manage/categories/",
                data={"name": "F7 唯一分类", "is_active": "on"},
                csrf_from="/manage/categories/",
            )
            self.assertEqual(dup_cat.status_code, 200)
            self.assertIn("已存在", dup_cat.text)
            self.assertEqual(MaterialCategory.objects.filter(name="F7 唯一分类").count(), 1)
        finally:
            client.close()

    def test_tier2_reset_password_forced_change_audit_and_guards(self) -> None:
        from library.models import AuditLog, UserAccountState

        target = SeedFactory.create_user(
            "f7_reset_target",
            password=DEFAULT_E2E_PASSWORD,
            must_change_password=False,
        )
        staff_client = self.server.make_client()
        target_client = self.server.make_client()
        try:
            staff_client.login(self.staff.username, DEFAULT_E2E_PASSWORD, expect_success=True)

            # Confirm GET page
            confirm_get = staff_client.get(f"/manage/users/{target.pk}/reset-password/")
            self.assertEqual(confirm_get.status_code, 200)
            self.assertIn(target.username, confirm_get.text)

            # Execute POST reset
            reset_post = staff_client.post(
                f"/manage/users/{target.pk}/reset-password/",
                data={},
                csrf_from=f"/manage/users/{target.pk}/reset-password/",
            )
            self.assertEqual(reset_post.status_code, 200)
            self.assertIn("no-store", reset_post.headers.get("Cache-Control", "").lower())
            self.assertIn('id="reset-credentials"', reset_post.text)

            pw_match = re.search(
                r'<textarea id="reset-credentials"[^>]*>.*?初始密码：([^\r\n<]+)',
                reset_post.text,
                re.DOTALL,
            )
            self.assertIsNotNone(pw_match, "Reset password missing from #reset-credentials")
            new_pw = pw_match.group(1).strip()
            self.assertGreaterEqual(len(new_pw), 24)

            self.assertTrue(UserAccountState.objects.get(user=target).must_change_password)
            audit = AuditLog.objects.filter(action="account.password.reset", object_id=str(target.pk)).latest("id")
            self.assertNotIn(new_pw, repr(audit.details))
            self.assertNotIn(new_pw, staff_client.get(f"/manage/users/{target.pk}/reset-password/").text)

            # Old password rejected; new password triggers forced password change
            bad_login = target_client.login(target.username, DEFAULT_E2E_PASSWORD, allow_redirects=False)
            self.assertEqual(bad_login.status_code, 200)
            good_login = target_client.login(target.username, new_pw, allow_redirects=False)
            self.assertEqual(good_login.status_code, 302)
            self.assertEqual(good_login.headers.get("Location"), "/password/change/")

            # Self-reset blocked -> 302 to /account/
            self_reset = staff_client.post(
                f"/manage/users/{self.staff.pk}/reset-password/",
                data={},
                allow_redirects=False,
                csrf_from="/manage/users/",
            )
            self.assertEqual(self_reset.status_code, 302)
            self.assertEqual(self_reset.headers.get("Location"), "/account/")

            # Staff -> superuser blocked -> 404
            self.assertEqual(
                staff_client.post(
                    f"/manage/users/{self.superuser.pk}/reset-password/",
                    data={},
                    csrf_from="/manage/users/",
                ).status_code,
                404,
            )
        finally:
            staff_client.close()
            target_client.close()

    def test_tier2_health_503_db_unavailable_and_system_unreachable_meili_redis(self) -> None:
        import os
        from pathlib import Path
        import subprocess
        import sys

        from tests.e2e.harness import REPO_ROOT

        srv = IsolatedSubprocessServer(
            meili_enabled=True,
            meili_url="http://127.0.0.1:1",
            dev_sync_processing=False,
            extra_env={"REDIS_URL": "redis://127.0.0.1:1/0"},
        ).start()
        try:
            # Seed a staff user inside the subprocess server's isolated SQLite DB
            seed_env = os.environ.copy()
            seed_env.update(
                {
                    "DJANGO_SETTINGS_MODULE": "config.settings",
                    "DB_ENGINE": "sqlite",
                    "SQLITE_PATH": str(srv.db_path),
                    "DATA_ROOT": str(srv.data_root),
                    "STATIC_ROOT": str(srv.static_root),
                }
            )
            seed_script = (
                "import sys, django; sys.path.insert(0, r'" + str(REPO_ROOT) + "'); "
                "django.setup(); "
                "from tests.e2e.harness import SeedFactory, DEFAULT_E2E_PASSWORD; "
                "SeedFactory.create_user('f7_sub_staff', password=DEFAULT_E2E_PASSWORD, "
                "is_staff=True, must_change_password=False)"
            )
            proc = subprocess.run(
                [sys.executable, "-c", seed_script],
                cwd=str(REPO_ROOT),
                env=seed_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(proc.returncode, 0)

            client = srv.make_client()
            try:
                client.login("f7_sub_staff", DEFAULT_E2E_PASSWORD, expect_success=True)

                # Verify /system/ reports unreachable Meilisearch & unreachable Redis accurately
                sys_resp = client.get("/system/")
                self.assertEqual(sys_resp.status_code, 200)
                self.assertIn("status-word bad", sys_resp.text)
                self.assertIn("连接异常（已切换至数据库检索）", sys_resp.text)
                self.assertIn("Redis 不可用", sys_resp.text)

                # Verify /health/ returns 200 initially
                ok_health = client.get("/health/")
                self.assertEqual(ok_health.status_code, 200)
                self.assertEqual(ok_health.json(), {"status": "ok", "database": "ok"})

                # Swap srv.db_path in /tmp with a directory so SQLite SELECT 1 fails -> 503
                assert srv.db_path is not None and srv.temp_dir is not None
                db_path = Path(srv.db_path)
                backup_path = Path(srv.temp_dir) / "db.sqlite3.bak"
                wal_path = Path(f"{db_path}-wal")
                shm_path = Path(f"{db_path}-shm")
                wal_bak = Path(srv.temp_dir) / "db.sqlite3.wal.bak"
                shm_bak = Path(srv.temp_dir) / "db.sqlite3.shm.bak"

                db_path.rename(backup_path)
                if wal_path.exists():
                    wal_path.rename(wal_bak)
                if shm_path.exists():
                    shm_path.rename(shm_bak)
                db_path.mkdir()
                anon_probe = srv.make_client()
                try:
                    down_health = anon_probe.get("/health/")
                    self.assertEqual(down_health.status_code, 503)
                    self.assertIn("application/json", down_health.headers.get("Content-Type", ""))
                    self.assertEqual(
                        down_health.json(),
                        {"status": "error", "database": "unavailable"},
                    )
                finally:
                    anon_probe.close()
                    if db_path.is_dir():
                        db_path.rmdir()
                    if backup_path.exists():
                        backup_path.rename(db_path)
                    if wal_bak.exists():
                        wal_bak.rename(wal_path)
                    if shm_bak.exists():
                        shm_bak.rename(shm_path)

                recovered = client.get("/health/")
                self.assertEqual(recovered.status_code, 200)
                self.assertEqual(recovered.json(), {"status": "ok", "database": "ok"})
            finally:
                client.close()
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main()
