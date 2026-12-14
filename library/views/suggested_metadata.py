from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..permissions import (
    accessible_groups,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
)
from ..services.material_ops.suggested_metadata import (
    adopt_material_suggested_metadata,
    collect_suggested_metadata_queue_entries,
    dismiss_material_suggested_metadata,
)
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..services.validation import strip_nul
from ._helpers import _audit, _call_audit, _call_enqueue_index_materials, _version_token
from .materials._helpers import _ConcurrencyConflict, _is_json_request


def _apply_blank_only_suggested_fields(
    request,
    *,
    material_id: int,
    expected_updated_at: str = "",
    selected_fields: set[str] | None = None,
    managed_ids: set[int] | None = None,
) -> dict:
    def _audit_cb(locked_obj, adopted_fields, diff):
        _call_audit(
            _audit,
            request,
            "material.metadata.adopt",
            locked_obj,
            queue=True,
            adopted_fields=adopted_fields,
            **diff,
        )

    res = adopt_material_suggested_metadata(
        request.user,
        material_id,
        managed_ids=managed_ids,
        selected_fields=selected_fields,
        expected_updated_at=expected_updated_at,
        require_expected_token=False,
        blank_only=True,
        check_duplicates=False,
        mark_queue_accepted=True,
        distinct_archived_error=True,
        audit_callback=_audit_cb,
        enqueue_index_fn=_call_enqueue_index_materials,
    )
    if res["status"] == "concurrency_conflict":
        raise _ConcurrencyConflict(res["locked"])
    if res["status"] == "no_suggestions":
        return {"status": "noop", "material_id": material_id, "title": res.get("title", ""), "adopted_fields": []}
    if res["status"] == "forbidden":
        err = res.get("error", "无权限。")
        if res.get("reason") == "archived":
            err = "资料已归档锁定，仅项目负责人或管理员可修改。"
        return {
            "status": "forbidden",
            "material_id": material_id,
            "title": res.get("title", ""),
            "error": err,
        }
    return {k: v for k, v in res.items() if k != "locked"}


def _dismiss_suggested_metadata(
    request,
    *,
    material_id: int,
    expected_updated_at: str = "",
    managed_ids: set[int] | None = None,
) -> dict:
    def _audit_cb(locked_obj, ver):
        _call_audit(
            _audit,
            request,
            "material.suggested_metadata.dismiss",
            locked_obj,
            version_id=ver.pk,
        )

    res = dismiss_material_suggested_metadata(
        request.user,
        material_id,
        managed_ids=managed_ids,
        expected_updated_at=expected_updated_at,
        audit_callback=_audit_cb,
    )
    if res["status"] == "concurrency_conflict":
        raise _ConcurrencyConflict(res["locked"])
    if res["status"] == "forbidden" and res.get("reason") == "archived":
        return {
            "status": "forbidden",
            "material_id": material_id,
            "title": res.get("title", ""),
            "error": "资料已归档锁定，仅项目负责人或管理员可操作。",
        }
    return {k: v for k, v in res.items() if k != "locked"}


def _collect_queue_entries(user, *, group_filter="", query_text=""):
    return collect_suggested_metadata_queue_entries(
        user,
        group_filter=group_filter,
        query_text=query_text,
    )


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def suggested_metadata_queue(request):
    is_json = _is_json_request(request)
    if is_restricted_security_role(request.user):
        msg = "当前安全角色账户无权访问或批量核对建议元数据队列。"
        if is_json:
            return JsonResponse({"ok": False, "error": msg}, status=403)
        messages.error(request, msg)
        return render(
            request,
            "library/suggested_metadata_queue.html",
            {"forbidden": True, "entries": [], "page_obj": None, "groups": []},
            status=403,
        )

    is_admin = is_unrestricted_staff(request.user)
    managed_ids = None if is_admin else (managed_group_id_set(request.user) or set())

    if request.method == "POST":
        action = strip_nul(request.POST.get("action") or "").strip()
        if action in {"accept_one", "dismiss_one"}:
            mat_id = _parse_ascii_int(request.POST.get("material_id") or "")
            if mat_id is None:
                if is_json:
                    return JsonResponse({"ok": False, "error": "无效的资料 ID。"}, status=400)
                messages.error(request, "无效的资料 ID。")
                return redirect("suggested_metadata_queue")
            exp_tok = strip_nul(
                request.POST.get("expected_updated_at") or request.POST.get(f"expected_updated_at_{mat_id}") or ""
            ).strip()
            try:
                if action == "accept_one":
                    sel_list = {
                        strip_nul(x).strip() for x in request.POST.getlist("selected_fields") if strip_nul(x).strip()
                    }
                    res = _apply_blank_only_suggested_fields(
                        request,
                        material_id=mat_id,
                        expected_updated_at=exp_tok,
                        selected_fields=sel_list or None,
                        managed_ids=managed_ids,
                    )
                else:
                    res = _dismiss_suggested_metadata(
                        request,
                        material_id=mat_id,
                        expected_updated_at=exp_tok,
                        managed_ids=managed_ids,
                    )
            except _ConcurrencyConflict as exc:
                msg = f"《{exc.latest.title}》在你操作期间已被他人更新，请刷新后重试。"
                if is_json:
                    return JsonResponse(
                        {
                            "ok": False,
                            "conflict": True,
                            "error": msg,
                            "expected_updated_at": _version_token(exc.latest.updated_at),
                        },
                        status=409,
                    )
                messages.warning(request, msg)
                entries = _collect_queue_entries(request.user)
                return render(
                    request,
                    "library/suggested_metadata_queue.html",
                    {
                        "entries": entries,
                        "page_obj": Paginator(entries, 25).get_page(1),
                        "groups": list(accessible_groups(request.user).order_by("name")),
                        "total_count": len(entries),
                        "conflict_error": msg,
                    },
                    status=409,
                )

            if res["status"] == "not_found":
                if is_json:
                    return JsonResponse({"ok": False, "error": "资料不存在或无权访问。"}, status=404)
                return render(
                    request,
                    "library/suggested_metadata_queue.html",
                    {"entries": [], "page_obj": None, "groups": [], "error_msg": "资料不存在或无权访问。"},
                    status=404,
                )
            if res["status"] == "forbidden":
                if is_json:
                    return JsonResponse({"ok": False, "error": res.get("error", "无权限。")}, status=403)
                messages.error(request, res.get("error", "无权限。"))
                entries = _collect_queue_entries(request.user)
                return render(
                    request,
                    "library/suggested_metadata_queue.html",
                    {
                        "entries": entries,
                        "page_obj": Paginator(entries, 25).get_page(1),
                        "groups": list(accessible_groups(request.user).order_by("name")),
                        "total_count": len(entries),
                    },
                    status=403,
                )

            from . import search as search_views

            if res["status"] == "adopted":
                search_views.bump_facet_catalog_version()
                msg = f"已为《{res['title']}》采纳 {len(res['adopted_fields'])} 项空白字段。"
                if is_json:
                    return JsonResponse({"ok": True, **res})
                messages.success(request, msg)
            elif res["status"] == "dismissed":
                msg = f"已忽略《{res['title']}》的待核对建议。"
                if is_json:
                    return JsonResponse({"ok": True, **res})
                messages.info(request, msg)
            else:
                msg = f"《{res.get('title', '')}》无新的可采纳空白字段。"
                if is_json:
                    return JsonResponse({"ok": True, **res})
                messages.info(request, msg)
            return redirect("suggested_metadata_queue")

        if action in {"batch_accept", "batch_dismiss"}:
            raw_ids = request.POST.getlist("material_ids")
            if not raw_ids and request.POST.get("ids"):
                raw_ids = [x.strip() for x in str(request.POST.get("ids") or "").split(",") if x.strip()]
            mat_ids: list[int] = []
            seen_ids: set[int] = set()
            for r in raw_ids:
                pid = _parse_ascii_int(r)
                if pid is not None and pid not in seen_ids:
                    seen_ids.add(pid)
                    mat_ids.append(pid)

            if not mat_ids:
                msg = "请至少勾选一条待核对资料。"
                if is_json:
                    return JsonResponse({"ok": False, "error": msg}, status=400)
                messages.warning(request, msg)
                return redirect("suggested_metadata_queue")

            succeeded = 0
            conflicts = 0
            forbidden = 0
            not_found = 0
            noop_count = 0
            for mid in mat_ids[:100]:
                exp_tok = strip_nul(request.POST.get(f"expected_updated_at_{mid}") or "").strip()
                try:
                    if action == "batch_accept":
                        res = _apply_blank_only_suggested_fields(
                            request,
                            material_id=mid,
                            expected_updated_at=exp_tok,
                            managed_ids=managed_ids,
                        )
                    else:
                        res = _dismiss_suggested_metadata(
                            request,
                            material_id=mid,
                            expected_updated_at=exp_tok,
                            managed_ids=managed_ids,
                        )
                except _ConcurrencyConflict:
                    conflicts += 1
                    continue
                st = res.get("status")
                if st in {"adopted", "dismissed"}:
                    succeeded += 1
                elif st == "forbidden":
                    forbidden += 1
                elif st == "not_found":
                    not_found += 1
                else:
                    noop_count += 1

            if succeeded and action == "batch_accept":
                from . import search as search_views

                search_views.bump_facet_catalog_version()

            if succeeded == 0 and conflicts > 0 and forbidden == 0 and not_found == 0:
                msg = f"{conflicts} 条资料在提交期间已被他人更新，请刷新后重试。"
                if is_json:
                    return JsonResponse(
                        {"ok": False, "conflict": True, "conflicts": conflicts, "error": msg}, status=409
                    )
                messages.warning(request, msg)
                entries = _collect_queue_entries(request.user)
                return render(
                    request,
                    "library/suggested_metadata_queue.html",
                    {
                        "entries": entries,
                        "page_obj": Paginator(entries, 25).get_page(1),
                        "groups": list(accessible_groups(request.user).order_by("name")),
                        "total_count": len(entries),
                        "conflict_error": msg,
                    },
                    status=409,
                )

            if succeeded == 0 and forbidden > 0 and not_found == 0 and conflicts == 0:
                msg = f"{forbidden} 条资料已锁定或无权修改。"
                if is_json:
                    return JsonResponse({"ok": False, "error": msg}, status=403)
                messages.error(request, msg)
                return redirect("suggested_metadata_queue")

            summary = f"批量处理完成：成功 {succeeded} 条"
            if conflicts:
                summary += f"，版本冲突 {conflicts} 条"
            if forbidden:
                summary += f"，锁定/无权 {forbidden} 条"
            if not_found:
                summary += f"，未找到 {not_found} 条"
            if noop_count:
                summary += f"，无变更 {noop_count} 条"
            if is_json:
                return JsonResponse(
                    {
                        "ok": True,
                        "succeeded": succeeded,
                        "conflicts": conflicts,
                        "forbidden": forbidden,
                        "not_found": not_found,
                        "noop": noop_count,
                    }
                )
            messages.success(request, summary)
            return redirect("suggested_metadata_queue")

        if is_json:
            return JsonResponse({"ok": False, "error": "未知操作类型。"}, status=400)
        messages.error(request, "未知操作类型。")
        return redirect("suggested_metadata_queue")

    group_filter = strip_nul(request.GET.get("group") or "").strip()[:64]
    query_text = strip_nul(request.GET.get("q") or "").strip()[:120]
    entries = _collect_queue_entries(request.user, group_filter=group_filter, query_text=query_text)
    paginator = Paginator(entries, 25)
    page_obj = paginator.get_page(request.GET.get("page"))
    groups = list(accessible_groups(request.user).order_by("name").only("id", "name"))
    return render(
        request,
        "library/suggested_metadata_queue.html",
        {
            "entries": list(page_obj.object_list),
            "page_obj": page_obj,
            "groups": groups,
            "group_filter": group_filter,
            "query_text": query_text,
            "total_count": len(entries),
            "forbidden": False,
        },
    )
