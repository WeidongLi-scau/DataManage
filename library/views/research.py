"""Server-rendered, version-aware research workflows."""

from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from ..models import (
    ArchiveGroup,
    DeliveryCheck,
    FilterSubscription,
    MaterialAnnotation,
    Notification,
    QualityDecision,
    ResearchHandover,
    RevisionResponse,
    SavedFilter,
)
from ..permissions import (
    accessible_groups,
    accessible_materials,
    can_annotate_material,
    can_modify_material_content,
    can_publish_to_group,
    can_transfer_group_ownership,
    can_write_folder,
    user_group_role,
)
from ..research_forms import ExperimentForm, MeetingForm
from ..services import delivery_followup
from ..services import research as desk
from ..services.agenda_navigation import agenda_origin
from ..services.dashboard_navigation import dashboard_back
from ..services.material_ops import BulkOrganizeError, batch_transfer_material_ownership
from ..services.validation import parse_ascii_int, strip_nul
from ._helpers import _audit, _call_enqueue_index_materials

RECORD_FILTERS = {"missing", "changed", "verify", "gap", "unchecked", "recheck"}


def _id(data, key):
    value = parse_ascii_int(data.get(key), min_value=1)
    if value is None:
        raise Http404
    return value


def _text(data, key, limit=500, required=True):
    value = strip_nul(data.get(key, "")).strip()
    if (required and not value) or len(value) > limit:
        raise ValidationError(f"请检查填写内容，必填项不能为空，最多 {limit} 字。")
    return value


def _require(ok):
    if not ok:
        raise PermissionDenied


def _page(qs, request, size=20):
    return Paginator(qs, size).get_page(request.GET.get("page"))


def _render(request, active, **context):
    return render(request, "library/research.html", dict(active=active, **context))


def _notify(user, material, title, actor):
    if user and user != actor and accessible_materials(user).filter(pk=material.pk).exists():
        Notification.objects.create(
            recipient=user,
            actor=actor,
            material=material,
            kind="research",
            title=title,
            link_url=reverse("research_record", args=[material.pk]),
        )


@login_required
@never_cache
def research_home(request):
    qs = accessible_materials(request.user)
    from ..permissions import accessible_collections

    collection = None
    if request.GET.get("collection"):
        collection = get_object_or_404(accessible_collections(request.user), pk=_id(request.GET, "collection"))
        qs = qs.filter(collections=collection)
    query = strip_nul(request.GET.get("q", "")).strip()[:160]
    if query:
        qs = qs.filter(
            Q(title__icontains=query)
            | Q(current_version__original_name__icontains=query)
            | Q(publication__doi__icontains=query)
        )
    status = request.GET.get("status", "")
    pending = desk.experiments_for(request.user).filter(version_id=OuterRef("current_version_id"), verified_at=None)
    if status == "verify":
        qs = qs.filter(Exists(pending))
    elif status == "unchecked":
        qs = qs.filter(~Exists(DeliveryCheck.objects.filter(material_id=OuterRef("pk"))))
    elif status not in RECORD_FILTERS:
        status = ""
    flags = {} if status == "unchecked" else None
    if status in ("missing", "changed", "gap", "recheck"):
        flags = desk.checked_flags(request.user, qs)
        if status == "missing":
            qs = qs.exclude(pk__in=[k for k, v in flags.items() if not v.missing])
        else:
            qs = qs.filter(pk__in=[k for k, v in flags.items() if getattr(v, status)])
    page = _page(qs.annotate(needs_verification=Exists(pending)).order_by("-updated_at", "-pk"), request)
    if flags is None:
        flags = desk.checked_flags(request.user, qs.filter(pk__in=[obj.pk for obj in page]))
    for obj in page:
        obj.unchecked = obj.pk not in flags
        obj.missing_label, obj.version_changed, obj.gap_kind, obj.recheck_kind = flags.get(
            obj.pk, ("定稿文件", False, "", "")
        )
    return _render(
        request,
        "records",
        page=page,
        query=query,
        status=status,
        collection=collection,
        params=urlencode({"q": query, "status": status, "collection": collection.pk if collection else ""}),
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def quality(request):
    reviewed = request.GET.get("reviewed") == "1"
    queues = desk.quality_queues(request.user, reviewed=reviewed)
    key = request.GET.get("issue", "attachment")
    if key not in queues:
        raise Http404
    if request.method == "POST":
        with transaction.atomic():
            obj = get_object_or_404(queues[key][1].select_for_update(of=("self",)), pk=_id(request.POST, "material"))
            _require(can_modify_material_content(request.user, obj))
            if request.POST.get("snapshot") != obj.updated_at.isoformat():
                messages.error(request, "书目已变更，请重新核对。")
            elif reviewed:
                obj.quality_decisions.filter(issue=key, snapshot=obj.updated_at).delete()
                _audit(request, "research.quality", obj, issue=key, decision="restore")
            else:
                try:
                    reason = _text(request.POST, "reason", 300)
                except ValidationError as exc:
                    messages.error(request, exc.messages[0])
                else:
                    QualityDecision.objects.create(
                        material=obj, issue=key, reviewer=request.user, reason=reason, snapshot=obj.updated_at
                    )
                    _audit(request, "research.quality", obj, issue=key, decision="ignore")
        return redirect(reverse("research_quality") + "?" + request.GET.urlencode())
    page = _page(
        queues[key][1]
        .select_related("publication")
        .prefetch_related("quality_decisions")
        .order_by("-updated_at", "-pk"),
        request,
    )
    for obj in page:
        obj.can_review = can_modify_material_content(request.user, obj)
        obj.decision = next(
            (d for d in obj.quality_decisions.all() if d.issue == key and d.snapshot == obj.updated_at), None
        )
    entries = [(k, name, qs.count()) for k, (name, qs) in queues.items()]
    return _render(
        request,
        "quality",
        issues=entries,
        issue=key,
        params=urlencode({"issue": key, "reviewed": int(reviewed)}),
        reviewed=reviewed,
        page=page,
    )


def _check_delivery(request, material, *, register=False):
    data = request.POST
    kind = data.get("kind")
    if kind not in DeliveryCheck.Kind.values:
        raise Http404
    delivery_followup.check_snapshot(material, data, kind, register=register)
    if register:
        if kind not in {"final", "source", *material.delivery_required}:
            raise ValidationError("仅可对必交项登记缺项。")
        return DeliveryCheck.objects.create(
            material=material,
            version=material.current_version,
            kind=kind,
            gap=True,
            required=True,
            note=_text(data, "note"),
            checked_by=request.user,
            fingerprint=desk.fingerprint(material),
        )
    waived = data.get("waived") == "1"
    if waived and kind in {"final", "source", *material.delivery_required}:
        raise ValidationError("必交项不可豁免。")
    note = _text(data, "note", required=waived or kind == "source")
    evidence = None
    if kind == "final" and (
        not material.current_version.original_file or material.lifecycle_status not in {"approved", "final", "archived"}
    ):
        raise ValidationError("请先上传文件并完成审定。")
    if not waived and kind not in {"final", "source"}:
        if not data.get("evidence"):
            raise ValidationError("请选择关联证据版本，或说明本项不适用。")
        evidence = delivery_followup.evidence_version(request.user, material, _id(data, "evidence"))
    return DeliveryCheck.objects.create(
        material=material,
        version=material.current_version,
        kind=kind,
        evidence=evidence,
        waived=waived,
        note=note,
        checked_by=request.user,
        fingerprint=desk.fingerprint(material),
        required=kind in {"final", "source", *material.delivery_required},
    )


def _revision(request, material, action):
    user, data = request.user, request.POST
    _require(can_annotate_material(user, material))
    ann = get_object_or_404(
        MaterialAnnotation.objects.select_for_update(), material=material, pk=_id(data, "annotation"), parent=None
    )
    if ann.is_resolved or ann.version_number >= material.current_version.version_number:
        raise ValidationError("请选择尚未解决且来自旧版本的批注。")
    pending = ann.revision_responses.select_for_update().filter(version=material.current_version, decision="open")
    if action == "respond":
        _require(can_modify_material_content(user, material))
        if pending.exists():
            raise ValidationError("已有答复等待复审。")
        response = ann.revision_responses.create(
            version=material.current_version, author=user, response=_text(data, "response", 3000)
        )
        _notify(material.assigned_reviewer or ann.author, material, "有一条修改答复待复审", user)
        return response
    response = get_object_or_404(pending, pk=_id(data, "revision"))
    _require(
        user != response.author
        and (user.pk in {ann.author_id, material.assigned_reviewer_id} or desk.is_lead(user, material))
    )
    response.decision = "accepted" if action == "accept" else "returned"
    response.feedback = _text(data, "feedback", required=action == "return")
    response.reviewer = user
    response.reviewed_at = timezone.now()
    response.save(update_fields=["reviewer", "reviewed_at", "feedback", "decision"])
    if action == "accept":
        ann.is_resolved = True
        ann.resolved_at = response.reviewed_at
        ann.resolved_by = user
        ann.save(update_fields=["is_resolved", "resolved_at", "resolved_by", "updated_at"])
    _notify(response.author, material, "复审结果已更新", user)
    return response


def _record_action(request, material, action, group=None):
    user, data = request.user, request.POST
    if action in {"rules", "check", "gap", "followup"}:
        _require(desk.is_lead(user, material) and can_modify_material_content(user, material))
        signature = data.get("signature")
        if (action == "followup" or action == "rules" and signature) and signature != desk.fingerprint(material):
            raise ValidationError("交付要求或书目信息已变化，请重新核对。")
    if action == "rules":
        material.delivery_required = sorted(set(data.getlist("required")) & {"code", "data", "slides"})
        material.save(update_fields=["delivery_required"])
        return material
    if action in {"check", "gap"}:
        return _check_delivery(request, material, register=action == "gap")
    if action == "followup":
        return delivery_followup.assign(user, material, data, group)
    if action in {"respond", "accept", "return"}:
        return _revision(request, material, action)
    if action == "experiment":
        _require(can_modify_material_content(user, material))
        form = ExperimentForm(data, user=user, material=material)
        if not form.is_valid():
            raise ValidationError(form.errors.as_data())
        record = form.save(commit=False)
        record.author = user
        record.version = material.current_version
        record.save()
        return record
    if action == "verify":
        _require(can_annotate_material(user, material))
        record = get_object_or_404(
            desk.experiments_for(user).select_for_update(of=("self",)),
            version=material.current_version,
            pk=_id(data, "experiment"),
            verified_at=None,
        )
        _require(user != record.author)
        record.verification = _text(data, "verification")
        _require(data.get("result") in {"yes", "no"})
        record.reproduced = data["result"] == "yes"
        record.verified_at = timezone.now()
        record.verified_by = user
        record.save(update_fields=["verified_at", "verified_by", "verification", "reproduced"])
        _notify(record.author, material, "实验复现结果已登记", user)
        return record
    if action == "meeting":
        group = get_object_or_404(accessible_groups(user), pk=_id(data, "group"), materials=material)
        _require(user_group_role(user, group) in {"manager", "editor", "contributor"})
        form = MeetingForm(data, people=desk.group_people(group))
        if not form.is_valid():
            raise ValidationError(form.errors.as_data())
        record = form.save(commit=False)
        _require(accessible_materials(record.presenter).filter(pk=material.pk).exists())
        record.group = group
        record.version = material.current_version
        record.organizer = user
        record.save()
        _notify(record.presenter, material, "你被指定为组会导读人", user)
        return record
    raise Http404


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def research_record(request, material_id):
    user = request.user
    data = request.GET
    suffix = ""
    back = dashboard_back(request, material_id=material_id)
    if back:
        suffix = "?" + urlencode({"dashboard": data["dashboard"]})
    elif page := parse_ascii_int(data.get("page"), min_value=1):
        status = data.get("status")
        suffix = "?" + urlencode(
            {
                "q": strip_nul(data.get("q", "")).strip()[:160],
                "status": status if status in RECORD_FILTERS else "",
                "collection": parse_ascii_int(data.get("collection"), min_value=1) or "",
                "page": page,
            }
        )
    qs = accessible_materials(user).select_related("publication", "folder__group")
    invalid = None
    if request.method == "POST":
        action = request.POST.get("action")
        delivery_error = False
        try:
            with transaction.atomic():
                group = None
                if action == "followup":
                    group = get_object_or_404(
                        ArchiveGroup.objects.select_for_update().filter(
                            pk__in=accessible_groups(user, include_public=False)
                        ),
                        pk=_id(request.POST, "group"),
                    )
                material = get_object_or_404(qs.select_for_update(of=("self",)), pk=material_id)
                if not material.current_version_id or _id(request.POST, "version") != material.current_version_id:
                    raise ValidationError("资料已换版，请重新核对后提交。")
                item = _record_action(request, material, action, group)
                details = dict(record_id=item.pk, version_id=material.current_version_id)
                if action == "followup":
                    details.update(gap_id=item.gap_id, task_id=item.task_id)
                _audit(request, f"research.{action}", material, **details)
        except ValidationError as exc:
            delivery_error = action == "check" and request.POST.get("kind") in delivery_followup.ATTACHMENT_KINDS
            if action in {"experiment", "meeting"} and hasattr(exc, "error_dict"):
                invalid = action
                messages.error(request, "请修正下方标出的字段。")
            else:
                messages.error(request, " ".join(exc.messages))
        else:
            if action == "gap":
                messages.success(request, "已登记缺项。可继续创建补交任务，也可以补齐后直接核对。")
            elif action == "followup":
                messages.success(request, f"已创建补交任务 #{item.task_id}。完成后请复核交付证据。")
            else:
                messages.success(request, "科研记录已保存。")
        section = {
            "check": "delivery",
            "rules": "delivery",
            "experiment": "experiments",
            "verify": "experiments",
            "meeting": "schedule",
        }.get(action, "review")
        if (delivery_error or action in {"gap", "followup"}) and request.POST.get("kind") in DeliveryCheck.Kind.values:
            section = "delivery-" + request.POST["kind"]
        if not invalid:
            return redirect(reverse("research_record", args=[material_id]) + suffix + "#" + section)
    material = get_object_or_404(qs, pk=material_id)
    related = list(desk.related_materials(user, material))
    rows, history = desk.delivery_rows(material, related)
    material.missing_label, material.version_changed = desk.delivery_flags(
        rows, material.delivery_required, material.current_version_id
    )
    if request.GET.get("export") in {"manifest", "zip"}:
        payload = {
            "material": material.pk,
            "title": material.title,
            "version": material.current_version_id,
            "sha256": material.current_version.sha256 if material.current_version else None,
            "generated": timezone.now().isoformat(),
            "checks": [
                dict(
                    kind=row["kind"],
                    valid=row["valid"],
                    required=row["required"],
                    gap=row["gap"],
                    fingerprint=check.fingerprint if check else None,
                    evidence=check.evidence_id if check else None,
                    sha256=check.evidence.sha256 if check and check.evidence else None,
                    note=check.note if check else "",
                    waived=bool(check and check.waived),
                    checked_by=check.checked_by_id if check else None,
                    checked_at=check.created_at if check else None,
                    source_version=check.version_id if check else None,
                )
                for row in rows
                for check in [row["check"]]
            ],
        }
        if request.GET.get("export") == "zip":
            try:
                output = desk.delivery_archive(user, material, rows, payload)
            except (OSError, ValueError):
                messages.error(request, "无法打包，请复核五项、文件可用性与大小（最多 1 GB）。")
                return redirect("research_record", material_id)
            _audit(request, "research.bundle", material, version_id=material.current_version_id)
            return FileResponse(output, as_attachment=True, filename=f"delivery-{material.pk}.zip")
        _audit(request, "research.manifest", material)
        return JsonResponse(
            payload,
            json_dumps_params={"ensure_ascii": False, "indent": 2},
            headers={"Content-Disposition": 'attachment; filename="MANIFEST.json"'},
        )
    can_edit = can_modify_material_content(user, material)
    can_comment = can_annotate_material(user, material)
    lead = desk.is_lead(user, material)
    writable = desk.writable_groups(user, material)
    groups = writable if material.current_version_id else []
    can_supplement = bool(writable) or any(
        g.is_public and g.allow_public_write and can_publish_to_group(user, g) for g in material.groups.all()
    )
    supplement_folder = (
        material.folder_id
        if can_supplement and material.folder_id and can_write_folder(user, material.folder)
        else None
    )
    people = desk.meeting_people(groups)
    delivery_followup.attach_tasks(user, material, rows, groups, people, can_check=can_edit and lead)
    for group in groups:
        group.meeting_form = MeetingForm(
            request.POST if invalid == "meeting" and str(group.pk) == request.POST.get("group") else None,
            people=people[group.pk],
            auto_id=f"meeting_{group.pk}_%s",
        )
    annotations = []
    if material.current_version:
        responses = RevisionResponse.objects.select_related("author", "reviewer", "version").defer(
            "version__extracted_text"
        )
        annotations = list(
            material.annotations.filter(parent=None, version_number__lt=material.current_version.version_number)
            .filter(Q(is_resolved=False) | Q(revision_responses__isnull=False))
            .distinct()
            .select_related("author")
            .prefetch_related(Prefetch("revision_responses", queryset=responses))
        )
        for ann in annotations:
            ann.pending = next(
                (
                    r
                    for r in ann.revision_responses.all()
                    if r.version_id == material.current_version_id and r.decision == "open"
                ),
                None,
            )
            ann.can_decide = (
                ann.pending
                and can_comment
                and ann.pending.author_id != user.pk
                and (lead or user.pk in {ann.author_id, material.assigned_reviewer_id})
            )
    return _render(
        request,
        "records",
        dashboard_back=back,
        can_supplement=can_supplement,
        supplement_folder=supplement_folder,
        back_to_records=reverse("research_home") + suffix + f"#record-{material_id}" if suffix and not back else None,
        material=material,
        related=related,
        rows=rows,
        history=history,
        signature=desk.fingerprint(material),
        complete=sum(row["valid"] for row in rows),
        today=timezone.localdate(),
        can_edit=can_edit,
        can_check=can_edit and lead,
        can_comment=can_comment,
        annotations=annotations,
        groups=groups,
        experiments=desk.experiments_for(user).filter(version__material=material),
        experiment_form=ExperimentForm(
            request.POST if invalid == "experiment" else None, user=user, material=material, related=related
        )
        if can_edit
        else None,
        meetings=desk.meetings_for(user).filter(version__material=material),
    )


def _meeting_task(request, qs):
    from ..models import MeetingTask
    from ..services.validation import parse_safe_date

    data = request.POST
    action = data.get("task_action")
    with transaction.atomic():
        meeting = get_object_or_404(
            qs.select_for_update(of=("self",)), pk=_id(data, "meeting"), closed_at__isnull=False
        )
        manage = request.user.pk in {meeting.presenter_id, meeting.organizer_id}
        if action == "create":
            task = MeetingTask(meeting=meeting)
        else:
            task = get_object_or_404(
                MeetingTask.objects.select_for_update(), meeting=meeting, pk=_id(data, "task"), closed_at=None
            )
            if data.get("snapshot") != task.updated_at.isoformat():
                raise ValidationError("任务已更新，请刷新核对。")
        _require(
            can_annotate_material(request.user, meeting.version.material)
            and (
                manage
                or (
                    action == "finish"
                    and task.assignee_id == request.user.pk
                    and desk.group_people(meeting.group).filter(pk=request.user.pk).exists()
                )
            )
        )
        if action in ("create", "edit"):
            assignee = get_object_or_404(desk.group_people(meeting.group), pk=_id(data, "assignee"))
            _require(
                accessible_materials(assignee).filter(pk=meeting.version.material_id).exists()
                and can_annotate_material(assignee, meeting.version.material)
            )
            task.assignee = assignee
            task.description = _text(data, "description")
            task.deadline = parse_safe_date(data.get("deadline", ""))
            if not task.deadline:
                raise ValidationError("请填写有效的任务截止日期。")
        elif action in ("cancel", "finish"):
            task.closed_at = timezone.now()
            task.cancelled = action == "cancel"
        else:
            raise Http404
        task.save()
        # Inbox only. Keep task content and project details behind the meeting ACL.
        recipients = {task.assignee}
        if action in {"finish", "cancel"}:
            recipients.update([meeting.presenter, meeting.organizer])
        for recipient in recipients - {request.user}:
            if recipient.is_active and desk.meetings_for(recipient).filter(pk=meeting.pk).exists():
                Notification.objects.create(
                    recipient=recipient,
                    actor=request.user,
                    group=meeting.group,
                    material=meeting.version.material,
                    kind=Notification.Kind.RESEARCH,
                    title={
                        "create": "你有新的组会任务",
                        "edit": "组会任务已调整",
                        "finish": "组会任务已完成",
                        "cancel": "组会任务已取消",
                    }[action],
                    link_url=reverse("research_meetings") + f"?meeting={meeting.pk}#task-{task.pk}",
                )
        _audit(request, "research.task", task, operation=action, assignee=task.assignee_id)


def _task_list(request, status):
    from ..services.task_calendar import calendar_response

    tasks = desk.tasks_for(request.user, mine=status == "mine")
    projects = accessible_groups(request.user)
    project = None
    if request.GET.get("project"):
        project = get_object_or_404(projects, pk=_id(request.GET, "project"))
        tasks = tasks.filter(meeting__group=project)
    query = strip_nul(request.GET.get("q", "")).strip()[:120]
    if query:
        tasks = tasks.filter(Q(description__icontains=query) | Q(meeting__title__icontains=query))
    state = request.GET.get("state", "open")
    if state in ("done", "cancelled"):
        tasks = tasks.filter(closed_at__isnull=False, cancelled=state == "cancelled").order_by("-closed_at", "-pk")
    else:
        state = "open"
        tasks = tasks.filter(closed_at=None)
    today = timezone.localdate()
    dates = {
        "late": Q(deadline__lt=today),
        "today": Q(deadline=today),
        "soon": Q(deadline__gt=today, deadline__lte=today + timedelta(days=7)),
    }
    due = request.GET.get("due", "") if state == "open" else ""
    totals = {}
    if state == "open":
        totals = tasks.aggregate(all=Count("pk"), **{k: Count("pk", filter=v) for k, v in dates.items()})
    if due in dates:
        tasks = tasks.filter(dates[due])
    else:
        due = ""
    if request.GET.get("export") == "ics":
        if status != "mine" or state != "open":
            raise Http404
        response = calendar_response(request, tasks)
        _audit(request, "research.calendar")
        return response
    return _render(
        request,
        "meetings",
        status=status,
        task_list=True,
        state=state,
        project=project,
        projects=projects,
        query=query,
        due=due,
        today=today,
        totals=totals,
        tasks_page=Paginator(tasks, 20).get_page(request.GET.get("tasks_page")),
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def meetings(request):
    qs = desk.meetings_for(request.user)
    if request.method == "POST" and request.POST.get("task_action"):
        try:
            _meeting_task(request, qs)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        else:
            messages.success(request, "组会任务已更新。")
        return redirect(request.get_full_path())
    meeting_id = _id(request.GET, "meeting") if request.GET.get("meeting") else None
    if meeting_id:
        qs = qs.filter(pk=meeting_id)
    if request.method == "POST":
        with transaction.atomic():
            meeting = get_object_or_404(
                qs.select_for_update(of=("self",)), pk=_id(request.POST, "meeting"), closed_at=None
            )
            _require(
                request.user.pk in {meeting.presenter_id, meeting.organizer_id}
                and can_annotate_material(request.user, meeting.version.material)
            )
            try:
                meeting.conclusion = _text(request.POST, "conclusion", 3000)
                meeting.follow_up = _text(request.POST, "follow_up")
            except ValidationError as exc:
                messages.error(request, exc.messages[0])
            else:
                meeting.closed_at = timezone.now()
                meeting.save(update_fields=["conclusion", "follow_up", "closed_at"])
                _audit(request, "research.minutes", meeting)
        return redirect("research_meetings")
    status = request.GET.get("status", "")
    if status in {"tasks", "mine"}:
        return _task_list(request, status)
    if status in ("open", "closed"):
        qs = qs.filter(closed_at__isnull=status == "open").order_by("date" if status == "open" else "-date", "-pk")
    else:
        status = ""
    from ..models import MeetingTask

    page = _page(
        qs.prefetch_related(Prefetch("tasks", queryset=MeetingTask.objects.select_related("assignee"))), request
    )
    people = desk.meeting_people(
        [m.group for m in page if m.closed_at and request.user.pk in {m.presenter_id, m.organizer_id}]
    )
    for m in page:
        if request.user.pk in {m.presenter_id, m.organizer_id}:
            m.people = people.get(m.group_id, [])
    pending = desk.tasks_for(request.user).filter(closed_at=None)
    if request.GET.get("meeting"):
        pending = pending.filter(meeting__group__in=qs.values("group_id"))
    origin = agenda_origin(request, "meeting", None, meeting_id) if meeting_id and page else None
    return _render(
        request,
        "meetings",
        page=page,
        open_tasks=pending[:5],
        agenda_back=origin.resolve_back(request.user) if origin else None,
        dashboard_back=dashboard_back(request, meeting_id=meeting_id),
        status=status,
        params=urlencode({"status": status}),
    )


def _handover_items(user, group, manifest):
    ids = [row[0] for row in manifest]
    items = accessible_materials(user).filter(groups=group, pk__in=ids).in_bulk()
    if len(items) != len(ids):
        return None
    return [items[mid] for mid in ids]


def _handover_action(request):
    from ..models import ArchiveGroup

    data, user = request.POST, request.user
    group = get_object_or_404(ArchiveGroup.objects.select_for_update(), pk=_id(data, "group"), is_active=True)
    action = data.get("action")
    manager = can_transfer_group_ownership(user, group)
    if not manager and action not in {"receive", "decline"}:
        raise Http404
    if action == "start":
        people = desk.group_people(group)
        owner = get_object_or_404(people, pk=_id(data, "owner"))
        recipient = get_object_or_404(people, pk=_id(data, "recipient"))
        if owner == recipient or user_group_role(recipient, group) not in {"manager", "editor", "contributor"}:
            raise ValidationError("请选择另一位有写入权限的组内接收人。")
        if ResearchHandover.objects.filter(group=group, owner=owner, state__in=["pending", "accepted"]).exists():
            raise ValidationError("该成员已有未完成交接。")
        manifest = desk.handover_manifest(user, group, owner, lock=True)
        if not manifest or not _handover_items(recipient, group, manifest):
            raise ValidationError("没有可共同核对的单项目资料。")
        ticket = ResearchHandover.objects.create(
            group=group, owner=owner, recipient=recipient, manager=user, manifest=manifest
        )
        Notification.objects.create(
            recipient=recipient,
            group=group,
            actor=user,
            kind="research",
            title="请核对毕业交接清单",
            link_url=reverse("research_handover"),
        )
    else:
        ticket = get_object_or_404(
            ResearchHandover.objects.select_for_update(of=("self",)).select_related("owner", "recipient"),
            pk=_id(data, "ticket"),
            group=group,
            state__in=["pending", "accepted"],
        )
        if action == "decline":
            if (
                ticket.recipient_id != user.pk
                or ticket.state != "pending"
                or not desk.group_people(group).filter(pk=user.pk).exists()
            ):
                raise Http404
            ticket.state = "cancelled"
            Notification.objects.create(
                recipient=ticket.manager,
                group=group,
                actor=user,
                kind="research",
                title="接收人已退回交接，请重新核对",
                link_url=reverse("research_handover"),
            )
        elif action == "cancel":
            ticket.state = "cancelled"
        else:
            if action == "receive" and (user != ticket.recipient or ticket.state != "pending"):
                raise Http404
            if (
                user_group_role(ticket.recipient, group) not in {"manager", "editor", "contributor"}
                or not desk.group_people(group).filter(pk=ticket.recipient_id).exists()
                or not accessible_groups(user).filter(pk=group.pk).exists()
            ):
                raise Http404
            current = desk.handover_manifest(user, group, ticket.owner, lock=True)
            if [list(row) for row in current] != ticket.manifest or not _handover_items(
                ticket.recipient, group, current
            ):
                raise ValidationError("资料范围、版本或审阅状态已改变，请撤销并重新发起。")
            if action == "receive":
                ticket.state = "accepted"
                ticket.accepted_at = timezone.now()
                Notification.objects.create(
                    recipient=ticket.manager,
                    group=group,
                    actor=user,
                    kind="research",
                    title="接收人已确认，请执行交接",
                    link_url=reverse("research_handover"),
                )
            elif action == "complete" and ticket.state == "accepted" and data.get("confirm") == "yes":
                batch_transfer_material_ownership(
                    user,
                    group,
                    ticket.owner,
                    ticket.recipient,
                    material_ids=[row[0] for row in current],
                    enqueue_index_fn=_call_enqueue_index_materials,
                )
                ticket.state = "completed"
            else:
                raise ValidationError("请等待接收人确认并勾选移交说明。")
        ticket.save(update_fields=["state", "accepted_at", "updated_at"])
    _audit(request, "research.handover." + action, ticket, group_id=group.pk, count=len(ticket.manifest))


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def handover(request):
    from ..permissions import manageable_groups
    from ..services.dashboard_team import with_owner_roster

    user = request.user
    if request.method == "POST":
        try:
            with transaction.atomic():
                _handover_action(request)
        except (ValidationError, BulkOrganizeError) as exc:
            messages.error(request, exc.messages[0] if isinstance(exc, ValidationError) else str(exc))
        else:
            messages.success(request, "已更新交接记录。")
        return redirect(request.get_full_path())
    groups = manageable_groups(user)
    group = None
    people = []
    if request.GET.get("group"):
        group = get_object_or_404(groups, pk=_id(request.GET, "group"))
        people = desk.group_people(group)
    tickets = (
        ResearchHandover.objects.filter(group__in=accessible_groups(user))
        .filter(Q(recipient=user) | Q(owner=user) | Q(group__in=groups))
        .select_related("group", "owner", "recipient", "manager")
    )
    if group:
        tickets = tickets.filter(group=group)
    page = _page(with_owner_roster(tickets), request, 8)
    if page:
        _populate_tickets(user, page, {g.pk for g in groups})
    params = urlencode({"group": group.pk}) if group else ""
    return _render(request, "handover", page=page, groups=groups, group=group, people=people, params=params)


def _populate_tickets(user, page, managed):
    """Load current data once per page and compare each ticket to its own snapshot."""
    from ..models import ProjectTask
    from ..services.project_plan import ACTIVE

    group_ids = {t.group_id for t in page}
    owners = {t.owner_id for t in page}
    ids = {row[0] for t in page for row in t.manifest}
    visible = accessible_materials(user).prefetch_related(None)
    materials = {
        (m.project_id, m.pk): m
        for m in visible.filter(pk__in=ids, groups__pk__in=group_ids)
        .annotate(project_id=F("groups__pk"))
        .select_related("current_version")
    }
    reviews = {
        (g, o): n
        for g, o, n in visible.filter(
            groups__pk__in=group_ids, assigned_reviewer_id__in=owners, lifecycle_status="in_review"
        )
        .order_by()
        .values_list("groups__pk", "assigned_reviewer_id")
        .annotate(n=Count("pk", distinct=True))
    }
    tasks = {
        (g, o): n
        for g, o, n in desk.tasks_for(user)
        .filter(closed_at=None, cancelled=False, meeting__group_id__in=group_ids, assignee_id__in=owners)
        .order_by()
        .values_list("meeting__group_id", "assignee_id")
        .annotate(n=Count("pk"))
    }
    project_tasks = {
        (g, o): n
        for g, o, n in ProjectTask.objects.filter(
            group_id__in=group_ids & managed, assignee_id__in=owners, status__in=ACTIVE
        )
        .order_by()
        .values_list("group_id", "assignee_id")
        .annotate(n=Count("pk"))
    }
    for t in page:
        t.can_manage = t.group_id in managed
        t.items = []
        for mid, version, status, reviewer in t.manifest:
            m = materials.get((t.group_id, mid))
            if m is None:
                t.items = []
                break
            t.items.append(
                (m, m.current_version_id != version, m.lifecycle_status != status, m.assigned_reviewer_id != reviewer)
            )
        t.missing = sum(1 for m, *_ in t.items if not m.current_version_id)
        t.reviews = reviews.get((t.group_id, t.owner_id), 0)
        t.tasks = tasks.get((t.group_id, t.owner_id), 0)
        t.project_tasks = project_tasks.get((t.group_id, t.owner_id), 0)


@login_required
@never_cache
@require_POST
def subscribe(request, filter_id):
    with transaction.atomic():
        saved = get_object_or_404(SavedFilter.objects.select_for_update(), user=request.user, pk=filter_id)
        freq = request.POST.get("frequency")
        if freq == "off":
            FilterSubscription.objects.filter(saved_filter=saved).delete()
        elif freq in {"daily", "weekly"}:
            now = timezone.now()
            FilterSubscription.objects.update_or_create(
                saved_filter=saved,
                create_defaults={
                    "started_at": now,
                    "last_run": now,
                    "next_run": now + timedelta(days=7 if freq == "weekly" else 1),
                    "weekly": freq == "weekly",
                },
                defaults={
                    "next_run": now + timedelta(days=7 if freq == "weekly" else 1),
                    "weekly": freq == "weekly",
                },
            )
        else:
            raise Http404
        _audit(request, "research.subscribe", saved, frequency=freq)
    messages.success(request, "订阅设置已保存。")
    return redirect("saved_filters")


@login_required
@never_cache
def updates(request, filter_id):
    from django.db.models import BigIntegerField, Exists, OuterRef, Value
    from django.db.models.functions import Coalesce

    from ..models import SubscriptionHit
    from ..services.subscriptions import matches

    saved = get_object_or_404(SavedFilter, pk=filter_id, user=request.user)
    batch = get_object_or_404(SubscriptionHit, subscription__saved_filter=saved, pk=_id(request.GET, "batch"))
    try:
        available = SubscriptionHit.objects.filter(
            subscription_id=batch.subscription_id,
            delivered_at=batch.delivered_at,
            material_id=OuterRef("pk"),
            version_key=Coalesce(OuterRef("current_version_id"), Value(0), output_field=BigIntegerField()),
        )
        qs = matches(saved).filter(Exists(available)).order_by("-created_at", "-pk")
    except (ValueError, OverflowError, OSError, LookupError):
        raise Http404
    return _render(
        request,
        "updates",
        saved=saved,
        params=urlencode({"batch": batch.pk}),
        page=_page(qs, request),
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def evidence(request):
    from django.http import HttpResponse

    from ..permissions import accessible_collections
    from ..services.evidence import TOPICS, attach_context, collect, coverage

    data = request.POST if request.method == "POST" else request.GET
    question = strip_nul(data.get("question", "")).strip()[:200]
    topic = data.get("topic", "general")
    if topic not in TOPICS:
        raise Http404
    scope = accessible_materials(request.user)
    collections = accessible_collections(request.user)
    collection = None
    if data.get("collection"):
        collection = get_object_or_404(collections, pk=_id(data, "collection"))
        scope = scope.filter(collections=collection)
    ids = {parse_ascii_int(x, min_value=1) for x in data.getlist("material")}
    if None in ids or len(ids) > 6:
        raise Http404
    from django.db.models import Exists, OuterRef

    from ..models import MaterialTextChunk

    indexed = MaterialTextChunk.objects.filter(version_id=OuterRef("current_version_id"))
    selected = list(scope.filter(pk__in=ids).annotate(has_index=Exists(indexed)))
    if len(selected) != len(ids):
        raise Http404
    matched = set()
    rows, terms = (
        collect(request.user, question, topic, selected, scope, matched_materials=matched) if question else ([], "")
    )
    for item in selected:
        if not item.has_index:
            item.evidence_status = "未索引，请检查附件和提取状态"
        elif not terms:
            item.evidence_status = "请补充有效关键词"
        elif item.pk not in matched:
            item.evidence_status = "未匹配到段落"
        else:
            item.evidence_status = "已匹配段落，未选出符合主题的原句"
    attach_context(rows)
    found = {row["material_id"] for row in rows}
    for i, row in enumerate(rows, 1):
        row["ref"] = i
        path = reverse("version_preview", args=[row["material_id"], row["version_id"]])
        row["source"] = request.build_absolute_uri(path) + (f"#page={row['page_number']}" if row["page_number"] else "")
        page = f"第 {row['page_number']} 页" if row["page_number"] else "页码未知"
        row["location"] = f"{page} · 片段 #{row['chunk_index'] + 1}"
        row["excerpt"] = (
            f"{row['sentence']}\n《{row['title']}》 · v{row['version_number']} · {row['location']}\n{row['source']}"
        )
    comparison = (
        [(obj, [r for r in rows if r["material_id"] == obj.pk]) for obj in selected] if len(selected) > 1 else []
    )
    if request.method == "POST" and data.get("export") and rows:
        _audit(request, "research.evidence.export", count=len(rows))
        lines = [question, ""]
        for i, row in enumerate(rows, 1):
            lines.extend(
                [
                    f"[{i}] {row['title']} · v{row['version_number']} · {row['location']}",
                    row["sentence"],
                    reverse("version_preview", args=[row["material_id"], row["version_id"]])
                    + (f"#page={row['page_number']}" if row["page_number"] else ""),
                    f"版本 ID {row['version_id']} · 段落索引 {row['chunk_index']} · 字符范围 {row['char_start'] if row['char_start'] is not None else '未标注'}–{row['char_end'] if row['char_end'] is not None else '未标注'}",
                    "",
                ]
            )
        return HttpResponse(
            "\n".join(lines),
            content_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="evidence.txt"'},
        )
    return _render(
        request,
        "evidence",
        coverage=coverage(scope.filter(pk__in=ids) if ids else scope) if question else None,
        terms=terms,
        question=question,
        topics=TOPICS,
        topic=topic,
        rows=rows,
        selected=selected,
        comparison=comparison,
        matched=bool(matched),
        missing=[item for item in selected if item.pk not in found],
        collections=collections,
        collection=collection,
    )


@login_required
@never_cache
def breakdown(request):
    from django.conf import settings

    from ..services.material_query import build_publication_queryset
    from ..services.stats import StatsValidationError, parse_stats_filter_params

    try:
        group_id, start, end = parse_stats_filter_params(request.GET)
    except StatsValidationError:
        raise Http404
    groups = accessible_groups(request.user)
    params = {}
    if group_id:
        get_object_or_404(groups, pk=group_id)
        groups = groups.filter(pk=group_id)
        params["group"] = group_id
    if start:
        params["year_from"] = start
    if end:
        params["year_to"] = end
    scope = accessible_materials(request.user, allowed_group_ids=set(groups.values_list("pk", flat=True)))
    today = timezone.localdate()
    cutoff = today + timedelta(days=max(1, min(30, int(getattr(settings, "REVIEW_DUE_SOON_DAYS", 3)))))
    active = scope.filter(lifecycle_status__in=["draft", "in_review"])
    papers = build_publication_queryset(request.user, params).filter(pk__in=scope.values("pk"))
    choices = {
        "missing_file": ("仅书目成果", papers.filter(current_version=None)),
        "missing_year": ("未标注年份的成果", papers.filter(publication__publication_year=None)),
        "overdue": ("已逾期的草稿与待审资料", active.filter(due_date__lt=today)),
        "due_soon": ("即将到期的草稿与待审资料", active.filter(due_date__range=(today, cutoff))),
        "on_track": ("期限充裕的草稿与待审资料", active.filter(due_date__gt=cutoff)),
        "approved": ("已审定、定稿或归档", scope.filter(lifecycle_status__in=["approved", "final", "archived"])),
    }
    kind = request.GET.get("kind")
    if kind not in choices:
        raise Http404
    title, qs = choices[kind]
    return _render(
        request,
        "breakdown",
        breakdown=title,
        stats_url=reverse("research_stats") + "?" + urlencode(params),
        params=urlencode(dict(params, kind=kind)),
        page=_page(qs.order_by("-updated_at", "-pk"), request),
    )
