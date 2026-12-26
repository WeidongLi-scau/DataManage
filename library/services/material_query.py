from collections import Counter
from datetime import date, datetime, time, timedelta
import re
import unicodedata

from django.db.models import BigIntegerField, Case, CharField, Count, Exists, F, OrderBy, OuterRef, Q, Value, When
from django.db.models.functions import Lower
from django.utils import timezone

from ..models import ArchiveGroup, Folder, GroupMembership, Material, MaterialVersion, StarredMaterial
from ..permissions import _UNSET, accessible_groups, accessible_materials, manageable_material_ids, managed_group_id_set
from ..templatetags.library_extras import can_preview_version, split_tags
from .bibliography import (
    AUTHOR_ROLE_FILTER_VALUES,
    build_author_filter_q,
    build_author_role_filter_q,
    build_journal_filter_q,
    matched_journals_for_query,
    publication_matches_author,
    publication_matches_author_role,
    publication_matches_journal,
)
from .folders import build_folder_path_map, descendants, folder_path
from .metadata_schemas import (
    CONTEXTUAL_FACET_KEYS,
    contextual_facet_spec,
    extract_effective_years,
    material_matches_year,
)
from .search import (
    build_search_snippet,
    fetch_extracted_text_windows,
    needs_extracted_text_for_snippet,
)
from .validation import parse_ascii_int as _parse_ascii_int
from .validation import strip_nul

SAFE_EXTENSION_RE = re.compile(r"[a-z0-9][a-z0-9._+-]{0,19}")
_TAG_REGEX_META_RE = re.compile(r"([.^$*+?{}\[\]()|\\])")
VALID_MATERIAL_STATUS_FILTERS = frozenset({*MaterialVersion.Status.values, "none"})
VALID_LIFECYCLE_STATUS_FILTERS = frozenset(Material.LifecycleStatus.values)
MATERIAL_SORT_KEYS = frozenset(
    {
        "relevance",
        "-created_at",
        "created_at",
        "-updated_at",
        "updated_at",
        "-document_date",
        "document_date",
        "title",
        "-title",
        "original_name",
        "-original_name",
        "file_size",
        "-file_size",
    }
)
PUBLICATION_SORT_KEYS = frozenset({"-year", "year", "-created_at", "title"})
PUBLICATION_SORT_CHOICES = (
    ("-year", "按发表年份降序"),
    ("year", "按发表年份升序"),
    ("-created_at", "按入库时间降序"),
    ("title", "按标题 A–Z"),
)
CAS_UNCLASSIFIED_SENTINEL = "unclassified"
CCF_UNCLASSIFIED_SENTINEL = "unclassified"
AUTHOR_ROLE_UNSPECIFIED_SENTINEL = "unspecified"

CAS_PARTITION_CHOICES: tuple[tuple[str, str], ...] = (
    ("1区", "1区 (Q1)"),
    ("2区", "2区 (Q2)"),
    ("3区", "3区 (Q3)"),
    ("4区", "4区 (Q4)"),
)
CAS_PARTITION_FILTER_CHOICES: tuple[tuple[str, str], ...] = (
    *CAS_PARTITION_CHOICES,
    (CAS_UNCLASSIFIED_SENTINEL, "未分区"),
)
_ZH_CAS_NUM_MAP = str.maketrans({"一": "1", "二": "2", "三": "3", "四": "4"})
_CAS_CANONICAL_STORED_VARIANTS: dict[str, tuple[str, ...]] = {
    "1区": (
        "1区",
        "Q1",
        "1区 Top",
        "1区Top",
        "1区 TOP",
        "1区-Top",
        "1区/Top",
        "中科院1区",
        "中科院1区 Top",
        "中科院1区Top",
        "一区",
        "一区 Top",
        "一区Top",
        "CAS1",
        "CAS 1",
        "T1",
        "1",
        "Top",
        "TOP",
    ),
    "2区": ("2区", "Q2", "2区 Top", "2区Top", "中科院2区", "二区", "CAS2", "CAS 2", "T2", "2"),
    "3区": ("3区", "Q3", "3区 Top", "3区Top", "中科院3区", "三区", "CAS3", "CAS 3", "T3", "3"),
    "4区": ("4区", "Q4", "4区 Top", "4区Top", "中科院4区", "四区", "CAS4", "CAS 4", "T4", "4"),
}
CCF_RANK_CHOICES: tuple[tuple[str, str], ...] = (
    ("A", "CCF A"),
    ("B", "CCF B"),
    ("C", "CCF C"),
)
CCF_RANK_FILTER_CHOICES: tuple[tuple[str, str], ...] = (
    *CCF_RANK_CHOICES,
    (CCF_UNCLASSIFIED_SENTINEL, "未评级"),
)
VALID_CCF_RANKS = frozenset({"A", "B", "C"})


class PublicationFilterValidationError(ValueError):
    def __init__(self, field: str, message: str):
        self.field = field
        self.message = message
        super().__init__(message)


class PublicationGroupNotFoundError(LookupError):
    def __init__(self, group_id=None):
        self.group_id = group_id
        super().__init__("Project group not found.")


def parse_cas_partition_input(raw: str | None, *, allow_bare_top: bool = False) -> tuple[str, bool]:
    cleaned = " ".join(unicodedata.normalize("NFKC", strip_nul(str(raw or ""))).split()).strip()
    if not cleaned:
        return "", False
    compact = re.sub(r"[\s\-_/·()（）]+", "", cleaned).translate(_ZH_CAS_NUM_MAP).casefold()
    if compact in {"top", "中科院top", "castop"}:
        if not allow_bare_top:
            raise ValueError("请填写具体中科院分区（如 1区 或 1区 Top），不能仅填写 Top")
        return "1区", True
    if compact in {"t1", "t2", "t3", "t4"}:
        return f"{compact[1]}区", True
    is_top = False
    if "top" in compact:
        is_top = True
        compact = compact.replace("top", "")
    if compact.startswith("中科院"):
        compact = compact[3:]
    elif compact.startswith("cas"):
        compact = compact[3:]
    match = re.fullmatch(r"(?:q?([1-4])|([1-4])区)", compact)
    if match:
        digit = match.group(1) or match.group(2)
        return f"{digit}区", is_top
    raise ValueError(f"无效的中科院分区：{cleaned!r}（支持 1区、1区 Top、2区、3区、4区 或 Q1–Q4）")


def normalize_cas_partition(raw_val, *, allow_unclassified: bool = False) -> tuple[str, tuple[str, ...]]:
    cleaned = " ".join(unicodedata.normalize("NFKC", strip_nul(str(raw_val or ""))).split()).strip()
    if not cleaned:
        return "", ()
    if allow_unclassified and cleaned.casefold() in {CAS_UNCLASSIFIED_SENTINEL, "未分区", "none"}:
        return CAS_UNCLASSIFIED_SENTINEL, (CAS_UNCLASSIFIED_SENTINEL,)
    try:
        canonical, _ = parse_cas_partition_input(cleaned, allow_bare_top=True)
    except ValueError as exc:
        raise PublicationFilterValidationError(
            "cas_partition",
            f"Invalid cas_partition filter: {cleaned!r} (expected 1区..4区 or Q1..Q4).",
        ) from exc
    return canonical, _CAS_CANONICAL_STORED_VARIANTS[canonical]


def cas_partition_bucket(raw_val) -> str:
    cleaned = " ".join(unicodedata.normalize("NFKC", strip_nul(str(raw_val or ""))).split()).strip()
    if not cleaned:
        return ""
    try:
        canonical, _ = parse_cas_partition_input(cleaned, allow_bare_top=True)
        return canonical
    except ValueError:
        return cleaned


def normalize_ccf_rank(raw_val, *, allow_unclassified: bool = False) -> str:
    cleaned = " ".join(unicodedata.normalize("NFKC", strip_nul(str(raw_val or ""))).split()).strip()
    if not cleaned:
        return ""
    if allow_unclassified and cleaned.casefold() in {CCF_UNCLASSIFIED_SENTINEL, "未评级", "none"}:
        return CCF_UNCLASSIFIED_SENTINEL
    compact = re.sub(r"[\s\-_]+", "", cleaned).upper()
    if compact.startswith("CCF"):
        compact = compact[3:]
    if compact not in VALID_CCF_RANKS:
        raise PublicationFilterValidationError(
            "ccf_rank",
            f"Invalid ccf_rank filter: {cleaned!r} (expected A, B, or C).",
        )
    return compact


def parse_year_bound(raw_val, *, field_name: str = "year_from") -> int | None:
    if raw_val is None:
        return None
    if isinstance(raw_val, int) and not isinstance(raw_val, bool):
        if 1900 <= raw_val <= 2100:
            return raw_val
        raise PublicationFilterValidationError(
            field_name,
            f"Invalid {field_name} parameter (expected integer between 1900 and 2100).",
        )
    cleaned = strip_nul(str(raw_val)).strip()
    if not cleaned:
        return None
    parsed = _parse_ascii_int(cleaned, min_value=1900, max_value=2100)
    if parsed is None or len(cleaned) != 4:
        raise PublicationFilterValidationError(
            field_name,
            f"Invalid {field_name} parameter (expected 4-digit integer between 1900 and 2100).",
        )
    return parsed


def validate_year_range(year_from: int | None, year_to: int | None) -> tuple[int | None, int | None]:
    if year_from is not None and year_to is not None and year_from > year_to:
        raise PublicationFilterValidationError(
            "year_from",
            "year_from cannot be greater than year_to.",
        )
    return year_from, year_to


def parse_optional_bool_param(raw_val) -> bool | None:
    if isinstance(raw_val, bool):
        return raw_val
    if raw_val is None:
        return None
    lowered = strip_nul(str(raw_val)).strip().lower()
    if not lowered:
        return None
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def parse_tag_filter_values(raw_values) -> list[str]:
    if raw_values is None:
        return []
    if isinstance(raw_values, str):
        values = [raw_values]
    else:
        values = list(raw_values)
    parsed: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if raw is None:
            continue
        for tag in split_tags(strip_nul(str(raw))):
            key = tag.casefold()
            if key and key not in seen:
                seen.add(key)
                parsed.append(key)
    return parsed


def resolve_folder_filter_ids(
    folder_pk: int | None,
    folders_iterable=None,
    *,
    recursive: bool = True,
) -> set[int] | None:
    if folder_pk is None:
        return None
    if not recursive:
        return {folder_pk}
    if folders_iterable is not None:
        children_map: dict[int | None, list[int]] = {}
        known_ids: set[int] = set()
        for folder in folders_iterable:
            known_ids.add(folder.pk)
            children_map.setdefault(folder.parent_id, []).append(folder.pk)
        if folder_pk not in known_ids:
            return {folder_pk}
        result: set[int] = set()
        pending = [folder_pk]
        while pending:
            pk = pending.pop()
            if pk in result:
                continue
            result.add(pk)
            pending.extend(children_map.get(pk, []))
        return result
    folder_obj = Folder.objects.filter(pk=folder_pk, deleted_at__isnull=True).first()
    if folder_obj is None:
        return {folder_pk}
    return descendants(folder_obj)


class PagedSearchPaginator:
    """Lightweight paginator backed by a remote Meilisearch total_hits count."""

    def __init__(self, total_hits: int, per_page: int):
        self.count = max(0, int(total_hits or 0))
        self.per_page = max(1, int(per_page))
        self.num_pages = max(1, (self.count + self.per_page - 1) // self.per_page)

    def get_elided_page_range(self, number=1, *, on_each_side=3, on_ends=2):
        from django.core.paginator import Paginator as DjangoPaginator

        dummy = DjangoPaginator(range(self.count), self.per_page)
        return dummy.get_elided_page_range(number, on_each_side=on_each_side, on_ends=on_ends)


class PagedSearchPage:
    """Minimal Django Page-compatible object for template pagination controls."""

    def __init__(self, object_list: list, number: int, paginator: PagedSearchPaginator):
        self.object_list = object_list
        self.number = max(1, min(int(number), paginator.num_pages))
        self.paginator = paginator

    def __iter__(self):
        return iter(self.object_list)

    def __len__(self):
        return len(self.object_list)

    def __getitem__(self, index):
        return self.object_list[index]

    def has_other_pages(self):
        return self.paginator.num_pages > 1

    def has_previous(self):
        return self.number > 1

    def has_next(self):
        return self.number < self.paginator.num_pages

    def previous_page_number(self):
        return max(1, self.number - 1)

    def next_page_number(self):
        return min(self.paginator.num_pages, self.number + 1)

    def start_index(self):
        if not self.paginator.count:
            return 0
        return (self.number - 1) * self.paginator.per_page + 1

    def end_index(self):
        if not self.paginator.count:
            return 0
        return min(self.paginator.count, self.number * self.paginator.per_page)


def local_date_range_bounds(start_date=None, end_date=None):
    start_dt = timezone.make_aware(datetime.combine(start_date, time.min)) if start_date is not None else None
    end_dt_exclusive = (
        timezone.make_aware(datetime.combine(end_date + timedelta(days=1), time.min)) if end_date is not None else None
    )
    return start_dt, end_dt_exclusive


def year_date_bounds(year: int) -> tuple[date, date]:
    return date(year, 1, 1), date(year + 1, 1, 1)


def effective_document_date(item):
    if item.record_type == Material.RecordType.PUBLICATION:
        if hasattr(item, "publication"):
            return item.publication.publication_date
        return None
    return item.document_date


def map_sort_to_meili(sort_key: str, *, has_query: bool = False):
    if sort_key == "-created_at":
        return ["uploaded_at:desc"]
    if sort_key == "created_at":
        return ["uploaded_at:asc"]
    if sort_key == "-updated_at":
        return ["updated_at:desc"]
    if sort_key == "updated_at":
        return ["updated_at:asc"]
    if sort_key == "-document_date":
        return ["document_date:desc", "uploaded_at:desc"]
    if sort_key == "document_date":
        return ["document_date:asc", "uploaded_at:desc"]
    if sort_key == "title":
        return ["title:asc"]
    if sort_key == "-title":
        return ["title:desc"]
    if sort_key == "original_name":
        return ["original_name_sort:asc", "uploaded_at:desc"]
    if sort_key == "-original_name":
        return ["original_name_sort:desc", "uploaded_at:desc"]
    if sort_key == "file_size":
        return ["file_size:asc", "uploaded_at:desc"]
    if sort_key == "-file_size":
        return ["file_size:desc", "uploaded_at:desc"]
    if sort_key == "" and has_query:
        return None
    return None


def _escape_meili_filter_value(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"')


def build_meili_material_filters(
    *,
    folder_ids=None,
    raw_ext: str = "",
    category_pk: int | None = None,
    group_pk: int | None = None,
    uploader_pk: int | None = None,
    uploaded_after=None,
    uploaded_before=None,
    collection_pk: int | None = None,
    record_type: str = "",
    document_after=None,
    document_before=None,
    year_int: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    author_role_filter: str = "",
    cas_partition: str = "",
    ccf_rank: str = "",
    has_file: bool | None = None,
    status_filter: str = "",
    tag_filters: list[str] | tuple[str, ...] = (),
    lifecycle_status: str = "",
    legal_status: str = "",
    project_stage: str = "",
    degree_level: str = "",
    semester: str = "",
) -> list[str]:
    meili_filters = []
    if folder_ids:
        meili_filters.append(f"folder_id IN [{','.join(str(fid) for fid in sorted(folder_ids))}]")
    if raw_ext and SAFE_EXTENSION_RE.fullmatch(raw_ext):
        meili_filters.append(f'extension = ".{raw_ext}"')
    if category_pk is not None:
        meili_filters.append(f"category_id = {category_pk}")
    if group_pk is not None:
        meili_filters.append(f"group_ids = {group_pk}")
    if uploader_pk is not None:
        meili_filters.append(f"uploaded_by_id = {uploader_pk}")
    if uploaded_after:
        start_ts = int(timezone.make_aware(datetime.combine(uploaded_after, time.min)).timestamp())
        meili_filters.append(f"uploaded_at >= {start_ts}")
    if uploaded_before:
        end_ts = int(timezone.make_aware(datetime.combine(uploaded_before, time.max)).timestamp())
        meili_filters.append(f"uploaded_at <= {end_ts}")
    if collection_pk is not None:
        meili_filters.append(f"collection_ids = {collection_pk}")
    if record_type:
        meili_filters.append(f'record_type = "{_escape_meili_filter_value(record_type)}"')
    if document_after:
        meili_filters.append(f'document_date >= "{document_after.isoformat()}"')
    if document_before:
        meili_filters.append(f'document_date <= "{document_before.isoformat()}"')
    if year_int is not None:
        meili_filters.append(f"effective_years = {year_int}")
    if year_from is not None:
        meili_filters.append(f"effective_year >= {int(year_from)}")
    if year_to is not None:
        meili_filters.append(f"effective_year <= {int(year_to)}")
    if author_role_filter:
        meili_filters.append(f'record_type = "{Material.RecordType.PUBLICATION}"')
        if author_role_filter == AUTHOR_ROLE_UNSPECIFIED_SENTINEL:
            meili_filters.append('author_role = ""')
        else:
            role_values = ", ".join(f'"{r}"' for r in AUTHOR_ROLE_FILTER_VALUES[author_role_filter])
            meili_filters.append(f"author_role IN [{role_values}]")
    if cas_partition:
        cas_canon, cas_variants = normalize_cas_partition(cas_partition, allow_unclassified=True)
        if cas_canon == CAS_UNCLASSIFIED_SENTINEL:
            meili_filters.append(f'record_type = "{Material.RecordType.PUBLICATION}"')
            meili_filters.append('cas_partition = ""')
        elif cas_variants:
            cas_values = ", ".join(f'"{_escape_meili_filter_value(v)}"' for v in cas_variants)
            meili_filters.append(f'record_type = "{Material.RecordType.PUBLICATION}"')
            meili_filters.append(f"cas_partition IN [{cas_values}]")
    if ccf_rank:
        ccf_norm = normalize_ccf_rank(ccf_rank, allow_unclassified=True)
        if ccf_norm == CCF_UNCLASSIFIED_SENTINEL:
            meili_filters.append(f'record_type = "{Material.RecordType.PUBLICATION}"')
            meili_filters.append('ccf_rank = ""')
        elif ccf_norm:
            meili_filters.append(f'record_type = "{Material.RecordType.PUBLICATION}"')
            meili_filters.append(f'ccf_rank = "{_escape_meili_filter_value(ccf_norm)}"')
    if has_file is True:
        meili_filters.append("has_file = true")
    elif has_file is False:
        meili_filters.append("has_file = false")
    cleaned_status = strip_nul(status_filter).strip().lower()
    if cleaned_status in VALID_MATERIAL_STATUS_FILTERS:
        meili_filters.append(f'status = "{cleaned_status}"')
    cleaned_lifecycle = strip_nul(lifecycle_status).strip().lower()
    if cleaned_lifecycle in VALID_LIFECYCLE_STATUS_FILTERS:
        meili_filters.append(f'lifecycle_status = "{cleaned_lifecycle}"')
    for field_name, raw_val in (
        ("legal_status", legal_status),
        ("project_stage", project_stage),
        ("degree_level", degree_level),
        ("semester", semester),
    ):
        cleaned_val = strip_nul(raw_val).strip()
        if cleaned_val:
            meili_filters.append(f'{field_name} = "{_escape_meili_filter_value(cleaned_val)}"')
    for tf in tag_filters or ():
        cleaned_tf = strip_nul(tf).strip()
        if cleaned_tf:
            meili_filters.append(f'tags = "{_escape_meili_filter_value(cleaned_tf)}"')
    return meili_filters


def apply_material_queryset_filters(
    qs,
    *,
    user=None,
    folder_ids=None,
    folder_pk: int | None = None,
    recursive: bool = True,
    raw_ext: str = "",
    category_pk: int | None = None,
    group_pk: int | None = None,
    uploader_pk: int | None = None,
    uploaded_after=None,
    uploaded_before=None,
    collection_pk: int | None = None,
    record_type: str = "",
    document_after=None,
    document_before=None,
    year_int: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    author_filter: str = "",
    author_role_filter: str = "",
    journal_filter: str = "",
    cas_partition: str = "",
    ccf_rank: str = "",
    volume_filter: str = "",
    issue_filter: str = "",
    doi_filter: str = "",
    starred_filter: bool | None = None,
    has_file: bool | None = None,
    status_filter: str = "",
    tag_filters: list[str] | tuple[str, ...] = (),
    lifecycle_status: str = "",
    legal_status: str = "",
    project_stage: str = "",
    degree_level: str = "",
    semester: str = "",
):
    if folder_ids is None and folder_pk is not None:
        folder_ids = resolve_folder_filter_ids(folder_pk, recursive=recursive)
    if folder_ids is not None:
        qs = qs.filter(folder_id__in=folder_ids)
    if raw_ext:
        qs = qs.filter(current_version__extension__iexact=f".{raw_ext}")
    if category_pk is not None:
        qs = qs.filter(category_id=category_pk)
    if group_pk is not None:
        qs = qs.filter(groups__id=group_pk)
    if uploader_pk is not None:
        qs = qs.filter(uploaded_by_id=uploader_pk)
    if uploaded_after or uploaded_before:
        start_dt, end_dt_exclusive = local_date_range_bounds(
            uploaded_after,
            None if uploaded_before == date.max else uploaded_before,
        )
        if start_dt is not None:
            qs = qs.filter(created_at__gte=start_dt)
        if end_dt_exclusive is not None:
            qs = qs.filter(created_at__lt=end_dt_exclusive)
        elif uploaded_before == date.max:
            qs = qs.filter(created_at__lte=timezone.make_aware(datetime.combine(date.max, time.max)))
    if collection_pk is not None:
        qs = qs.filter(collections__id=collection_pk)
    if record_type:
        qs = qs.filter(record_type=record_type)
    if document_after:
        qs = qs.filter(
            (~Q(record_type=Material.RecordType.PUBLICATION) & Q(document_date__gte=document_after))
            | Q(record_type=Material.RecordType.PUBLICATION, publication__publication_date__gte=document_after)
        )
    if document_before:
        qs = qs.filter(
            (~Q(record_type=Material.RecordType.PUBLICATION) & Q(document_date__lte=document_before))
            | Q(record_type=Material.RecordType.PUBLICATION, publication__publication_date__lte=document_before)
        )
    if author_filter:
        qs = qs.filter(Q(record_type=Material.RecordType.PUBLICATION) & build_author_filter_q(author_filter))
    if author_role_filter:
        qs = qs.filter(Q(record_type=Material.RecordType.PUBLICATION) & build_author_role_filter_q(author_role_filter))
    if journal_filter:
        qs = qs.filter(Q(record_type=Material.RecordType.PUBLICATION) & build_journal_filter_q(journal_filter))
    if cas_partition:
        cas_canon, cas_variants = normalize_cas_partition(cas_partition, allow_unclassified=True)
        if cas_canon == CAS_UNCLASSIFIED_SENTINEL:
            qs = qs.filter(
                Q(record_type=Material.RecordType.PUBLICATION)
                & Q(publication__isnull=False)
                & (Q(publication__journal__isnull=True) | Q(publication__journal__cas_partition=""))
            )
        elif cas_variants:
            cas_q = Q()
            for variant in cas_variants:
                cas_q |= Q(publication__journal__cas_partition__iexact=variant)
            qs = qs.filter(Q(record_type=Material.RecordType.PUBLICATION) & cas_q)
    if ccf_rank:
        ccf_norm = normalize_ccf_rank(ccf_rank, allow_unclassified=True)
        if ccf_norm == CCF_UNCLASSIFIED_SENTINEL:
            qs = qs.filter(
                Q(record_type=Material.RecordType.PUBLICATION)
                & Q(publication__isnull=False)
                & (Q(publication__journal__isnull=True) | Q(publication__journal__ccf_rank=""))
            )
        elif ccf_norm:
            qs = qs.filter(
                record_type=Material.RecordType.PUBLICATION,
                publication__journal__ccf_rank__iexact=ccf_norm,
            )
    if year_int is not None:
        if year_int < 9999:
            year_start, year_end = year_date_bounds(year_int)
            pub_date_q = Q(publication__publication_date__gte=year_start, publication__publication_date__lt=year_end)
            doc_date_q = Q(document_date__gte=year_start, document_date__lt=year_end)
        else:
            pub_date_q = Q(
                publication__publication_date__gte=date(9999, 1, 1),
                publication__publication_date__lte=date(9999, 12, 31),
            )
            doc_date_q = Q(document_date__gte=date(9999, 1, 1), document_date__lte=date(9999, 12, 31))
        qs = qs.filter(
            (Q(record_type=Material.RecordType.PUBLICATION) & (Q(publication__publication_year=year_int) | pub_date_q))
            | (~Q(record_type=Material.RecordType.PUBLICATION) & doc_date_q)
            | (Q(record_type=Material.RecordType.PROJECT) & Q(extra_metadata__project_year=str(year_int)))
            | (Q(record_type=Material.RecordType.THESIS) & Q(extra_metadata__graduation_year=str(year_int)))
        )
    if year_from is not None:
        lower_date = date(year_from, 1, 1)
        qs = qs.filter(
            (
                Q(record_type=Material.RecordType.PUBLICATION)
                & (
                    Q(publication__publication_year__gte=year_from)
                    | (Q(publication__publication_year__isnull=True) & Q(publication__publication_date__gte=lower_date))
                )
            )
            | (~Q(record_type=Material.RecordType.PUBLICATION) & Q(document_date__gte=lower_date))
            | (Q(record_type=Material.RecordType.PROJECT) & Q(extra_metadata__project_year__gte=str(year_from)))
            | (Q(record_type=Material.RecordType.THESIS) & Q(extra_metadata__graduation_year__gte=str(year_from)))
        )
    if year_to is not None:
        upper_date = date(year_to, 12, 31)
        qs = qs.filter(
            (
                Q(record_type=Material.RecordType.PUBLICATION)
                & (
                    Q(publication__publication_year__lte=year_to)
                    | (Q(publication__publication_year__isnull=True) & Q(publication__publication_date__lte=upper_date))
                )
            )
            | (~Q(record_type=Material.RecordType.PUBLICATION) & Q(document_date__lte=upper_date))
            | (
                Q(record_type=Material.RecordType.PROJECT)
                & Q(extra_metadata__project_year__gte="1000", extra_metadata__project_year__lte=str(year_to))
            )
            | (
                Q(record_type=Material.RecordType.THESIS)
                & Q(extra_metadata__graduation_year__gte="1000", extra_metadata__graduation_year__lte=str(year_to))
            )
        )
    if volume_filter:
        qs = qs.filter(record_type=Material.RecordType.PUBLICATION, publication__volume__icontains=volume_filter)
    if issue_filter:
        qs = qs.filter(record_type=Material.RecordType.PUBLICATION, publication__issue__icontains=issue_filter)
    if doi_filter:
        qs = qs.filter(record_type=Material.RecordType.PUBLICATION, publication__doi__icontains=doi_filter)
    if has_file is True:
        qs = qs.filter(current_version__isnull=False)
    elif has_file is False:
        qs = qs.filter(current_version__isnull=True)
    cleaned_status = strip_nul(status_filter).strip().lower()
    if cleaned_status == "none":
        qs = qs.filter(current_version__isnull=True)
    elif cleaned_status in MaterialVersion.Status.values:
        qs = qs.filter(current_version__status=cleaned_status)
    if starred_filter is not None:
        if user is not None and getattr(user, "is_authenticated", False) and getattr(user, "is_active", False):
            if starred_filter is True:
                qs = qs.filter(starred_by__user=user)
            elif starred_filter is False:
                qs = qs.exclude(starred_by__user=user)
        elif starred_filter is True:
            qs = qs.none()
    cleaned_lifecycle = strip_nul(lifecycle_status).strip().lower()
    if cleaned_lifecycle in VALID_LIFECYCLE_STATUS_FILTERS:
        qs = qs.filter(lifecycle_status=cleaned_lifecycle)
    for rt_type, extra_key, raw_val in (
        (Material.RecordType.PATENT, "legal_status", legal_status),
        (Material.RecordType.PROJECT, "project_stage", project_stage),
        (Material.RecordType.THESIS, "degree_level", degree_level),
        (Material.RecordType.TEACHING, "semester", semester),
    ):
        cleaned_val = strip_nul(raw_val).strip()
        if cleaned_val:
            qs = qs.filter(record_type=rt_type, **{f"extra_metadata__{extra_key}": cleaned_val})
    for tf in tag_filters or ():
        cleaned_tf = strip_nul(tf).strip()
        if cleaned_tf:
            escaped_tf = _TAG_REGEX_META_RE.sub(r"\\\1", cleaned_tf)
            qs = qs.filter(tags__iregex=rf"(^|[,，])\s*{escaped_tf}\s*([,，]|$)")
    if group_pk is not None or collection_pk is not None:
        qs = qs.distinct()
    return qs


def apply_material_queryset_sort(qs, db_sort: str):
    if db_sort.lstrip("-") == "document_date":
        effective_expr = Case(
            When(record_type=Material.RecordType.PUBLICATION, then=F("publication__publication_date")),
            default=F("document_date"),
        )
        return qs.annotate(effective_date=effective_expr).order_by(
            OrderBy(F("effective_date"), descending=db_sort.startswith("-"), nulls_last=True),
            "-created_at",
            "-pk",
        )
    if db_sort.lstrip("-") == "original_name":
        is_desc = db_sort.startswith("-")
        name_expr = Case(
            When(
                Q(current_version__isnull=False) & ~Q(current_version__original_name=""),
                then=Lower("current_version__original_name"),
            ),
            default=Value(None),
            output_field=CharField(),
        )
        return qs.annotate(_sort_original_name=name_expr).order_by(
            OrderBy(F("_sort_original_name"), descending=is_desc, nulls_last=True),
            "-created_at",
            "-pk",
        )
    if db_sort.lstrip("-") == "file_size":
        is_desc = db_sort.startswith("-")
        size_expr = Case(
            When(current_version__isnull=False, then=F("current_version__file_size")),
            default=Value(None),
            output_field=BigIntegerField(),
        )
        return qs.annotate(_sort_file_size=size_expr).order_by(
            OrderBy(F("_sort_file_size"), descending=is_desc, nulls_last=True),
            "-created_at",
            "-pk",
        )
    return qs.order_by(db_sort, "-pk")


def apply_material_list_filters(
    results: list,
    *,
    user=None,
    folder_ids=None,
    folder_pk: int | None = None,
    recursive: bool = True,
    raw_ext: str = "",
    category_pk: int | None = None,
    group_pk: int | None = None,
    uploader_pk: int | None = None,
    uploaded_after=None,
    uploaded_before=None,
    collection_pk: int | None = None,
    record_type: str = "",
    document_after=None,
    document_before=None,
    year_int: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    author_filter: str = "",
    author_role_filter: str = "",
    journal_filter: str = "",
    cas_partition: str = "",
    ccf_rank: str = "",
    volume_filter: str = "",
    issue_filter: str = "",
    doi_filter: str = "",
    starred_filter: bool | None = None,
    has_file: bool | None = None,
    status_filter: str = "",
    tag_filters: list[str] | tuple[str, ...] = (),
    lifecycle_status: str = "",
    legal_status: str = "",
    project_stage: str = "",
    degree_level: str = "",
    semester: str = "",
) -> list:
    if folder_ids is None and folder_pk is not None:
        folder_ids = resolve_folder_filter_ids(folder_pk, recursive=recursive)
    if folder_ids is not None:
        results = [item for item in results if item.folder_id in folder_ids]
    if raw_ext:
        results = [item for item in results if item.extension.lstrip(".").lower() == raw_ext]
    if category_pk is not None:
        results = [item for item in results if item.category_id == category_pk]
    if group_pk is not None and results:
        matching_group_mat_ids = set(
            Material.groups.through.objects.filter(
                archivegroup_id=group_pk, material_id__in=[item.pk for item in results]
            ).values_list("material_id", flat=True)
        )
        results = [item for item in results if item.pk in matching_group_mat_ids]
    if uploader_pk is not None:
        results = [item for item in results if item.uploaded_by_id == uploader_pk]
    if uploaded_after:
        results = [item for item in results if timezone.localdate(item.created_at) >= uploaded_after]
    if uploaded_before:
        results = [item for item in results if timezone.localdate(item.created_at) <= uploaded_before]
    if collection_pk is not None:
        results = [item for item in results if any(c.pk == collection_pk for c in item.collections.all())]
    if record_type:
        results = [item for item in results if item.record_type == record_type]
    if document_after:
        results = [
            item
            for item in results
            if effective_document_date(item) and effective_document_date(item) >= document_after
        ]
    if document_before:
        results = [
            item
            for item in results
            if effective_document_date(item) and effective_document_date(item) <= document_before
        ]
    if author_filter:
        results = [
            item
            for item in results
            if item.record_type == Material.RecordType.PUBLICATION
            and hasattr(item, "publication")
            and publication_matches_author(item.publication, author_filter)
        ]
    if author_role_filter:
        results = [
            item
            for item in results
            if item.record_type == Material.RecordType.PUBLICATION
            and hasattr(item, "publication")
            and publication_matches_author_role(item.publication, author_role_filter)
        ]
    if journal_filter:
        matched_journals = matched_journals_for_query(journal_filter)
        results = [
            item
            for item in results
            if item.record_type == Material.RecordType.PUBLICATION
            and hasattr(item, "publication")
            and publication_matches_journal(item.publication, journal_filter, matched_journals=matched_journals)
        ]
    if cas_partition:
        cas_canon, cas_variants = normalize_cas_partition(cas_partition, allow_unclassified=True)
        if cas_canon == CAS_UNCLASSIFIED_SENTINEL:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and getattr(item, "publication", None) is not None
                and (
                    not getattr(item.publication, "journal_id", None)
                    or not cas_partition_bucket(getattr(item.publication.journal, "cas_partition", ""))
                )
            ]
        elif cas_variants:
            cas_cf = {v.casefold() for v in cas_variants}
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and getattr(item, "publication", None) is not None
                and getattr(item.publication, "journal_id", None)
                and (
                    cas_partition_bucket(getattr(item.publication.journal, "cas_partition", "")) == cas_canon
                    or (getattr(item.publication.journal, "cas_partition", "") or "").strip().casefold() in cas_cf
                )
            ]
    if ccf_rank:
        ccf_norm = normalize_ccf_rank(ccf_rank, allow_unclassified=True)
        if ccf_norm == CCF_UNCLASSIFIED_SENTINEL:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and getattr(item, "publication", None) is not None
                and (
                    not getattr(item.publication, "journal_id", None)
                    or not (getattr(item.publication.journal, "ccf_rank", "") or "").strip()
                )
            ]
        elif ccf_norm:
            results = [
                item
                for item in results
                if item.record_type == Material.RecordType.PUBLICATION
                and getattr(item, "publication", None) is not None
                and getattr(item.publication, "journal_id", None)
                and (getattr(item.publication.journal, "ccf_rank", "") or "").strip().upper() == ccf_norm
            ]
    if year_int is not None:
        results = [item for item in results if material_matches_year(item, year_int)]
    if year_from is not None or year_to is not None:
        results = [
            item
            for item in results
            if any(
                (year_from is None or y >= year_from) and (year_to is None or y <= year_to)
                for y in extract_effective_years(item)
            )
        ]
    if volume_filter:
        results = [
            item
            for item in results
            if item.record_type == Material.RecordType.PUBLICATION
            and hasattr(item, "publication")
            and volume_filter.casefold() in item.publication.volume.casefold()
        ]
    if issue_filter:
        results = [
            item
            for item in results
            if item.record_type == Material.RecordType.PUBLICATION
            and hasattr(item, "publication")
            and issue_filter.casefold() in item.publication.issue.casefold()
        ]
    if doi_filter:
        results = [
            item
            for item in results
            if item.record_type == Material.RecordType.PUBLICATION
            and hasattr(item, "publication")
            and doi_filter.casefold() in item.publication.doi.casefold()
        ]
    if has_file is True:
        results = [item for item in results if item.current_version_id is not None]
    elif has_file is False:
        results = [item for item in results if item.current_version_id is None]
    cleaned_status = strip_nul(status_filter).strip().lower()
    if cleaned_status == "none":
        results = [item for item in results if item.current_version_id is None]
    elif cleaned_status in MaterialVersion.Status.values:
        results = [
            item
            for item in results
            if item.current_version_id is not None and item.current_version.status == cleaned_status
        ]
    cleaned_lifecycle = strip_nul(lifecycle_status).strip().lower()
    if cleaned_lifecycle in VALID_LIFECYCLE_STATUS_FILTERS:
        results = [item for item in results if getattr(item, "lifecycle_status", "") == cleaned_lifecycle]
    for rt_type, extra_key, raw_val in (
        (Material.RecordType.PATENT, "legal_status", legal_status),
        (Material.RecordType.PROJECT, "project_stage", project_stage),
        (Material.RecordType.THESIS, "degree_level", degree_level),
        (Material.RecordType.TEACHING, "semester", semester),
    ):
        cleaned_val = strip_nul(raw_val).strip()
        if cleaned_val:
            results = [
                item
                for item in results
                if item.record_type == rt_type
                and isinstance(getattr(item, "extra_metadata", None), dict)
                and str(item.extra_metadata.get(extra_key, "")).strip() == cleaned_val
            ]
    if tag_filters:
        normalized_tfs = [strip_nul(tf).strip().casefold() for tf in tag_filters if strip_nul(tf).strip()]
        if normalized_tfs:
            results = [
                item
                for item in results
                if all(tf in {t.casefold() for t in split_tags(item.tags)} for tf in normalized_tfs)
            ]
    if starred_filter is not None and results:
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            if starred_filter is True:
                return []
        else:
            starred_set = set(
                StarredMaterial.objects.filter(user=user, material_id__in=[item.pk for item in results]).values_list(
                    "material_id", flat=True
                )
            )
            if starred_filter:
                results = [item for item in results if item.pk in starred_set]
            else:
                results = [item for item in results if item.pk not in starred_set]
    return results


def apply_material_list_sort(results: list, sort_key: str) -> list:
    if not sort_key:
        return results
    reverse = sort_key.startswith("-")
    field = sort_key.lstrip("-")
    if field == "document_date":
        dated = [item for item in results if effective_document_date(item) is not None]
        undated = [item for item in results if effective_document_date(item) is None]
        dated.sort(key=lambda item: item.created_at, reverse=True)
        dated.sort(key=effective_document_date, reverse=reverse)
        undated.sort(key=lambda item: item.created_at, reverse=True)
        return dated + undated
    if field == "original_name":
        with_name = [
            item for item in results if item.current_version_id and (item.current_version.original_name or "").strip()
        ]
        without_name = [
            item
            for item in results
            if not (item.current_version_id and (item.current_version.original_name or "").strip())
        ]
        with_name.sort(key=lambda item: (item.created_at, item.pk), reverse=True)
        with_name.sort(key=lambda item: item.current_version.original_name.casefold(), reverse=reverse)
        without_name.sort(key=lambda item: (item.created_at, item.pk), reverse=True)
        return with_name + without_name
    if field == "file_size":
        with_file = [item for item in results if item.current_version_id is not None]
        without_file = [item for item in results if item.current_version_id is None]
        with_file.sort(key=lambda item: (item.created_at, item.pk), reverse=True)
        with_file.sort(key=lambda item: item.current_version.file_size, reverse=reverse)
        without_file.sort(key=lambda item: (item.created_at, item.pk), reverse=True)
        return with_file + without_file
    if field == "title":
        return sorted(results, key=lambda item: (item.title.casefold(), item.pk), reverse=reverse)
    return sorted(results, key=lambda item: (getattr(item, field), item.pk), reverse=reverse)


def resolve_starred_ids(user, items) -> set[int]:
    if not items or not getattr(user, "is_authenticated", False):
        return set()
    return set(
        StarredMaterial.objects.filter(
            user=user,
            material_id__in=[item.pk for item in items],
        ).values_list("material_id", flat=True)
    )


def is_material_previewable(item) -> bool:
    return bool(
        item.current_version_id
        and item.current_version.status != MaterialVersion.Status.FAILED
        and can_preview_version(item.current_version)
    )


def annotate_material_display_flags(
    items: list,
    user,
    *,
    allowed_group_id_set=None,
    managed_ids=_UNSET,
    folder_path_map=None,
    starred_ids=None,
):
    if not items:
        return []
    if allowed_group_id_set is None and managed_ids is _UNSET:
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            allowed_group_id_set = set()
            managed_ids = set()
        elif user.is_superuser or user.is_staff:
            allowed_group_id_set = set(accessible_groups(user).values_list("pk", flat=True))
            managed_ids = None
        else:
            non_manager_override = GroupMembership.objects.filter(
                group_id=OuterRef("pk"),
                user=user,
            ).exclude(role=GroupMembership.Role.MANAGER)
            manager_membership = GroupMembership.objects.filter(
                group_id=OuterRef("pk"),
                user=user,
                role=GroupMembership.Role.MANAGER,
            )
            rows = list(
                accessible_groups(user)
                .annotate(
                    _is_managed=Case(
                        When(
                            Exists(manager_membership)
                            | (
                                Exists(
                                    ArchiveGroup.managers.through.objects.filter(
                                        archivegroup_id=OuterRef("pk"),
                                        user=user,
                                    )
                                )
                                & ~Exists(non_manager_override)
                            ),
                            then=Value(True),
                        ),
                        default=Value(False),
                    )
                )
                .values_list("pk", "_is_managed")
            )
            allowed_group_id_set = {pk for pk, _ in rows}
            managed_ids = {pk for pk, is_managed in rows if is_managed}
    else:
        if allowed_group_id_set is None:
            allowed_group_id_set = set(accessible_groups(user).values_list("pk", flat=True))
        if managed_ids is _UNSET:
            managed_ids = managed_group_id_set(user)
    if folder_path_map is None:
        folder_path_map = build_folder_path_map([item.folder_id for item in items if item.folder_id])
    if starred_ids is None:
        starred_ids = resolve_starred_ids(user, items)
    manageable = manageable_material_ids(user, items, managed_group_ids=managed_ids)
    for item in items:
        item.can_open_folder = bool(
            item.folder and item.folder.group_id in allowed_group_id_set and item.folder.deleted_at is None
        )
        if item.can_open_folder:
            item.visible_path = folder_path_map.get(item.folder_id) or folder_path(item.folder)
        else:
            item.visible_path = "原归档项目不可访问，可按现有资料授权查看"
        item.can_manage = item.pk in manageable
        item.is_starred = item.pk in starred_ids
        item.is_previewable = is_material_previewable(item)
    return items


def resolve_material_snippets(
    items: list, query: str, *, meili_snippets: dict | None = None
) -> dict[int, tuple[str | None, str | None]]:
    if not query or not items:
        return {}
    meili_snippets = meili_snippets or {}
    fallback_items = [
        item for item in items if not (meili_snippets.get(item.pk) and meili_snippets[item.pk][1] is not None)
    ]
    extracted_map = {}
    if fallback_items:
        version_ids = [
            item.current_version_id for item in fallback_items if needs_extracted_text_for_snippet(item, query)
        ]
        if version_ids:
            extracted_map = fetch_extracted_text_windows(version_ids, query)

    resolved: dict[int, tuple[str | None, str | None]] = {}
    for item in items:
        meili_entry = meili_snippets.get(item.pk)
        if meili_entry and meili_entry[1] is not None:
            resolved[item.pk] = (meili_entry[1], meili_entry[2])
        else:
            resolved[item.pk] = build_search_snippet(
                item,
                query,
                extracted_text=extracted_map.get(item.current_version_id, ""),
            )
    return resolved


def build_publication_queryset(user, params: dict, *, token=None, search_fn=None):
    if search_fn is None:
        from ..views._helpers import _call_search_materials

        search_fn = _call_search_materials

    cas_canonical, cas_variants = normalize_cas_partition(params.get("cas_partition", ""), allow_unclassified=True)
    ccf_norm = normalize_ccf_rank(params.get("ccf_rank", ""), allow_unclassified=True)
    year_from = parse_year_bound(params.get("year_from"), field_name="year_from")
    year_to = parse_year_bound(params.get("year_to"), field_name="year_to")
    validate_year_range(year_from, year_to)

    raw_group = strip_nul(str(params.get("group") or "")).strip()
    target_group = None
    if raw_group:
        group_pk = _parse_ascii_int(raw_group)
        if group_pk is None:
            raise PublicationGroupNotFoundError(raw_group)
        target_group = accessible_groups(user, token=token).filter(pk=group_pk).first()
        if target_group is None:
            raise PublicationGroupNotFoundError(group_pk)

    items = (
        accessible_materials(user, token=token)
        .filter(record_type=Material.RecordType.PUBLICATION)
        .select_related("publication", "publication__journal", "category", "current_version")
        .defer("current_version__extracted_text")
        .prefetch_related("groups")
    )
    raw_tags_list = []
    if hasattr(params, "getlist"):
        raw_tags_list.extend(params.getlist("tag"))
        raw_tags_list.extend(params.getlist("tags"))
    else:
        if params.get("tag"):
            raw_tags_list.append(params.get("tag"))
        if params.get("tags"):
            raw_tags_list.append(params.get("tags"))
    tag_filters = parse_tag_filter_values(raw_tags_list)
    starred_filter = parse_optional_bool_param(params.get("starred"))
    has_file = parse_optional_bool_param(params.get("has_file"))
    status_filter = strip_nul(params.get("status") or "").strip().lower()
    if status_filter not in VALID_MATERIAL_STATUS_FILTERS:
        status_filter = ""

    query = (params.get("q") or "").strip()
    if query:
        meili_filters = build_meili_material_filters(
            record_type=Material.RecordType.PUBLICATION,
            group_pk=target_group.pk if target_group is not None else None,
            year_from=year_from,
            year_to=year_to,
            author_role_filter=params.get("author_role") or "",
            cas_partition=cas_canonical,
            ccf_rank=ccf_norm,
            has_file=has_file,
            status_filter=status_filter,
            tag_filters=tag_filters,
        )
        search_kwargs = {"meili_filters": meili_filters}
        if token is not None:
            search_kwargs["token"] = token
        search_res = search_fn(
            user,
            query,
            **search_kwargs,
        )
        if isinstance(search_res, list):
            matched_ids = [item.pk for item in search_res if item.record_type == Material.RecordType.PUBLICATION]
            if not matched_ids:
                items = items.none()
            elif len(matched_ids) <= 900:
                items = items.filter(pk__in=matched_ids)
            else:
                pk_q = Q()
                for idx in range(0, len(matched_ids), 900):
                    pk_q |= Q(pk__in=matched_ids[idx : idx + 900])
                items = items.filter(pk_q)
        elif search_res is not None:
            items = items.filter(pk__in=search_res.values("pk"))

    target_year = _parse_ascii_int(params.get("year", ""), min_value=1, max_value=9999)
    if target_year is not None:
        if target_year < 9999:
            year_start, year_end = year_date_bounds(target_year)
            pub_date_q = Q(publication__publication_date__gte=year_start, publication__publication_date__lt=year_end)
        else:
            pub_date_q = Q(
                publication__publication_date__gte=date(9999, 1, 1),
                publication__publication_date__lte=date(9999, 12, 31),
            )
        items = items.filter(Q(publication__publication_year=target_year) | pub_date_q)
    if year_from is not None:
        items = items.filter(
            Q(publication__publication_year__gte=year_from)
            | Q(publication__publication_year__isnull=True, publication__publication_date__gte=date(year_from, 1, 1))
        )
    if year_to is not None:
        items = items.filter(
            Q(publication__publication_year__lte=year_to)
            | Q(publication__publication_year__isnull=True, publication__publication_date__lte=date(year_to, 12, 31))
        )
    if params.get("author"):
        items = items.filter(build_author_filter_q(params["author"]))
    if params.get("journal"):
        items = items.filter(build_journal_filter_q(params["journal"]))
    if params.get("author_role"):
        items = items.filter(build_author_role_filter_q(params["author_role"]))
    if cas_canonical == CAS_UNCLASSIFIED_SENTINEL:
        items = items.filter(
            Q(publication__isnull=False)
            & (Q(publication__journal__isnull=True) | Q(publication__journal__cas_partition=""))
        )
    elif cas_variants:
        cas_q = Q()
        for variant in cas_variants:
            cas_q |= Q(publication__journal__cas_partition__iexact=variant)
        items = items.filter(cas_q)
    if ccf_norm == CCF_UNCLASSIFIED_SENTINEL:
        items = items.filter(
            Q(publication__isnull=False) & (Q(publication__journal__isnull=True) | Q(publication__journal__ccf_rank=""))
        )
    elif ccf_norm:
        items = items.filter(publication__journal__ccf_rank__iexact=ccf_norm)
    if target_group is not None:
        items = items.filter(groups=target_group)
    if tag_filters or starred_filter is not None or has_file is not None or status_filter:
        items = apply_material_queryset_filters(
            items,
            user=user,
            starred_filter=starred_filter,
            has_file=has_file,
            status_filter=status_filter,
            tag_filters=tag_filters,
        )

    sort_key = params.get("sort") or "-year"
    if sort_key not in PUBLICATION_SORT_KEYS:
        sort_key = "-year"
    if sort_key == "year":
        items = items.order_by(
            F("publication__publication_year").asc(nulls_last=True),
            "publication__publication_date",
            "-created_at",
            "-pk",
        )
    elif sort_key == "-created_at":
        items = items.order_by("-created_at", "-pk")
    elif sort_key == "title":
        items = items.order_by("title", "-pk")
    else:
        items = items.order_by(
            F("publication__publication_year").desc(nulls_last=True),
            "-publication__publication_date",
            "-created_at",
            "-pk",
        )
    return items


def accessible_tag_counts(
    user,
    *,
    query: str = "",
    limit: int = 50,
    group_pk: int | None = None,
    base_queryset=None,
    allowed_group_ids=None,
    token=None,
) -> list[dict]:
    if base_queryset is None:
        base_qs = accessible_materials(user, allowed_group_ids=allowed_group_ids, token=token)
    else:
        base_qs = base_queryset
    if group_pk is not None:
        base_qs = base_qs.filter(groups__id=group_pk)
    base_pks = base_qs.select_related(None).prefetch_related(None).defer(None).values("pk")
    through_qs = Material.tag_items.through.objects.filter(material_id__in=base_pks)
    cleaned_q = strip_nul(query or "").strip()
    if cleaned_q:
        through_qs = through_qs.filter(tag__name__icontains=cleaned_q)
    max_rows = max(1, min(int(limit or 50), 200))
    rows = (
        through_qs.values("tag_id", "tag__name", "tag__slug")
        .annotate(material_count=Count("material_id", distinct=True))
        .order_by("-material_count", "tag__name", "tag_id")[:max_rows]
    )
    return [
        {
            "id": row["tag_id"],
            "name": row["tag__name"],
            "slug": row["tag__slug"],
            "count": int(row["material_count"]),
        }
        for row in rows
    ]


def compute_contextual_facets(
    user,
    *,
    base_queryset=None,
    record_type: str = "",
    allowed_group_ids=None,
    token=None,
    tag_limit: int = 30,
) -> dict:
    if base_queryset is None:
        base_qs = accessible_materials(user, allowed_group_ids=allowed_group_ids, token=token)
    else:
        base_qs = base_queryset
    clean_qs = base_qs.select_related(None).prefetch_related(None).defer(None)

    lifecycle_raw = dict(
        clean_qs.values("lifecycle_status")
        .annotate(total=Count("pk", distinct=True))
        .values_list("lifecycle_status", "total")
    )
    lifecycle_statuses = [
        {"value": value, "label": label, "count": int(lifecycle_raw.get(value, 0))}
        for value, label in Material.LifecycleStatus.choices
        if lifecycle_raw.get(value, 0) > 0
    ]

    cleaned_rt = strip_nul(record_type or "").strip()
    contextual_key = CONTEXTUAL_FACET_KEYS.get(cleaned_rt, "")
    contextual_spec = contextual_facet_spec(cleaned_rt) if contextual_key else None
    contextual_options: list[dict] = []
    if contextual_key and contextual_spec is not None:
        counter: Counter[str] = Counter()
        contextual_qs = Material.objects.filter(
            pk__in=clean_qs.filter(record_type=cleaned_rt).values("pk")
        ).values_list("extra_metadata", flat=True)
        for extra in contextual_qs:
            if not isinstance(extra, dict):
                continue
            raw_val = extra.get(contextual_key)
            if raw_val is None:
                continue
            val = str(raw_val).strip()
            if val:
                counter[val] += 1
        contextual_options = [
            {"value": val, "label": val, "count": cnt}
            for val, cnt in sorted(counter.items(), key=lambda pair: (-pair[1], pair[0]))
        ]

    tags = accessible_tag_counts(
        user,
        base_queryset=clean_qs,
        limit=tag_limit,
        token=token,
    )
    return {
        "record_type": cleaned_rt,
        "contextual_key": contextual_key,
        "contextual_label": contextual_spec.label if contextual_spec is not None else "",
        "contextual_options": contextual_options,
        "lifecycle_statuses": lifecycle_statuses,
        "tags": tags,
    }
