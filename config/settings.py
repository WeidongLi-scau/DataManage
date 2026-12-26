import os
from pathlib import Path
import sys
from urllib.parse import quote, urlsplit, urlunsplit

from django.core.exceptions import ImproperlyConfigured


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_str(name: str, default: str = "") -> str:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip()


def _env_tuple(name: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


BASE_DIR = Path(__file__).resolve().parent.parent
TESTING = (len(sys.argv) > 1 and sys.argv[1] == "test") or ("pytest" in sys.modules)
DEBUG = os.environ.get("DJANGO_DEBUG", "0") == "1"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "local-development-only-secret-key")
if not DEBUG and not TESTING and (len(SECRET_KEY) < 50 or "replace-with" in SECRET_KEY):
    raise ImproperlyConfigured("Set a unique, strong DJANGO_SECRET_KEY before production startup.")
ALLOWED_HOSTS = [
    host.strip() for host in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if host.strip()
]
CSRF_TRUSTED_ORIGINS = [
    origin.strip() for origin in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if origin.strip()
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_rq",
    "library.apps.LibraryConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "library.middleware.RequestIDMiddleware",
    "library.middleware.StrictCSPMiddleware",
    "library.middleware.AgentAPIMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "library.middleware.PasswordChangeRequiredMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "library.context_processors.account_flags",
            ],
        },
    },
]
WSGI_APPLICATION = "config.wsgi.application"

if os.environ.get("DB_ENGINE", "sqlite") == "postgres":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("DATABASE_NAME", "teaminfo"),
            "USER": os.environ.get("DATABASE_USER", "teaminfo"),
            "PASSWORD": os.environ.get("DATABASE_PASSWORD", ""),
            "HOST": os.environ.get("DATABASE_HOST", "db"),
            "PORT": os.environ.get("DATABASE_PORT", "5432"),
            "CONN_MAX_AGE": 60,
            "CONN_HEALTH_CHECKS": True,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": os.environ.get("SQLITE_PATH", BASE_DIR / "data" / "teaminfo.sqlite3"),
            "OPTIONS": {
                "timeout": 15,
                "transaction_mode": "IMMEDIATE",
            },
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = Path(os.environ.get("STATIC_ROOT") or (BASE_DIR / "staticfiles"))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"
            if (not DEBUG and not TESTING)
            else "django.contrib.staticfiles.storage.StaticFilesStorage"
        )
    },
}
DATA_ROOT = Path(os.environ.get("DATA_ROOT", BASE_DIR / "data"))
MEDIA_ROOT = DATA_ROOT / "files"
MEDIA_URL = "/private-files/"
FILE_UPLOAD_PERMISSIONS = 0o644
FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o755
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"
CSRF_FAILURE_VIEW = "library.views.system.csrf_failure"
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_AGE = 60 * 60 * 8
USER_SESSION_STALE_SECONDS = max(60, _env_int("USER_SESSION_STALE_SECONDS", max(SESSION_COOKIE_AGE, 86400)))
USER_SESSION_LAST_SEEN_THROTTLE_SECONDS = max(0, _env_int("USER_SESSION_LAST_SEEN_THROTTLE_SECONDS", 300))
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
X_FRAME_OPTIONS = "SAMEORIGIN"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
SILENCED_SYSTEM_CHECKS = ["security.W019"]  # X_FRAME_OPTIONS = "SAMEORIGIN" is required for PDF iframe previews.
ENABLE_HTTPS = os.environ.get("ENABLE_HTTPS", "0") == "1"
if ENABLE_HTTPS:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(os.environ.get("SECURE_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = os.environ.get("SECURE_HSTS_INCLUDE_SUBDOMAINS", "0") == "1"
    SECURE_HSTS_PRELOAD = os.environ.get("SECURE_HSTS_PRELOAD", "0") == "1"
    if not SECURE_HSTS_INCLUDE_SUBDOMAINS:
        SILENCED_SYSTEM_CHECKS.append("security.W005")
    if not SECURE_HSTS_PRELOAD:
        SILENCED_SYSTEM_CHECKS.append("security.W021")

TRUSTED_PROXY_CIDRS = [cidr.strip() for cidr in os.environ.get("TRUSTED_PROXY_CIDRS", "").split(",") if cidr.strip()]
LOGIN_THROTTLE_LIMIT = int(os.environ.get("LOGIN_THROTTLE_LIMIT", "5"))
LOGIN_THROTTLE_IP_LIMIT = int(os.environ.get("LOGIN_THROTTLE_IP_LIMIT", "20"))
LOGIN_THROTTLE_WINDOW_SECONDS = int(os.environ.get("LOGIN_THROTTLE_WINDOW_SECONDS", "300"))

DATA_UPLOAD_MAX_NUMBER_FILES = int(os.environ.get("DATA_UPLOAD_MAX_NUMBER_FILES", 1000))
DATA_UPLOAD_MAX_NUMBER_FIELDS = int(os.environ.get("DATA_UPLOAD_MAX_NUMBER_FIELDS", 10000))
MAX_UPLOAD_FILES = int(os.environ.get("MAX_UPLOAD_FILES", 500))
MAX_UPLOAD_SIZE = int(os.environ.get("MAX_UPLOAD_SIZE", 100 * 1024 * 1024))
MAX_BATCH_UPLOAD_SIZE = int(os.environ.get("MAX_BATCH_UPLOAD_SIZE", 1024 * 1024 * 1024))
MAX_CHUNKED_FILE_SIZE = max(1, int(os.environ.get("MAX_CHUNKED_FILE_SIZE", 2 * 1024 * 1024 * 1024)))
MAX_ACTIVE_CHUNKED_UPLOADS_PER_USER = max(1, _env_int("MAX_ACTIVE_CHUNKED_UPLOADS_PER_USER", 5))
MAX_CHUNKED_STAGED_BYTES_PER_USER = max(1, _env_int("MAX_CHUNKED_STAGED_BYTES_PER_USER", 4 * 1024 * 1024 * 1024))
MAX_CHUNKED_STAGED_BYTES_TOTAL = max(1, _env_int("MAX_CHUNKED_STAGED_BYTES_TOTAL", 16 * 1024 * 1024 * 1024))
UPLOAD_CHUNKED_PART_SIZE = max(1, int(os.environ.get("UPLOAD_CHUNKED_PART_SIZE", 20 * 1024 * 1024)))
UPLOAD_CHUNK_MAX_FILES = max(1, int(os.environ.get("UPLOAD_CHUNK_MAX_FILES", 50)))
UPLOAD_CHUNK_MAX_SIZE_MB = max(1, int(os.environ.get("UPLOAD_CHUNK_MAX_SIZE_MB", 200)))
PREVIEW_TEXT_MAX_BYTES = int(os.environ.get("PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024))
PREVIEW_CSV_MAX_ROWS = int(os.environ.get("PREVIEW_CSV_MAX_ROWS", 500))
PREVIEW_CSV_MAX_COLS = int(os.environ.get("PREVIEW_CSV_MAX_COLS", 100))
PREVIEW_TIFF_MAX_PAGES = max(1, _env_int("PREVIEW_TIFF_MAX_PAGES", 50))
PREVIEW_XLSX_MAX_SHEETS = max(1, _env_int("PREVIEW_XLSX_MAX_SHEETS", 10))
PREVIEW_ZIP_MAX_ENTRIES = max(1, _env_int("PREVIEW_ZIP_MAX_ENTRIES", 500))
PREVIEW_ZIP_MAX_COMPRESSION_RATIO = max(1, _env_int("PREVIEW_ZIP_MAX_COMPRESSION_RATIO", 100))
MAX_IMAGE_PIXELS = max(1, _env_int("MAX_IMAGE_PIXELS", 25_000_000))
PREVIEW_RATE_LIMIT = int(os.environ.get("PREVIEW_RATE_LIMIT", 120))
PREVIEW_RATE_WINDOW_SECONDS = int(os.environ.get("PREVIEW_RATE_WINDOW_SECONDS", 60))
AGENT_API_ALLOWED_CIDRS = [
    cidr.strip() for cidr in os.environ.get("AGENT_API_ALLOWED_CIDRS", "").split(",") if cidr.strip()
]
AGENT_API_RATE_LIMIT = int(os.environ.get("AGENT_API_RATE_LIMIT", PREVIEW_RATE_LIMIT))
AGENT_API_RATE_WINDOW_SECONDS = max(
    1, int(os.environ.get("AGENT_API_RATE_WINDOW_SECONDS", PREVIEW_RATE_WINDOW_SECONDS))
)
AGENT_API_MAX_TEXT_SLICE = max(1, int(os.environ.get("AGENT_API_MAX_TEXT_SLICE", 50000)))
AGENT_API_IP_FAIL_LIMIT = max(1, int(os.environ.get("AGENT_API_IP_FAIL_LIMIT", "30")))
AGENT_API_IP_FAIL_WINDOW_SECONDS = max(1, int(os.environ.get("AGENT_API_IP_FAIL_WINDOW_SECONDS", "60")))
API_AUTH_AUDIT_WINDOW_SECONDS = max(1, _env_int("API_AUTH_AUDIT_WINDOW_SECONDS", 60))
API_AUTH_AUDIT_BURST = max(1, _env_int("API_AUTH_AUDIT_BURST", 10))
PUBLICATION_EXPORT_MAX_ROWS = max(1, _env_int("PUBLICATION_EXPORT_MAX_ROWS", 2000))
SEARCH_EXPORT_MAX_ROWS = max(1, _env_int("SEARCH_EXPORT_MAX_ROWS", 2000))
MAX_ACTIVE_PATS_PER_USER = max(1, int(os.environ.get("MAX_ACTIVE_PATS_PER_USER", "50")))
MAX_PAT_TTL_DAYS = max(0, int(os.environ.get("MAX_PAT_TTL_DAYS", "365")))
TEAMINFO_SERVER_VERSION = os.environ.get("TEAMINFO_SERVER_VERSION", "1.0.0").strip() or "1.0.0"
TEAMINFO_SKILL_VERSION = os.environ.get("TEAMINFO_SKILL_VERSION", "1.0.0").strip() or "1.0.0"
TEAMINFO_MIN_SKILL_VERSION = os.environ.get("TEAMINFO_MIN_SKILL_VERSION", "1.0.0").strip() or "1.0.0"
PASSAGE_RANK_VECTOR = os.environ.get("PASSAGE_RANK_VECTOR", "0") == "1"
MEILI_ENABLED = os.environ.get("MEILI_ENABLED", "1" if os.environ.get("DB_ENGINE") == "postgres" else "0") == "1"
MEILI_URL = os.environ.get("MEILI_URL", "http://127.0.0.1:7700")
MEILI_MASTER_KEY = os.environ.get("MEILI_MASTER_KEY", "")
MEILI_INDEX = os.environ.get("MEILI_INDEX", "teaminfo_documents")
MEILI_MAX_TOTAL_HITS = max(1, int(os.environ.get("MEILI_MAX_TOTAL_HITS", "50000")))
MEILI_REQUIRED_FOR_READY = _env_bool("MEILI_REQUIRED_FOR_READY", False)
_RAW_MEILI_CB_FAILURE_THRESHOLD = os.environ.get("MEILI_CB_FAILURE_THRESHOLD")
if _RAW_MEILI_CB_FAILURE_THRESHOLD is not None and _RAW_MEILI_CB_FAILURE_THRESHOLD.strip():
    MEILI_CB_FAILURE_THRESHOLD = max(1, int(_RAW_MEILI_CB_FAILURE_THRESHOLD.strip()))
else:
    MEILI_CB_FAILURE_THRESHOLD = max(1, _env_int("MEILI_CIRCUIT_FAILURE_THRESHOLD", 5))
MEILI_CB_OPEN_SECONDS = max(1, _env_int("MEILI_CB_OPEN_SECONDS", 30))
MEILI_CB_FAILURE_WINDOW_SECONDS = max(1, _env_int("MEILI_CB_FAILURE_WINDOW_SECONDS", 60))
DEV_SYNC_FILE_PROCESSING = (
    os.environ.get(
        "DEV_SYNC_FILE_PROCESSING",
        "0" if os.environ.get("DB_ENGINE") == "postgres" else "1",
    )
    == "1"
)
RQ_PROCESS_TIMEOUT = int(os.environ.get("RQ_PROCESS_TIMEOUT", "600"))
RQ_MAX_QUEUE_DEPTH = int(os.environ.get("RQ_MAX_QUEUE_DEPTH", "500"))
RQ_MIN_WORKERS = max(0, _env_int("RQ_MIN_WORKERS", 0))
STALE_PROCESSING_MINUTES = int(os.environ.get("STALE_PROCESSING_MINUTES", "15"))
OCR_ENABLED = os.environ.get("OCR_ENABLED", "1").strip().lower() in {"1", "true", "yes"}
OCR_BACKEND = os.environ.get("OCR_BACKEND", "auto").strip().lower() or "auto"
OCR_HTTP_URL = os.environ.get("OCR_HTTP_URL", "").strip()
OCR_HTTP_TOKEN = os.environ.get("OCR_HTTP_TOKEN", "").strip()
OCR_TIMEOUT_SECONDS = max(1, int(os.environ.get("OCR_TIMEOUT_SECONDS", "120")))
OCR_MIN_CHARS_PER_PAGE = max(1, int(os.environ.get("OCR_MIN_CHARS_PER_PAGE", "30")))
OCR_MAX_PAGES = max(1, int(os.environ.get("OCR_MAX_PAGES", "100")))
SEMANTIC_SEARCH_ENABLED = os.environ.get("SEMANTIC_SEARCH_ENABLED", "0").strip().lower() in {"1", "true", "yes"}
EMBEDDING_API_URL = os.environ.get("EMBEDDING_API_URL", "").strip()
EMBEDDING_API_KEY = os.environ.get("EMBEDDING_API_KEY", "").strip()
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "").strip()
EMBEDDING_DIMENSIONS = max(1, int(os.environ.get("EMBEDDING_DIMENSIONS", "1024")))
EMBEDDING_TIMEOUT_SECONDS = max(1, int(os.environ.get("EMBEDDING_TIMEOUT_SECONDS", "10")))
EMBEDDING_QUERY_TIMEOUT_SECONDS = max(1, _env_int("EMBEDDING_QUERY_TIMEOUT_SECONDS", 2))
EMBEDDING_SEND_DIMENSIONS = _env_bool("EMBEDDING_SEND_DIMENSIONS", False)
EMBEDDING_MAX_RESPONSE_BYTES = max(1, _env_int("EMBEDDING_MAX_RESPONSE_BYTES", 4 * 1024 * 1024))
EMBEDDING_CB_FAILURE_THRESHOLD = max(1, _env_int("EMBEDDING_CB_FAILURE_THRESHOLD", 5))
EMBEDDING_CB_OPEN_SECONDS = max(1, _env_int("EMBEDDING_CB_OPEN_SECONDS", 30))
EMBEDDING_CB_FAILURE_WINDOW_SECONDS = max(1, _env_int("EMBEDDING_CB_FAILURE_WINDOW_SECONDS", 60))
HYBRID_EMBED_BATCH_SIZE = max(1, min(_env_int("HYBRID_EMBED_BATCH_SIZE", 32), 128))
HYBRID_EMBED_CACHE_TTL = max(1, _env_int("HYBRID_EMBED_CACHE_TTL", 604800))
HYBRID_QUERY_EMBED_CACHE_TTL = max(1, _env_int("HYBRID_QUERY_EMBED_CACHE_TTL", 60))
OCR_HTTP_MAX_RESPONSE_BYTES = max(1024, _env_int("OCR_HTTP_MAX_RESPONSE_BYTES", 16 * 1024 * 1024))
WATERMARK_DISK_CACHE_DIR = _env_str("WATERMARK_DISK_CACHE_DIR", "")
WATERMARK_DISK_CACHE_TTL_SECONDS = max(0, _env_int("WATERMARK_DISK_CACHE_TTL_SECONDS", 300))
WATERMARK_DISK_CACHE_BUCKET_SECONDS = max(1, _env_int("WATERMARK_DISK_CACHE_BUCKET_SECONDS", 300))
WATERMARK_DISK_CACHE_MAX_BYTES = max(0, _env_int("WATERMARK_DISK_CACHE_MAX_BYTES", 2 * 1024 * 1024 * 1024))
NOTIFICATION_WEBHOOK_ENABLED = os.environ.get("NOTIFICATION_WEBHOOK_ENABLED", "0").strip().lower() in {
    "1",
    "true",
    "yes",
}
NOTIFICATION_WEBHOOK_STRICT_DNS = _env_bool("NOTIFICATION_WEBHOOK_STRICT_DNS", True)
NOTIFICATION_WEBHOOK_ALLOWED_HOSTS = tuple(
    host.rstrip(".").lower() for host in _env_tuple("NOTIFICATION_WEBHOOK_ALLOWED_HOSTS") if host.rstrip(".")
)
NOTIFICATION_WEBHOOK_SECRET_KEY = os.environ.get("NOTIFICATION_WEBHOOK_SECRET_KEY", "")
NOTIFICATION_WEBHOOK_FALLBACK_KEYS = _env_tuple("NOTIFICATION_WEBHOOK_FALLBACK_KEYS")
NOTIFICATION_WEBHOOK_TIMEOUT = max(1, _env_int("NOTIFICATION_WEBHOOK_TIMEOUT", 5))
NOTIFICATION_WEBHOOK_ALLOW_PRIVATE_URLS = _env_bool("NOTIFICATION_WEBHOOK_ALLOW_PRIVATE_URLS", False)
NOTIFICATION_EMAIL_ENABLED = os.environ.get("NOTIFICATION_EMAIL_ENABLED", "0").strip().lower() in {"1", "true", "yes"}
PUBLIC_BASE_URL = _env_str("PUBLIC_BASE_URL", "").rstrip("/")
EMAIL_BACKEND = (
    _env_str("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
    or "django.core.mail.backends.smtp.EmailBackend"
)
EMAIL_HOST = _env_str("EMAIL_HOST", "localhost")
EMAIL_PORT = max(1, _env_int("EMAIL_PORT", 25))
EMAIL_HOST_USER = _env_str("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = _env_bool("EMAIL_USE_TLS", False)
EMAIL_USE_SSL = _env_bool("EMAIL_USE_SSL", False)
if EMAIL_USE_TLS and EMAIL_USE_SSL:
    raise ImproperlyConfigured("EMAIL_USE_TLS and EMAIL_USE_SSL cannot both be True.")
DEFAULT_FROM_EMAIL = _env_str("DEFAULT_FROM_EMAIL", "webmaster@localhost") or "webmaster@localhost"
NGINX_X_ACCEL_REDIRECT_PREFIX = os.environ.get("NGINX_X_ACCEL_REDIRECT_PREFIX", "").strip().rstrip("/")
LOG_FORMAT = os.environ.get("LOG_FORMAT", "text").strip().lower() or "text"
METRICS_BEARER_TOKEN = os.environ.get("METRICS_BEARER_TOKEN", "").strip()
METRICS_ALLOWLIST = [entry.strip() for entry in os.environ.get("METRICS_ALLOWLIST", "").split(",") if entry.strip()]
METRICS_DB_CACHE_TTL_SECONDS = max(0, _env_int("METRICS_DB_CACHE_TTL_SECONDS", 15))
TELEMETRY_ENABLED = _env_bool("TELEMETRY_ENABLED", True)
MEDIA_MIN_FREE_BYTES = max(0, int(os.environ.get("MEDIA_MIN_FREE_BYTES", 100 * 1024 * 1024)))
PENDING_UPLOAD_TTL_SECONDS = max(0, _env_int("PENDING_UPLOAD_TTL_SECONDS", 86400))
AUDIT_LOG_RETENTION_DAYS = max(0, _env_int("AUDIT_LOG_RETENTION_DAYS", 0))
NOTIFICATION_RETENTION_DAYS = max(0, _env_int("NOTIFICATION_RETENTION_DAYS", 0))
CHUNKED_UPLOAD_RETENTION_DAYS = max(0, _env_int("CHUNKED_UPLOAD_RETENTION_DAYS", 7))
BACKUP_STATUS_FILE = Path(os.environ.get("BACKUP_STATUS_FILE") or (DATA_ROOT / "backup-status" / "status.json"))
BACKUP_STALE_HOURS = max(1, _env_int("BACKUP_STALE_HOURS", 36))
MAINTENANCE_STALE_HOURS = max(1, _env_int("MAINTENANCE_STALE_HOURS", 24))
SYSTEM_OPS_MAX_QUEUE_DEPTH = max(0, _env_int("SYSTEM_OPS_MAX_QUEUE_DEPTH", 500))
AUTH_OIDC_ENABLED = os.environ.get("AUTH_OIDC_ENABLED", "0").strip().lower() in {"1", "true", "yes"}
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "").strip()
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "").strip()
OIDC_ISSUER = os.environ.get("OIDC_ISSUER", "").strip()
OIDC_AUTHORIZE_URL = os.environ.get("OIDC_AUTHORIZE_URL", "").strip()
OIDC_TOKEN_URL = os.environ.get("OIDC_TOKEN_URL", "").strip()
OIDC_USERINFO_URL = os.environ.get("OIDC_USERINFO_URL", "").strip()
OIDC_JWKS_URI = _env_str("OIDC_JWKS_URI", "")
OIDC_REDIRECT_URI = os.environ.get("OIDC_REDIRECT_URI", "").strip()
OIDC_SCOPE = _env_str("OIDC_SCOPE", "openid profile email") or "openid profile email"
OIDC_TIMEOUT_SECONDS = max(1, _env_int("OIDC_TIMEOUT_SECONDS", 10))
OIDC_JWKS_CACHE_TTL = max(0, _env_int("OIDC_JWKS_CACHE_TTL", 300))
OIDC_ALLOWED_ALGS = _env_tuple("OIDC_ALLOWED_ALGS", ("RS256", "ES256", "PS256", "EdDSA"))
OIDC_AUTO_CREATE_USER = _env_bool("OIDC_AUTO_CREATE_USER", False)
OIDC_AUTO_LINK_VERIFIED_EMAIL = _env_bool("OIDC_AUTO_LINK_VERIFIED_EMAIL", False)
AUTH_LDAP_ENABLED = os.environ.get("AUTH_LDAP_ENABLED", "0").strip().lower() in {"1", "true", "yes"}
LDAP_SERVER_URL = os.environ.get("LDAP_SERVER_URL", "").strip()
LDAP_STARTTLS = _env_bool("LDAP_STARTTLS", False)
LDAP_CA_CERT_FILE = _env_str("LDAP_CA_CERT_FILE", "")
LDAP_BIND_DN = _env_str("LDAP_BIND_DN", "")
LDAP_BIND_PASSWORD = os.environ.get("LDAP_BIND_PASSWORD", "")
LDAP_USER_SEARCH_BASE = _env_str("LDAP_USER_SEARCH_BASE", "")
LDAP_USER_SEARCH_FILTER = _env_str("LDAP_USER_SEARCH_FILTER", "(uid={username})") or "(uid={username})"
LDAP_BIND_DN_TEMPLATE = os.environ.get("LDAP_BIND_DN_TEMPLATE", "").strip()
LDAP_USER_ATTR = os.environ.get("LDAP_USER_ATTR", "uid").strip() or "uid"
LDAP_AUTO_CREATE_USER = _env_bool("LDAP_AUTO_CREATE_USER", False)
TOTP_ENCRYPTION_KEY = os.environ.get("TOTP_ENCRYPTION_KEY", "")
TOTP_ENCRYPTION_FALLBACK_KEYS = _env_tuple("TOTP_ENCRYPTION_FALLBACK_KEYS")
TOTP_ALLOW_SECRET_KEY_FALLBACK = _env_bool("TOTP_ALLOW_SECRET_KEY_FALLBACK", True)
CLAMAV_HOST = os.environ.get("CLAMAV_HOST", "").strip()
CLAMAV_PORT = max(1, int(os.environ.get("CLAMAV_PORT", "3310")))
CLAMAV_FAIL_CLOSED = _env_bool("CLAMAV_FAIL_CLOSED", True)
UPLOAD_BLOCK_MACROS = os.environ.get("UPLOAD_BLOCK_MACROS", "0").strip().lower() in {"1", "true", "yes"}
UPLOAD_BLOCK_MALWARE = os.environ.get("UPLOAD_BLOCK_MALWARE", "1").strip().lower() in {"1", "true", "yes"}
UPLOAD_XLSX_MAX_UNCOMPRESSED_BYTES = max(1, _env_int("UPLOAD_XLSX_MAX_UNCOMPRESSED_BYTES", 50 * 1024 * 1024))
UPLOAD_XLSX_MAX_ZIP_RATIO = max(1, _env_int("UPLOAD_XLSX_MAX_ZIP_RATIO", 100))

# Track E: Research workflows, opt-in metadata enricher, deadline alerts & research stats
ENABLE_EXTERNAL_METADATA_ENRICHER = _env_bool("ENABLE_EXTERNAL_METADATA_ENRICHER", default=False)
EXTERNAL_METADATA_ENRICHER_TIMEOUT = max(1, min(30, _env_int("EXTERNAL_METADATA_ENRICHER_TIMEOUT", default=5)))
EXTERNAL_METADATA_ENRICHER_MAX_BYTES = max(
    4096, min(2 * 1024 * 1024, _env_int("EXTERNAL_METADATA_ENRICHER_MAX_BYTES", default=262144))
)
EXTERNAL_METADATA_ENRICHER_ALLOWED_HOSTS = tuple(
    host.rstrip(".").lower()
    for host in _env_tuple("EXTERNAL_METADATA_ENRICHER_ALLOWED_HOSTS", default=("api.crossref.org", "export.arxiv.org"))
    if host.rstrip(".")
)
REVIEW_DUE_SOON_DAYS = max(1, min(30, _env_int("REVIEW_DUE_SOON_DAYS", default=3)))
RESEARCH_STATS_CACHE_TTL = max(0, min(86400, _env_int("RESEARCH_STATS_CACHE_TTL", default=900)))


def _build_redis_url(host: str, port: int, db: int, password: str = "") -> str:
    auth = f":{quote(password, safe='')}@" if password else ""
    return f"redis://{auth}{host}:{port}/{db}"


_RAW_REDIS_URL = os.environ.get("REDIS_URL", "").strip()
_REDIS_HOST = _env_str("REDIS_HOST", "")
_REDIS_PORT = max(1, _env_int("REDIS_PORT", 6379))
_REDIS_DB = max(0, _env_int("REDIS_DB", 0))
_REDIS_PASSWORD = os.environ.get("REDIS_PASSWORD", "")

if _RAW_REDIS_URL:
    _REDIS_URL = _RAW_REDIS_URL
elif _REDIS_HOST:
    _REDIS_URL = _build_redis_url(_REDIS_HOST, _REDIS_PORT, _REDIS_DB, _REDIS_PASSWORD)
elif "REDIS_URL" not in os.environ:
    _REDIS_URL = _build_redis_url("127.0.0.1", _REDIS_PORT, _REDIS_DB, _REDIS_PASSWORD)
else:
    _REDIS_URL = ""

RQ_QUEUES = {
    "default": {
        "URL": _REDIS_URL,
        "DEFAULT_TIMEOUT": RQ_PROCESS_TIMEOUT,
    },
    "search": {
        "URL": _REDIS_URL,
        "DEFAULT_TIMEOUT": 300,
    },
    "notifications": {
        "URL": _REDIS_URL,
        "DEFAULT_TIMEOUT": 60,
    },
    "ocr": {
        "URL": _REDIS_URL,
        "DEFAULT_TIMEOUT": RQ_PROCESS_TIMEOUT,
    },
}
_CACHE_BACKEND = os.environ.get("CACHE_BACKEND", "").strip().lower()
_REDIS_CACHE_HOST = _env_str("REDIS_CACHE_HOST", "")
_REDIS_CACHE_PORT = max(1, _env_int("REDIS_CACHE_PORT", 6379))
_REDIS_CACHE_DB = max(0, _env_int("REDIS_CACHE_DB", 0))
_REDIS_CACHE_PASSWORD = (
    os.environ["REDIS_CACHE_PASSWORD"] if os.environ.get("REDIS_CACHE_PASSWORD", "") != "" else _REDIS_PASSWORD
)
_REDIS_CACHE_URL = os.environ.get("REDIS_CACHE_URL", "").strip()
if not _REDIS_CACHE_URL:
    if _REDIS_CACHE_HOST:
        _REDIS_CACHE_URL = _build_redis_url(
            _REDIS_CACHE_HOST, _REDIS_CACHE_PORT, _REDIS_CACHE_DB, _REDIS_CACHE_PASSWORD
        )
    elif _RAW_REDIS_URL:
        try:
            _parts = urlsplit(_RAW_REDIS_URL)
            _REDIS_CACHE_URL = urlunsplit((_parts.scheme, _parts.netloc, "/1", _parts.query, _parts.fragment))
        except ValueError:
            _REDIS_CACHE_URL = ""
_HAS_VALID_REDIS_URL = False
if _REDIS_CACHE_URL:
    try:
        _HAS_VALID_REDIS_URL = urlsplit(_REDIS_CACHE_URL).port != 0
    except ValueError:
        _HAS_VALID_REDIS_URL = False

if (
    not TESTING
    and _HAS_VALID_REDIS_URL
    and _CACHE_BACKEND != "locmem"
    and (_CACHE_BACKEND == "redis" or not DEV_SYNC_FILE_PROCESSING)
):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": _REDIS_CACHE_URL,
            "KEY_PREFIX": "teaminfo",
            "OPTIONS": {
                "socket_connect_timeout": 1,
                "socket_timeout": 1,
                "retry_on_timeout": False,
            },
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "teaminfo-local",
        }
    }

_IS_PRODUCTION_ENV = (
    os.environ.get("RUNNING_UNDER_COMPOSE", "").strip().lower() in {"1", "true", "yes"}
    or os.environ.get("DJANGO_ENV", "").strip().lower() == "production"
)
if (
    (TESTING or DEBUG)
    and not _IS_PRODUCTION_ENV
    and (
        os.environ.get("TEAMINFO_TEST_FAST_HASHERS") == "1"
        or (TESTING and os.environ.get("TEAMINFO_TEST_FAST_HASHERS") != "0")
    )
):
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "request_id": {
            "()": "library.middleware.RequestIDLogFilter",
        },
    },
    "formatters": {
        "standard": {
            "format": "%(asctime)s %(levelname)s [%(name)s] [%(request_id)s] %(message)s",
        },
        "json": {
            "()": "library.middleware.JsonLogFormatter",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "filters": ["request_id"],
            "formatter": "json" if LOG_FORMAT == "json" else "standard",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": os.environ.get("DJANGO_LOG_LEVEL", "INFO"),
    },
}
