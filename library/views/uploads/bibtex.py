import time as time_mod
import uuid

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from ...models import ArchiveGroup, Folder, MaterialCategory, PublicationMetadata
from ...permissions import (
    accessible_collections,
    accessible_groups,
    can_manage_group_membership,
    can_publish_to_group,
    can_write_folder,
    is_restricted_security_role,
    is_unrestricted_staff,
    locked_folder_tree_id_set,
    managed_group_id_set,
    requires_public_upload_confirmation,
)
from ...services.bib_import import (
    create_imported_publications,
    extract_pdf_match_signals,
    match_pdfs_to_bib_entries,
    prepare_bibtex_preview_entries,
)
from ...services.bibliography import (
    _split_rule_names,
    annotate_bib_duplicates,
    build_publication_duplicate_maps,
    decode_bib_bytes,
    infer_author_role,
    match_active_journal,
)
from ...services.bibliography import parse_bibliography_entry as parse_entry
from ...services.folders import folder_choices, visible_folders
from ...services.uploads import StagedUploadedFile, clean_upload_filename
from ...services.validation import parse_ascii_int as _parse_ascii_int
from ...services.validation import parse_safe_date, strip_nul
from .._helpers import (
    _audit,
    _call_audit,
    _call_enqueue_index_materials,
    _call_enqueue_processing,
    _call_group_queryset,
    _group_queryset,
)
from ._helpers import (
    _ORIG_SAVE_PUBLICATION,
    _PENDING_BIB_PDF_PREFIX,
    _cleanup_expired_pending_bib_pdfs,
    _pkg_attr,
    _save_publication,
    _validate_bib_pdf_uploads,
)


@login_required
@require_POST
def parse_bibtex(request):
    try:
        values = parse_entry(strip_nul(request.POST.get("bibtex", "")))
    except Exception:
        return JsonResponse({"error": "无法识别这段 BibTeX / RIS；可保留原文并手动填写书目信息。"}, status=400)
    journal_name = values.get("journal_name", "")
    journal = match_active_journal(journal_name, issn=values.get("issn", ""))
    values["journal_id"] = journal.pk if journal else None
    values["journal_name"] = journal.name if journal else journal_name
    values["journal_matched"] = bool(journal)
    for field in ("publication_date",):
        if values[field]:
            values[field] = values[field].isoformat()
    return JsonResponse(values)


@login_required
@never_cache
def publications_import_bib(request):
    call_group_qs_fn = _pkg_attr("_call_group_queryset", _call_group_queryset)
    group_qs_fn = _pkg_attr("_group_queryset", _group_queryset)
    allowed_groups = list(call_group_qs_fn(group_qs_fn, request.user))
    allowed_group_map = {group.pk: group for group in allowed_groups}
    allowed_collections = list(accessible_collections(request.user).filter(groups__in=allowed_groups).distinct())
    allowed_collection_map = {col.pk: col for col in allowed_collections}
    categories = list(MaterialCategory.objects.filter(is_active=True))
    category_map = {cat.pk: cat for cat in categories}
    all_folder_choices = folder_choices(request.user)
    locked_tree_ids = locked_folder_tree_id_set(all_folder_choices)
    if is_restricted_security_role(request.user):
        writable_folders = []
    elif is_unrestricted_staff(request.user):
        writable_folders = [folder for folder in all_folder_choices if folder.group.is_active]
    else:
        mgr_ids = managed_group_id_set(request.user)
        pub_cache: dict[int, bool] = {}
        writable_folders = []
        for folder in all_folder_choices:
            if not folder.group.is_active:
                continue
            if folder.pk in locked_tree_ids:
                if mgr_ids is None or folder.group_id in mgr_ids:
                    writable_folders.append(folder)
            else:
                can_pub = pub_cache.get(folder.group_id)
                if can_pub is None:
                    can_pub = can_publish_to_group(request.user, folder.group)
                    pub_cache[folder.group_id] = can_pub
                if can_pub:
                    writable_folders.append(folder)

    private_groups = [group.pk for group in allowed_groups if not group.is_public]
    default_group_ids = [private_groups[0]] if len(private_groups) == 1 else []

    context = {
        "step": "upload",
        "groups": allowed_groups,
        "collections": allowed_collections,
        "categories": categories,
        "writable_folders": writable_folders,
        "selected_group_ids": set(default_group_ids),
        "selected_collection_ids": set(),
        "selected_category_id": "",
        "selected_folder_id": "",
        "bibtex_text": "",
        "entries": [],
        "failed_count": 0,
        "errors": [],
        "public_confirm_required": False,
        "public_group_names": [],
        "author_role_choices": PublicationMetadata.AuthorRole.choices,
        "first_author_names": "",
        "corresponding_names": "",
        "can_save_author_rules": any(can_manage_group_membership(request.user, g) for g in allowed_groups),
        "pending_pdf_token": "",
        "staged_pdfs": [],
        "unmatched_pdfs": [],
        "matched_pdf_count": 0,
    }

    if request.method != "POST":
        return render(request, "library/publications_import_bib.html", context)

    _cleanup_expired_pending_bib_pdfs(request.session)
    step = strip_nul(request.POST.get("step") or "preview").strip().lower()
    raw_group_ids = request.POST.getlist("groups")
    parsed_group_ids = [_parse_ascii_int(val) for val in raw_group_ids]
    selected_group_ids = [gid for gid in parsed_group_ids if gid is not None and gid in allowed_group_map]
    if raw_group_ids and len(selected_group_ids) != len(raw_group_ids):
        context["errors"].append("包含无权限或无效的项目分组。")
    context["selected_group_ids"] = set(selected_group_ids) if raw_group_ids else set(default_group_ids)

    raw_folder_id = strip_nul(request.POST.get("folder_id") or "").strip()
    selected_folder = None
    if raw_folder_id:
        folder_pk = _parse_ascii_int(raw_folder_id, min_value=1)
        if folder_pk is None:
            raise Http404
        selected_folder = get_object_or_404(visible_folders(request.user), pk=folder_pk)
        if not can_write_folder(request.user, selected_folder):
            raise Http404
        if not raw_group_ids:
            selected_group_ids = [selected_folder.group_id]
            context["selected_group_ids"] = {selected_folder.group_id}
        elif selected_folder.group_id not in selected_group_ids:
            context["errors"].append("所选目标文件夹不属于已选项目/课题组。")
    context["selected_folder_id"] = str(selected_folder.pk) if selected_folder else ""

    raw_cat_id = (request.POST.get("category") or "").strip()
    cat_pk = _parse_ascii_int(raw_cat_id) if raw_cat_id else None
    selected_category = category_map.get(cat_pk) if cat_pk is not None else None
    if raw_cat_id and selected_category is None:
        context["errors"].append("所选资料分类无效。")
    context["selected_category_id"] = str(selected_category.pk) if selected_category else ""

    raw_collection_ids = request.POST.getlist("collections")
    parsed_col_ids = [_parse_ascii_int(val) for val in raw_collection_ids]
    selected_collections = [
        allowed_collection_map[cid] for cid in parsed_col_ids if cid is not None and cid in allowed_collection_map
    ]
    if raw_collection_ids and len(selected_collections) != len(raw_collection_ids):
        context["errors"].append("包含无权限或无效的资料集合。")
    context["selected_collection_ids"] = {col.pk for col in selected_collections}

    build_dup_maps_fn = _pkg_attr("_build_publication_duplicate_maps", build_publication_duplicate_maps)
    annotate_dup_fn = _pkg_attr("_annotate_bib_duplicates", annotate_bib_duplicates)
    decode_bib_fn = _pkg_attr("_decode_bib_bytes", decode_bib_bytes)
    staged_file_cls = _pkg_attr("_StagedUploadedFile", StagedUploadedFile)
    call_audit_fn = _pkg_attr("_call_audit", _call_audit)
    audit_fn = _pkg_attr("_audit", _audit)
    enqueue_proc_fn = _pkg_attr("_call_enqueue_processing", _call_enqueue_processing)
    enqueue_idx_fn = _pkg_attr("_call_enqueue_index_materials", _call_enqueue_index_materials)
    save_pub_fn = _pkg_attr("_save_publication", _save_publication)
    orig_save_pub_fn = _pkg_attr("_ORIG_SAVE_PUBLICATION", _ORIG_SAVE_PUBLICATION)

    first_author_names = strip_nul(request.POST.get("first_author_names") or "").strip()[:500]
    corresponding_names = strip_nul(request.POST.get("corresponding_names") or "").strip()[:500]
    context["first_author_names"] = first_author_names
    context["corresponding_names"] = corresponding_names

    selected_group_objs = [allowed_group_map[gid] for gid in selected_group_ids if gid in allowed_group_map]
    if not selected_group_objs and default_group_ids:
        selected_group_objs = [allowed_group_map[gid] for gid in default_group_ids if gid in allowed_group_map]

    def _infer_role_for_entry(authors_text: str) -> str:
        if selected_group_objs:
            for grp in selected_group_objs:
                role_hit = infer_author_role(
                    authors_text,
                    first_author_names=first_author_names,
                    corresponding_names=corresponding_names,
                    group=grp,
                )
                if role_hit:
                    return role_hit
            return ""
        return infer_author_role(
            authors_text,
            first_author_names=first_author_names,
            corresponding_names=corresponding_names,
        )

    def _maybe_save_group_rules() -> int:
        if request.POST.get("save_author_rules") != "1":
            return 0
        new_first = _split_rule_names(first_author_names)
        new_corr = _split_rule_names(corresponding_names)
        if not new_first and not new_corr:
            return 0
        saved_count = 0
        for grp in selected_group_objs:
            if not can_manage_group_membership(request.user, grp):
                continue
            with transaction.atomic():
                locked_grp = ArchiveGroup.objects.select_for_update().filter(pk=grp.pk).first()
                if locked_grp is None:
                    continue
                rules = dict(locked_grp.publication_author_rules or {})
                if new_first:
                    rules["first_authors"] = list(dict.fromkeys(new_first))[:50]
                if new_corr:
                    rules["corresponding_authors"] = list(dict.fromkeys(new_corr))[:50]
                locked_grp.publication_author_rules = rules
                locked_grp.save(update_fields=["publication_author_rules"])
                grp.publication_author_rules = rules
                call_audit_fn(
                    audit_fn,
                    request,
                    "group.author_rules.update",
                    locked_grp,
                    first_authors=rules.get("first_authors", []),
                    corresponding_authors=rules.get("corresponding_authors", []),
                )
                saved_count += 1
        return saved_count

    if step == "confirm":
        sub_action = strip_nul(request.POST.get("sub_action") or "").strip().lower()
        is_infer_preview = sub_action == "infer_roles"
        if is_infer_preview:
            _maybe_save_group_rules()
        raw_indices = request.POST.getlist("entry_indices")
        parsed_indices = [_parse_ascii_int(val, min_value=0, max_value=199) for val in raw_indices]
        all_indices = list(dict.fromkeys(idx for idx in parsed_indices if idx is not None))
        raw_selected = request.POST.getlist("selected_entries")
        parsed_selected = [_parse_ascii_int(val, min_value=0, max_value=199) for val in raw_selected]
        selected_set = {idx for idx in parsed_selected if idx is not None}

        if not selected_group_ids:
            context["errors"].append("请至少选择一个所属项目/课题组。")
        elif any(not col.groups.filter(pk__in=selected_group_ids).exists() for col in selected_collections):
            context["errors"].append("所选资料集合与项目分组不匹配，请调整。")
        if not raw_selected or any(idx is None for idx in parsed_selected):
            if not is_infer_preview:
                context["errors"].append("请至少勾选 1 条待导入文献。")
        if len(selected_set) > 200:
            context["errors"].append("单次最多导入 200 条文献。")

        pending_pdf_token = strip_nul(request.POST.get("pending_pdf_token") or "").strip()
        staged_pdf_items: list[dict] = []
        direct_pdf_files = request.FILES.getlist("pdf_files")
        if pending_pdf_token:
            raw_pdf_session = request.session.get(f"{_PENDING_BIB_PDF_PREFIX}{pending_pdf_token}")
            if not isinstance(raw_pdf_session, dict) or raw_pdf_session.get("user_id") != request.user.pk:
                context["errors"].append("待匹配的 PDF 上传会话已过期或无效，请重新上传。")
            else:
                staged_pdf_items = list(raw_pdf_session.get("items") or [])
        elif direct_pdf_files:
            pdf_errs = _validate_bib_pdf_uploads(direct_pdf_files)
            if pdf_errs:
                context["errors"].extend(pdf_errs)
        staged_pdf_by_idx = {int(item["pdf_index"]): item for item in staged_pdf_items}
        context["pending_pdf_token"] = pending_pdf_token
        context["staged_pdfs"] = staged_pdf_items

        url_validator = forms.URLField(required=False, max_length=500, assume_scheme="https")
        entries_for_render = []
        rows_to_create = []
        chosen_pdf_map: dict[int, int] = {}
        used_pdf_indices: set[int] = set()
        for idx in all_indices:
            prefix = f"entry_{idx}_"
            title = strip_nul(request.POST.get(f"{prefix}title") or "").strip()
            authors = strip_nul(request.POST.get(f"{prefix}authors") or "").strip()
            author_role = strip_nul(request.POST.get(f"{prefix}author_role") or "").strip()
            if author_role not in set(PublicationMetadata.AuthorRole.values):
                author_role = ""
            corresponding_authors = strip_nul(request.POST.get(f"{prefix}corresponding_authors") or "").strip()[:500]
            journal_name = strip_nul(request.POST.get(f"{prefix}journal_name") or "").strip()[:255]
            year_raw = strip_nul(request.POST.get(f"{prefix}publication_year") or "").strip()
            month_raw = strip_nul(request.POST.get(f"{prefix}publication_month") or "").strip()
            date_raw = strip_nul(request.POST.get(f"{prefix}publication_date") or "").strip()
            volume = strip_nul(request.POST.get(f"{prefix}volume") or "").strip()[:80]
            issue = strip_nul(request.POST.get(f"{prefix}issue") or "").strip()[:80]
            pages = strip_nul(request.POST.get(f"{prefix}pages") or "").strip()[:120]
            doi = strip_nul(request.POST.get(f"{prefix}doi") or "").strip()[:255]
            url_raw = strip_nul(request.POST.get(f"{prefix}url") or "").strip()
            citation_key = strip_nul(request.POST.get(f"{prefix}citation_key") or "").strip()[:120]
            bibtex_raw = strip_nul(request.POST.get(f"{prefix}bibtex_raw") or "").strip()
            entry_type = strip_nul(request.POST.get(f"{prefix}entry_type") or "").strip().lower()[:64]
            booktitle = strip_nul(request.POST.get(f"{prefix}booktitle") or "").strip()[:255]
            publisher = strip_nul(request.POST.get(f"{prefix}publisher") or "").strip()[:255]
            abstract = strip_nul(request.POST.get(f"{prefix}abstract") or "").strip()
            keywords = strip_nul(request.POST.get(f"{prefix}keywords") or "").strip()
            issn = strip_nul(request.POST.get(f"{prefix}issn") or "").strip()[:64]
            raw_pdf_idx = strip_nul(request.POST.get(f"{prefix}pdf_index") or "").strip()
            matched_pdf_idx = None
            if raw_pdf_idx and staged_pdf_by_idx:
                parsed_pdf_idx = _parse_ascii_int(raw_pdf_idx, min_value=0, max_value=199)
                if parsed_pdf_idx is None or parsed_pdf_idx not in staged_pdf_by_idx:
                    context["errors"].append(f"第 {idx + 1} 条文献关联的 PDF 索引无效。")
                else:
                    matched_pdf_idx = parsed_pdf_idx

            if bibtex_raw and not (entry_type and booktitle and publisher and abstract and keywords and issn):
                try:
                    raw_parsed = parse_entry(bibtex_raw)
                except Exception:
                    raw_parsed = {}
                if not entry_type:
                    entry_type = (raw_parsed.get("entry_type") or "").strip().lower()[:64]
                if not citation_key:
                    citation_key = (raw_parsed.get("citation_key") or "").strip()[:120]
                if not booktitle:
                    booktitle = (raw_parsed.get("booktitle") or "").strip()[:255]
                if not publisher:
                    publisher = (
                        raw_parsed.get("publisher") or raw_parsed.get("school") or raw_parsed.get("institution") or ""
                    ).strip()[:255]
                if not abstract:
                    abstract = (raw_parsed.get("abstract") or "").strip()
                if not keywords:
                    keywords = (raw_parsed.get("keywords") or "").strip()
                if not issn:
                    issn = (raw_parsed.get("issn") or "").strip()[:64]

            row_errors = []
            pub_year = None
            if year_raw:
                pub_year = _parse_ascii_int(year_raw, min_value=1500, max_value=2200)
                if pub_year is None:
                    row_errors.append("发表年份须为 1500–2200。")
            pub_month = None
            if month_raw:
                pub_month = _parse_ascii_int(month_raw, min_value=1, max_value=12)
                if pub_month is None:
                    row_errors.append("发表月份须为 1–12。")
            pub_date = None
            if date_raw:
                pub_date = parse_safe_date(date_raw)
                if pub_date is None:
                    row_errors.append("发表日期格式无效（应为 YYYY-MM-DD）。")
            cleaned_url = ""
            if url_raw:
                try:
                    cleaned_url = url_validator.clean(url_raw)
                except ValidationError:
                    row_errors.append("成果链接格式无效。")

            is_checked = idx in selected_set
            if is_checked:
                if not title:
                    row_errors.append("标题不能为空。")
                elif len(title) > 255:
                    row_errors.append("标题不能超过 255 个字符。")
                if matched_pdf_idx is not None:
                    if matched_pdf_idx in used_pdf_indices:
                        row_errors.append("同一份 PDF 不能同时挂载到多条文献。")
                    else:
                        used_pdf_indices.add(matched_pdf_idx)
                        chosen_pdf_map[idx] = matched_pdf_idx

            inferred_role = _infer_role_for_entry(authors) if is_infer_preview else ""
            entry_obj = {
                "index": idx,
                "title": title,
                "authors": authors,
                "author_role": (inferred_role or author_role) if is_infer_preview else author_role,
                "corresponding_authors": corresponding_authors,
                "journal_name": journal_name,
                "publication_year": pub_year if pub_year is not None else year_raw,
                "publication_month": pub_month if pub_month is not None else month_raw,
                "publication_date": pub_date.isoformat() if pub_date else date_raw,
                "volume": volume,
                "issue": issue,
                "pages": pages,
                "doi": doi,
                "url": cleaned_url or url_raw,
                "citation_key": citation_key,
                "bibtex_raw": bibtex_raw,
                "row_errors": row_errors,
                "selected": is_checked,
                "matched_pdf_index": matched_pdf_idx,
                "matched_pdf": staged_pdf_by_idx.get(matched_pdf_idx) if matched_pdf_idx is not None else None,
            }
            entries_for_render.append(entry_obj)
            if is_checked and row_errors:
                context["errors"].append(f"第 {idx + 1} 条文献校验未通过：{'；'.join(row_errors)}")
            elif is_checked:
                rows_to_create.append(
                    {
                        "index": idx,
                        "title": title,
                        "authors": authors,
                        "author_role": author_role,
                        "corresponding_authors": corresponding_authors,
                        "journal_name": journal_name,
                        "publication_year": pub_year,
                        "publication_month": pub_month,
                        "publication_date": pub_date,
                        "volume": volume,
                        "issue": issue,
                        "pages": pages,
                        "doi": doi,
                        "url": cleaned_url,
                        "entry_type": entry_type,
                        "citation_key": citation_key,
                        "booktitle": booktitle,
                        "publisher": publisher,
                        "abstract": abstract,
                        "keywords": keywords,
                        "issn": issn,
                        "bibtex_raw": bibtex_raw,
                    }
                )

        if not is_infer_preview and not context["errors"] and rows_to_create:
            selected_group_objs = [allowed_group_map[gid] for gid in selected_group_ids]
            if not all(can_publish_to_group(request.user, g) for g in selected_group_objs):
                context["errors"].append("包含无权限或无效的项目分组。")
            elif (
                requires_public_upload_confirmation(allowed_groups, selected_group_objs)
                and request.POST.get("confirm_public") != "yes"
            ):
                context["public_confirm_required"] = True
                context["public_group_names"] = [group.name for group in selected_group_objs if group.is_public]
                context["errors"].append("所选分组包含公共资料组，导入后将对全站成员可见；请勾选下方确认框后再提交。")

        if not is_infer_preview and not context["errors"] and rows_to_create:
            created_materials = []
            attached_pdf_count = 0
            opened_handles = []
            cleanup_paths = []
            matched_pdf_files: dict[int, object] = {}
            try:
                if staged_pdf_by_idx and chosen_pdf_map:
                    for entry_idx, pdf_idx in chosen_pdf_map.items():
                        pdf_item = staged_pdf_by_idx[pdf_idx]
                        spath = pdf_item.get("staged_path") or ""
                        if not spath or not default_storage.exists(spath):
                            raise ValidationError("暂存的 PDF 文件已失效，请重新上传。")
                        fh = default_storage.open(spath, "rb")
                        opened_handles.append(fh)
                        matched_pdf_files[entry_idx] = staged_file_cls(
                            fh,
                            name=pdf_item["original_name"],
                            size=int(pdf_item["file_size"]),
                            content_type="application/pdf",
                        )
                elif direct_pdf_files:
                    direct_signals = [
                        extract_pdf_match_signals(f, filename=clean_upload_filename(f.name)) for f in direct_pdf_files
                    ]
                    direct_match = match_pdfs_to_bib_entries(rows_to_create, direct_signals)
                    for entry_idx, minfo in direct_match["entry_matches"].items():
                        matched_pdf_files[entry_idx] = direct_pdf_files[minfo["pdf_index"]]

                attached_pdf_count = len(matched_pdf_files)
                with transaction.atomic():
                    locked_groups = list(
                        ArchiveGroup.objects.select_for_update()
                        .filter(pk__in=sorted(selected_group_ids), is_active=True)
                        .order_by("pk")
                    )
                    if len(locked_groups) != len(selected_group_ids) or any(
                        not can_publish_to_group(request.user, grp) for grp in locked_groups
                    ):
                        context["errors"].append("所选项目分组已停用或不可用。")
                    elif (
                        requires_public_upload_confirmation(accessible_groups(request.user), locked_groups)
                        and request.POST.get("confirm_public") != "yes"
                    ):
                        context["public_confirm_required"] = True
                        context["public_group_names"] = [group.name for group in locked_groups if group.is_public]
                        context["errors"].append(
                            "所选分组包含公共资料组，导入后将对全站成员可见；请勾选下方确认框后再提交。"
                        )
                    else:
                        locked_folder = None
                        if selected_folder is not None:
                            locked_folder = (
                                Folder.objects.select_for_update()
                                .filter(pk=selected_folder.pk, deleted_at__isnull=True)
                                .first()
                            )
                            if locked_folder is None or not can_write_folder(request.user, locked_folder):
                                context["errors"].append("目标文件夹已锁定、已删除或无写入权限。")
                        if not context["errors"]:

                            def _on_version_created(version, _row, material):
                                transaction.on_commit(lambda vid=version.pk, fn=enqueue_proc_fn: fn(vid))
                                call_audit_fn(
                                    audit_fn,
                                    request,
                                    "material.upload",
                                    material,
                                    file_name=version.original_name,
                                    size=version.file_size,
                                    source="bib_import",
                                )

                            created_materials = create_imported_publications(
                                rows_to_create,
                                user=request.user,
                                locked_groups=locked_groups,
                                selected_category=selected_category,
                                selected_collections=selected_collections,
                                target_folder=locked_folder,
                                matched_pdf_files=matched_pdf_files,
                                save_publication_fn=save_pub_fn,
                                orig_save_publication_fn=orig_save_pub_fn,
                                on_version_created=_on_version_created,
                                on_created=lambda row, material: call_audit_fn(
                                    audit_fn,
                                    request,
                                    "publication.import_bib",
                                    material,
                                    citation_key=row["citation_key"],
                                    doi=row["doi"],
                                    folder_id=locked_folder.pk if locked_folder else None,
                                    has_pdf=row.get("index") in matched_pdf_files,
                                ),
                            )
                            created_ids = [m.pk for m in created_materials]
                            if created_ids:
                                transaction.on_commit(lambda ids=list(created_ids), fn=enqueue_idx_fn: fn(ids))
                if not context["errors"]:
                    if pending_pdf_token:
                        request.session.pop(f"{_PENDING_BIB_PDF_PREFIX}{pending_pdf_token}", None)
                    cleanup_paths.extend(item["staged_path"] for item in staged_pdf_items if item.get("staged_path"))
            except ValidationError as exc:
                context["errors"].extend(exc.messages)
            finally:
                for fh in opened_handles:
                    try:
                        fh.close()
                    except Exception:
                        pass
                for spath in cleanup_paths:
                    try:
                        default_storage.delete(spath)
                    except Exception:
                        pass

            if not context["errors"]:
                if attached_pdf_count:
                    messages.success(
                        request,
                        f"已成功导入 {len(created_materials)} 条学术成果（其中 {attached_pdf_count} 条已挂载匹配 PDF）。",
                    )
                else:
                    messages.success(request, f"已成功导入 {len(created_materials)} 条学术成果。")
                return redirect("publications")

        dup_res = build_dup_maps_fn(request.user)
        if isinstance(dup_res, tuple) and len(dup_res) == 3:
            doi_map, title_map, arxiv_map = dup_res
        else:
            doi_map, title_map = dup_res
            arxiv_map = {}
        if annotate_dup_fn is annotate_bib_duplicates:
            annotate_dup_fn(entries_for_render, doi_map, title_map, arxiv_map=arxiv_map)
        else:
            annotate_dup_fn(entries_for_render, doi_map, title_map)
        for entry_obj in entries_for_render:
            entry_obj["selected"] = entry_obj["index"] in selected_set
        used_render_pdfs = {
            entry_obj["matched_pdf_index"]
            for entry_obj in entries_for_render
            if entry_obj.get("matched_pdf_index") is not None
        }
        context["unmatched_pdfs"] = [item for item in staged_pdf_items if item.get("pdf_index") not in used_render_pdfs]
        context["matched_pdf_count"] = len(used_render_pdfs)
        context["step"] = "preview"
        context["entries"] = entries_for_render
        return render(request, "library/publications_import_bib.html", context)

    # Preview step (upload .bib/.ris or paste BibTeX/RIS text + optional PDF files)
    bibtex_text = strip_nul(request.POST.get("bibtex_text") or "").strip()
    bib_file = request.FILES.get("bib_file")
    upload_filename = ""
    if bib_file is not None:
        upload_filename = clean_upload_filename(getattr(bib_file, "name", "") or "")
        if bib_file.size > 2 * 1024 * 1024:
            if upload_filename.lower().endswith(".ris"):
                context["errors"].append("RIS 文件不能超过 2 MB。")
            else:
                context["errors"].append("BibTeX 文件不能超过 2 MB（.bib / .ris 均限制为 2 MB）。")
            return render(request, "library/publications_import_bib.html", context)
        raw_content = strip_nul(decode_bib_fn(bib_file.read())).strip()
        if raw_content:
            bibtex_text = raw_content
    context["bibtex_text"] = bibtex_text

    if not bibtex_text:
        context["errors"].append("请上传 .bib / .ris 文件或粘贴 BibTeX / RIS 内容。")
        return render(request, "library/publications_import_bib.html", context)

    pdf_files = request.FILES.getlist("pdf_files")
    if pdf_files:
        pdf_errors = _validate_bib_pdf_uploads(pdf_files)
        if pdf_errors:
            context["errors"].extend(pdf_errors)
            return render(request, "library/publications_import_bib.html", context)

    try:
        parsed_batch = prepare_bibtex_preview_entries(
            bibtex_text,
            user=request.user,
            max_entries=200,
            dup_maps_fn=build_dup_maps_fn,
            annotate_dup_fn=annotate_dup_fn,
            empty_date_value="",
            filename=upload_filename,
        )
    except ValueError as exc:
        context["errors"].append(str(exc))
        return render(request, "library/publications_import_bib.html", context)
    except Exception:
        context["errors"].append("书目内容解析失败，请检查 BibTeX 或 RIS 条目语法是否完整。")
        return render(request, "library/publications_import_bib.html", context)

    if pdf_files:
        pending_pdf_token = uuid.uuid4().hex
        pdf_signals = []
        staged_pdf_items = []
        for pdf_idx, uploaded_pdf in enumerate(pdf_files):
            clean_name = clean_upload_filename(uploaded_pdf.name)
            signals = extract_pdf_match_signals(uploaded_pdf, filename=clean_name)
            uploaded_pdf.seek(0)
            staged_path = default_storage.save(
                f"_pending_uploads/{request.user.pk}/bib_{pending_pdf_token}/{pdf_idx}.pdf",
                uploaded_pdf,
            )
            uploaded_pdf.seek(0)
            pdf_signals.append(signals)
            staged_pdf_items.append(
                {
                    "pdf_index": pdf_idx,
                    "original_name": clean_name,
                    "file_size": uploaded_pdf.size,
                    "staged_path": staged_path,
                    "doi": signals.get("raw_doi", ""),
                    "title": signals.get("title", ""),
                }
            )
        match_result = match_pdfs_to_bib_entries(parsed_batch["entries"], pdf_signals)
        entry_matches = match_result["entry_matches"]
        for entry in parsed_batch["entries"]:
            matched = entry_matches.get(entry["index"])
            entry["matched_pdf"] = matched
            entry["matched_pdf_index"] = matched["pdf_index"] if matched else None
        request.session[f"{_PENDING_BIB_PDF_PREFIX}{pending_pdf_token}"] = {
            "user_id": request.user.pk,
            "created_at": time_mod.time(),
            "items": staged_pdf_items,
        }
        context["pending_pdf_token"] = pending_pdf_token
        context["staged_pdfs"] = staged_pdf_items
        context["unmatched_pdfs"] = match_result["unmatched_pdfs"]
        context["matched_pdf_count"] = match_result["matched_count"]

    for entry in parsed_batch["entries"]:
        if not entry.get("author_role"):
            entry["author_role"] = _infer_role_for_entry(entry.get("authors", ""))
    context["step"] = "preview"
    context["entries"] = parsed_batch["entries"]
    context["failed_count"] = parsed_batch["failed_count"]
    return render(request, "library/publications_import_bib.html", context)


__all__ = [
    "parse_bibtex",
    "publications_import_bib",
]
