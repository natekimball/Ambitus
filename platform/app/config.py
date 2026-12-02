"""All settings come from environment variables so the same image runs locally and on Fly."""
import os
from pathlib import Path


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip().lower() for x in os.environ.get(name, default).split(",") if x.strip()]


# Where everything persistent lives. On Fly this is the mounted volume.
DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
DB_PATH = DATA_DIR / "platform.db"
RUNS_DIR = DATA_DIR / "runs"      # one directory per run: Harbor's trial output lands here
TASK_STORE = DATA_DIR / "tasks"   # task versions: tasks/<task_id>/v<n>/ (immutable copies)

# Static task directories shipped with the app; registered (by directory name = task ID) at startup.
TASKS_SOURCE_DIR = Path(os.environ.get("TASKS_SOURCE_DIR", Path(__file__).resolve().parent.parent / "tasks"))
ENVIRONMENT_NAME = os.environ.get("ENVIRONMENT_NAME", "blender")

# Worker
MAX_CONCURRENCY = int(os.environ.get("MAX_CONCURRENCY", "4"))
LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", "60"))        # a run with no heartbeat for this long is presumed orphaned
HEARTBEAT_SECONDS = int(os.environ.get("HEARTBEAT_SECONDS", "10"))
RUN_DEADLINE_SLACK_SEC = int(os.environ.get("RUN_DEADLINE_SLACK_SEC", "900"))  # on top of task timeouts
SANDBOX_TTL_MINUTES = int(os.environ.get("SANDBOX_TTL_MINUTES", "150"))         # Daytona-side backstop
DAYTONA_CALL_TIMEOUT_SEC = int(os.environ.get("DAYTONA_CALL_TIMEOUT_SEC", "60"))
HARBOR_ENV_TYPE = os.environ.get("HARBOR_ENV_TYPE", "daytona")  # "docker" for local testing
JUDGE_MODEL = os.environ.get("JUDGE_MODEL", "claude-sonnet-5-5")

# Every sandbox we create carries this label, so cleanup only ever touches our own sandboxes
# (the Daytona org is shared with other projects).
SANDBOX_APP_LABEL = os.environ.get("SANDBOX_APP_LABEL", "nate-rollout-platform")

MODELS = [m.strip() for m in os.environ.get(
    "MODELS", "anthropic/claude-sonnet-5-5,anthropic/claude-opus-5-5,anthropic/claude-haiku-4-5-20251001"
).split(",") if m.strip()]
AGENT = os.environ.get("AGENT", "claude-code")

# Auth
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "dev-insecure-secret")
ALLOWED_EMAIL_DOMAINS = _list("ALLOWED_EMAIL_DOMAINS", "ambitus.ai")
ALLOWED_EMAILS = _list("ALLOWED_EMAILS", "natekimball1@gmail.com")
API_TOKENS = [t for t in os.environ.get("API_TOKENS", "").split(",") if t]  # bearer tokens for scripts
DEV_LOGIN = os.environ.get("DEV_LOGIN", "") == "1"  # local only: log in by typing an allowed email
SESSION_HTTPS_ONLY = os.environ.get("SESSION_HTTPS_ONLY", "") == "1"  # secure cookies in production


def email_allowed(email: str) -> bool:
    email = email.strip().lower()
    return email in ALLOWED_EMAILS or email.rsplit("@", 1)[-1] in ALLOWED_EMAIL_DOMAINS
