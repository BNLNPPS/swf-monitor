"""Runtime policy for the independent dev deployment on pandaserver02."""
import json
from .settings import *  # noqa: F403

DEV_REVISIONS = json.loads((BASE_DIR.parents[1] / "revisions.json").read_text())
if not DEV_REVISIONS or MONITOR_PREFIX != "/swf-monitor-dev" or PUBLIC_PREFIX != "/dev" or DEBUG:
    raise RuntimeError("Invalid development monitor configuration")
# Keep the shared Channels notification bus. Only Django's application cache is private.
CACHES["default"]["KEY_PREFIX"] = "swf-monitor-dev"
SESSION_COOKIE_NAME = "swfdevsession"
CSRF_COOKIE_NAME = "swfdevcsrf"
SESSION_COOKIE_PATH = CSRF_COOKIE_PATH = MONITOR_PREFIX + "/"
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
FILE_UPLOAD_TEMP_DIR = SWF_TMP_DIR

# No private dialog or board content in the shared SWF database.
DATABASES["tc_personal"] = {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": "/data/wenauseic/swf-dev/personal/teamcomms.sqlite3",
    "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 10},
}
