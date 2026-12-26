from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from ..models import ArchiveGroup, Folder, GroupMembership, Material, PersonalAccessToken, UserAccountState
from ..permissions import can_manage_material, manageable_material_ids, managed_group_id_set

User = get_user_model()


class MaterialManagementFlagsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("owner")
        cls.lead = User.objects.create_user("lead")
        cls.staff = User.objects.create_user("staff", is_staff=True)
        cls.project = ArchiveGroup.objects.create(name="Primary")
        cls.other = ArchiveGroup.objects.create(name="Other")
        cls.project.managers.add(cls.lead)
        cls.project.members.add(cls.owner)
        cls.other.managers.add(cls.owner)
        GroupMembership.objects.create(user=cls.owner, group=cls.other, role=GroupMembership.Role.VIEWER)
        cls.root = Folder.objects.create(name="Root", group=cls.project)
        cls.child = Folder.objects.create(name="Child", group=cls.project, parent=cls.root)

    def material(self, name, *groups, folder=None, locked=False):
        item = Material.objects.create(title=name, uploaded_by=self.owner, folder=folder, is_locked=locked)
        item.groups.set(groups)
        return item.pk

    def items(self):
        return list(Material.objects.select_related("folder__group").prefetch_related("groups").order_by("pk"))

    def check_flags(self, actor, items, expected):
        with self.subTest(actor=actor):
            self.assertEqual({item.pk for item in items if can_manage_material(actor, item)}, expected)
            self.assertEqual(manageable_material_ids(actor, items), expected)
            managed_ids = managed_group_id_set(actor)
            self.assertEqual(manageable_material_ids(actor, items, managed_group_ids=managed_ids), expected)

    def test_roles_and_locks_across_projects(self):
        locked = Folder.objects.create(name="Locked", group=self.project, is_locked=True)
        leaf = Folder.objects.create(name="Leaf", group=self.project, parent=locked)
        other = Folder.objects.create(name="Other", group=self.other, is_locked=True)
        inactive = ArchiveGroup.objects.create(name="Inactive", is_active=False)
        plain = self.material("Plain", self.project, folder=self.child)
        direct = self.material("Locked", self.project, folder=self.child, locked=True)
        folder = self.material("Folder", self.project, folder=locked)
        inherited = self.material("Inherited", self.project, folder=leaf)
        shared = self.material("Shared", self.project, self.other, folder=self.child)
        self.material("Unmanaged locked folder", self.project, folder=other)
        self.material("Shared unfiled", self.project, self.other)
        unfiled = self.material("Unfiled", self.project, inactive)
        self.material("Inactive", inactive)
        items = self.items()
        self.check_flags(self.owner, items, {plain, unfiled})
        self.check_flags(self.lead, items, {plain, direct, folder, inherited, unfiled})
        self.check_flags(self.staff, items, {item.pk for item in items})
        GroupMembership.objects.filter(user=self.owner, group=self.other).update(role=GroupMembership.Role.EDITOR)
        self.assertIn(shared, manageable_material_ids(self.owner, items))
        self.other.managers.add(self.lead)
        self.assertIn(shared, manageable_material_ids(self.lead, items))

    def test_public_write_and_folder_group_are_honored(self):
        writable = ArchiveGroup.objects.create(name="Open", is_public=True)
        readonly = ArchiveGroup.objects.create(name="Closed", is_public=True, allow_public_write=False)
        inactive = ArchiveGroup.objects.create(name="Inactive", is_active=False)
        open_folder = Folder.objects.create(name="Open", group=writable)
        closed_folder = Folder.objects.create(name="Closed", group=readonly)
        inactive_folder = Folder.objects.create(name="Inactive", group=inactive)
        own = self.material("Open", writable)
        filed = self.material("Open folder", writable, folder=open_folder)
        self.material("Closed", readonly)
        self.material("Closed folder", self.project, folder=closed_folder)
        self.material("Inactive folder", self.project, folder=inactive_folder)
        self.material("No groups")
        self.check_flags(self.owner, self.items(), {own, filed})

    def test_restricted_and_inactive_staff_cannot_manage(self):
        self.material("Plain", self.project, folder=self.child)
        items = self.items()
        self.check_flags(AnonymousUser(), items, set())
        self.check_flags(User.objects.create_user("inactive", is_active=False, is_staff=True), items, set())
        for role in (UserAccountState.SecurityRole.OPS_ADMIN, UserAccountState.SecurityRole.AUDITOR):
            actor = User.objects.create_user(role, is_staff=True)
            UserAccountState.objects.create(user=actor, security_role=role)
            self.project.managers.add(actor)
            self.check_flags(actor, items, set())

    def test_batch_data_is_not_reused_for_single_item_checks(self):
        pk = self.material("Shared", self.project, self.other, folder=self.child)
        token, _ = PersonalAccessToken.create_token(user=self.staff, name="One project", allowed_groups=[self.project])
        items = self.items()
        self.assertEqual(manageable_material_ids(self.staff, items), {pk})
        self.assertFalse(can_manage_material(self.staff, items[0], token=token))
        GroupMembership.objects.filter(user=self.owner, group=self.other).update(role=GroupMembership.Role.EDITOR)
        self.assertEqual(manageable_material_ids(self.owner, items), {pk})
        Folder.objects.filter(pk=self.root.pk).update(is_locked=True)
        self.assertFalse(can_manage_material(self.owner, items[0]))
        self.assertEqual(manageable_material_ids(self.owner, items), set())
        Folder.objects.filter(pk=self.root.pk).update(is_locked=False)
        GroupMembership.objects.filter(user=self.owner, group=self.other).update(role=GroupMembership.Role.VIEWER)
        self.assertFalse(can_manage_material(self.owner, items[0]))

    def test_queries_do_not_grow_per_folder_or_material(self):
        managed_ids = managed_group_id_set(self.owner)
        with self.assertNumQueries(0):
            self.assertEqual(manageable_material_ids(self.owner, []), set())
        for i in range(20):
            child = Folder.objects.create(name=f"Child {i}", group=self.project, parent=self.root)
            self.material(f"Item {i}", self.project, folder=child)
        items = self.items()
        with CaptureQueriesContext(connection) as one:
            self.assertEqual(
                manageable_material_ids(self.owner, items[:1], managed_group_ids=managed_ids), {items[0].pk}
            )
        with CaptureQueriesContext(connection) as many:
            ids = manageable_material_ids(self.owner, items, managed_group_ids=managed_ids)
        self.assertEqual(ids, {item.pk for item in items})
        self.assertEqual(len(one), len(many))
        self.assertLessEqual(len(many), 4)
