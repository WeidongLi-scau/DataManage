import re
import sys

IMAGE_PREVIEW_FORMATS = {
    ".png": ("PNG", "image/png"),
    ".jpg": ("JPEG", "image/jpeg"),
    ".jpeg": ("JPEG", "image/jpeg"),
    ".webp": ("WEBP", "image/webp"),
    ".gif": ("GIF", "image/gif"),
    ".tif": ("TIFF", "image/tiff"),
    ".tiff": ("TIFF", "image/tiff"),
}
TIFF_PREVIEW_EXTENSIONS = {".tif", ".tiff"}
TIFF_MAX_PAGES = 50
MAX_IMAGE_PIXELS = 25_000_000

LEGACY_OFFICE_PREVIEW_EXTENSIONS = {".doc", ".xls", ".ppt"}
OFFICE_PREVIEW_EXTENSIONS = {".docx", ".pptx", ".xlsx", ".docm"} | LEGACY_OFFICE_PREVIEW_EXTENSIONS
OFFICE_MIME_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".docm": "application/vnd.ms-word.document.macroEnabled.12",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".doc": "application/msword",
    ".xls": "application/vnd.ms-excel",
    ".ppt": "application/vnd.ms-powerpoint",
}

MARKDOWN_PREVIEW_EXTENSIONS = {".md", ".markdown"}
CSV_PREVIEW_EXTENSIONS = {".csv"}
TSV_PREVIEW_EXTENSIONS = {".tsv"}
XLSX_PREVIEW_EXTENSIONS = {".xlsx"}
IPYNB_PREVIEW_EXTENSIONS = {".ipynb"}
VIDEO_PREVIEW_EXTENSIONS = {".mp4", ".webm", ".mov"}
AUDIO_PREVIEW_EXTENSIONS = {".mp3", ".wav", ".ogg", ".flac", ".m4a"}
MEDIA_PREVIEW_EXTENSIONS = VIDEO_PREVIEW_EXTENSIONS | AUDIO_PREVIEW_EXTENSIONS
MEDIA_PREVIEW_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
}
PREVIEW_XLSX_MAX_SHEETS = 10
PREVIEW_TABLE_PAGE_SIZE = 100
PREVIEW_IPYNB_MAX_CELLS = 200
PREVIEW_IPYNB_MAX_OUTPUTS = 20
PREVIEW_IPYNB_MAX_IMAGE_BYTES = 512 * 1024
CODE_TEXT_PREVIEW_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".xml",
    ".sql",
    ".sh",
    ".bash",
    ".zsh",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cc",
    ".java",
    ".go",
    ".rs",
    ".r",
    ".tex",
    ".bib",
    ".m",
    ".log",
    ".env",
    ".gitignore",
}
PREVIEW_CODE_MAX_LINES = 5000
TEXT_PREVIEW_EXTENSIONS = (
    MARKDOWN_PREVIEW_EXTENSIONS | CSV_PREVIEW_EXTENSIONS | TSV_PREVIEW_EXTENSIONS | CODE_TEXT_PREVIEW_EXTENSIONS
)

TEXT_PREVIEW_MIME_TYPES = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "application/toml",
    ".ini": "text/plain",
    ".cfg": "text/plain",
    ".conf": "text/plain",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".ts": "text/typescript",
    ".tsx": "text/tsx",
    ".jsx": "text/jsx",
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".scss": "text/x-scss",
    ".xml": "application/xml",
    ".sql": "application/sql",
    ".sh": "application/x-sh",
    ".bash": "application/x-sh",
    ".zsh": "application/x-sh",
    ".c": "text/x-csrc",
    ".h": "text/x-chdr",
    ".cpp": "text/x-c++src",
    ".hpp": "text/x-c++hdr",
    ".cc": "text/x-c++src",
    ".java": "text/x-java-source",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".r": "text/x-r-source",
    ".tex": "application/x-tex",
    ".m": "text/x-matlab",
    ".bib": "application/x-bibtex",
    ".log": "text/plain",
    ".env": "text/plain",
    ".gitignore": "text/plain",
}

ARCHIVE_PREVIEW_EXTENSIONS = {".zip"}
ARCHIVE_PREVIEW_MIME_TYPES = {
    ".zip": "application/zip",
}

PREVIEWABLE_EXTENSIONS = (
    {".pdf"}
    | set(IMAGE_PREVIEW_FORMATS)
    | OFFICE_PREVIEW_EXTENSIONS
    | TEXT_PREVIEW_EXTENSIONS
    | IPYNB_PREVIEW_EXTENSIONS
    | MEDIA_PREVIEW_EXTENSIONS
    | ARCHIVE_PREVIEW_EXTENSIONS
    | {".tar", ".tgz", ".tar.gz", ".tbz2", ".tar.bz2", ".txz", ".tar.xz", ".7z", ".rar"}
)

_SAFE_MD_TAGS = {
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "br",
    "hr",
    "blockquote",
    "pre",
    "code",
    "em",
    "strong",
    "del",
    "s",
    "sub",
    "sup",
    "ul",
    "ol",
    "li",
    "dl",
    "dt",
    "dd",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "a",
    "img",
    "kbd",
    "mark",
    "details",
    "summary",
    "span",
    "div",
}
_SAFE_MD_CLEAN_CONTENT_TAGS = {"script", "style", "iframe", "object", "embed", "svg", "math"}
_SAFE_MD_ATTRIBUTES = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "height"},
    "th": {"align", "colspan", "rowspan"},
    "td": {"align", "colspan", "rowspan"},
    "ol": {"start"},
}
_SAFE_MD_URL_SCHEMES = {"http", "https", "mailto"}

_ZIP_MEMBER_SANDBOX_CSP = "default-src 'none'; sandbox; object-src 'none'; base-uri 'none'"
_ZIP_ACTIVE_WEB_EXTENSIONS = frozenset({".html", ".htm", ".xhtml", ".svg", ".svgz", ".xml", ".js", ".mjs", ".cjs"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_FENCE_START_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_BACKTICK_RUN_RE = re.compile(r"`+")
_DISPLAY_DOLLAR_RE = re.compile(r"\$\$(.+?)\$\$", re.S)
_INLINE_DOLLAR_RE = re.compile(r"(?<![\\$\w])\$(?!\s)([^\n$]+?)(?<!\s)(?<!\\)\$(?![\w$])")
_PLAIN_NO_HIGHLIGHT_EXTS = frozenset({".txt", ".log", ".env", ".gitignore", ".csv", ".tsv", ".html", ".htm"})
_PYGMENTS_MAX_BYTES = 512 * 1024
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class PreviewRateLimitError(Exception):
    """Raised when a user exceeds the preview request rate limit."""


def _pkg_attr(name: str, default=None):
    pkg = sys.modules.get("library.services.preview")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    return default


__all__ = [
    "ARCHIVE_PREVIEW_EXTENSIONS",
    "ARCHIVE_PREVIEW_MIME_TYPES",
    "AUDIO_PREVIEW_EXTENSIONS",
    "CODE_TEXT_PREVIEW_EXTENSIONS",
    "CSV_PREVIEW_EXTENSIONS",
    "IMAGE_PREVIEW_FORMATS",
    "IPYNB_PREVIEW_EXTENSIONS",
    "LEGACY_OFFICE_PREVIEW_EXTENSIONS",
    "MARKDOWN_PREVIEW_EXTENSIONS",
    "MAX_IMAGE_PIXELS",
    "MEDIA_PREVIEW_EXTENSIONS",
    "MEDIA_PREVIEW_MIME_TYPES",
    "OFFICE_MIME_TYPES",
    "OFFICE_PREVIEW_EXTENSIONS",
    "PREVIEWABLE_EXTENSIONS",
    "PREVIEW_CODE_MAX_LINES",
    "PREVIEW_IPYNB_MAX_CELLS",
    "PREVIEW_IPYNB_MAX_IMAGE_BYTES",
    "PREVIEW_IPYNB_MAX_OUTPUTS",
    "PREVIEW_TABLE_PAGE_SIZE",
    "PREVIEW_XLSX_MAX_SHEETS",
    "PreviewRateLimitError",
    "TEXT_PREVIEW_EXTENSIONS",
    "TEXT_PREVIEW_MIME_TYPES",
    "TIFF_MAX_PAGES",
    "TIFF_PREVIEW_EXTENSIONS",
    "TSV_PREVIEW_EXTENSIONS",
    "VIDEO_PREVIEW_EXTENSIONS",
    "XLSX_PREVIEW_EXTENSIONS",
    "_ANSI_ESCAPE_RE",
    "_BACKTICK_RUN_RE",
    "_DISPLAY_DOLLAR_RE",
    "_FENCE_START_RE",
    "_INLINE_DOLLAR_RE",
    "_PLAIN_NO_HIGHLIGHT_EXTS",
    "_PYGMENTS_MAX_BYTES",
    "_SAFE_MD_ATTRIBUTES",
    "_SAFE_MD_CLEAN_CONTENT_TAGS",
    "_SAFE_MD_TAGS",
    "_SAFE_MD_URL_SCHEMES",
    "_SHA256_HEX_RE",
    "_ZIP_ACTIVE_WEB_EXTENSIONS",
    "_ZIP_MEMBER_SANDBOX_CSP",
    "_pkg_attr",
]
