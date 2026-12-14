from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..permissions import is_restricted_security_role
from ..services.bib_import import (
    MATCH_PDF_MAX_BATCH,
    PdfMatchBatchError,
    attach_matched_pdfs,
    cleanup_staged_match_pdfs,
    get_has_file_zero_candidates,
    load_staged_match_pdfs,
    publication_to_match_entry,
    stage_match_pdfs_and_preview,
)
from ..services.uploads import format_size_limit
from ..services.validation import parse_ascii_int, strip_nul
from ._helpers import _call_enqueue_index_materials, _call_enqueue_processing


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def publications_match_pdfs(request):
    max_upload_size = max(1, int(getattr(settings, "MAX_UPLOAD_SIZE", 100 * 1024 * 1024)))
    is_restricted = is_restricted_security_role(request.user)
    candidates = get_has_file_zero_candidates(request.user) if not is_restricted else []
    candidate_entries = [publication_to_match_entry(mat, idx) for idx, mat in enumerate(candidates)]

    context = {
        "step": "upload",
        "is_restricted": is_restricted,
        "candidates": candidate_entries,
        "candidates_count": len(candidate_entries),
        "max_batch_files": MATCH_PDF_MAX_BATCH,
        "max_upload_size_label": format_size_limit(max_upload_size),
        "staging_token": "",
        "staged_items": [],
        "matched_count": 0,
        "unmatched_count": 0,
        "errors": [],
        "attach_result": None,
    }

    if request.method != "POST":
        return render(request, "library/publications_match_pdfs.html", context)

    if is_restricted:
        context["errors"].append("当前安全角色无权为成果挂载 PDF 附件。")
        return render(request, "library/publications_match_pdfs.html", context, status=403)

    step = strip_nul(request.POST.get("step") or "preview").strip().lower()

    if step == "confirm":
        raw_token = strip_nul(request.POST.get("staging_token") or "").strip()
        try:
            staged = load_staged_match_pdfs(request.user, raw_token)
        except PdfMatchBatchError as exc:
            context["errors"].append(exc.message)
            return render(request, "library/publications_match_pdfs.html", context, status=exc.status)

        staged_items = staged["items"]
        staged_by_idx = {int(item["pdf_index"]): item for item in staged_items}
        assignments: list[dict] = []
        parse_errors: list[str] = []
        for item in staged_items:
            pidx = int(item["pdf_index"])
            raw_mid = strip_nul(request.POST.get(f"match_pdf_{pidx}") or "").strip()
            if not raw_mid:
                item["matched_material_id"] = None
                continue
            mid = parse_ascii_int(raw_mid, min_value=1)
            if mid is None:
                parse_errors.append(f"PDF「{item['original_name']}」关联的成果 ID 无效。")
                item["matched_material_id"] = None
            else:
                item["matched_material_id"] = mid
                assignments.append({"pdf_index": pidx, "material_id": mid})

        context["step"] = "confirm"
        context["staging_token"] = staged["token"]
        context["staged_items"] = staged_items
        context["matched_count"] = sum(1 for item in staged_items if item.get("matched_material_id"))
        context["unmatched_count"] = len(staged_items) - context["matched_count"]

        if parse_errors:
            context["errors"].extend(parse_errors)
            return render(request, "library/publications_match_pdfs.html", context, status=400)

        try:
            result = attach_matched_pdfs(
                request.user,
                assignments=assignments,
                staged_items_by_idx=staged_by_idx,
                enqueue_processing_cb=_call_enqueue_processing,
                enqueue_index_cb=lambda mids, vids: _call_enqueue_index_materials(mids, version_ids=vids),
            )
        except PdfMatchBatchError as exc:
            context["errors"].append(exc.message)
            return render(request, "library/publications_match_pdfs.html", context, status=exc.status)

        if result["attached_count"] == 0 and result["conflict_count"] > 0 and result["error_count"] == 0:
            for c in result["conflicts"]:
                context["errors"].append(f"「{c['title']}」：{c['error']}")
            return render(request, "library/publications_match_pdfs.html", context, status=409)

        if result["attached_count"] == 0 and result["error_count"] > 0:
            first_status = result["errors"][0].get("status", 400)
            for err in result["errors"]:
                context["errors"].append(err["error"])
            return render(request, "library/publications_match_pdfs.html", context, status=first_status)

        cleanup_staged_match_pdfs(request.user.pk, staged["token"], staged_items)
        if result["conflict_count"] == 0 and result["error_count"] == 0:
            messages.success(request, f"已成功为 {result['attached_count']} 条成果挂载 PDF 原件并提交后台解析。")
            return redirect("publications")

        context["step"] = "done"
        context["attach_result"] = result
        for c in result["conflicts"]:
            context["errors"].append(f"「{c['title']}」：{c['error']}")
        for err in result["errors"]:
            context["errors"].append(err["error"])
        messages.warning(
            request,
            f"已挂载 {result['attached_count']} 份 PDF，另有 {result['conflict_count'] + result['error_count']} 项未挂载。",
        )
        return render(
            request,
            "library/publications_match_pdfs.html",
            context,
            status=409 if result["conflict_count"] > 0 and result["attached_count"] == 0 else 200,
        )

    # Step 1 -> Preview
    pdf_files = request.FILES.getlist("pdf_files") or request.FILES.getlist("files")
    try:
        preview = stage_match_pdfs_and_preview(request.user, pdf_files)
    except PdfMatchBatchError as exc:
        context["errors"].append(exc.message)
        return render(request, "library/publications_match_pdfs.html", context, status=exc.status)

    context["step"] = "confirm"
    context["staging_token"] = preview["staging_token"]
    context["staged_items"] = preview["staged_items"]
    context["candidates"] = preview["candidates"]
    context["candidates_count"] = len(preview["candidates"])
    context["matched_count"] = preview["matched_count"]
    context["unmatched_count"] = preview["unmatched_count"]
    return render(request, "library/publications_match_pdfs.html", context)
