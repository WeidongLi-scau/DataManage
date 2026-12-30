#!/usr/bin/env python3
"""Boot an isolated E2E server, seed realistic data, and capture UI snapshots.

Usage:
    .venv/bin/python scripts/ui_snapshots.py --out outputs/ui-baseline
    .venv/bin/python scripts/ui_snapshots.py --out outputs/ui-after --routes home,detail_pdf
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Capture TeamInfo UI snapshots across viewports and themes.")
    parser.add_argument(
        "--out",
        default="outputs/ui-baseline",
        help="Output directory for PNG snapshots and metrics.json (default: outputs/ui-baseline).",
    )
    parser.add_argument(
        "--routes",
        default="",
        help="Comma-separated route names to capture (default: all routes). Login always runs if auth is needed.",
    )
    parser.add_argument(
        "--contexts",
        default="",
        help="Comma-separated context labels from {1440-light,1440-dark,1280-light,390-light,320-light} (default: all 5).",
    )
    parser.add_argument(
        "--busy", action="store_true", help="Include 20 personal reviews, project tasks and delivery data."
    )
    parser.add_argument("--member", action="store_true", help="Capture a non-manager's authorized routes.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = REPO_ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    from tests.e2e.harness import (
        DEFAULT_E2E_PASSWORD,
        LiveE2EServer,
        SeedFactory,
        ensure_e2e_django,
        make_docx_bytes,
        make_pdf_bytes,
        make_png_bytes,
        make_text_bytes,
        make_xlsx_bytes,
        make_zip_bytes,
        run_node_playwright,
    )

    ensure_e2e_django()

    server = LiveE2EServer(isolated=True).start()
    try:
        from django.contrib.sessions.models import Session

        from library.models import (
            AuditLog,
            Material,
            MaterialAnnotation,
            RecentMaterialAccess,
            UserAccountState,
            UserSession,
        )

        admin = SeedFactory.create_user("zhang_pi", is_staff=True, is_superuser=True, last_name="张", first_name="伟")
        li = SeedFactory.create_user("li_phd", last_name="李", first_name="明")
        wang = SeedFactory.create_user("wang_ms", last_name="王", first_name="芳")
        for u in (admin, li, wang):
            UserAccountState.objects.filter(user=u).update(onboarding_dismissed=True)

        g1 = SeedFactory.create_group(
            "触觉感知课题组",
            members=[li, wang],
            managers=[admin],
            created_by=admin,
            description="柔性触觉传感器与机器人抓取",
        )
        g2 = SeedFactory.create_group(
            "多模态大模型项目",
            members=[li],
            managers=[admin],
            created_by=admin,
            description="国家自然科学基金面上项目",
        )
        g3 = SeedFactory.create_group(
            "公共资料", is_public=True, members=[li, wang], managers=[admin], created_by=admin
        )

        f = {}
        f["papers"] = SeedFactory.create_folder(g1, "01_论文", created_by=admin)
        f["drafts"] = SeedFactory.create_folder(g1, "投稿草稿", parent=f["papers"], created_by=admin)
        f["final"] = SeedFactory.create_folder(g1, "终稿与录用通知", parent=f["papers"], created_by=admin)
        f["data"] = SeedFactory.create_folder(g1, "02_实验数据", created_by=admin)
        f["raw"] = SeedFactory.create_folder(g1, "2025-03_raw_tactile_capture", parent=f["data"], created_by=admin)
        f["code"] = SeedFactory.create_folder(g1, "03_代码", created_by=admin)
        f["slides"] = SeedFactory.create_folder(g1, "04_组会汇报", created_by=admin)
        f["g2docs"] = SeedFactory.create_folder(g2, "申请书与任务书", created_by=admin)
        f["g2fund"] = SeedFactory.create_folder(g2, "经费台账", created_by=admin)
        f["g3"] = SeedFactory.create_folder(g3, "写作模板", created_by=admin)

        R = Material.RecordType
        today = datetime.date(2025, 11, 2)

        def add(title, folder, group, user, fname, data, rt=R.MATERIAL, tags="", text="", pub=None, desc=""):
            m, _v = SeedFactory.create_material_with_version(
                title=title,
                uploaded_by=user,
                groups=[group],
                folder=folder,
                file_name=fname,
                file_bytes=data,
                record_type=rt,
                tags=tags,
                extracted_text=text or title,
                pub_kwargs=pub,
                description=desc,
                document_date=today,
            )
            return m

        pdf_main = add(
            "Flexible Tactile Skin for Dexterous Robotic Grasping via Multimodal Fusion",
            f["final"],
            g1,
            li,
            "tactile_skin_TRO_2025_camera_ready.pdf",
            make_pdf_bytes("Flexible Tactile Skin for Dexterous Robotic Grasping"),
            R.PUBLICATION,
            "tactile, robotics, grasping",
            "tactile sensing robotics grasping multimodal fusion benchmark",
            {
                "authors": "Ming Li and Fang Wang and Wei Zhang",
                "publication_year": 2025,
                "journal_name": "IEEE Transactions on Robotics",
                "doi": "10.1109/TRO.2025.1234567",
            },
            desc="T-RO 录用终稿，含补充材料。",
        )
        add(
            "基于图神经网络的触觉滑移检测方法",
            f["final"],
            g1,
            wang,
            "slip_detection_gnn_自动化学报.pdf",
            make_pdf_bytes("Slip detection GNN"),
            R.PUBLICATION,
            "tactile, GNN",
            "触觉 滑移 检测 图神经网络",
            {"authors": "王芳 and 李明 and 张伟", "publication_year": 2024, "journal_name": "自动化学报"},
        )
        add(
            "Visuo-Tactile Pretraining for Manipulation",
            f["drafts"],
            g1,
            li,
            "vt_pretrain_corl_draft_v3.pdf",
            make_pdf_bytes("Visuo-Tactile Pretraining"),
            R.PUBLICATION,
            "tactile, pretraining",
            "visuo tactile pretraining",
            {
                "authors": "Ming Li and Wei Zhang",
                "publication_year": 2025,
                "journal_name": "Conference on Robot Learning",
            },
        )
        add(
            "一种柔性压阻式触觉传感阵列及其制备方法",
            f["final"],
            g1,
            admin,
            "patent_CN2025_tactile_array.pdf",
            make_pdf_bytes("Patent"),
            R.PATENT,
            "patent, tactile",
        )
        add(
            "王芳 硕士学位论文 — 触觉滑移检测",
            f["papers"],
            g1,
            wang,
            "thesis_wangfang_final.pdf",
            make_pdf_bytes("Thesis"),
            R.THESIS,
            "thesis",
        )
        add(
            "Tactile capture session 2025-03-14 (raw)",
            f["raw"],
            g1,
            li,
            "capture_20250314_session01.zip",
            make_zip_bytes({"readme.txt": b"raw data", "s01/frame_0001.csv": b"1,2,3"}),
            R.CODE_DATA,
            "dataset, raw",
        )
        add(
            "标定结果汇总表",
            f["data"],
            g1,
            wang,
            "calibration_summary_v2.xlsx",
            make_xlsx_bytes([["sensor", "gain", "offset"], ["A1", 1.02, 0.01], ["A2", 0.98, -0.02]]),
            R.CODE_DATA,
            "calibration",
        )
        add(
            "grasp_policy_train.py",
            f["code"],
            g1,
            li,
            "grasp_policy_train.py",
            make_text_bytes("import torch\n\nclass Policy(torch.nn.Module):\n    pass\n"),
            R.CODE_DATA,
            "code, policy",
        )
        add(
            "实验记录 README",
            f["code"],
            g1,
            li,
            "README.md",
            make_text_bytes("# Experiments\n\n- run 1\n"),
            R.CODE_DATA,
        )
        add(
            "组会汇报 2025-10-28 李明",
            f["slides"],
            g1,
            li,
            "group_meeting_20251028_liming.pdf",
            make_pdf_bytes("Group meeting"),
            R.MATERIAL,
            "组会",
        )
        add(
            "组会汇报 2025-10-21 王芳",
            f["slides"],
            g1,
            wang,
            "group_meeting_20251021_wangfang.docx",
            make_docx_bytes(["组会汇报", "本周进展"]),
            R.MATERIAL,
            "组会",
        )
        add(
            "传感器阵列显微照片",
            f["data"],
            g1,
            wang,
            "array_microscope_x40.png",
            make_png_bytes(64, 48),
            R.MATERIAL,
            "image",
        )
        add(
            "国家自然科学基金面上项目申请书（终稿）",
            f["g2docs"],
            g2,
            admin,
            "NSFC_2025_申请书_终稿.pdf",
            make_pdf_bytes("NSFC proposal"),
            R.PROJECT,
            "NSFC, 申请书",
        )
        add(
            "项目任务书",
            f["g2docs"],
            g2,
            admin,
            "任务书_签字版.pdf",
            make_pdf_bytes("Task"),
            R.PROJECT,
        )
        add(
            "2025 年度经费台账",
            f["g2fund"],
            g2,
            admin,
            "经费台账_2025.xlsx",
            make_xlsx_bytes([["日期", "科目", "金额"], ["2025-01-05", "设备费", 12000]]),
            R.PROJECT,
            "经费",
        )
        add(
            "Multimodal LLM for Embodied Agents: A Survey",
            f["g2docs"],
            g2,
            li,
            "mllm_embodied_survey.pdf",
            make_pdf_bytes("Survey"),
            R.PUBLICATION,
            "survey, LLM",
            "multimodal llm embodied survey",
            {"authors": "Ming Li and Wei Zhang", "publication_year": 2025, "journal_name": "ACM Computing Surveys"},
        )
        add(
            "IEEE 期刊 LaTeX 模板",
            f["g3"],
            g3,
            admin,
            "IEEEtran_template.zip",
            make_zip_bytes({"main.tex": b"\\documentclass{IEEEtran}"}),
            R.TEACHING,
            "template",
        )
        add(
            "学位论文写作规范（2025 版）",
            f["g3"],
            g3,
            admin,
            "thesis_writing_guide_2025.pdf",
            make_pdf_bytes("Guide"),
            R.TEACHING,
            "规范",
        )
        add(
            "机器人学导论 课件 第3章",
            f["g3"],
            g3,
            admin,
            "robotics_intro_ch3.pdf",
            make_pdf_bytes("Slides ch3"),
            R.TEACHING,
            "课件",
        )
        add(
            "tactile_dataset_loader.py",
            f["code"],
            g1,
            wang,
            "tactile_dataset_loader.py",
            make_text_bytes("def load():\n    return []\n"),
            R.CODE_DATA,
            "code, dataset",
        )
        MaterialAnnotation.objects.create(
            material=pdf_main,
            version=pdf_main.current_version,
            author=wang,
            body="第 3 节实验设置需要补充传感器采样率。",
            is_resolved=False,
        )

        actor = li if args.member else admin
        if args.busy:
            from django.utils import timezone

            from library.models import (
                DeliveryCheck,
                Folder,
                FolderTemplate,
                MeetingTask,
                ProjectMilestone,
                ProjectTarget,
                ProjectTask,
                ReadingMeeting,
            )
            from library.services.research import fingerprint

            day = timezone.localdate()

            def offset(n):
                return day + datetime.timedelta(days=n)

            milestone = ProjectMilestone.objects.create(
                group=g1, title="第一阶段 · 原型与实验验证", start_date=offset(-18), deadline=offset(16), status="doing"
            )
            ProjectMilestone.objects.create(
                group=g1, title="阶段报告与数据归档", start_date=offset(6), deadline=offset(22)
            )
            planning = []
            for title, status, person, priority, begin, end in [
                ("复核传感器漂移与标定参数", "doing", li, 1, -8, -1),
                ("完成触觉信号对照实验", "todo", wang, 1, 0, 5),
                ("整理可复现实验脚本与环境说明", "todo", admin, 2, 2, 8),
                ("核对跨批次误差分布", "doing", admin, 2, -2, 4),
                ("冻结第一版采集协议", "done", wang, 1, -14, -6),
                ("确认受试样本分组", "done", li, 2, -6, 0),
            ]:
                planning.append(
                    ProjectTask.objects.create(
                        group=g1,
                        milestone=milestone,
                        title=title,
                        status=status,
                        assignee=person,
                        priority=priority,
                        start_date=offset(begin),
                        deadline=offset(end),
                        completed_at=timezone.now() if status == "done" else None,
                    )
                )
            planning[1].dependencies.add(planning[0])
            planning[3].dependencies.add(planning[4])
            for key, n in [("publication", 4), ("patent", 2), ("code_data", 1)]:
                ProjectTarget.objects.create(group=g1, year=day.year, category=key, quantity=n)
            for key in ["patent", "code_data"]:
                obj = Material.objects.create(
                    title="传感器组件" if key == "patent" else "采集工具集",
                    record_type=key,
                    document_date=day,
                    lifecycle_status="final",
                    uploaded_by=li,
                )
                obj.groups.add(g1)

            # Exercise both checklist scopes: one missing directory and several verified files.
            roots = [f[key] for key in ("papers", "data", "code", "slides")]
            template = FolderTemplate.objects.create(
                name="课题归档",
                group=g1,
                structure_json=[{"name": folder.name, "required": True} for folder in roots]
                + [{"name": "05_结题报告", "required": True}],
            )
            Folder.objects.filter(pk__in=[folder.pk for folder in roots]).update(template=template)
            Material.objects.filter(folder=f["final"]).update(lifecycle_status="final")
            Material.objects.filter(folder=f["slides"]).update(lifecycle_status="archived")
            Material.objects.filter(folder=f["data"]).update(lifecycle_status="approved")
            for item in Material.objects.filter(folder__in=[f["final"], f["slides"]]).select_related(
                "publication", "current_version"
            ):
                for kind in ("final", "source"):
                    DeliveryCheck.objects.create(
                        material=item,
                        version=item.current_version,
                        kind=kind,
                        fingerprint=fingerprint(item),
                        checked_by=admin,
                    )
            # Give the other two members live work without changing the 20-item personal queue.
            for item in Material.objects.filter(folder=f["code"]):
                item.lifecycle_status = "in_review"
                item.assigned_reviewer = wang if item.uploaded_by_id == li.pk else (admin if args.member else li)
                item.due_date = timezone.localdate() + datetime.timedelta(days=5)
                item.save(update_fields=["lifecycle_status", "assigned_reviewer", "due_date"])

            meet = ReadingMeeting.objects.create(
                group=g1,
                version=pdf_main.current_version,
                date=timezone.localdate(),
                title="触觉感知论文复现讨论",
                organizer=actor,
                presenter=actor,
                questions="不同采集频率下的结果是否稳定？",
                pages="第 3 节",
                conclusion="补充不同采样率下的误差对比。",
                follow_up="补充采样率实验",
                closed_at=timezone.now(),
            )
            MeetingTask.objects.create(
                meeting=meet,
                assignee=actor,
                description=meet.follow_up,
                deadline=timezone.localdate() + datetime.timedelta(days=3),
            )
            MeetingTask.objects.create(
                meeting=meet,
                assignee=wang,
                description="整理滑移检测基线",
                deadline=timezone.localdate(),
                closed_at=timezone.now(),
            )
            for days, label in [(-2, "检查传感器标定误差"), (0, "上传实验记录与环境配置")]:
                MeetingTask.objects.create(
                    meeting=meet,
                    assignee=actor,
                    description=label,
                    deadline=timezone.localdate() + datetime.timedelta(days=days),
                )
            for n in range(20):
                review = Material.objects.create(
                    title=f"实验方案 {n + 1:02d} · 多传感器标定与多模态模型消融实验",
                    assigned_reviewer=actor,
                    uploaded_by=wang,
                    lifecycle_status="in_review",
                    due_date=timezone.localdate() - datetime.timedelta(days=1) if n == 0 else None,
                )
                review.groups.add(g1)
            if not args.member:
                # Exercise a second queue, an unassigned former member's work and an explicit delivery gap.
                extra = Material.objects.create(
                    title="项目中期进度报告", uploaded_by=admin, lifecycle_status="in_review"
                )
                extra.groups.add(g2)
                former = SeedFactory.create_user("former_student", last_name="陈", first_name="晓")
                predecessor = ProjectTask.objects.create(
                    group=g1, title="整理跨设备标定文件", start_date=offset(-5), deadline=offset(1), assignee=former
                )
                planning[2].dependencies.add(predecessor)
                pdf_main.refresh_from_db()
                DeliveryCheck.objects.create(
                    material=pdf_main,
                    version=pdf_main.current_version,
                    kind="source",
                    gap=True,
                    required=True,
                    note="请补充录用证明和最终书目。",
                    fingerprint=fingerprint(pdf_main),
                    checked_by=admin,
                )
                for n, title in enumerate(
                    [
                        "柔性传感器标定实验记录与误差分析",
                        "多模态模型消融实验 · 第二轮结果",
                        "不同温度下的触觉阵列响应",
                        "机械臂抓取策略训练脚本",
                        "数据采集与设备校准规范",
                        "组会汇报 · 跨模态特征融合",
                    ]
                ):
                    pending = Material.objects.create(
                        title=title,
                        uploaded_by=wang if n % 2 else admin,
                        lifecycle_status="in_review",
                        due_date=timezone.localdate() + datetime.timedelta(days=n - 1) if n < 3 else None,
                    )
                    pending.groups.add(g1)
        all_routes = [
            ("login", "/login/", False),
            ("home", "/", True),
            ("workbench", "/workbench/", True),
            ("agenda", "/workbench/agenda/", True),
            ("agenda_tasks", "/workbench/agenda/?source=task", True),
            ("agenda_empty", "/workbench/agenda/?q=zzz_no_action", True),
            ("projects", "/projects/", True),
            ("portfolio", "/projects/portfolio/", True),
            ("plan", f"/projects/{g1.pk}/plan/", True),
            ("milestones", f"/projects/{g1.pk}/plan/?view=milestones", True),
            ("timeline", f"/projects/{g1.pk}/plan/?view=timeline", True),
            ("targets", f"/projects/{g1.pk}/plan/?view=targets", True),
            ("report", f"/projects/{g1.pk}/report/", True),
            ("dashboard", f"/projects/dashboard/?project={g1.pk}", True),
            ("dashboard_overdue", f"/projects/dashboard/?project={g1.pk}&queue=overdue", True),
            ("directory_root", f"/projects/{g1.pk}/files/", True),
            ("project_files", f"/projects/{g1.pk}/files/list/", True),
            ("project_filed", f"/projects/{g1.pk}/files/list/?location=filed", True),
            ("project_folder_files", f"/projects/{g1.pk}/files/list/?folder={f['papers'].pk}", True),
            ("directory_folder", f"/projects/{g1.pk}/files/{f['papers'].pk}/", True),
            ("search_tactile", "/?q=tactile", True),
            ("search_empty", "/?q=zzqqxx_nohit", True),
            ("detail_pdf", f"/materials/{pdf_main.pk}/", True),
            ("publications", "/publications/", True),
            ("stats", "/publications/stats/", True),
            ("manage_home", "/manage/", True),
            ("upload", "/upload/", True),
            ("starred", "/workspace/starred/", True),
            ("research", "/research/", True),
            ("record", f"/research/materials/{pdf_main.pk}/", True),
            ("evidence", "/research/evidence/?question=tactile", True),
            ("quality", "/research/quality/", True),
            ("handover", f"/research/handover/?group={g1.pk}", True),
            ("meetings", "/research/meetings/", True),
            ("tasks", "/research/meetings/?status=mine", True),
            ("account", "/account/", True),
        ]
        if not args.member:
            all_routes.append(("responsibilities", f"/projects/{g1.pk}/plan/?view=responsibilities", True))
            all_routes.append(("dashboard_gap", f"/projects/dashboard/?project={g1.pk}&queue=gap", True))
            all_routes.append(("plan_new", f"/projects/{g1.pk}/plan/?new=task", True))
            all_routes.append(("dispatch", f"/workbench/dispatch/?project={g1.pk}", True))
            if args.busy:
                all_routes.append(("dispatch_preview", f"/workbench/dispatch/?project={g1.pk}", True))
        if args.member:
            all_routes = [row for row in all_routes if row[0] not in {"manage_home", "handover"}]
        if args.busy:
            all_routes.append(("plan_detail", f"/projects/{g1.pk}/plan/?task={planning[1].pk}", True))
            all_routes.append(("review_detail", f"/materials/{review.pk}/?queue=reviews&focus=1", True))
            all_routes.append(("review_queue", "/workbench/?queue=reviews&focus=1", True))
        all_contexts = [
            {"label": "1440-light", "w": 1440, "h": 900, "scheme": "light"},
            {"label": "1440-dark", "w": 1440, "h": 900, "scheme": "dark"},
            {"label": "1280-light", "w": 1280, "h": 800, "scheme": "light"},
            {"label": "320-light", "w": 320, "h": 640, "scheme": "light"},
            {"label": "390-light", "w": 390, "h": 844, "scheme": "light"},
        ]

        selected_route_names = {r.strip() for r in args.routes.split(",") if r.strip()}
        if selected_route_names:
            routes = [r for r in all_routes if r[0] == "login" or r[0] in selected_route_names]
            capture_login = "login" in selected_route_names
        else:
            routes = all_routes
            capture_login = True

        selected_context_labels = {c.strip() for c in args.contexts.split(",") if c.strip()}
        contexts = [c for c in all_contexts if not selected_context_labels or c["label"] in selected_context_labels]

        js = r"""
const results = [];
const metrics = {};
for (const c of payload.contexts) {
  const ctx = await browser.newContext({
    viewport: { width: c.w, height: c.h },
    colorScheme: c.scheme,
    deviceScaleFactor: 1,
  });
  const page = await ctx.newPage();
  for (const [name, path, auth] of payload.routes) {
    if (!auth) {
      await helpers.gotoReady(page, payload.baseUrl + path);
      if (payload.captureLogin) {
        await page.screenshot({ path: `${payload.out}/${name}__${c.label}.png`, fullPage: true });
        results.push(`${name}__${c.label}`);
      }
      await page.fill('input[name="username"]', payload.user);
      await page.fill('input[name="password"]', payload.pw);
      await Promise.all([page.waitForNavigation({ waitUntil: "load" }), page.click('button[type="submit"]')]);
      continue;
    }
    try {
      await helpers.gotoReady(page, payload.baseUrl + path);
      if (name === "dispatch_preview") {
        await page.locator('input[name=deadline]').fill(payload.deadline);
        await page.getByRole('button', {name: '预览分配'}).click();
        await page.getByRole('button', {name: '确认指派'}).waitFor();
      }
      await page.waitForTimeout(400);
      await page.screenshot({ path: `${payload.out}/${name}__${c.label}.png`, fullPage: true });
      const m = await page.evaluate(({ routeName, vw, vh }) => {
        const overflow = Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth);
        const h1 = document.querySelector("main h1, h1");
        const h1Top = h1 ? Math.round(h1.getBoundingClientRect().top) : null;
        const out = { overflow, h1Top };
        if (routeName === "workbench") {
          out.firstReview = document.querySelector("#wb-reviews li")?.getBoundingClientRect().top;
          const priorities = [...document.querySelectorAll(".workbench-priority li")];
          out.firstPriority = priorities[0]?.getBoundingClientRect().top;
          out.firstPriorityReview = priorities.find(el => el.dataset.source === "review")?.getBoundingClientRect().top;
          out.priorityComplete = priorities.filter(el => {
            const rect = el.getBoundingClientRect();
            return rect.top >= 0 && rect.bottom <= vh;
          }).length;
        }
        if (routeName === "dashboard") {
          out.overdueTop = document.querySelector('[data-queue="overdue"]')?.getBoundingClientRect().top;
        }
        if (routeName === "dashboard_overdue") {
          out.resultsTop = document.querySelector(".pd-results")?.getBoundingClientRect().top;
        }
        if (["project_files", "project_filed", "project_folder_files"].includes(routeName)) {
          out.firstMaterial = document.querySelector(".inventory-row")?.getBoundingClientRect().top;
        }
        if (routeName === "directory_folder") {
          out.firstFolder = document.querySelector(".folder-select-form li")?.getBoundingClientRect().top;
          out.firstMaterial = document.querySelector(".material-row")?.getBoundingClientRect().top;
        }
        if (routeName === "home" || routeName === "search_tactile") {
          const list = document.querySelector("#material-results-list, .material-list, .results-list");
          out.resultsTop = list ? Math.round(list.getBoundingClientRect().top) : null;
          const rows = Array.from(document.querySelectorAll(".material-row, .material-card, [data-material-row]"));
          const visibleAboveFold = rows.filter((el) => {
            const r = el.getBoundingClientRect();
            return r.height > 0 && r.top >= 0 && r.bottom <= vh;
          });
          out.rowsTotal = rows.length;
          out.rowsVisibleAboveFold = visibleAboveFold.length;
          out.firstRowHeight = rows[0] ? Math.round(rows[0].getBoundingClientRect().height) : null;
        }
        if (routeName === "detail_pdf") {
          const canvas = document.querySelector(".pdf-viewer-canvas, [data-pdf-canvas], .preview-stage");
          if (canvas) {
            const r = canvas.getBoundingClientRect();
            out.pdfTop = Math.round(r.top);
            out.pdfVisibleInFirstScreen = r.top < vh && r.bottom > 0 && r.height > 40;
          }
        }
        return out;
      }, { routeName: name, vw: c.w, vh: c.h });
      metrics[`${name}__${c.label}`] = m;
      results.push(`${name}__${c.label} ${page.url()}`);
    } catch (e) {
      results.push(`ERR ${name}__${c.label}: ${e.message}`);
    }
  }
  await ctx.close();
}
return { results, metrics };
"""
        all_results: list[str] = []
        all_metrics: dict[str, dict] = {}
        for ctx_cfg in contexts:
            # Reset cross-context DB side effects (e.g. detail_pdf access/audit logs & active sessions)
            # so every viewport/theme captures identical deterministic state (especially /workbench/, /detail/, & /account/).
            AuditLog.objects.all().delete()
            RecentMaterialAccess.objects.all().delete()
            UserSession.objects.all().delete()
            Session.objects.all().delete()
            res = run_node_playwright(
                None,
                js,
                {
                    "baseUrl": server.base_url,
                    "routes": routes,
                    "deadline": (datetime.date.today() + datetime.timedelta(days=7)).isoformat(),
                    "contexts": [ctx_cfg],
                    "out": str(out_dir),
                    "user": actor.username,
                    "pw": DEFAULT_E2E_PASSWORD,
                    "captureLogin": capture_login,
                },
                timeout=900,
            )
            all_results.extend(res.get("results", []))
            all_metrics.update(res.get("metrics", {}))

        (out_dir / "metrics.json").write_text(
            json.dumps(all_metrics, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(json.dumps({"results": all_results, "metrics": all_metrics}, ensure_ascii=False, indent=1))
        return int(
            any(line.startswith("ERR ") for line in all_results)
            or any(row.get("overflow") for row in all_metrics.values())
        )
    finally:
        server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
