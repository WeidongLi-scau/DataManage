from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from library.models import (
    ArchiveGroup,
    DeliveryCheck,
    Folder,
    FolderTemplate,
    Material,
    MaterialRelation,
    MaterialVersion,
    UserAccountState,
)
from library.permissions import get_security_role
from library.services.dashboard_delivery import delivery_queue, delivery_summary
from library.services.research import fingerprint

User = get_user_model()


class DashboardDeliveryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = User.objects.create_user("member")
        cls.project = ArchiveGroup.objects.create(name="Project")
        cls.project.members.add(cls.member)
        cls.other = ArchiveGroup.objects.create(name="Other")

    def item(self, title, *, group=None, **fields):
        obj = Material.objects.create(title=title, uploaded_by=self.member, **fields)
        obj.groups.add(group or self.project)
        return obj

    def version(self, obj, number=1):
        obj.current_version = MaterialVersion.objects.create(
            material=obj,
            version_number=number,
            created_by=self.member,
            original_file="test.txt",
            original_name="test.txt",
            status="ready",
        )
        obj.save()
        return obj.current_version

    def check(self, obj, kind, evidence=None):
        DeliveryCheck.objects.create(
            material=obj,
            version=obj.current_version,
            kind=kind,
            evidence=evidence,
            fingerprint=fingerprint(obj),
            checked_by=self.member,
        )

    def verified(self, title, **fields):
        obj = self.item(title, **fields)
        self.version(obj)
        self.check(obj, "final")
        self.check(obj, "source")
        return obj

    def assert_queues(self, *, complete=(), missing=(), changed=(), unchecked=()):
        counts = delivery_summary(self.member, self.project)
        self.assertEqual(counts["total"], len(complete) + len(missing))
        for kind, expected in dict(complete=complete, missing=missing, changed=changed, unchecked=unchecked).items():
            with self.subTest(kind=kind):
                self.assertEqual(counts[kind], len(expected))
                self.assertCountEqual(delivery_queue(self.member, self.project, kind), expected)

    def test_queues_match_research_records_for_versions_metadata_and_unchecked_items(self):
        ready = self.verified("Ready")
        changed = self.verified("Replaced")
        self.version(changed, 2)
        edited = self.verified("Edited")
        edited.description = "New metadata"
        edited.save()
        partial = self.item("Only final")
        self.version(partial)
        self.check(partial, "final")
        no_file = self.item("No attachment")
        unchecked = self.item("Unchecked")
        self.version(unchecked)
        self.assert_queues(
            complete=[ready],
            missing=[changed, edited, partial, no_file, unchecked],
            changed=[changed],
            unchecked=[no_file, unchecked],
        )
        self.client.force_login(self.member)
        for kind in ("missing", "changed"):
            records = self.client.get("/research/", {"status": kind}).context["page"]
            self.assertEqual(list(delivery_queue(self.member, self.project, kind)), list(records))

    def test_evidence_outside_project_must_remain_visible_and_current(self):
        self.other.members.add(self.member)
        evidence = self.item("External code", group=self.other)
        self.version(evidence)
        required = self.verified("Requires code", delivery_required=["code"])
        optional = self.verified("Optional code")
        for obj in (required, optional):
            MaterialRelation.objects.create(from_material=obj, to_material=evidence)
            self.check(obj, "code", evidence.current_version)
        self.assert_queues(complete=[required, optional])
        self.version(evidence, 2)
        self.assert_queues(complete=[optional], missing=[required], changed=[required, optional])
        self.check(required, "code", evidence.current_version)
        self.assert_queues(complete=[required, optional], changed=[optional])
        self.other.members.remove(self.member)
        self.assert_queues(complete=[optional], missing=[required])

    def test_folder_progress_and_shared_materials_require_project_access(self):
        template = FolderTemplate.objects.create(
            group=self.other,
            name="Milestones",
            structure_json=[{"name": "Draft", "required": True}, {"name": "Final", "required": True}],
        )
        folder = Folder.objects.create(group=self.other, name="Draft", template=template)
        shared = self.item("Shared", folder=folder)
        shared.groups.add(self.other)
        self.assert_queues(missing=[shared], unchecked=[shared])
        self.assertEqual(
            delivery_summary(self.member, self.other),
            dict(total=0, complete=0, missing=0, changed=0, unchecked=0, gap=0, recheck=0, folders=None),
        )
        self.assertFalse(delivery_queue(self.member, self.other, "missing").exists())
        self.other.members.add(self.member)
        progress = delivery_summary(self.member, self.other)["folders"]
        self.assertEqual(progress["percent"], 50)
        self.assertTrue(progress["items"][0]["completed"])
        self.assertTrue(progress["items"][1]["missing"])
        self.other.is_active = False
        self.other.save()
        self.assertIsNone(delivery_summary(self.member, self.other)["folders"])
        self.assertFalse(delivery_queue(self.member, self.other, "unchecked").exists())

    def test_deleted_out_of_project_and_restricted_materials_are_excluded(self):
        self.item("Deleted", deleted_at=timezone.now())
        self.item(
            "Deleted folder", folder=Folder.objects.create(group=self.project, name="Old", deleted_at=timezone.now())
        )
        self.item("Other project", group=self.other)
        self.other.sensitivity = ArchiveGroup.Sensitivity.SECRET
        self.other.save()
        self.verified("Restricted").groups.add(self.other)
        UserAccountState.objects.update_or_create(
            user=self.member, defaults={"security_role": UserAccountState.SecurityRole.AUDITOR}
        )
        self.member = User.objects.get(pk=self.member.pk)
        self.assert_queues()
        self.item("Visible")
        self.assertFalse(delivery_queue(self.member, self.project, "unknown").exists())

    def test_search_limits_the_versions_checked_before_pagination(self):
        self.verified("Unrelated")
        target = self.verified("Target")
        get_security_role(self.member)
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(list(delivery_queue(self.member, self.project, "complete", query="target")), [target])
        self.assertIn("LIKE", next(q["sql"] for q in queries if "library_deliverycheck" in q["sql"]).upper())
        self.assertFalse(delivery_queue(self.member, self.project, "missing", query="target").exists())

    def test_checked_records_are_batched_and_text_is_deferred(self):
        get_security_role(self.member)
        evidence = self.item("Code")
        self.version(evidence)
        for n in range(12):
            obj = self.verified(str(n), delivery_required=["code"])
            MaterialRelation.objects.create(from_material=obj, to_material=evidence)
            self.check(obj, "code", evidence.current_version)
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(delivery_summary(self.member, self.project)["complete"], 12)
        self.assertLessEqual(len(queries), 7)
        self.assertFalse(any("extracted_text" in q["sql"] for q in queries))
        with self.assertNumQueries(1):
            self.assertEqual(
                list(delivery_queue(self.member, self.project, "unchecked").values_list("pk", flat=True)), [evidence.pk]
            )
        obj = delivery_queue(self.member, self.project, "complete").first()
        self.assertIn("extracted_text", obj.current_version.get_deferred_fields())

    def test_check_density_crosses_batch_boundary_without_per_record_queries(self):
        items = [self.item(f"条目 {i}") for i in range(302)]
        get_security_role(self.member)
        for checked in (0, 151, 302):
            with self.subTest(checked=checked):
                for obj in items[max(0, checked - 151) : checked]:
                    self.version(obj)
                    self.check(obj, "final")
                    self.check(obj, "source")
                with CaptureQueriesContext(connection) as queries:
                    summary = delivery_summary(self.member, self.project)
                self.assertEqual(summary["complete"], checked)
                self.assertEqual(summary["unchecked"], len(items) - checked)
                self.assertEqual(summary["missing"], len(items) - checked)
                self.assertLessEqual(len(queries), 4 + 2 * ((checked + 299) // 300))
                self.assertFalse(any("extracted_text" in q["sql"] for q in queries))
        # A later gap on either side of the batch boundary supersedes the earlier checks.
        for item in items[299:301]:
            DeliveryCheck.objects.create(
                material=item,
                version=item.current_version,
                kind="source",
                required=True,
                gap=True,
                checked_by=self.member,
                fingerprint=fingerprint(item),
            )
        self.assertCountEqual(delivery_queue(self.member, self.project, "gap"), items[299:301])
        self.assertEqual(delivery_summary(self.member, self.project)["complete"], 300)
