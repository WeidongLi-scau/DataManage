from pathlib import Path

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..models import Folder, Material, PublicationMetadata
from ..permissions import (
    _material_is_locked,
    accessible_groups,
    accessible_materials,
    can_edit_material,
    can_manage_material,
    is_restricted_security_role,
    is_unrestricted_staff,
    managed_group_id_set,
)
from ..services.audit import build_audit_diff
from ..services.material_ops import matches_version_token, normalize_tags_value
from ..services.metadata_extract import _match_journal_by_issn_or_name
from ..services.metadata_schemas import normalize_extra_metadata
from ..services.validation import parse_ascii_int as _parse_ascii_int
from ..services.validation import strip_nul
from ._helpers import _audit, _call_audit, _call_enqueue_index_materials, _version_token
from .materials._helpers import (
    _append_unique_note,
    _build_suggested_metadata_card,
    _ConcurrencyConflict,
    _extract_suggested_field_values,
    _is_json_request,
    _material_audit_snapshot,
)


def _apply_blank_only_suggested_fields(
    request,
    *,
    material_id: int,
    expected_updated_at: str = "",
    selected_fields: set[str] | None = None,
    managed_ids: set[int] | None = None,
) -> dict:
    with transaction.atomic():
        raw_folder_id = (
            Material.objects.filter(pk=material_id, deleted_at__isnull=True).values_list("folder_id", flat=True).first()
        )
        if raw_folder_id:
            Folder.objects.select_for_update().filter(pk=raw_folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related(
                "folder", "folder__group", "folder__parent", "publication", "publication__journal", "current_version"
            )
            .defer("current_version__extracted_text")
            .prefetch_related("groups", "collections")
            .filter(pk=material_id, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(request.user).filter(pk=locked.pk).exists()
        ):
            return {"status": "not_found", "material_id": material_id}

        if is_restricted_security_role(request.user):
            return {
                "status": "forbidden",
                "material_id": material_id,
                "title": locked.title,
                "error": "安全角色无权修改资料。",
            }

        if not can_edit_material(request.user, locked, managed_group_ids=managed_ids):
            return {
                "status": "forbidden",
                "material_id": material_id,
                "title": locked.title,
                "error": "无编辑权限或资料/目录已锁定。",
            }

        if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED and not can_manage_material(
            request.user, locked, managed_group_ids=managed_ids
        ):
            return {
                "status": "forbidden",
                "material_id": material_id,
                "title": locked.title,
                "error": "资料已归档锁定，仅项目负责人或管理员可修改。",
            }

        if expected_updated_at and not matches_version_token(expected_updated_at, locked.updated_at)[0]:
            raise _ConcurrencyConflict(locked)

        ver = locked.current_version
        if ver is None or not isinstance(ver.suggested_metadata, dict) or not ver.suggested_metadata:
            return {"status": "noop", "material_id": material_id, "title": locked.title, "adopted_fields": []}

        sugg = _extract_suggested_field_values(ver.suggested_metadata)
        card = _build_suggested_metadata_card(locked, ver)
        if not sugg or not card:
            return {"status": "noop", "material_id": material_id, "title": locked.title, "adopted_fields": []}

        blank_keys = [f["key"] for f in card["fields"] if f["is_blank"]]
        if selected_fields is not None:
            blank_keys = [k for k in blank_keys if k in selected_fields]
        if not blank_keys:
            return {"status": "noop", "material_id": material_id, "title": locked.title, "adopted_fields": []}

        before_map = _material_audit_snapshot(locked)
        adopted_fields: list[str] = []
        mat_update_fields: set[str] = set()
        extra = dict(locked.extra_metadata or {})
        extra_changed = False
        pub = getattr(locked, "publication", None)
        pub_changed = False
        pub_created = False

        def _ensure_pub():
            nonlocal pub, pub_created
            if pub is None:
                pub = PublicationMetadata(material=locked)
                pub_created = True
            return pub

        for key in blank_keys:
            val = sugg.get(key, "")
            if not val:
                continue
            if key == "title":
                orig_name = (getattr(ver, "original_name", "") or "").strip()
                orig_stem = Path(orig_name).stem if orig_name else ""
                title_is_auto = bool(
                    orig_name and locked.title.strip().casefold() in {orig_name.casefold(), orig_stem.casefold()}
                )
                if (title_is_auto or not locked.title.strip()) and locked.title != val[:255]:
                    locked.title = val[:255]
                    mat_update_fields.add("title")
                    adopted_fields.append("title")
            elif key == "description":
                if not (locked.description or "").strip():
                    locked.description = val
                    mat_update_fields.add("description")
                    adopted_fields.append("description")
            elif key == "keywords":
                if not (locked.tags or "").strip():
                    merged = normalize_tags_value(val)
                    if merged:
                        locked.tags = merged[:500]
                        mat_update_fields.add("tags")
                        adopted_fields.append("keywords")
            elif key == "document_date":
                if locked.record_type != Material.RecordType.PUBLICATION and locked.document_date is None:
                    parsed = parse_date(val[:10])
                    if parsed is not None:
                        locked.document_date = parsed
                        mat_update_fields.add("document_date")
                        adopted_fields.append("document_date")
            elif key == "author":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.authors or "").strip():
                        p.authors = val
                        pub_changed = True
                        adopted_fields.append("author")
                elif locked.record_type == Material.RecordType.THESIS:
                    if not str(extra.get("student_name") or "").strip():
                        extra["student_name"] = val[:120]
                        extra_changed = True
                        adopted_fields.append("author")
                else:
                    new_note = _append_unique_note(str(extra.get("source_note") or ""), f"作者: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        adopted_fields.append("author")
            elif key == "doi":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.doi or "").strip():
                        p.doi = val[:255]
                        if not (p.url or "").strip():
                            p.url = f"https://doi.org/{val}"[:500]
                        pub_changed = True
                        adopted_fields.append("doi")
                else:
                    new_note = _append_unique_note(str(extra.get("source_note") or ""), f"DOI: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        adopted_fields.append("doi")
            elif key == "arxiv_id":
                if not str(extra.get("arxiv_id") or "").strip():
                    extra["arxiv_id"] = val[:120]
                    extra_changed = True
                    adopted_fields.append("arxiv_id")
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.url or "").strip():
                        p.url = f"https://arxiv.org/abs/{val}"[:500]
                        pub_changed = True
            elif key == "year":
                y_int = _parse_ascii_int(val, min_value=1500, max_value=2200)
                if y_int is not None:
                    if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                        p = _ensure_pub()
                        if not p.publication_year:
                            p.publication_year = y_int
                            pub_changed = True
                            adopted_fields.append("year")
                    elif locked.record_type == Material.RecordType.PROJECT:
                        if not str(extra.get("project_year") or "").strip():
                            extra["project_year"] = str(y_int)
                            extra_changed = True
                            adopted_fields.append("year")
                    elif locked.record_type == Material.RecordType.THESIS:
                        if not str(extra.get("graduation_year") or "").strip():
                            extra["graduation_year"] = str(y_int)
                            extra_changed = True
                            adopted_fields.append("year")
                    else:
                        new_note = _append_unique_note(str(extra.get("source_note") or ""), f"年份: {y_int}")
                        if new_note != str(extra.get("source_note") or ""):
                            extra["source_note"] = new_note
                            extra_changed = True
                            adopted_fields.append("year")
            elif key == "publication_month":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    m_int = _parse_ascii_int(val, min_value=1, max_value=12)
                    if m_int is not None:
                        p = _ensure_pub()
                        if not p.publication_month:
                            p.publication_month = m_int
                            pub_changed = True
                            adopted_fields.append("publication_month")
            elif key == "publication_date":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    parsed_pd = parse_date(val[:10])
                    if parsed_pd is not None:
                        p = _ensure_pub()
                        if p.publication_date is None:
                            p.publication_date = parsed_pd
                            if not p.publication_year:
                                p.publication_year = parsed_pd.year
                            if not p.publication_month:
                                p.publication_month = parsed_pd.month
                            pub_changed = True
                            adopted_fields.append("publication_date")
            elif key == "journal_name":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.journal_name or "").strip():
                        p.journal_name = val[:255]
                        pub_changed = True
                        adopted_fields.append("journal_name")
            elif key == "issn":
                if not str(extra.get("issn") or "").strip():
                    extra["issn"] = val[:32]
                    extra_changed = True
                    adopted_fields.append("issn")
            elif key == "volume":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.volume or "").strip():
                        p.volume = val[:80]
                        pub_changed = True
                        adopted_fields.append("volume")
            elif key == "issue":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.issue or "").strip():
                        p.issue = val[:80]
                        pub_changed = True
                        adopted_fields.append("issue")
            elif key == "pages":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.pages or "").strip():
                        p.pages = val[:120]
                        pub_changed = True
                        adopted_fields.append("pages")
            elif key == "url":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.url or "").strip():
                        p.url = val[:500]
                        pub_changed = True
                        adopted_fields.append("url")

        if (locked.record_type == Material.RecordType.PUBLICATION or pub is not None) and any(
            k in adopted_fields for k in ("journal_name", "issn")
        ):
            p = _ensure_pub()
            if p.journal_id is None:
                matched_j, clean_issn = _match_journal_by_issn_or_name(
                    issn=sugg.get("issn", "") or str(extra.get("issn") or ""),
                    journal_name=p.journal_name or sugg.get("journal_name", ""),
                )
                if matched_j is not None:
                    p.journal = matched_j
                    pub_changed = True
                    if not (p.journal_name or "").strip():
                        p.journal_name = matched_j.name[:255]
                    if clean_issn and not (matched_j.issn or "").strip():
                        matched_j.issn = clean_issn[:32]
                        matched_j.save(update_fields=["issn"])

        if extra_changed:
            cleaned_extra, _ = normalize_extra_metadata(extra, strict=False)
            locked.extra_metadata = cleaned_extra
            mat_update_fields.add("extra_metadata")

        if pub is not None and pub_changed:
            pub.save()
            if pub_created:
                locked.publication = pub

        if adopted_fields:
            sugg_meta = dict(ver.suggested_metadata or {})
            sugg_meta["queue_dismissed"] = True
            sugg_meta["queue_accepted_at"] = timezone.now().isoformat()
            ver.suggested_metadata = sugg_meta
            ver.save(update_fields=["suggested_metadata", "updated_at"])

            mat_update_fields.add("updated_at")
            locked.save(update_fields=sorted(mat_update_fields))
            after_map = _material_audit_snapshot(locked)
            _call_audit(
                _audit,
                request,
                "material.metadata.adopt",
                locked,
                queue=True,
                adopted_fields=adopted_fields,
                **build_audit_diff(before_map, after_map),
            )
            vids = [locked.current_version_id] if locked.current_version_id else []
            transaction.on_commit(
                lambda mid=locked.pk, version_ids=vids: _call_enqueue_index_materials([mid], version_ids=version_ids)
            )

        return {
            "status": "adopted" if adopted_fields else "noop",
            "material_id": locked.pk,
            "title": locked.title,
            "adopted_fields": adopted_fields,
            "expected_updated_at": _version_token(locked.updated_at),
        }


def _dismiss_suggested_metadata(
    request,
    *,
    material_id: int,
    expected_updated_at: str = "",
    managed_ids: set[int] | None = None,
) -> dict:
    with transaction.atomic():
        raw_folder_id = (
            Material.objects.filter(pk=material_id, deleted_at__isnull=True).values_list("folder_id", flat=True).first()
        )
        if raw_folder_id:
            Folder.objects.select_for_update().filter(pk=raw_folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related("folder", "folder__group", "folder__parent", "current_version")
            .defer("current_version__extracted_text")
            .prefetch_related("groups")
            .filter(pk=material_id, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not accessible_materials(request.user).filter(pk=locked.pk).exists()
        ):
            return {"status": "not_found", "material_id": material_id}

        if is_restricted_security_role(request.user):
            return {
                "status": "forbidden",
                "material_id": material_id,
                "title": locked.title,
                "error": "安全角色无权操作。",
            }

        if not can_edit_material(request.user, locked, managed_group_ids=managed_ids):
            return {
                "status": "forbidden",
                "material_id": material_id,
                "title": locked.title,
                "error": "无编辑权限或资料/目录已锁定。",
            }

        if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED and not can_manage_material(
            request.user, locked, managed_group_ids=managed_ids
        ):
            return {
                "status": "forbidden",
                "material_id": material_id,
                "title": locked.title,
                "error": "资料已归档锁定，仅项目负责人或管理员可操作。",
            }

        if expected_updated_at and not matches_version_token(expected_updated_at, locked.updated_at)[0]:
            raise _ConcurrencyConflict(locked)

        ver = locked.current_version
        if ver is None or not isinstance(ver.suggested_metadata, dict) or not ver.suggested_metadata:
            return {"status": "noop", "material_id": material_id, "title": locked.title}

        sugg_meta = dict(ver.suggested_metadata or {})
        if not sugg_meta.get("queue_dismissed"):
            sugg_meta["queue_dismissed"] = True
            sugg_meta["dismissed_by"] = request.user.pk
            sugg_meta["dismissed_at"] = timezone.now().isoformat()
            ver.suggested_metadata = sugg_meta
            ver.save(update_fields=["suggested_metadata", "updated_at"])
            _call_audit(
                _audit,
                request,
                "material.suggested_metadata.dismiss",
                locked,
                version_id=ver.pk,
            )

        return {"status": "dismissed", "material_id": locked.pk, "title": locked.title}


def _collect_queue_entries(user, *, group_filter="", query_text=""):
    is_admin = is_unrestricted_staff(user)
    managed_ids = None if is_admin else (managed_group_id_set(user) or set())

    qs = (
        accessible_materials(user)
        .filter(
            deleted_at__isnull=True,
            current_version__isnull=False,
        )
        .exclude(current_version__suggested_metadata={})
        .exclude(current_version__suggested_metadata__isnull=True)
        .select_related(
            "folder",
            "folder__group",
            "folder__parent",
            "current_version",
            "publication",
            "publication__journal",
        )
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
        .order_by("-updated_at", "-pk")
    )
    if group_filter:
        gid = _parse_ascii_int(group_filter)
        if gid is not None:
            qs = qs.filter(groups__id=gid)
        else:
            qs = qs.filter(groups__name__iexact=group_filter)
    if query_text:
        qs = qs.filter(Q(title__icontains=query_text) | Q(publication__authors__icontains=query_text))

    entries = []
    for mat in qs[:250]:
        ver = mat.current_version
        sugg_raw = getattr(ver, "suggested_metadata", None)
        if not isinstance(sugg_raw, dict) or not sugg_raw or sugg_raw.get("queue_dismissed"):
            continue
        if not can_edit_material(user, mat, managed_group_ids=managed_ids):
            continue
        card = _build_suggested_metadata_card(mat, ver)
        if not card or not card.get("fields"):
            continue
        blank_fields = [f for f in card["fields"] if f["is_blank"]]
        existing_fields = [f for f in card["fields"] if not f["is_blank"]]
        if not blank_fields:
            continue
        is_archived = mat.lifecycle_status == Material.LifecycleStatus.ARCHIVED
        is_locked = _material_is_locked(mat) or (
            is_archived and not can_manage_material(user, mat, managed_group_ids=managed_ids)
        )
        entries.append(
            {
                "material": mat,
                "version": ver,
                "blank_fields": blank_fields,
                "existing_fields": existing_fields,
                "expected_updated_at": _version_token(mat.updated_at),
                "is_locked": is_locked,
                "source_label": str(sugg_raw.get("enriched_source") or sugg_raw.get("source") or "提取"),
            }
        )
    return entries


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
