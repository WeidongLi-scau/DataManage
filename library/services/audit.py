import csv
from datetime import UTC, datetime, time
import json
import re

from django.db.models import Q, TextField
from django.db.models.functions import Cast
from django.http import StreamingHttpResponse
from django.utils import timezone

from ..models import AuditLog
from ..templatetags.library_extras import display_name as format_display_name
from .exports import sanitize_csv_cell
from .validation import MAX_DB_INT32, parse_ascii_int, parse_safe_date, strip_nul

AUDIT_EXPORT_MAX_ROWS = 50_000

AUDIT_ACTION_GROUP_LABELS = {
    "login": "登录与会话",
    "download": "下载与打包",
    "preview": "在线预览",
    "update": "上传、修改与导入",
    "delete": "软删除与恢复",
    "purge": "彻底清理",
    "permission": "权限、分组与目录",
    "password": "密码与账户安全",
    "token": "访问令牌 (PAT)",
    "collab": "星标、批注与关联",
    "system": "系统运维与导出",
}

AUDIT_ACTION_GROUPS = {
    "login": ("login.success", "login.failure", "logout"),
    "download": ("material.download", "material.bulk.download", "folder.download"),
    "preview": ("material.preview", "material.preview.content"),
    "update": (
        "material.upload",
        "material.upload.failure",
        "material.update",
        "material.replace",
        "material.batch_organize",
        "material.processing.retry",
        "material.version.restore",
        "material.folder.move",
        "material.bulk.category",
        "folder.create",
        "folder.rename",
        "folder.move",
        "folder.batch.move",
        "publication.import_bib",
    ),
    "delete": (
        "material.delete",
        "material.restore",
        "material.bulk.delete",
        "folder.delete",
        "folder.restore",
        "folder.batch.delete",
    ),
    "purge": ("material.purge", "folder.purge"),
    "permission": (
        "account.create",
        "account.update",
        "group.create",
        "group.update",
        "group.members.update",
        "group.managers.update",
        "collection.create",
        "collection.update",
        "category.create",
        "category.update",
        "journal.create",
        "journal.update",
        "material.bulk.add_group",
        "material.bulk.remove_group",
        "material.bulk.add_collection",
        "material.bulk.remove_collection",
    ),
    "password": (
        "account.password.reset",
        "account.password.changed",
        "account.initial_password.changed",
        "account.profile.update",
    ),
    "token": (
        "token.create",
        "token.revoke",
        "token.force_revoke",
    ),
    "collab": (
        "material.star",
        "material.unstar",
        "material.annotation.create",
        "material.annotation.edit",
        "material.annotation.delete",
        "material.relation.create",
        "material.relation.delete",
        "saved_filter.create",
        "saved_filter.update",
        "saved_filter.delete",
    ),
    "system": (
        "system.tasks.recover_stale",
        "system.search.reindex",
        "system.storage.refresh",
        "audit.export",
        "publication.export",
    ),
}

AUDIT_ACTION_LABELS = {
    "login.success": "登录成功",
    "login.failure": "登录失败",
    "logout": "退出登录",
    "material.download": "下载资料",
    "material.bulk.download": "批量打包下载",
    "folder.download": "下载目录压缩包",
    "material.preview": "打开预览页",
    "material.preview.content": "读取预览内容",
    "material.upload": "上传资料",
    "material.upload.failure": "上传失败",
    "material.update": "编辑资料元数据",
    "material.replace": "上传新版本",
    "material.batch_organize": "批量整理资料",
    "material.processing.retry": "重试解析任务",
    "material.version.restore": "回退历史版本",
    "material.folder.move": "移动资料目录",
    "material.bulk.category": "批量修改分类",
    "folder.create": "新建目录",
    "folder.rename": "重命名目录",
    "folder.move": "移动目录",
    "folder.batch.move": "批量移动目录",
    "publication.import_bib": "批量导入 BibTeX",
    "material.delete": "移入回收站（资料）",
    "material.restore": "恢复资料",
    "material.bulk.delete": "批量移入回收站",
    "folder.delete": "移入回收站（目录）",
    "folder.restore": "恢复目录",
    "folder.batch.delete": "批量删除目录",
    "material.purge": "彻底清理资料",
    "folder.purge": "彻底清理目录",
    "account.create": "创建成员账户",
    "account.update": "更新成员账户",
    "group.create": "创建项目分组",
    "group.update": "更新项目分组",
    "group.members.update": "变更分组成员",
    "group.managers.update": "变更分组负责人",
    "collection.create": "创建资料集合",
    "collection.update": "更新资料集合",
    "category.create": "创建资料分类",
    "category.update": "更新资料分类",
    "journal.create": "创建期刊目录",
    "journal.update": "更新期刊目录",
    "material.bulk.add_group": "批量加入项目分组",
    "material.bulk.remove_group": "批量移出项目分组",
    "material.bulk.add_collection": "批量加入资料集合",
    "material.bulk.remove_collection": "批量移出资料集合",
    "account.password.reset": "重置成员密码",
    "account.password.changed": "修改登录密码",
    "account.initial_password.changed": "修改初始密码",
    "account.profile.update": "更新个人资料",
    "token.create": "创建访问令牌",
    "token.revoke": "吊销访问令牌",
    "token.force_revoke": "管理员强制吊销令牌",
    "material.star": "收藏资料",
    "material.unstar": "取消收藏资料",
    "material.annotation.create": "发表批注",
    "material.annotation.edit": "编辑批注",
    "material.annotation.delete": "删除批注",
    "material.relation.create": "添加关联资料",
    "material.relation.delete": "移除关联资料",
    "saved_filter.create": "创建常用筛选",
    "saved_filter.update": "更新常用筛选",
    "saved_filter.delete": "删除常用筛选",
    "system.tasks.recover_stale": "释放僵死任务",
    "system.search.reindex": "重建全文索引",
    "system.storage.refresh": "刷新孤儿存储统计",
    "audit.export": "导出审计日志",
    "publication.export": "导出成果清单",
}

_ACTION_TO_GROUP_KEY = {action: group_key for group_key, actions in AUDIT_ACTION_GROUPS.items() for action in actions}


def describe_audit_action(action: str) -> tuple[str, str]:
    group_key = _ACTION_TO_GROUP_KEY.get(action or "")
    group_label = AUDIT_ACTION_GROUP_LABELS.get(group_key, "其他")
    action_label = AUDIT_ACTION_LABELS.get(action or "", action or "—")
    return group_label, action_label


def format_audit_details(details) -> str:
    if not details:
        return ""
    if not isinstance(details, dict):
        return str(details)
    parts = []
    for key, value in details.items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        if isinstance(value, (list, tuple)):
            rendered = ", ".join(str(item) for item in value)
        elif isinstance(value, dict):
            rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
        else:
            rendered = str(value)
        parts.append(f"{key}={rendered}")
    return " · ".join(parts)


def filter_audit_logs(params):
    queryset = AuditLog.objects.select_related("actor").order_by("-created_at", "-pk")

    raw_actor = strip_nul(params.get("actor")).strip()[:120]
    if raw_actor == "__system__":
        queryset = queryset.filter(actor__isnull=True)
    elif raw_actor:
        actor_pk = parse_ascii_int(raw_actor, min_value=1, max_value=MAX_DB_INT32)
        if actor_pk is not None:
            queryset = queryset.filter(Q(actor_id=actor_pk) | Q(actor__username__iexact=raw_actor))
        else:
            queryset = queryset.filter(
                Q(actor__username__iexact=raw_actor)
                | Q(actor__first_name__icontains=raw_actor)
                | Q(actor__last_name__icontains=raw_actor)
            )

    raw_action = strip_nul(params.get("action")).strip()[:80]
    if raw_action:
        group_key = raw_action[4:] if raw_action.startswith("cat:") else raw_action
        if group_key in AUDIT_ACTION_GROUPS:
            queryset = queryset.filter(action__in=AUDIT_ACTION_GROUPS[group_key])
        else:
            queryset = queryset.filter(action=raw_action)

    date_from = parse_safe_date(strip_nul(params.get("date_from", "")))
    if date_from is not None:
        try:
            start_dt = timezone.make_aware(datetime.combine(date_from, time.min)).astimezone(UTC)
        except OverflowError:
            start_dt = datetime.min.replace(tzinfo=UTC)
        queryset = queryset.filter(created_at__gte=start_dt)

    date_to = parse_safe_date(strip_nul(params.get("date_to", "")))
    if date_to is not None:
        try:
            end_dt = timezone.make_aware(datetime.combine(date_to, time.max)).astimezone(UTC)
        except OverflowError:
            end_dt = datetime.max.replace(tzinfo=UTC)
        queryset = queryset.filter(created_at__lte=end_dt)

    raw_q = strip_nul(params.get("q")).strip()[:120]
    if raw_q:
        queryset = queryset.annotate(details_text=Cast("details", TextField())).filter(
            Q(action__icontains=raw_q)
            | Q(object_type__icontains=raw_q)
            | Q(object_id__icontains=raw_q)
            | Q(actor__username__icontains=raw_q)
            | Q(actor__first_name__icontains=raw_q)
            | Q(actor__last_name__icontains=raw_q)
            | Q(details_text__icontains=raw_q)
        )

    return queryset


class _EchoBuffer:
    def write(self, value):
        return value


def audit_csv_response(queryset) -> StreamingHttpResponse:
    headers = ["时间", "操作人", "动作分类", "动作标识", "动作说明", "对象类型", "对象 ID", "详情"]

    def iter_rows():
        writer = csv.writer(_EchoBuffer())
        yield "\ufeff" + writer.writerow(headers)
        for entry in queryset[:AUDIT_EXPORT_MAX_ROWS].iterator(chunk_size=500):
            local_ts = timezone.localtime(entry.created_at).strftime("%Y-%m-%d %H:%M:%S")
            if entry.actor_id and entry.actor:
                display = format_display_name(entry.actor)
                actor_text = (
                    f"{display} ({entry.actor.username})"
                    if display and display != entry.actor.username
                    else entry.actor.username
                )
            else:
                actor_text = "系统 / 匿名"
            group_label, action_label = describe_audit_action(entry.action)
            details_text = format_audit_details(entry.details)
            row = [
                local_ts,
                actor_text,
                group_label,
                entry.action,
                action_label,
                entry.object_type or "",
                entry.object_id or "",
                details_text,
            ]
            yield writer.writerow([sanitize_csv_cell(cell) for cell in row])

    response = StreamingHttpResponse(iter_rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="audit-logs.csv"'
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


_SENSITIVE_AUDIT_KEYS = frozenset(
    {
        "token",
        "raw_token",
        "token_hash",
        "password",
        "password_hash",
        "initial_password",
        "secret",
        "raw_secret",
        "plaintext",
        "authorization",
        "bearer",
    }
)


def scrub_sensitive_audit_value(value):
    if isinstance(value, dict):
        return {
            (strip_nul(key) if isinstance(key, str) else key): scrub_sensitive_audit_value(item)
            for key, item in value.items()
            if str(key).casefold() not in _SENSITIVE_AUDIT_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [scrub_sensitive_audit_value(item) for item in value]
    if isinstance(value, str):
        return strip_nul(value)
    return value


_scrub_sensitive_audit_value = scrub_sensitive_audit_value


def build_audit_diff(before_map: dict, after_map: dict) -> dict:
    changed_fields = []
    before_diff = {}
    after_diff = {}
    for key in dict.fromkeys([*before_map.keys(), *after_map.keys()]):
        before_val = before_map.get(key)
        after_val = after_map.get(key)
        if before_val != after_val:
            changed_fields.append(key)
            before_diff[key] = before_val
            after_diff[key] = after_val
    return scrub_sensitive_audit_value(
        {
            "changed_fields": changed_fields,
            "before": before_diff,
            "after": after_diff,
        }
    )


def audit_agent_api(request, action: str, obj=None, *, details=None) -> AuditLog:
    merged: dict = scrub_sensitive_audit_value(details) if isinstance(details, dict) else {}
    token = getattr(request, "agent_token", None)
    merged["source"] = "agent_api"
    merged["token_prefix"] = strip_nul(token.prefix if token is not None else "")
    remote_ip = strip_nul(getattr(request, "agent_client_ip", ""))
    if remote_ip:
        merged["remote_ip"] = remote_ip
    actor = getattr(request, "agent_user", None)
    if actor is None and getattr(request, "user", None) is not None and request.user.is_authenticated:
        actor = request.user
    return AuditLog.objects.create(
        actor=actor,
        action=strip_nul(action),
        object_type=strip_nul(obj.__class__.__name__) if obj is not None else "",
        object_id=strip_nul(str(obj.pk)) if obj is not None and obj.pk is not None else "",
        details=merged,
    )


_UI_HIDDEN_AUDIT_KEYS = _SENSITIVE_AUDIT_KEYS | frozenset(
    {
        "token_prefix",
        "pat",
        "pat_id",
        "api_key",
        "access_token",
        "refresh_token",
        "remote_ip",
        "ip",
        "ip_address",
        "client_ip",
        "x_forwarded_for",
        "forwarded_for",
        "user_agent",
        "session_key",
        "session_id",
        "csrf_token",
        "csrfmiddlewaretoken",
        "cookie",
        "cookies",
        "source",
        "internal_config",
        "system_config",
        "server_config",
        "config",
        "env",
        "settings",
        "deletion_batch",
        "folder_deletion_batch",
    }
)

_UI_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:token|tokens|secret|secrets|password|passwords|passwd|session|sessions|"
    r"cookie|cookies|ip|ip_address|remote_ip|client_ip|csrf|auth|authorization|bearer|"
    r"api_key|internal_config|system_config|config)(?:$|_)",
    re.IGNORECASE,
)

MATERIAL_AUDIT_FIELD_LABELS = {
    "title": "标题",
    "description": "摘要 / 说明",
    "category_id": "分类",
    "tags": "标签",
    "record_type": "资料类型",
    "document_date": "资料日期",
    "extra_metadata": "扩展属性",
    "group_ids": "项目组 ID",
    "group_names": "项目组",
    "collection_ids": "专题合集 ID",
    "collection_names": "专题合集",
    "folder_id": "所属目录",
    "deleted_at": "删除时间",
    "publication": "学术成果元数据",
    "publication.authors": "作者",
    "publication.author_role": "署名角色",
    "publication.corresponding_authors": "通讯作者",
    "publication.publication_date": "发表日期",
    "publication.publication_year": "发表年份",
    "publication.publication_month": "发表月份",
    "publication.journal_id": "期刊 ID",
    "publication.journal_name": "期刊名称",
    "publication.volume": "卷",
    "publication.issue": "期",
    "publication.pages": "页码",
    "publication.doi": "DOI",
    "publication.url": "外部链接",
    "version": "版本号",
    "source_version": "恢复源版本",
    "new_version": "新版本号",
    "change_note": "版本备注",
    "version_label": "版本标签",
    "file_name": "文件名",
    "size": "文件大小",
    "batch": "上传批次",
    "cross_project": "跨项目移动",
    "target_id": "目标对象",
}


def _is_ui_hidden_audit_key(key) -> bool:
    key_str = strip_nul(str(key)).strip()
    if not key_str:
        return True
    if key_str.casefold() in _UI_HIDDEN_AUDIT_KEYS:
        return True
    return bool(_UI_SENSITIVE_KEY_RE.search(key_str))


def scrub_audit_details_for_display(value):
    if isinstance(value, dict):
        return {
            (strip_nul(key) if isinstance(key, str) else key): scrub_audit_details_for_display(item)
            for key, item in value.items()
            if not _is_ui_hidden_audit_key(key)
        }
    if isinstance(value, (list, tuple)):
        return [scrub_audit_details_for_display(item) for item in value]
    if isinstance(value, str):
        return strip_nul(value)
    return value


def format_audit_diff_value(value) -> str:
    if value is None or value == "":
        return "（空）"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple)):
        if not value:
            return "（空）"
        return ", ".join(
            format_audit_diff_value(item) if isinstance(item, (dict, list, tuple)) else str(item) for item in value
        )
    if isinstance(value, dict):
        if not value:
            return "（空）"
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def extract_audit_field_diffs(details) -> list[dict]:
    if not isinstance(details, dict):
        return []
    cleaned = scrub_audit_details_for_display(details)
    before_map = cleaned.get("before") if isinstance(cleaned.get("before"), dict) else {}
    after_map = cleaned.get("after") if isinstance(cleaned.get("after"), dict) else {}
    raw_changed = cleaned.get("changed_fields")
    ordered_keys = list(
        dict.fromkeys(
            [
                *(raw_changed if isinstance(raw_changed, (list, tuple)) else []),
                *before_map.keys(),
                *after_map.keys(),
            ]
        )
    )
    diffs: list[dict] = []
    for key in ordered_keys:
        if _is_ui_hidden_audit_key(key):
            continue
        before_val = before_map.get(key)
        after_val = after_map.get(key)
        if before_val == after_val:
            continue
        if key == "publication" and (isinstance(before_val, dict) or isinstance(after_val, dict)):
            pub_before = before_val if isinstance(before_val, dict) else {}
            pub_after = after_val if isinstance(after_val, dict) else {}
            for sub_key in dict.fromkeys([*pub_before.keys(), *pub_after.keys()]):
                if _is_ui_hidden_audit_key(sub_key):
                    continue
                sub_b = pub_before.get(sub_key)
                sub_a = pub_after.get(sub_key)
                if sub_b == sub_a:
                    continue
                full_key = f"publication.{sub_key}"
                diffs.append(
                    {
                        "field": full_key,
                        "label": MATERIAL_AUDIT_FIELD_LABELS.get(full_key, full_key),
                        "before": sub_b,
                        "after": sub_a,
                        "before_display": format_audit_diff_value(sub_b),
                        "after_display": format_audit_diff_value(sub_a),
                    }
                )
            continue
        diffs.append(
            {
                "field": str(key),
                "label": MATERIAL_AUDIT_FIELD_LABELS.get(str(key), str(key)),
                "before": before_val,
                "after": after_val,
                "before_display": format_audit_diff_value(before_val),
                "after_display": format_audit_diff_value(after_val),
            }
        )
    return diffs


def format_material_audit_entry(entry: AuditLog) -> dict:
    group_label, action_label = describe_audit_action(entry.action)
    if entry.actor_id and entry.actor:
        display = format_display_name(entry.actor)
        actor_username = entry.actor.username
        actor_display = f"{display} ({actor_username})" if display and display != actor_username else actor_username
    else:
        actor_username = ""
        actor_display = "系统 / 匿名"

    cleaned_details = scrub_audit_details_for_display(entry.details) if isinstance(entry.details, dict) else {}
    diffs = extract_audit_field_diffs(cleaned_details)
    metadata_items: list[dict] = []
    for key, val in cleaned_details.items():
        if key in {"before", "after", "changed_fields"}:
            continue
        if val is None or val == "" or val == [] or val == {}:
            continue
        metadata_items.append(
            {
                "field": str(key),
                "label": MATERIAL_AUDIT_FIELD_LABELS.get(str(key), str(key)),
                "value": val,
                "display": format_audit_diff_value(val),
            }
        )
    return {
        "id": entry.pk,
        "created_at": entry.created_at,
        "actor_display": actor_display,
        "actor_username": actor_username,
        "action": entry.action,
        "group_label": group_label,
        "action_label": action_label,
        "diffs": diffs,
        "metadata": metadata_items,
        "has_diffs": bool(diffs),
    }


def get_material_audit_history(material, *, limit: int = 30) -> list[dict]:
    if material is None or getattr(material, "pk", None) is None:
        return []
    material_pk = str(material.pk)
    entries = list(
        AuditLog.objects.filter(object_type="Material", object_id=material_pk)
        .select_related("actor")
        .order_by("-created_at", "-pk")[: max(1, int(limit))]
    )
    return [format_material_audit_entry(entry) for entry in entries]
