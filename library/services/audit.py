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
    "delete": "删除与恢复",
    "purge": "彻底清理",
    "permission": "权限、分组与目录",
    "password": "密码与账户安全",
    "token": "访问令牌 (PAT)",
    "collab": "星标、批注与关联",
    "system": "系统运维与导出",
}

AUDIT_ACTION_GROUPS = {
    "login": (
        "login.success",
        "login.failure",
        "logout",
        "auth.session.revoke",
        "auth.session.revoke_all",
        "auth.oidc.login",
        "auth.ldap.login",
    ),
    "download": (
        "material.download",
        "material.bulk.download",
        "folder.download",
        "material.zip.member_download",
        "collection.export",
    ),
    "preview": (
        "material.preview",
        "material.preview.content",
        "material.zip.member_preview",
        "share_link.access",
    ),
    "update": (
        "material.upload",
        "material.upload.failure",
        "material.update",
        "material.replace",
        "material.batch_organize",
        "material.processing.retry",
        "material.processing.reextract",
        "material.version.restore",
        "material.folder.move",
        "material.cross_group_move",
        "material.lifecycle.update",
        "material.lifecycle.api",
        "material.bulk.lifecycle",
        "material.reviewer.assign",
        "material.ownership.transfer",
        "material.tag.merge",
        "material.tag.rename",
        "material.zip.extract",
        "material.archive.convert_zip",
        "material.metadata.adopt",
        "material.metadata.enrich",
        "material.suggested_metadata.dismiss",
        "material.bulk_metadata.update",
        "material.bulk.category",
        "material.security.flagged",
        "upload.chunked.init",
        "upload.chunked.complete",
        "upload.chunked.abort",
        "folder.create",
        "folder.rename",
        "folder.move",
        "folder.batch.move",
        "folder.template.apply",
        "folder.template.backfill",
        "folder.template.create",
        "folder_template.create",
        "folder_template.update",
        "tag.merge",
        "tag.rename",
        "synonym.create",
        "synonym.update",
        "publication.import_bib",
        "publication.attach_pdf",
        "publication.author_role.bulk_update",
        "publication.bulk_organize",
    ),
    "delete": (
        "material.delete",
        "material.restore",
        "material.bulk.delete",
        "folder.delete",
        "folder.restore",
        "folder.batch.delete",
        "collection.delete",
        "folder_template.delete",
        "synonym.delete",
    ),
    "purge": ("material.purge", "folder.purge"),
    "permission": (
        "account.create",
        "account.update",
        "group.create",
        "group.update",
        "group.settings.update",
        "group.members.update",
        "group.managers.update",
        "group.membership.update",
        "group.membership.upsert",
        "group.membership.remove",
        "group.ownership.transfer",
        "group.public_write.update",
        "folder.lock.update",
        "folder.lock",
        "folder.unlock",
        "material.lock.update",
        "material.lock",
        "material.unlock",
        "collection.create",
        "collection.update",
        "category.create",
        "category.update",
        "journal.create",
        "journal.update",
        "journal.deactivate",
        "journal.import",
        "journal.merge",
        "journal.sync",
        "material.bulk.add_group",
        "material.bulk.remove_group",
        "material.bulk.add_collection",
        "material.bulk.remove_collection",
        "share_link.create",
        "share_link.revoke",
        "share_link.access_denied",
    ),
    "password": (
        "account.password.reset",
        "account.password.changed",
        "account.initial_password.changed",
        "account.profile.update",
        "auth.totp.enable",
        "auth.totp.disable",
        "auth.totp.recovery_used",
    ),
    "token": (
        "token.create",
        "token.revoke",
        "token.force_revoke",
        "api.auth.denied",
        "api.scope.denied",
    ),
    "collab": (
        "research.bundle",
        "research.rules",
        "research.quality",
        "research.manifest",
        "research.evidence.export",
        "research.dashboard.export",
        "project.report.export",
        "project.targets.save",
        "project.task.create",
        "project.task.edit",
        "project.task.reassign",
        "project.task.start",
        "project.task.finish",
        "project.task.cancel",
        "project.task.reopen",
        "project.milestone.create",
        "project.milestone.edit",
        "project.milestone.start",
        "project.milestone.finish",
        "project.milestone.cancel",
        "project.milestone.reopen",
        "agenda.calendar",
        "research.calendar",
        "research.task",
        "research.minutes",
        "research.subscribe",
        "research.check",
        "research.gap",
        "research.followup",
        "research.respond",
        "research.accept",
        "research.return",
        "research.experiment",
        "research.verify",
        "research.meeting",
        "research.handover.start",
        "research.handover.receive",
        "research.handover.complete",
        "research.handover.decline",
        "research.handover.cancel",
        "material.star",
        "material.unstar",
        "material.annotation.create",
        "material.annotation.edit",
        "material.annotation.delete",
        "material.annotation.resolve",
        "material.annotation.reopen",
        "material.relation.create",
        "material.relation.delete",
        "collection.item.upsert",
        "collection.item.remove",
        "collection.item.reorder",
        "collection.items.reorder",
        "saved_filter.create",
        "saved_filter.update",
        "saved_filter.delete",
    ),
    "system": (
        "system.tasks.recover_stale",
        "system.search.reindex",
        "system.storage.refresh",
        "system.dlq.retry",
        "system.dlq.discard",
        "system.maintenance",
        "system.security.backfill",
        "system.totp_keys.rotate",
        "audit.export",
        "publication.export",
        "publication.compile",
        "notification.webhook.create",
        "notification.webhook.update",
        "notification.webhook.delete",
        "notification.webhook.dispatch",
        "notification.webhook.test_ping",
    ),
}

AUDIT_ACTION_LABELS = {
    "research.bundle": "导出交付档案",
    "research.rules": "设置交付要求",
    "research.quality": "处理书目缺项",
    "research.manifest": "导出交付清单",
    "research.evidence.export": "导出证据摘录",
    "research.dashboard.export": "导出项目驾驶舱快照",
    "project.report.export": "导出项目周期报告",
    "project.targets.save": "更新年度成果目标",
    "project.task.create": "创建项目任务",
    "project.task.edit": "编辑项目任务",
    "project.task.reassign": "改派项目任务",
    "project.task.start": "开始项目任务",
    "project.task.finish": "完成项目任务",
    "project.task.cancel": "取消项目任务",
    "project.task.reopen": "重新打开项目任务",
    "project.milestone.create": "创建项目里程碑",
    "project.milestone.edit": "编辑项目里程碑",
    "project.milestone.start": "开始项目里程碑",
    "project.milestone.finish": "完成项目里程碑",
    "project.milestone.cancel": "取消项目里程碑",
    "project.milestone.reopen": "重新打开项目里程碑",
    "agenda.calendar": "导出个人日程",
    "research.calendar": "导出个人任务日历",
    "research.task": "更新组会任务",
    "research.minutes": "记录组会结论",
    "research.subscribe": "调整检索订阅",
    "research.check": "核对成果交付",
    "research.gap": "登记交付缺项",
    "research.followup": "创建补交任务",
    "research.respond": "提交复审答复",
    "research.accept": "复审通过",
    "research.return": "退回修改",
    "research.experiment": "登记实验",
    "research.verify": "记录复现结论",
    "research.meeting": "安排组会",
    "research.handover.start": "发起毕业交接",
    "research.handover.receive": "确认接收资料",
    "research.handover.complete": "执行毕业交接",
    "research.handover.decline": "退回交接",
    "research.handover.cancel": "撤销毕业交接",
    "login.success": "登录成功",
    "login.failure": "登录失败",
    "logout": "退出登录",
    "auth.session.revoke": "注销指定会话",
    "auth.session.revoke_all": "注销其他全部会话",
    "auth.oidc.login": "OIDC 统一认证登录",
    "auth.ldap.login": "LDAP 统一认证登录",
    "auth.totp.enable": "启用 TOTP 双因素认证",
    "auth.totp.disable": "停用 TOTP 双因素认证",
    "auth.totp.recovery_used": "使用 TOTP 恢复码登录",
    "share_link.create": "创建外部分享链接",
    "share_link.access": "访问外部分享链接",
    "share_link.access_denied": "外部分享访问被拒",
    "share_link.revoke": "吊销外部分享链接",
    "upload.chunked.init": "初始化分片上传",
    "upload.chunked.complete": "完成分片合并入库",
    "upload.chunked.abort": "中止分片上传",
    "material.security.flagged": "标记上传文件安全风险",
    "system.dlq.retry": "重试后台失败任务",
    "system.dlq.discard": "清理后台失败任务",
    "system.maintenance": "执行系统例行维护",
    "system.security.backfill": "回扫历史文件安全标签",
    "system.totp_keys.rotate": "轮换 TOTP 加密密钥",
    "material.download": "下载资料",
    "material.bulk.download": "批量打包下载",
    "folder.download": "下载目录压缩包",
    "material.zip.member_download": "下载压缩包内成员文件",
    "material.preview": "打开预览页",
    "material.preview.content": "读取预览内容",
    "material.zip.member_preview": "预览压缩包内成员文件",
    "material.upload": "上传资料",
    "material.upload.failure": "上传失败",
    "material.update": "编辑资料元数据",
    "material.replace": "上传新版本",
    "material.batch_organize": "批量整理资料",
    "material.processing.retry": "重试解析任务",
    "material.processing.reextract": "单文件重新提取与 OCR",
    "material.version.restore": "回退历史版本",
    "material.folder.move": "移动资料目录",
    "material.cross_group_move": "跨项目组移动资料",
    "material.lifecycle.update": "变更资料生命周期",
    "material.lifecycle.api": "API 变更资料生命周期",
    "material.bulk.lifecycle": "批量变更资料生命周期",
    "material.reviewer.assign": "指派资料审阅人",
    "material.ownership.transfer": "移交资料所有权",
    "material.tag.merge": "合并资料标签",
    "material.tag.rename": "重命名资料标签",
    "material.zip.extract": "解压 ZIP 至目录",
    "material.archive.convert_zip": "归档包转换为标准 ZIP",
    "material.metadata.adopt": "采纳自动提取元数据",
    "material.metadata.enrich": "外部 DOI/arXiv 元数据补全",
    "material.suggested_metadata.dismiss": "忽略待补全元数据建议",
    "material.bulk_metadata.update": "批量更新资料元数据",
    "material.bulk.category": "批量修改分类",
    "folder.create": "新建目录",
    "folder.rename": "重命名目录",
    "folder.move": "移动目录",
    "folder.batch.move": "批量移动目录",
    "folder.template.apply": "套用目录模板",
    "folder.template.backfill": "补齐目录模板缺失必交目录",
    "folder.template.create": "API 创建目录模板",
    "folder_template.create": "创建目录模板",
    "folder_template.update": "更新目录模板",
    "tag.merge": "合并全局标签",
    "tag.rename": "重命名全局标签",
    "synonym.create": "创建检索同义词",
    "synonym.update": "更新检索同义词",
    "publication.import_bib": "批量导入 BibTeX",
    "publication.attach_pdf": "批量匹配挂载成果 PDF",
    "publication.author_role.bulk_update": "批量维护成果署名角色",
    "publication.bulk_organize": "批量整理成果元数据",
    "material.delete": "移入回收站（资料）",
    "material.restore": "恢复资料",
    "material.bulk.delete": "批量移入回收站",
    "folder.delete": "移入回收站（目录）",
    "folder.restore": "恢复目录",
    "folder.batch.delete": "批量删除目录",
    "collection.delete": "删除资料集合",
    "folder_template.delete": "删除目录模板",
    "synonym.delete": "删除检索同义词",
    "material.purge": "彻底清理资料",
    "folder.purge": "彻底清理目录",
    "account.create": "创建成员账户",
    "account.update": "更新成员账户",
    "group.create": "创建项目分组",
    "group.update": "更新项目分组",
    "group.settings.update": "更新项目分组设置",
    "group.members.update": "变更分组成员",
    "group.managers.update": "变更分组负责人",
    "group.membership.update": "变更分组成员角色",
    "group.membership.upsert": "API 添加或更新分组成员",
    "group.membership.remove": "API 移出分组成员",
    "group.ownership.transfer": "移交项目组资料所有权",
    "group.public_write.update": "变更公开组写入策略",
    "folder.lock.update": "变更目录锁定状态",
    "folder.lock": "锁定目录",
    "folder.unlock": "解锁目录",
    "material.lock.update": "变更资料锁定状态",
    "material.lock": "锁定资料",
    "material.unlock": "解锁资料",
    "collection.create": "创建资料集合",
    "collection.update": "更新资料集合",
    "category.create": "创建资料分类",
    "category.update": "更新资料分类",
    "journal.create": "创建期刊目录",
    "journal.update": "更新期刊目录",
    "journal.deactivate": "停用期刊目录",
    "journal.import": "批量导入期刊分区目录",
    "journal.merge": "合并重复期刊记录",
    "journal.sync": "同步期刊分区与影响因子",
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
    "api.auth.denied": "API 鉴权拒绝",
    "api.scope.denied": "API 权限域不足",
    "material.star": "收藏资料",
    "material.unstar": "取消收藏资料",
    "material.annotation.create": "发表批注",
    "material.annotation.edit": "编辑批注",
    "material.annotation.delete": "删除批注",
    "material.annotation.resolve": "解决批注",
    "material.annotation.reopen": "重新打开批注",
    "material.relation.create": "添加关联资料",
    "material.relation.delete": "移除关联资料",
    "collection.item.upsert": "添加或更新合集条目",
    "collection.item.remove": "移出合集条目",
    "collection.item.reorder": "调整合集条目顺序",
    "collection.items.reorder": "调整合集条目排序",
    "saved_filter.create": "创建常用筛选",
    "saved_filter.update": "更新常用筛选",
    "saved_filter.delete": "删除常用筛选",
    "system.tasks.recover_stale": "重置超时任务",
    "system.search.reindex": "重建全文索引",
    "system.storage.refresh": "刷新冗余存储统计",
    "audit.export": "导出审计日志",
    "publication.export": "导出成果清单",
    "publication.compile": "编译成果汇编包",
    "collection.export": "导出专题合集档案包",
    "notification.webhook.create": "创建通知 Webhook",
    "notification.webhook.update": "更新通知 Webhook",
    "notification.webhook.delete": "删除通知 Webhook",
    "notification.webhook.dispatch": "派发通知 Webhook",
    "notification.webhook.test_ping": "测试通知 Webhook 连通性",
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

    raw_object_type = strip_nul(params.get("object_type")).strip()[:80]
    if raw_object_type:
        queryset = queryset.filter(object_type=raw_object_type)

    raw_object_id = strip_nul(params.get("object_id")).strip()[:80]
    if raw_object_id:
        queryset = queryset.filter(object_id=raw_object_id)

    raw_source = strip_nul(params.get("source")).strip()[:24]
    if raw_source:
        queryset = queryset.filter(Q(source=raw_source) | Q(details__source=raw_source))

    raw_token_prefix = strip_nul(params.get("token_prefix")).strip()[:24]
    if raw_token_prefix:
        queryset = queryset.filter(Q(token_prefix=raw_token_prefix) | Q(details__token_prefix=raw_token_prefix))

    raw_remote_ip = strip_nul(params.get("remote_ip")).strip()[:64]
    if raw_remote_ip:
        queryset = queryset.filter(
            Q(remote_ip=raw_remote_ip) | Q(details__remote_ip=raw_remote_ip) | Q(details__ip=raw_remote_ip)
        )

    raw_q = strip_nul(params.get("q")).strip()[:120]
    if raw_q:
        queryset = queryset.annotate(details_text=Cast("details", TextField())).filter(
            Q(action__icontains=raw_q)
            | Q(object_type__icontains=raw_q)
            | Q(object_id__icontains=raw_q)
            | Q(source__icontains=raw_q)
            | Q(token_prefix__icontains=raw_q)
            | Q(remote_ip__icontains=raw_q)
            | Q(actor__username__icontains=raw_q)
            | Q(actor__first_name__icontains=raw_q)
            | Q(actor__last_name__icontains=raw_q)
            | Q(details_text__icontains=raw_q)
        )

    return queryset


class _EchoBuffer:
    def write(self, value):
        return value


def audit_csv_response(
    queryset, *, max_rows: int | None = None, truncated: bool | None = None
) -> StreamingHttpResponse:
    limit = max(1, int(max_rows or AUDIT_EXPORT_MAX_ROWS))
    headers = ["时间", "操作人", "动作分类", "动作标识", "动作说明", "对象类型", "对象 ID", "详情"]

    def iter_rows():
        writer = csv.writer(_EchoBuffer())
        yield "\ufeff" + writer.writerow(headers)
        for entry in queryset[:limit].iterator(chunk_size=500):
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
    if truncated is not None:
        response["X-Audit-Export-Truncated"] = "1" if truncated else "0"
    return response


def export_audit_logs_jsonl(
    queryset, *, max_rows: int | None = None, truncated: bool | None = None
) -> StreamingHttpResponse:
    limit = max(1, int(max_rows or AUDIT_EXPORT_MAX_ROWS))

    def iter_lines():
        for entry in queryset[:limit].iterator(chunk_size=500):
            if entry.actor_id and entry.actor:
                display = format_display_name(entry.actor)
                actor_username = entry.actor.username
                actor_text = (
                    f"{display} ({actor_username})" if display and display != actor_username else actor_username
                )
            else:
                actor_username = ""
                actor_text = "系统 / 匿名"
            group_label, action_label = describe_audit_action(entry.action)
            details_dict = entry.details if isinstance(entry.details, dict) else {}
            record = {
                "id": entry.pk,
                "created_at": entry.created_at.isoformat() if entry.created_at else "",
                "actor_id": entry.actor_id,
                "actor_username": actor_username,
                "actor_display": actor_text,
                "group_label": group_label,
                "action": entry.action,
                "action_label": action_label,
                "object_type": entry.object_type or "",
                "object_id": entry.object_id or "",
                "source": entry.source or str(details_dict.get("source") or ""),
                "token_prefix": entry.token_prefix or str(details_dict.get("token_prefix") or ""),
                "remote_ip": entry.remote_ip or str(details_dict.get("remote_ip") or details_dict.get("ip") or ""),
                "details": scrub_sensitive_audit_value(details_dict),
            }
            yield json.dumps(record, ensure_ascii=False) + "\n"

    response = StreamingHttpResponse(iter_lines(), content_type="application/x-ndjson; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="audit-logs.jsonl"'
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    if truncated is not None:
        response["X-Audit-Export-Truncated"] = "1" if truncated else "0"
    return response


audit_jsonl_response = export_audit_logs_jsonl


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
