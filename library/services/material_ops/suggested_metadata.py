from pathlib import Path
import re

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from ...models import Folder, Material, PublicationMetadata
from ...permissions import (
    _UNSET,
    accessible_materials,
    can_edit_material,
    can_modify_material_content,
    is_restricted_security_role,
    is_unrestricted_staff,
    locked_folder_tree_id_set,
    managed_group_id_set,
)
from ..audit import build_audit_diff
from ..bibliography import find_publication_duplicates
from ..metadata_extract import _match_journal_by_issn_or_name
from ..metadata_schemas import normalize_extra_metadata
from ..validation import parse_ascii_int, strip_nul
from ._common import _pkg_attr, normalize_tags_value, version_token_for_datetime

_KNOWN_FILENAME_EXTENSIONS = (
    ".tar.gz",
    ".tgz",
    ".pdf",
    ".docx",
    ".doc",
    ".docm",
    ".pptx",
    ".ppt",
    ".pptm",
    ".xlsx",
    ".xls",
    ".xlsm",
    ".txt",
    ".md",
    ".csv",
    ".ipynb",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".tif",
    ".tiff",
    ".svg",
    ".zip",
    ".tar",
    ".gz",
    ".rar",
    ".7z",
    ".rtf",
    ".odt",
    ".ods",
    ".odp",
    ".tex",
    ".bib",
    ".ris",
    ".json",
    ".xml",
    ".html",
    ".htm",
    ".yaml",
    ".yml",
)

_PLACEHOLDER_FILENAME_RE = re.compile(
    r"^(?:img|dsc|pxl|scan|scanned|doc|document|untitled|paper|manuscript|draft|final"
    r"|new[_ -]?doc(?:ument)?|untitled[_ -]?doc(?:ument)?|copy(?:\s+of\s+\S+)?"
    r"|file|attachment|upload|image|photo|pic|screenshot|screen[_ -]?shot|temp|tmp"
    r"|未命名|新建文档|扫描件|论文|文档|资料|附件)(?:[_ \-\(\)\[\]v]*\d+)*$",
    re.IGNORECASE,
)
_PURE_DIGITS_OR_DATE_RE = re.compile(r"^\d+(?:[_.\-/\s]\d+)*$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_HEX_HASH_RE = re.compile(r"^[0-9a-f]{12,}$", re.IGNORECASE)
_VENUE_YEAR_SUFFIX_RE = re.compile(r"\([A-Za-z0-9\u4e00-\u9fff ._/-]{2,28}\s+(?:19|20)\d{2}\)\s*$")


def _stem_without_archive_ext(filename: str) -> str:
    cleaned = strip_nul(filename or "").strip()
    if not cleaned:
        return ""
    low = cleaned.lower()
    if low.endswith(".tar.gz"):
        return cleaned[:-7]
    return Path(cleaned).stem


def title_is_filename(title: str, original_name: str = "") -> bool:
    """Return True only when a material title looks like a raw filename or placeholder stem."""
    cleaned = strip_nul(title or "").strip()
    if not cleaned:
        return True
    low = cleaned.casefold()

    if low.endswith(_KNOWN_FILENAME_EXTENSIONS):
        return True

    orig_clean = strip_nul(original_name or "").strip()
    if orig_clean and "." in orig_clean and low == orig_clean.casefold():
        return True

    if _PLACEHOLDER_FILENAME_RE.match(cleaned):
        return True
    if _PURE_DIGITS_OR_DATE_RE.match(cleaned):
        return True
    if _UUID_RE.match(cleaned) or _HEX_HASH_RE.match(cleaned):
        return True

    cjk_count = sum(1 for ch in cleaned if "\u4e00" <= ch <= "\u9fff")
    alpha_words = re.findall(r"[A-Za-z]{2,}", cleaned)
    has_venue_year = bool(_VENUE_YEAR_SUFFIX_RE.search(cleaned))

    if " " not in cleaned:
        if "_" in cleaned:
            return True
        orig_stem = _stem_without_archive_ext(orig_clean)
        if orig_stem and low == orig_stem.casefold():
            if cjk_count >= 2 and "-" not in cleaned and not re.search(r"\d+$", cleaned):
                return False
            if "-" in cleaned or re.search(r"\d", cleaned) or (cjk_count < 2 and len(cleaned) <= 16):
                return True
        if cjk_count >= 3 and "-" not in cleaned:
            return False
        if len(cleaned) <= 3 and cjk_count == 0:
            return True
        if len(alpha_words) <= 1 and cjk_count < 2:
            return True
        return False

    if has_venue_year and (len(alpha_words) >= 2 or cjk_count >= 2):
        return False
    if len(alpha_words) >= 2 or cjk_count >= 2:
        return False
    return True


def append_unique_note(existing: str, line: str, *, max_len: int = 500) -> str:
    cleaned_line = strip_nul(line).strip()
    if not cleaned_line:
        return existing
    if cleaned_line.casefold() in (existing or "").casefold():
        return existing
    combined = f"{existing}\n{cleaned_line}".strip() if existing else cleaned_line
    return combined[:max_len]


def extract_suggested_field_values(suggested: dict) -> dict[str, str]:
    if not isinstance(suggested, dict) or not suggested:
        return {}

    def _clean(val, max_len=500) -> str:
        if val is None:
            return ""
        if isinstance(val, (list, tuple)):
            val = ", ".join(str(x).strip() for x in val if str(x).strip())
        return strip_nul(str(val)).strip()[:max_len]

    out: dict[str, str] = {}
    title = _clean(suggested.get("title"), 255)
    if title:
        out["title"] = title
    author = _clean(suggested.get("author") or suggested.get("authors"), 500)
    if author:
        out["author"] = author
    doi = _clean(suggested.get("doi"), 255)
    if doi:
        out["doi"] = doi
    arxiv_id = _clean(suggested.get("arxiv_id"), 120)
    if arxiv_id:
        out["arxiv_id"] = arxiv_id
    year_raw = suggested.get("year") if suggested.get("year") is not None else suggested.get("publication_year")
    if year_raw is not None and str(year_raw).strip():
        year_int = parse_ascii_int(str(year_raw).strip(), min_value=1500, max_value=2200)
        if year_int is not None:
            out["year"] = str(year_int)
    doc_date = _clean(suggested.get("document_date") or suggested.get("creation_date"), 32)
    if doc_date and parse_date(doc_date[:10]) is not None:
        out["document_date"] = doc_date[:10]
    desc = _clean(suggested.get("description") or suggested.get("abstract"), 2000)
    if desc:
        out["description"] = desc
    keywords = _clean(suggested.get("keywords") or suggested.get("tags"), 500)
    if keywords:
        out["keywords"] = keywords
    journal_name = _clean(suggested.get("journal_name") or suggested.get("journal"), 255)
    if journal_name:
        out["journal_name"] = journal_name
    issn_raw = _clean(suggested.get("issn"), 32)
    if issn_raw:
        from ..journal_rankings import normalize_issn

        norm_issn = normalize_issn(issn_raw)
        if norm_issn:
            out["issn"] = norm_issn[:32]
    volume = _clean(suggested.get("volume"), 80)
    if volume:
        out["volume"] = volume
    issue = _clean(suggested.get("issue"), 80)
    if issue:
        out["issue"] = issue
    pages = _clean(suggested.get("pages"), 120)
    if pages:
        out["pages"] = pages
    month_raw = suggested.get("publication_month")
    if month_raw is not None and str(month_raw).strip():
        month_int = parse_ascii_int(str(month_raw).strip(), min_value=1, max_value=12)
        if month_int is not None:
            out["publication_month"] = str(month_int)
    pub_date = _clean(suggested.get("publication_date"), 32)
    if pub_date and parse_date(pub_date[:10]) is not None:
        out["publication_date"] = pub_date[:10]
    url_val = _clean(suggested.get("url"), 500)
    if url_val and url_val.lower().startswith(("http://", "https://")):
        out["url"] = url_val
    return out


def build_suggested_metadata_card(material, current_version) -> dict | None:
    if not current_version or not isinstance(getattr(current_version, "suggested_metadata", None), dict):
        return None
    values = extract_suggested_field_values(current_version.suggested_metadata)
    if not values:
        return None

    pub = getattr(material, "publication", None)
    extra = material.extra_metadata if isinstance(material.extra_metadata, dict) else {}
    source_note = str(extra.get("source_note") or "")
    orig_name = (getattr(current_version, "original_name", "") or "").strip()
    title_is_auto = title_is_filename(material.title or "", orig_name)
    is_pub_like = material.record_type == Material.RecordType.PUBLICATION or pub is not None
    current_issn = (pub.journal.issn if pub and getattr(pub, "journal_id", None) and pub.journal else "") or str(
        extra.get("issn") or ""
    )

    specs = [
        ("title", "标题", material.title or "", title_is_auto),
        (
            "author",
            "作者",
            (pub.authors if pub else "") or str(extra.get("student_name") or ""),
            not bool((pub.authors if pub else "") or extra.get("student_name")),
        ),
        (
            "doi",
            "DOI",
            (pub.doi if pub else "") or (values["doi"] if (values.get("doi") and values["doi"] in source_note) else ""),
            not bool((pub.doi if pub else "") or (values.get("doi") and values["doi"] in source_note)),
        ),
        (
            "arxiv_id",
            "arXiv ID",
            (str(extra.get("arxiv_id") or ""))
            or (values["arxiv_id"] if values.get("arxiv_id") and values["arxiv_id"] in source_note else ""),
            not bool(extra.get("arxiv_id") or (values.get("arxiv_id") and values["arxiv_id"] in source_note)),
        ),
        (
            "year",
            "年份",
            str(
                (pub.publication_year if pub and pub.publication_year else "")
                or extra.get("project_year")
                or extra.get("graduation_year")
                or (material.document_date.year if material.document_date else "")
            ),
            not bool(
                (pub and pub.publication_year)
                or extra.get("project_year")
                or extra.get("graduation_year")
                or material.document_date
            ),
        ),
        (
            "publication_month",
            "发表月份",
            str(pub.publication_month if pub and pub.publication_month else ""),
            not bool(pub and pub.publication_month),
        ),
        (
            "publication_date",
            "发表日期",
            pub.publication_date.isoformat() if pub and pub.publication_date else "",
            not bool(pub and pub.publication_date),
        ),
        (
            "journal_name",
            "期刊 / 会议",
            (pub.displayed_journal if pub else ""),
            not bool(pub and pub.displayed_journal),
        ),
        (
            "issn",
            "ISSN",
            current_issn,
            not bool((current_issn or "").strip()),
        ),
        (
            "volume",
            "卷 (Volume)",
            pub.volume if pub else "",
            not bool(pub and (pub.volume or "").strip()),
        ),
        (
            "issue",
            "期 (Issue)",
            pub.issue if pub else "",
            not bool(pub and (pub.issue or "").strip()),
        ),
        (
            "pages",
            "页码 (Pages)",
            pub.pages if pub else "",
            not bool(pub and (pub.pages or "").strip()),
        ),
        (
            "url",
            "链接 (URL)",
            pub.url if pub else "",
            not bool(pub and (pub.url or "").strip()),
        ),
        (
            "document_date",
            "资料日期",
            material.document_date.isoformat() if material.document_date else "",
            material.document_date is None and material.record_type != Material.RecordType.PUBLICATION,
        ),
        (
            "description",
            "摘要 / 说明",
            material.description or "",
            not bool((material.description or "").strip()),
        ),
        (
            "keywords",
            "关键词标签",
            material.tags or "",
            not bool((material.tags or "").strip()),
        ),
    ]

    pub_only_keys = {"publication_month", "publication_date", "journal_name", "issn", "volume", "issue", "pages", "url"}
    fields: list[dict] = []
    for key, label, current_val, is_blank in specs:
        sugg_val = values.get(key, "")
        if not sugg_val:
            continue
        if key in pub_only_keys and not is_pub_like:
            continue
        if current_val.strip().casefold() == sugg_val.strip().casefold():
            continue
        if key == "document_date" and material.record_type == Material.RecordType.PUBLICATION:
            continue
        fields.append(
            {
                "key": key,
                "label": label,
                "suggested_value": sugg_val,
                "current_value": current_val,
                "is_blank": is_blank,
                "checked_by_default": is_blank,
            }
        )

    if not fields:
        return None
    return {
        "fields": fields,
        "has_blank_targets": any(f["is_blank"] for f in fields),
    }


def material_audit_snapshot(mat) -> dict:
    groups = list(mat.groups.order_by("pk").values_list("pk", "name"))
    cols = list(mat.collections.order_by("pk").values_list("pk", "name"))
    pub = getattr(mat, "publication", None)
    snapshot = {
        "title": mat.title,
        "description": mat.description,
        "category_id": mat.category_id,
        "tags": mat.tags,
        "record_type": mat.record_type,
        "document_date": mat.document_date.isoformat() if mat.document_date else None,
        "extra_metadata": dict(mat.extra_metadata or {}),
        "group_ids": [pk for pk, _ in groups],
        "group_names": [name for _, name in groups],
        "collection_ids": [pk for pk, _ in cols],
        "collection_names": [name for _, name in cols],
    }
    if mat.record_type == Material.RecordType.PUBLICATION and pub is not None:
        snapshot["publication"] = {
            "authors": pub.authors,
            "author_role": pub.author_role,
            "corresponding_authors": pub.corresponding_authors,
            "publication_date": pub.publication_date.isoformat() if pub.publication_date else None,
            "publication_year": pub.publication_year,
            "publication_month": pub.publication_month,
            "journal_id": pub.journal_id,
            "journal_name": pub.journal_name,
            "volume": pub.volume,
            "issue": pub.issue,
            "pages": pub.pages,
            "doi": pub.doi,
            "url": pub.url,
        }
    else:
        snapshot["publication"] = None
    return snapshot


def _check_expected_token(expected_updated_at, updated_at, *, require_token: bool) -> tuple[bool, str]:
    if expected_updated_at is None or str(expected_updated_at).strip() == "":
        if require_token:
            return False, "missing"
        return True, "skipped"
    raw = str(expected_updated_at).strip()
    if updated_at is None:
        return False, "missing_timestamp"
    if raw.isdigit():
        if raw == version_token_for_datetime(updated_at):
            return True, "matched"
        return False, "mismatch"
    parsed = parse_datetime(raw)
    if parsed is None:
        return False, "invalid"
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    actual = updated_at
    if timezone.is_naive(actual):
        actual = timezone.make_aware(actual, timezone.get_current_timezone())
    if parsed == actual:
        return True, "matched"
    if abs((parsed - actual).total_seconds()) < 1e-6:
        return True, "matched"
    return False, "mismatch"


def adopt_material_suggested_metadata(
    actor,
    material_id: int,
    *,
    token=None,
    managed_ids=_UNSET,
    requested_fields: list[str] | None = None,
    selected_fields: set[str] | None = None,
    mode: str = "",
    overwrite: bool = False,
    force_overwrite: bool = False,
    skip_optimistic_lock: bool | None = None,
    confirm_duplicate: bool = False,
    expected_updated_at=None,
    require_expected_token: bool = False,
    blank_only: bool = False,
    check_duplicates: bool = True,
    mark_queue_accepted: bool = False,
    distinct_archived_error: bool = False,
    accessible_materials_fn=None,
    can_edit_material_fn=None,
    can_modify_fn=None,
    find_dups_fn=None,
    audit_callback=None,
    enqueue_index_fn=None,
) -> dict:
    """Apply suggested metadata onto a material atomically with ACL, ARCHIVED, lock, and dedup guards."""
    acc_fn = accessible_materials_fn or _pkg_attr("accessible_materials", accessible_materials)
    edit_fn = can_edit_material_fn or _pkg_attr("can_edit_material", can_edit_material)
    mod_fn = can_modify_fn or _pkg_attr("can_modify_material_content", can_modify_material_content)
    dups_fn = find_dups_fn or find_publication_duplicates

    resolved_managed_ids = managed_ids
    if resolved_managed_ids is _UNSET:
        resolved_managed_ids = (
            None if is_unrestricted_staff(actor, token=token) else (managed_group_id_set(actor, token=token) or set())
        )

    with transaction.atomic():
        raw_folder_id = (
            Material.objects.filter(pk=material_id, deleted_at__isnull=True).values_list("folder_id", flat=True).first()
        )
        if raw_folder_id:
            Folder.objects.select_for_update().filter(pk=raw_folder_id, deleted_at__isnull=True).first()
        locked = (
            Material.objects.select_for_update(of=("self",))
            .select_related(
                "folder",
                "folder__group",
                "folder__parent",
                "category",
                "publication",
                "publication__journal",
                "current_version",
            )
            .defer("current_version__extracted_text")
            .prefetch_related("groups", "collections")
            .filter(pk=material_id, deleted_at__isnull=True)
            .first()
        )
        if (
            locked is None
            or (locked.folder_id and locked.folder.deleted_at is not None)
            or not acc_fn(actor, token=token).filter(pk=locked.pk).exists()
        ):
            return {"status": "not_found", "material_id": material_id}

        if distinct_archived_error:
            if is_restricted_security_role(actor):
                return {
                    "status": "forbidden",
                    "reason": "restricted_role",
                    "material_id": material_id,
                    "title": locked.title,
                    "error": "安全角色无权修改资料。",
                }
            if not edit_fn(actor, locked, managed_group_ids=resolved_managed_ids, token=token):
                return {
                    "status": "forbidden",
                    "reason": "not_editable",
                    "material_id": material_id,
                    "title": locked.title,
                    "error": "无编辑权限或资料/目录已锁定。",
                }
            if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED and not mod_fn(
                actor, locked, managed_group_ids=resolved_managed_ids, token=token
            ):
                return {
                    "status": "forbidden",
                    "reason": "archived",
                    "material_id": material_id,
                    "title": locked.title,
                    "error": "Material is archived and locked; only managers or staff can edit.",
                }
        else:
            if is_restricted_security_role(actor) or not mod_fn(
                actor, locked, managed_group_ids=resolved_managed_ids, token=token
            ):
                return {
                    "status": "forbidden",
                    "reason": (
                        "archived" if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED else "not_editable"
                    ),
                    "material_id": material_id,
                    "title": locked.title,
                    "error": "Material is archived and locked; only managers or staff can edit."
                    if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED
                    else "You do not have permission to edit this material.",
                }

        bypass_lock = force_overwrite if skip_optimistic_lock is None else skip_optimistic_lock
        if not bypass_lock:
            matched, reason = _check_expected_token(
                expected_updated_at,
                locked.updated_at,
                require_token=require_expected_token,
            )
            if not matched:
                return {
                    "status": "concurrency_conflict",
                    "material_id": locked.pk,
                    "title": locked.title,
                    "reason": reason,
                    "expected_updated_at": "" if expected_updated_at is None else str(expected_updated_at),
                    "current_updated_at": locked.updated_at.isoformat() if locked.updated_at else None,
                    "current_version_token": version_token_for_datetime(locked.updated_at),
                    "locked": locked,
                }

        ver = locked.current_version
        raw_suggested = getattr(ver, "suggested_metadata", None) if ver is not None else None
        sugg = extract_suggested_field_values(raw_suggested or {})
        if ver is None or not isinstance(raw_suggested, dict) or not raw_suggested or not sugg:
            return {
                "status": "no_suggestions",
                "material_id": locked.pk,
                "title": locked.title,
                "adopted_fields": [],
                "expected_updated_at": version_token_for_datetime(locked.updated_at),
                "locked": locked,
            }

        card = build_suggested_metadata_card(locked, ver)
        card_fields_by_key = {f["key"]: f for f in (card["fields"] if card else [])}

        req_list = [f for f in (requested_fields or []) if f]
        if blank_only:
            if not card:
                return {
                    "status": "noop",
                    "material_id": locked.pk,
                    "title": locked.title,
                    "adopted_fields": [],
                    "expected_updated_at": version_token_for_datetime(locked.updated_at),
                    "locked": locked,
                }
            selected_keys = [f["key"] for f in card["fields"] if f["is_blank"]]
            if selected_fields is not None:
                selected_keys = [k for k in selected_keys if k in selected_fields]
            if not selected_keys:
                return {
                    "status": "noop",
                    "material_id": locked.pk,
                    "title": locked.title,
                    "adopted_fields": [],
                    "expected_updated_at": version_token_for_datetime(locked.updated_at),
                    "locked": locked,
                }
            allow_overwrite = False
        elif mode == "blank_only" or not req_list:
            selected_keys = [key for key, f in card_fields_by_key.items() if (f["is_blank"] or overwrite)]
            allow_overwrite = bool(overwrite)
        else:
            if all(key not in sugg for key in req_list):
                return {
                    "status": "invalid_fields",
                    "material_id": locked.pk,
                    "title": locked.title,
                    "available_fields": sorted(sugg.keys()),
                    "locked": locked,
                }
            selected_keys = [key for key in req_list if key in sugg]
            allow_overwrite = True

        before_map = material_audit_snapshot(locked)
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

        for key in selected_keys:
            val = sugg.get(key, "")
            if not val:
                continue
            if key == "title":
                orig_name = (getattr(ver, "original_name", "") or "").strip()
                title_is_auto = title_is_filename(locked.title or "", orig_name)
                if allow_overwrite or title_is_auto or not (locked.title or "").strip():
                    if locked.title != val[:255]:
                        locked.title = val[:255]
                        mat_update_fields.add("title")
                        adopted_fields.append("title")
            elif key == "description":
                if allow_overwrite or not (locked.description or "").strip():
                    if locked.description != val:
                        locked.description = val
                        mat_update_fields.add("description")
                        adopted_fields.append("description")
            elif key == "keywords":
                if blank_only:
                    if not (locked.tags or "").strip():
                        merged = normalize_tags_value(val)
                        if merged:
                            locked.tags = merged[:500]
                            mat_update_fields.add("tags")
                            adopted_fields.append("keywords")
                else:
                    merged = normalize_tags_value(f"{locked.tags}, {val}" if locked.tags else val)
                    if merged and merged != locked.tags:
                        locked.tags = merged[:500]
                        mat_update_fields.add("tags")
                        adopted_fields.append("keywords")
            elif key == "document_date":
                if locked.record_type != Material.RecordType.PUBLICATION:
                    parsed = parse_date(val[:10])
                    if parsed is not None and (allow_overwrite or locked.document_date is None):
                        if locked.document_date != parsed:
                            locked.document_date = parsed
                            mat_update_fields.add("document_date")
                            adopted_fields.append("document_date")
            elif key == "author":
                if locked.record_type == Material.RecordType.PUBLICATION or (blank_only and pub is not None):
                    p = _ensure_pub()
                    if allow_overwrite or not (p.authors or "").strip():
                        p.authors = val
                        pub_changed = True
                        adopted_fields.append("author")
                elif locked.record_type == Material.RecordType.THESIS:
                    if allow_overwrite or not str(extra.get("student_name") or "").strip():
                        extra["student_name"] = val[:120]
                        extra_changed = True
                        adopted_fields.append("author")
                else:
                    new_note = append_unique_note(str(extra.get("source_note") or ""), f"作者: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        adopted_fields.append("author")
            elif key == "doi":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if allow_overwrite or not (p.doi or "").strip():
                        p.doi = val[:255]
                        if not (p.url or "").strip():
                            p.url = f"https://doi.org/{val}"[:500]
                        pub_changed = True
                        adopted_fields.append("doi")
                else:
                    new_note = append_unique_note(str(extra.get("source_note") or ""), f"DOI: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        adopted_fields.append("doi")
            elif key == "arxiv_id":
                if allow_overwrite or not str(extra.get("arxiv_id") or "").strip():
                    if extra.get("arxiv_id") != val[:120]:
                        extra["arxiv_id"] = val[:120]
                        extra_changed = True
                        adopted_fields.append("arxiv_id")
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if not (p.url or "").strip():
                        p.url = f"https://arxiv.org/abs/{val}"[:500]
                        pub_changed = True
                if not mark_queue_accepted:
                    new_note = append_unique_note(str(extra.get("source_note") or ""), f"arXiv: {val}")
                    if new_note != str(extra.get("source_note") or ""):
                        extra["source_note"] = new_note
                        extra_changed = True
                        if "arxiv_id" not in adopted_fields:
                            adopted_fields.append("arxiv_id")
                if pub_changed and "arxiv_id" not in adopted_fields:
                    adopted_fields.append("arxiv_id")
            elif key == "year":
                y_int = parse_ascii_int(val, min_value=1500, max_value=2200)
                if y_int is not None:
                    if locked.record_type == Material.RecordType.PUBLICATION or (blank_only and pub is not None):
                        p = _ensure_pub()
                        if allow_overwrite or not p.publication_year:
                            p.publication_year = y_int
                            pub_changed = True
                            adopted_fields.append("year")
                    elif locked.record_type == Material.RecordType.PROJECT:
                        if allow_overwrite or not str(extra.get("project_year") or "").strip():
                            extra["project_year"] = str(y_int)
                            extra_changed = True
                            adopted_fields.append("year")
                    elif locked.record_type == Material.RecordType.THESIS:
                        if allow_overwrite or not str(extra.get("graduation_year") or "").strip():
                            extra["graduation_year"] = str(y_int)
                            extra_changed = True
                            adopted_fields.append("year")
                    else:
                        new_note = append_unique_note(str(extra.get("source_note") or ""), f"年份: {y_int}")
                        if new_note != str(extra.get("source_note") or ""):
                            extra["source_note"] = new_note
                            extra_changed = True
                            adopted_fields.append("year")
            elif key == "publication_month":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    m_int = parse_ascii_int(val, min_value=1, max_value=12)
                    if m_int is not None:
                        p = _ensure_pub()
                        if allow_overwrite or not p.publication_month:
                            p.publication_month = m_int
                            pub_changed = True
                            adopted_fields.append("publication_month")
            elif key == "publication_date":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    parsed_pd = parse_date(val[:10])
                    if parsed_pd is not None:
                        p = _ensure_pub()
                        if allow_overwrite or p.publication_date is None:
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
                    if allow_overwrite or not (p.journal_name or "").strip():
                        p.journal_name = val[:255]
                        pub_changed = True
                        adopted_fields.append("journal_name")
            elif key == "issn":
                if allow_overwrite or not str(extra.get("issn") or "").strip():
                    extra["issn"] = val[:32]
                    extra_changed = True
                    adopted_fields.append("issn")
            elif key == "volume":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if allow_overwrite or not (p.volume or "").strip():
                        p.volume = val[:80]
                        pub_changed = True
                        adopted_fields.append("volume")
            elif key == "issue":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if allow_overwrite or not (p.issue or "").strip():
                        p.issue = val[:80]
                        pub_changed = True
                        adopted_fields.append("issue")
            elif key == "pages":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if allow_overwrite or not (p.pages or "").strip():
                        p.pages = val[:120]
                        pub_changed = True
                        adopted_fields.append("pages")
            elif key == "url":
                if locked.record_type == Material.RecordType.PUBLICATION or pub is not None:
                    p = _ensure_pub()
                    if allow_overwrite or not (p.url or "").strip():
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

        if (
            check_duplicates
            and (locked.record_type == Material.RecordType.PUBLICATION or pub is not None)
            and any(k in adopted_fields for k in ("title", "doi", "arxiv_id"))
            and not (confirm_duplicate or force_overwrite)
        ):
            dup_kwargs = {
                "title": locked.title if "title" in adopted_fields else "",
                "doi": (pub.doi if pub is not None else "") if "doi" in adopted_fields else "",
                "arxiv_id": sugg.get("arxiv_id", "") if "arxiv_id" in adopted_fields else "",
                "exclude_material_id": locked.pk,
            }
            if token is not None:
                dup_kwargs["token"] = token
            dup_hits = dups_fn(actor, **dup_kwargs)
            if dup_hits:
                transaction.set_rollback(True)
                return {
                    "status": "duplicate_conflict",
                    "material_id": locked.pk,
                    "duplicates": dup_hits,
                    "locked": locked,
                }

        if extra_changed:
            cleaned_extra, _ = normalize_extra_metadata(extra, strict=False)
            locked.extra_metadata = cleaned_extra
            mat_update_fields.add("extra_metadata")

        if pub is not None and pub_changed:
            pub.save()
            if pub_created:
                locked.publication = pub

        if mark_queue_accepted and adopted_fields:
            sugg_meta = dict(ver.suggested_metadata or {})
            sugg_meta["queue_dismissed"] = True
            sugg_meta["queue_accepted_at"] = timezone.now().isoformat()
            ver.suggested_metadata = sugg_meta
            ver.save(update_fields=["suggested_metadata", "updated_at"])

        if mat_update_fields or pub_changed:
            mat_update_fields.add("updated_at")
            locked.save(update_fields=sorted(mat_update_fields))
            after_map = material_audit_snapshot(locked)
            if audit_callback is not None:
                audit_callback(locked, adopted_fields, build_audit_diff(before_map, after_map))
            if enqueue_index_fn is not None:
                vids = [locked.current_version_id] if locked.current_version_id else []
                transaction.on_commit(
                    lambda mid=locked.pk, version_ids=vids, fn=enqueue_index_fn: fn([mid], version_ids=version_ids)
                )

    return {
        "status": "adopted" if adopted_fields else "noop",
        "material_id": locked.pk,
        "title": locked.title,
        "adopted_fields": adopted_fields,
        "expected_updated_at": version_token_for_datetime(locked.updated_at),
        "locked": locked,
    }


def dismiss_material_suggested_metadata(
    actor,
    material_id: int,
    *,
    token=None,
    managed_ids=_UNSET,
    expected_updated_at=None,
    accessible_materials_fn=None,
    can_edit_material_fn=None,
    can_modify_fn=None,
    audit_callback=None,
) -> dict:
    """Dismiss a material's pending suggested metadata from the global review queue."""
    acc_fn = accessible_materials_fn or _pkg_attr("accessible_materials", accessible_materials)
    edit_fn = can_edit_material_fn or _pkg_attr("can_edit_material", can_edit_material)
    mod_fn = can_modify_fn or _pkg_attr("can_modify_material_content", can_modify_material_content)

    resolved_managed_ids = managed_ids
    if resolved_managed_ids is _UNSET:
        resolved_managed_ids = (
            None if is_unrestricted_staff(actor, token=token) else (managed_group_id_set(actor, token=token) or set())
        )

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
            or not acc_fn(actor, token=token).filter(pk=locked.pk).exists()
        ):
            return {"status": "not_found", "material_id": material_id}

        if is_restricted_security_role(actor):
            return {
                "status": "forbidden",
                "reason": "restricted_role",
                "material_id": material_id,
                "title": locked.title,
                "error": "安全角色无权操作。",
            }

        if not edit_fn(actor, locked, managed_group_ids=resolved_managed_ids, token=token):
            return {
                "status": "forbidden",
                "reason": "not_editable",
                "material_id": material_id,
                "title": locked.title,
                "error": "无编辑权限或资料/目录已锁定。",
            }

        if locked.lifecycle_status == Material.LifecycleStatus.ARCHIVED and not mod_fn(
            actor, locked, managed_group_ids=resolved_managed_ids, token=token
        ):
            return {
                "status": "forbidden",
                "reason": "archived",
                "material_id": material_id,
                "title": locked.title,
                "error": "Material is archived and locked; only managers or staff can edit.",
            }

        matched, reason = _check_expected_token(expected_updated_at, locked.updated_at, require_token=False)
        if not matched:
            return {
                "status": "concurrency_conflict",
                "material_id": locked.pk,
                "title": locked.title,
                "reason": reason,
                "expected_updated_at": "" if expected_updated_at is None else str(expected_updated_at),
                "current_updated_at": locked.updated_at.isoformat() if locked.updated_at else None,
                "current_version_token": version_token_for_datetime(locked.updated_at),
                "locked": locked,
            }

        ver = locked.current_version
        if ver is None or not isinstance(ver.suggested_metadata, dict) or not ver.suggested_metadata:
            return {
                "status": "noop",
                "material_id": locked.pk,
                "title": locked.title,
                "adopted_fields": [],
                "locked": locked,
            }

        sugg_meta = dict(ver.suggested_metadata or {})
        if not sugg_meta.get("queue_dismissed"):
            sugg_meta["queue_dismissed"] = True
            sugg_meta["dismissed_by"] = actor.pk
            sugg_meta["dismissed_at"] = timezone.now().isoformat()
            ver.suggested_metadata = sugg_meta
            ver.save(update_fields=["suggested_metadata", "updated_at"])
            if audit_callback is not None:
                audit_callback(locked, ver)

        return {
            "status": "dismissed",
            "material_id": locked.pk,
            "title": locked.title,
            "adopted_fields": [],
            "expected_updated_at": version_token_for_datetime(locked.updated_at),
            "locked": locked,
        }


def collect_suggested_metadata_queue_entries(
    user,
    *,
    token=None,
    group_filter: str = "",
    group_id: int | None = None,
    query_text: str = "",
    managed_ids=_UNSET,
    accessible_materials_fn=None,
    can_edit_material_fn=None,
    can_modify_fn=None,
    batch_size: int = 250,
) -> list[dict]:
    """Collect pending suggested-metadata review queue entries using DB-level dismissed exclusion and sliced batches."""
    acc_fn = accessible_materials_fn or _pkg_attr("accessible_materials", accessible_materials)
    edit_fn = can_edit_material_fn or _pkg_attr("can_edit_material", can_edit_material)
    mod_fn = can_modify_fn or _pkg_attr("can_modify_material_content", can_modify_material_content)

    resolved_managed_ids = managed_ids
    if resolved_managed_ids is _UNSET:
        resolved_managed_ids = (
            None if is_unrestricted_staff(user, token=token) else (managed_group_id_set(user, token=token) or set())
        )

    qs = (
        acc_fn(user, token=token)
        .filter(deleted_at__isnull=True, current_version__isnull=False)
        .exclude(current_version__suggested_metadata={})
        .exclude(current_version__suggested_metadata__isnull=True)
        .exclude(
            current_version__suggested_metadata__has_key="queue_dismissed",
            current_version__suggested_metadata__queue_dismissed=True,
        )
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
    if group_id is not None:
        qs = qs.filter(groups__id=group_id).distinct()
    elif group_filter:
        gid = parse_ascii_int(group_filter)
        if gid is not None:
            qs = qs.filter(groups__id=gid).distinct()
        else:
            qs = qs.filter(groups__name__iexact=group_filter).distinct()
    if query_text:
        qs = qs.filter(Q(title__icontains=query_text) | Q(publication__authors__icontains=query_text))

    entries: list[dict] = []
    step = max(1, int(batch_size or 250))
    offset = 0
    while True:
        batch = list(qs[offset : offset + step])
        if not batch:
            break
        batch_folders = []
        for mat in batch:
            if mat.folder_id and mat.folder is not None and not mat.is_locked:
                batch_folders.append(mat.folder)
                f_cache = getattr(getattr(mat.folder, "_state", None), "fields_cache", None)
                if isinstance(f_cache, dict) and f_cache.get("parent") is not None:
                    batch_folders.append(f_cache["parent"])
        locked_folder_ids = locked_folder_tree_id_set(batch_folders) if batch_folders else set()
        for mat in batch:
            ver = mat.current_version
            sugg_raw = getattr(ver, "suggested_metadata", None)
            if not isinstance(sugg_raw, dict) or not sugg_raw or sugg_raw.get("queue_dismissed"):
                continue
            if not edit_fn(user, mat, managed_group_ids=resolved_managed_ids, token=token):
                continue
            card = build_suggested_metadata_card(mat, ver)
            if not card or not card.get("fields"):
                continue
            blank_fields = [f for f in card["fields"] if f["is_blank"]]
            existing_fields = [f for f in card["fields"] if not f["is_blank"]]
            if not blank_fields:
                continue
            is_pub_or_thesis = (
                mat.record_type in {Material.RecordType.PUBLICATION, Material.RecordType.THESIS}
                or getattr(mat, "publication", None) is not None
            )
            if not is_pub_or_thesis and {f["key"] for f in blank_fields} <= {"author"}:
                continue
            is_archived = mat.lifecycle_status == Material.LifecycleStatus.ARCHIVED
            is_locked = (
                bool(mat.is_locked)
                or (mat.folder_id in locked_folder_ids)
                or (is_archived and not mod_fn(user, mat, managed_group_ids=resolved_managed_ids, token=token))
            )
            entries.append(
                {
                    "material": mat,
                    "version": ver,
                    "blank_fields": blank_fields,
                    "existing_fields": existing_fields,
                    "expected_updated_at": version_token_for_datetime(mat.updated_at),
                    "is_locked": is_locked,
                    "source_label": str(sugg_raw.get("enriched_source") or sugg_raw.get("source") or "提取"),
                }
            )
        if len(batch) < step:
            break
        offset += step
    return entries


__all__ = [
    "adopt_material_suggested_metadata",
    "append_unique_note",
    "build_suggested_metadata_card",
    "collect_suggested_metadata_queue_entries",
    "dismiss_material_suggested_metadata",
    "extract_suggested_field_values",
    "material_audit_snapshot",
    "title_is_filename",
]
