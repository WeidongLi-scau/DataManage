import os
from pathlib import Path
import sys
from urllib.parse import urlsplit, urlunsplit

from django.core.exceptions import ImproperlyConfigured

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
UPLOAD_CHUNK_MAX_FILES = max(1, int(os.environ.get("UPLOAD_CHUNK_MAX_FILES", 50)))
UPLOAD_CHUNK_MAX_SIZE_MB = max(1, int(os.environ.get("UPLOAD_CHUNK_MAX_SIZE_MB", 200)))
PREVIEW_TEXT_MAX_BYTES = int(os.environ.get("PREVIEW_TEXT_MAX_BYTES", 2 * 1024 * 1024))
PREVIEW_CSV_MAX_ROWS = int(os.environ.get("PREVIEW_CSV_MAX_ROWS", 500))
PREVIEW_CSV_MAX_COLS = int(os.environ.get("PREVIEW_CSV_MAX_COLS", 100))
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
MAX_ACTIVE_PATS_PER_USER = max(1, int(os.environ.get("MAX_ACTIVE_PATS_PER_USER", "50")))
TEAMINFO_SERVER_VERSION = os.environ.get("TEAMINFO_SERVER_VERSION", "1.0.0").strip() or "1.0.0"
TEAMINFO_SKILL_VERSION = os.environ.get("TEAMINFO_SKILL_VERSION", "1.0.0").strip() or "1.0.0"
TEAMINFO_MIN_SKILL_VERSION = os.environ.get("TEAMINFO_MIN_SKILL_VERSION", "1.0.0").strip() or "1.0.0"
MEILI_ENABLED = os.environ.get("MEILI_ENABLED", "1" if os.environ.get("DB_ENGINE") == "postgres" else "0") == "1"
MEILI_URL = os.environ.get("MEILI_URL", "http://127.0.0.1:7700")
MEILI_MASTER_KEY = os.environ.get("MEILI_MASTER_KEY", "")
MEILI_INDEX = os.environ.get("MEILI_INDEX", "teaminfo_documents")
MEILI_MAX_TOTAL_HITS = max(1, int(os.environ.get("MEILI_MAX_TOTAL_HITS", "50000")))
DEV_SYNC_FILE_PROCESSING = (
    os.environ.get(
        "DEV_SYNC_FILE_PROCESSING",
        "0" if os.environ.get("DB_ENGINE") == "postgres" else "1",
    )
    == "1"
)
RQ_PROCESS_TIMEOUT = int(os.environ.get("RQ_PROCESS_TIMEOUT", "600"))
RQ_MAX_QUEUE_DEPTH = int(os.environ.get("RQ_MAX_QUEUE_DEPTH", "500"))
STALE_PROCESSING_MINUTES = int(os.environ.get("STALE_PROCESSING_MINUTES", "15"))
NGINX_X_ACCEL_REDIRECT_PREFIX = os.environ.get("NGINX_X_ACCEL_REDIRECT_PREFIX", "").strip().rstrip("/")
_REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")
RQ_QUEUES = {
    "default": {
        "URL": _REDIS_URL,
        "DEFAULT_TIMEOUT": RQ_PROCESS_TIMEOUT,
    },
    "search": {
        "URL": _REDIS_URL,
        "DEFAULT_TIMEOUT": 300,
    },
}
_CACHE_BACKEND = os.environ.get("CACHE_BACKEND", "").strip().lower()
_REDIS_CACHE_URL = os.environ.get("REDIS_CACHE_URL", "").strip()
if not _REDIS_CACHE_URL:
    _RAW_REDIS_URL = os.environ.get("REDIS_URL", "").strip()
    if _RAW_REDIS_URL:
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
if TESTING or (os.environ.get("TEAMINFO_TEST_FAST_HASHERS") == "1" and not _IS_PRODUCTION_ENV):
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": os.environ.get("DJANGO_LOG_LEVEL", "INFO"),
    },
}
