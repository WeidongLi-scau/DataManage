import json

from ...permissions import is_restricted_security_role
from ...services.audit import audit_agent_api
from ...services.bib_import import (
    PdfMatchBatchError,
    attach_matched_pdfs,
    cleanup_staged_match_pdfs,
    extract_pdf_match_signals,
    get_has_file_zero_candidates,
    load_staged_match_pdfs,
    match_pdfs_to_bib_entries,
    publication_to_match_entry,
    stage_match_pdfs_and_preview,
    validate_pdf_upload_batch,
)
from ...services.uploads import clean_upload_filename
from ...services.validation import parse_ascii_int, strip_nul
from ...views._helpers import _call_enqueue_index_materials, _call_enqueue_processing
from ..auth import (
    agent_method_dispatch,
    api_error,
    api_json_response,
    parse_bool_value,
    parse_json_body,
    parse_multipart_request,
)


def _parse_matches_override(raw_matches) -> tuple[list[dict] | None, object]:
    if raw_matches is None or raw_matches == "":
        return None, None
    parsed = raw_matches
    if isinstance(raw_matches, str):
        try:
            parsed = json.loads(raw_matches)
        except json.JSONDecodeError:
            return None, api_error(
                "VALIDATION_ERROR",
                "matches must be valid JSON.",
                details={"field": "matches"},
            )
    assignments: list[dict] = []
    if isinstance(parsed, dict):
        for raw_pdf_idx, raw_mat_id in parsed.items():
            pidx = parse_ascii_int(raw_pdf_idx, min_value=0, max_value=49)
            if raw_mat_id in (None, ""):
                continue
            mid = parse_ascii_int(raw_mat_id, min_value=1)
            if pidx is None or mid is None:
                return None, api_error(
                    "VALIDATION_ERROR",
                    "Invalid pdf_index or material_id in matches.",
                    details={"field": "matches"},
                )
            assignments.append({"pdf_index": pidx, "material_id": mid})
        return assignments, None
    if isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                return None, api_error(
                    "VALIDATION_ERROR",
                    "Each item in matches must be an object.",
                    details={"field": "matches"},
                )
            raw_mid = item.get("material_id")
            if raw_mid in (None, ""):
                continue
            pidx = parse_ascii_int(item.get("pdf_index"), min_value=0, max_value=49)
            mid = parse_ascii_int(raw_mid, min_value=1)
            if pidx is None or mid is None:
                return None, api_error(
                    "VALIDATION_ERROR",
                    "Invalid pdf_index or material_id in matches.",
                    details={"field": "matches"},
                )
            assignments.append({"pdf_index": pidx, "material_id": mid})
        return assignments, None
    return None, api_error(
        "VALIDATION_ERROR",
        "matches must be a JSON array or object mapping pdf_index to material_id.",
        details={"field": "matches"},
    )


def _publications_match_pdfs_view(request):
    user = request.agent_user
    token = request.agent_token

    if is_restricted_security_role(user):
        return api_error("PERMISSION_DENIED", "Security roles cannot attach PDFs to publications.", status=403)

    content_type = (request.content_type or "").split(";")[0].strip().lower()
    pdf_files: list = []
    raw_staging_token = ""
    raw_matches = None
    dry_run = False

    if content_type.startswith("multipart/"):
        post_data, files_data, err = parse_multipart_request(request)
        if err is not None:
            return err
        pdf_files = [
            *files_data.getlist("files"),
            *files_data.getlist("pdf_files"),
            *files_data.getlist("pdf_file"),
        ]
        raw_staging_token = strip_nul(post_data.get("staging_token") or "").strip()
        raw_matches = post_data.get("matches")
        if "dry_run" in post_data:
            dry_run_val, err = parse_bool_value(post_data.get("dry_run"), field_name="dry_run", default=False)
            if err is not None:
                return err
            dry_run = bool(dry_run_val)
    else:
        payload, err = parse_json_body(request, required=True)
        if err is not None:
            return err
        raw_staging_token = strip_nul(str(payload.get("staging_token") or "")).strip()
        raw_matches = payload.get("matches")
        dry_run_val, err = parse_bool_value(payload.get("dry_run"), field_name="dry_run", default=False)
        if err is not None:
            return err
        dry_run = bool(dry_run_val)

    matches_override, err = _parse_matches_override(raw_matches)
    if err is not None:
        return err

    if pdf_files and raw_staging_token:
        return api_error(
            "VALIDATION_ERROR",
            "Provide either uploaded files or staging_token, not both.",
            details={"field": "staging_token"},
        )

    if not pdf_files and not raw_staging_token:
        return api_error(
            "VALIDATION_ERROR",
            "Provide PDF files (files/pdf_files) or a staging_token.",
            details={"field": "files"},
        )

    def _audit_attach(material_obj, details_dict):
        audit_agent_api(request, "publication.attach_pdf", material_obj, details=details_dict)

    if raw_staging_token:
        try:
            staged = load_staged_match_pdfs(user, raw_staging_token)
        except PdfMatchBatchError as exc:
            return api_error(exc.code, exc.message, status=exc.status, details=exc.details)

        staged_items = staged["items"]
        staged_by_idx = {int(item["pdf_index"]): item for item in staged_items}
        if matches_override is not None:
            assignments = matches_override
        else:
            assignments = [
                {"pdf_index": int(item["pdf_index"]), "material_id": int(item["matched_material_id"])}
                for item in staged_items
                if item.get("matched_material_id")
            ]

        if dry_run:
            return api_json_response(
                {
                    "ok": True,
                    "dry_run": True,
                    "staging_token": staged["token"],
                    "matches": [
                        {
                            "pdf_index": item["pdf_index"],
                            "original_name": item["original_name"],
                            "doi": item.get("doi", ""),
                            "arxiv_id": item.get("arxiv_id", ""),
                            "title": item.get("title", ""),
                            "material_id": item.get("matched_material_id"),
                            "material_title": item.get("matched_material_title", ""),
                            "method": item.get("match_method", ""),
                            "score": item.get("match_score"),
                        }
                        for item in staged_items
                    ],
                    "matched_count": sum(1 for item in staged_items if item.get("matched_material_id")),
                    "unmatched_count": sum(1 for item in staged_items if not item.get("matched_material_id")),
                }
            )

        try:
            result = attach_matched_pdfs(
                user,
                assignments=assignments,
                staged_items_by_idx=staged_by_idx,
                token=token,
                audit_cb=_audit_attach,
                enqueue_processing_cb=_call_enqueue_processing,
                enqueue_index_cb=lambda mids, vids: _call_enqueue_index_materials(mids, version_ids=vids),
            )
        except PdfMatchBatchError as exc:
            return api_error(exc.code, exc.message, status=exc.status, details=exc.details)

        if result["attached_count"] == 0 and result["conflict_count"] > 0 and result["error_count"] == 0:
            return api_error(
                "CONFLICT",
                result["conflicts"][0]["error"],
                status=409,
                details={"conflicts": result["conflicts"]},
            )
        if result["attached_count"] == 0 and result["error_count"] > 0:
            first_err = result["errors"][0]
            return api_error(
                first_err["code"],
                first_err["error"],
                status=first_err["status"],
                details={"errors": result["errors"]},
            )

        cleanup_staged_match_pdfs(user.pk, staged["token"], staged_items)
        return api_json_response({"ok": True, "dry_run": False, **result})

    # Direct multipart upload (dry_run=true stages and previews; dry_run=false attaches directly)
    if dry_run:
        try:
            preview = stage_match_pdfs_and_preview(user, pdf_files, token=token)
        except PdfMatchBatchError as exc:
            return api_error(exc.code, exc.message, status=exc.status, details=exc.details)
        return api_json_response(
            {
                "ok": True,
                "dry_run": True,
                "staging_token": preview["staging_token"],
                "candidates_count": len(preview["candidates"]),
                "matched_count": preview["matched_count"],
                "unmatched_count": preview["unmatched_count"],
                "matches": [
                    {
                        "pdf_index": item["pdf_index"],
                        "original_name": item["original_name"],
                        "doi": item.get("doi", ""),
                        "arxiv_id": item.get("arxiv_id", ""),
                        "title": item.get("title", ""),
                        "material_id": item.get("matched_material_id"),
                        "material_title": item.get("matched_material_title", ""),
                        "method": item.get("match_method", ""),
                        "score": item.get("match_score"),
                    }
                    for item in preview["staged_items"]
                ],
            }
        )

    try:
        validate_pdf_upload_batch(pdf_files)
    except PdfMatchBatchError as exc:
        return api_error(exc.code, exc.message, status=exc.status, details=exc.details)

    files_by_idx = {idx: f for idx, f in enumerate(pdf_files)}
    if matches_override is not None:
        assignments = matches_override
    else:
        candidates = get_has_file_zero_candidates(user, token=token)
        entries = [publication_to_match_entry(mat, idx) for idx, mat in enumerate(candidates)]
        pdf_signals = [
            extract_pdf_match_signals(f, filename=clean_upload_filename(getattr(f, "name", ""))) for f in pdf_files
        ]
        match_res = match_pdfs_to_bib_entries(entries, pdf_signals, title_threshold=0.85)
        assignments = [
            {"pdf_index": info["pdf_index"], "material_id": entries[entry_idx]["material_id"]}
            for entry_idx, info in match_res["entry_matches"].items()
        ]
        if not assignments:
            return api_error(
                "VALIDATION_ERROR",
                "No uploaded PDF matched any editable has_file=0 publication; pass explicit matches or use dry_run=true.",
                status=400,
                details={"matched_count": 0, "candidates_count": len(entries)},
            )

    try:
        result = attach_matched_pdfs(
            user,
            assignments=assignments,
            uploaded_files_by_idx=files_by_idx,
            token=token,
            audit_cb=_audit_attach,
            enqueue_processing_cb=_call_enqueue_processing,
            enqueue_index_cb=lambda mids, vids: _call_enqueue_index_materials(mids, version_ids=vids),
        )
    except PdfMatchBatchError as exc:
        return api_error(exc.code, exc.message, status=exc.status, details=exc.details)

    if result["attached_count"] == 0 and result["conflict_count"] > 0 and result["error_count"] == 0:
        return api_error(
            "CONFLICT",
            result["conflicts"][0]["error"],
            status=409,
            details={"conflicts": result["conflicts"]},
        )
    if result["attached_count"] == 0 and result["error_count"] > 0:
        first_err = result["errors"][0]
        return api_error(
            first_err["code"],
            first_err["error"],
            status=first_err["status"],
            details={"errors": result["errors"]},
        )

    return api_json_response({"ok": True, "dry_run": False, **result})


publications_match_pdfs = agent_method_dispatch({"POST": ("write", _publications_match_pdfs_view)})
