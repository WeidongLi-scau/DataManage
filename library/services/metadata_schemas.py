from dataclasses import dataclass

from ..models import Material
from .validation import parse_ascii_int


@dataclass(frozen=True)
class MetadataFieldSpec:
    key: str
    label: str
    placeholder: str = ""
    max_length: int = 300
    kind: str = "text"  # "text" | "year" | "choice"
    choices: tuple[str, ...] = ()
    mono: bool = False
    copyable: bool = False
    wide: bool = False


RECORD_TYPE_FIELD_SPECS: dict[str, tuple[MetadataFieldSpec, ...]] = {
    Material.RecordType.PUBLICATION: (
        MetadataFieldSpec("arxiv_id", "arXiv ID", placeholder="例如：2502.00001", max_length=64, mono=True),
        MetadataFieldSpec("issn", "ISSN", placeholder="例如：1089-778X", max_length=32, mono=True),
    ),
    Material.RecordType.PATENT: (
        MetadataFieldSpec(
            "patent_number", "申请号 / 登记号", placeholder="例如：CN202310405415.6", max_length=120, mono=True
        ),
        MetadataFieldSpec(
            "publication_number", "公布 / 授权号", placeholder="例如：CN116521300B", max_length=120, mono=True
        ),
        MetadataFieldSpec(
            "legal_status",
            "法律状态",
            max_length=40,
            kind="choice",
            choices=("撰写中", "实审中", "已公布", "已授权", "已转让", "已登记"),
        ),
        MetadataFieldSpec(
            "inventors", "发明人 / 著作权人", placeholder="多位发明人可用顿号或逗号分隔", max_length=500, wide=True
        ),
        MetadataFieldSpec("applicant", "申请人 / 权利人", placeholder="例如：华南农业大学", max_length=255),
    ),
    Material.RecordType.PROJECT: (
        MetadataFieldSpec("project_category", "项目类别", placeholder="例如：国家自然科学基金面上项目", max_length=120),
        MetadataFieldSpec("project_code", "项目编号", placeholder="例如：2026A1515012270", max_length=120, mono=True),
        MetadataFieldSpec(
            "project_year", "立项 / 申报年度", placeholder="例如：2026", max_length=4, kind="year", mono=True
        ),
        MetadataFieldSpec(
            "project_stage",
            "项目阶段",
            max_length=40,
            kind="choice",
            choices=("申报书", "任务书", "合同", "进展报告", "结项", "经费"),
        ),
        MetadataFieldSpec(
            "funding_agency", "资助单位 / 委托方", placeholder="例如：国家自然科学基金委员会", max_length=255, wide=True
        ),
    ),
    Material.RecordType.THESIS: (
        MetadataFieldSpec(
            "degree_level",
            "学位层次",
            max_length=40,
            kind="choice",
            choices=("硕士", "本科", "博士"),
        ),
        MetadataFieldSpec("graduation_year", "届别", placeholder="例如：2026", max_length=4, kind="year", mono=True),
        MetadataFieldSpec("student_name", "作者", placeholder="例如：董国兵", max_length=120),
        MetadataFieldSpec("advisor", "指导教师", placeholder="例如：彭超达", max_length=120),
    ),
    Material.RecordType.CODE_DATA: (
        MetadataFieldSpec(
            "code_language", "语言 / 框架", placeholder="例如：MATLAB / PlatEMO、Python / PyTorch", max_length=160
        ),
        MetadataFieldSpec(
            "cleaned_from_size", "清洗前原始体量", placeholder="例如：6.63 GiB（89,761 文件）", max_length=120
        ),
    ),
    Material.RecordType.TEACHING: (
        MetadataFieldSpec("course_code", "课程号", placeholder="例如：613656", max_length=80, mono=True),
        MetadataFieldSpec("course_name", "课程名称", placeholder="例如：数据挖掘与机器学习", max_length=200),
        MetadataFieldSpec("semester", "学期", placeholder="例如：2024-2025 学年第 2 学期", max_length=80),
        MetadataFieldSpec("class_name", "授课班级", placeholder="例如：22计算机1-6班", max_length=160),
    ),
}

COMMON_FIELD_SPECS: tuple[MetadataFieldSpec, ...] = (
    MetadataFieldSpec(
        "cold_storage_path",
        "冷存储归档路径",
        placeholder="例如：/data/Data/团队冷存储归档/...",
        max_length=500,
        mono=True,
        copyable=True,
        wide=True,
    ),
    MetadataFieldSpec(
        "cold_storage_sha256",
        "冷存储 SHA-256",
        placeholder="64 位十六进制校验和（可选）",
        max_length=64,
        mono=True,
        copyable=True,
        wide=True,
    ),
    MetadataFieldSpec("cold_storage_size", "冷存储体量", placeholder="例如：1.51 GiB", max_length=80),
    MetadataFieldSpec(
        "source_note", "来源与归档备注", placeholder="补充原始来源、清理规则或说明", max_length=500, wide=True
    ),
)

RECORD_TYPE_SECTION_TITLES: dict[str, str] = {
    Material.RecordType.PUBLICATION: "科研出版物属性",
    Material.RecordType.PATENT: "专利与软著属性",
    Material.RecordType.PROJECT: "科研项目属性",
    Material.RecordType.THESIS: "学位论文属性",
    Material.RecordType.CODE_DATA: "代码与实验数据属性",
    Material.RecordType.TEACHING: "教学材料属性",
}

ALL_FIELD_SPECS: dict[str, MetadataFieldSpec] = {}
for _specs in RECORD_TYPE_FIELD_SPECS.values():
    for _spec in _specs:
        ALL_FIELD_SPECS[_spec.key] = _spec
for _spec in COMMON_FIELD_SPECS:
    ALL_FIELD_SPECS[_spec.key] = _spec

ALLOWED_EXTRA_METADATA_KEYS: frozenset[str] = frozenset(ALL_FIELD_SPECS.keys())


def _clean_single_value(spec: MetadataFieldSpec, raw_val, *, strict: bool = False) -> tuple[str | None, str | None]:
    if raw_val is None or raw_val == "":
        return None, None
    if isinstance(raw_val, bool):
        return None, f"{spec.label}格式无效。"
    if spec.kind == "year" and isinstance(raw_val, int):
        raw_str = str(raw_val)
    elif isinstance(raw_val, str):
        raw_str = raw_val
    else:
        return None, f"{spec.label}必须是字符串。"

    if "\x00" in raw_str:
        return None, f"{spec.label}不能包含空字符。"
    cleaned = raw_str.strip()
    if not cleaned:
        return None, None

    if spec.kind == "year":
        parsed = parse_ascii_int(cleaned, min_value=1500, max_value=2200)
        if parsed is None:
            return None, f"{spec.label}须为 1500–2200 之间的年份。"
        return str(parsed), None

    if len(cleaned) > spec.max_length:
        if strict:
            return None, f"{spec.label}长度不能超过 {spec.max_length} 个字符。"
        cleaned = cleaned[: spec.max_length]

    if spec.kind == "choice" and spec.choices and strict and cleaned not in spec.choices:
        return None, f"{spec.label}可选值为：{' / '.join(spec.choices)}。"

    return cleaned, None


def normalize_extra_metadata(raw_data, *, strict: bool = False) -> tuple[dict[str, str], dict[str, str]]:
    if raw_data is None:
        return {}, {}
    if not isinstance(raw_data, dict):
        return {}, {"__all__": "extra_metadata 必须是对象。"}
    cleaned: dict[str, str] = {}
    errors: dict[str, str] = {}
    for key, raw_val in raw_data.items():
        if not isinstance(key, str) or key not in ALL_FIELD_SPECS:
            if strict:
                errors[str(key)] = f"不支持的扩展属性字段：{key}"
            continue
        spec = ALL_FIELD_SPECS[key]
        val, err = _clean_single_value(spec, raw_val, strict=strict)
        if err:
            errors[key] = err
        elif val is not None:
            cleaned[key] = val
    return cleaned, errors


def active_field_specs(record_type: str) -> tuple[MetadataFieldSpec, ...]:
    """Return ordered metadata field specs active for a given record_type (type-specific + common)."""
    ordered: list[MetadataFieldSpec] = []
    seen: set[str] = set()
    for spec in (*RECORD_TYPE_FIELD_SPECS.get(record_type, ()), *COMMON_FIELD_SPECS):
        if spec.key not in seen:
            ordered.append(spec)
            seen.add(spec.key)
    return tuple(ordered)


def extract_extra_metadata_from_post(
    post_data, *, record_type: str, existing: dict | None = None
) -> tuple[dict[str, str], dict[str, str]]:
    """Extract and validate extra_<key> fields submitted by upload/edit forms.

    Preserves existing inactive record-type keys (like PublicationMetadata on type switch),
    only reads/validates fields active for ``record_type`` (plus common fields), and retains
    raw submitted values for invalid fields so re-rendered forms show user input next to errors.
    """
    result, _ = normalize_extra_metadata(existing, strict=False)

    errors: dict[str, str] = {}
    active_specs = active_field_specs(record_type)
    for spec in active_specs:
        key = spec.key
        field_name = f"extra_{key}"
        if field_name not in post_data:
            continue
        raw_val = post_data.get(field_name, "")
        if not raw_val.strip():
            result.pop(key, None)
            continue
        val, err = _clean_single_value(spec, raw_val, strict=False)
        if err:
            errors[key] = err
            result[key] = raw_val.replace("\x00", "").strip()
        elif val is not None:
            result[key] = val
    return result, errors


def build_extra_metadata_form_groups(
    record_type: str, values: dict | None = None, errors: dict[str, str] | None = None
) -> dict:
    """Build template context for rendering type-specific and common extra metadata fields."""
    vals = values if isinstance(values, dict) else {}
    errs = errors if isinstance(errors, dict) else {}

    def _serialize_fields(specs: tuple[MetadataFieldSpec, ...]) -> list[dict]:
        rows = []
        for spec in specs:
            rows.append(
                {
                    "key": spec.key,
                    "input_name": f"extra_{spec.key}",
                    "input_id": f"id_extra_{spec.key}",
                    "label": spec.label,
                    "placeholder": spec.placeholder,
                    "max_length": spec.max_length,
                    "kind": spec.kind,
                    "choices": spec.choices,
                    "wide": spec.wide,
                    "value": str(vals.get(spec.key, "") or ""),
                    "error": errs.get(spec.key, ""),
                }
            )
        return rows

    type_sections = []
    for rt_key, specs in RECORD_TYPE_FIELD_SPECS.items():
        fields = _serialize_fields(specs)
        has_values = any(f["value"] or f["error"] for f in fields)
        type_sections.append(
            {
                "record_type": rt_key,
                "title": RECORD_TYPE_SECTION_TITLES[rt_key],
                "is_active": rt_key == record_type,
                "has_values": has_values,
                "fields": fields,
            }
        )

    common_fields = _serialize_fields(COMMON_FIELD_SPECS)
    common_has_values = any(f["value"] or f["error"] for f in common_fields)
    return {
        "type_sections": type_sections,
        "common_fields": common_fields,
        "common_has_values": common_has_values,
    }


def build_extra_metadata_display(material) -> list[dict]:
    extra = getattr(material, "extra_metadata", None)
    if not isinstance(extra, dict) or not extra:
        return []
    rows = []
    for spec in active_field_specs(material.record_type):
        raw_val = extra.get(spec.key)
        if raw_val is None:
            continue
        text = str(raw_val).strip()
        if not text:
            continue
        rows.append(
            {
                "key": spec.key,
                "label": spec.label,
                "value": text,
                "mono": spec.mono,
                "copyable": spec.copyable,
                "wide": spec.wide,
            }
        )
    return rows


def extra_metadata_search_text(material) -> str:
    extra = getattr(material, "extra_metadata", None)
    if not isinstance(extra, dict) or not extra:
        return ""
    parts = []
    for spec in active_field_specs(material.record_type):
        value = extra.get(spec.key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            parts.append(text)
    return " ".join(parts)


def extract_effective_years(material) -> list[int]:
    """Return sorted unique years that match this material for ?year= filtering."""
    years: set[int] = set()
    if material.record_type == Material.RecordType.PUBLICATION:
        pub = getattr(material, "publication", None)
        if pub is None:
            return []
        if pub.publication_year:
            years.add(int(pub.publication_year))
        if pub.publication_date:
            years.add(pub.publication_date.year)
        return sorted(years)

    if material.document_date:
        years.add(material.document_date.year)

    extra = getattr(material, "extra_metadata", None)
    extra_dict = extra if isinstance(extra, dict) else {}
    if material.record_type == Material.RecordType.PROJECT:
        proj_year = parse_ascii_int(extra_dict.get("project_year"), min_value=1500, max_value=2200)
        if proj_year is not None:
            years.add(proj_year)
    elif material.record_type == Material.RecordType.THESIS:
        grad_year = parse_ascii_int(extra_dict.get("graduation_year"), min_value=1500, max_value=2200)
        if grad_year is not None:
            years.add(grad_year)
    return sorted(years)


def extract_effective_year(material) -> int | None:
    if material.record_type == Material.RecordType.PUBLICATION:
        pub = getattr(material, "publication", None)
        if pub is None:
            return None
        if pub.publication_year:
            return int(pub.publication_year)
        if pub.publication_date:
            return pub.publication_date.year
        return None

    extra = getattr(material, "extra_metadata", None)
    extra_dict = extra if isinstance(extra, dict) else {}
    if material.record_type == Material.RecordType.PROJECT:
        proj_year = parse_ascii_int(extra_dict.get("project_year"), min_value=1500, max_value=2200)
        if proj_year is not None:
            return proj_year
    elif material.record_type == Material.RecordType.THESIS:
        grad_year = parse_ascii_int(extra_dict.get("graduation_year"), min_value=1500, max_value=2200)
        if grad_year is not None:
            return grad_year

    if material.document_date:
        return material.document_date.year
    return None


def material_matches_year(material, year_int: int) -> bool:
    return year_int in extract_effective_years(material)


def serialize_extra_metadata_schemas() -> dict:
    def _serialize_spec(spec: MetadataFieldSpec) -> dict:
        return {
            "key": spec.key,
            "label": spec.label,
            "placeholder": spec.placeholder,
            "max_length": spec.max_length,
            "kind": spec.kind,
            "choices": list(spec.choices),
        }

    return {
        "common_fields": [_serialize_spec(spec) for spec in COMMON_FIELD_SPECS],
        "by_record_type": {
            rt: [_serialize_spec(spec) for spec in specs] for rt, specs in RECORD_TYPE_FIELD_SPECS.items()
        },
    }


CONTEXTUAL_FACET_KEYS: dict[str, str] = {
    Material.RecordType.PATENT: "legal_status",
    Material.RecordType.PROJECT: "project_stage",
    Material.RecordType.THESIS: "degree_level",
    Material.RecordType.TEACHING: "semester",
}

SEARCH_INDEXED_EXTRA_KEYS: tuple[str, ...] = ("legal_status", "project_stage", "degree_level", "semester")


def contextual_facet_spec(record_type: str) -> MetadataFieldSpec | None:
    key = CONTEXTUAL_FACET_KEYS.get(record_type or "")
    if not key:
        return None
    return ALL_FIELD_SPECS.get(key)


def extract_contextual_search_fields(material) -> dict[str, str]:
    extra = getattr(material, "extra_metadata", None)
    extra_dict = extra if isinstance(extra, dict) else {}
    active_key = CONTEXTUAL_FACET_KEYS.get(getattr(material, "record_type", "") or "")
    result: dict[str, str] = {}
    for key in SEARCH_INDEXED_EXTRA_KEYS:
        if key == active_key:
            raw = extra_dict.get(key)
            result[key] = str(raw).strip() if raw is not None else ""
        else:
            result[key] = ""
    return result
