"""Start one development process from a fixed release, including during rollback."""
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import sys

ROOT = Path("/data/wenauseic/swf-dev")
RELEASE = Path.cwd()
PORTS = {"web": 8010, "mcp": 8011}
MODULES = {
    "teamcomms-ai/src": ("teamcomms",),
    "swf-monitor/src": ("monitor_app", "swf_monitor_project"),
    "swf-epicprod": ("pcs", "swf_epicprod"),
    "swf-common-lib/src": ("swf_common_lib",),
    "swf-testbed/src": ("swf_agent_lib",),
    "site-canary": ("canary",),
    "snapper-ai": ("snapper_ai",),
    "rucio-eic-mcp-server": ("rucio_eic_mcp_server",),
}


def configure():
    venv = ROOT / "venv"
    if (RELEASE.parent != ROOT / "releases" or Path(sys.prefix).resolve() != venv
            or Path(__file__).resolve() != RELEASE / "swf-monitor/deploy/dev/run.py"
            or not sys.flags.isolated):
        raise RuntimeError("Expected the isolated development runtime")
    stdlib = (Path("/usr/lib64/python3.11"), Path("/usr/lib/python3.11"))
    for path in sys.path:
        resolved = Path(path).resolve()
        if not (resolved.is_relative_to(venv) or resolved == Path("/usr/lib64/python311.zip")
                or (any(resolved.is_relative_to(base) for base in stdlib)
                    and "site-packages" not in resolved.parts)):
            raise RuntimeError(f"Unexpected Python search path: {path}")
    sys.path[:0] = [str(RELEASE / directory) for directory in MODULES]
    for directory, names in MODULES.items():
        for name in names:
            spec = importlib.util.find_spec(name)
            if not spec or not spec.origin or not Path(spec.origin).resolve().is_relative_to(RELEASE / directory):
                raise RuntimeError(f"Unexpected import for {name}: {spec}")
    revisions = json.loads((RELEASE / "revisions.json").read_text())
    dist = importlib.metadata.distribution("wrangle-ai")
    info = json.loads(dist.read_text("direct_url.json"))
    if (info["vcs_info"]["commit_id"] != revisions["wrangle-ai"]
            or not Path(dist.locate_file("")).resolve().is_relative_to(venv)):
        raise RuntimeError("Wrong development package: wrangle-ai")

    from decouple import RepositoryEnv
    env = RepositoryEnv("/opt/swf-monitor/config/env/production.env").data
    if env["DB_NAME"] != "swfdb" or env["DB_USER"] != "swf_runtime":
        raise RuntimeError("Expected swf_runtime on swfdb")
    # Use only service connections needed by the monitor. No bot or publisher.
    keys = {"SECRET_KEY", "SWF_ALLOWED_HOSTS", "MCP_BEARER_TOKEN", "SWF_API_TOKEN",
            "REDIS_URL", "REQUESTS_CA_BUNDLE", "NO_PROXY", "CORUN_BASE_URL",
            "CORUN_API_TOKEN", "PANDA_BASE_URL", "CANARY_PANDA_DSN", "X509_USER_PROXY"}
    prefixes = ("DB_", "PANDA_DB_", "IDDS_DB_", "CANARY_DB_", "ACTIVEMQ_",
                "SWF_TEAMCOMMS_", "AUTH0_", "RUCIO_")
    os.environ.update({k: v for k, v in env.items() if k in keys or k.startswith(prefixes)})
    tmp = ROOT / "tmp"
    prefix = "/swf-monitor-dev"
    host = "pandaserver02.sdcc.bnl.gov"
    os.environ.update(
        DJANGO_SETTINGS_MODULE="swf_monitor_project.dev_settings", DEBUG="False",
        SWF_DEPLOYMENT_SUBPATH=prefix, SWF_PUBLIC_PREFIX="/dev",
        SWF_MONITOR_URL="https://" + host + prefix, SWF_MONITOR_HTTP_URL="https://" + host + prefix,
        SWF_LOGIN_REDIRECT=prefix + "/home/", SWF_LOGOUT_REDIRECT=prefix + "/",
        SWF_HOME=str(ROOT), TMPDIR=str(tmp), SWF_TMP_DIR=str(tmp),
        XDG_CACHE_HOME=str(tmp / "cache"), HF_HOME=str(tmp / "huggingface"),
        RUCIO_MCP_MODULE_PATH=str(RELEASE / "rucio-eic-mcp-server/rucio_eic_mcp_server.py"),
        RUCIO_JLAB_TOKEN_FILE=str(tmp / "jlab.token"), RUCIO_BNL_TOKEN_FILE=str(tmp / "bnl.token"),
    )
    return revisions


def main(action):
    revisions = configure()
    # EL8's SQLite 3.26 predates Django's minimum. Use the installed
    # pysqlite3-binary dependency in these isolated dev processes only.
    import pysqlite3
    sys.modules["sqlite3"] = pysqlite3
    sys.modules["sqlite3.dbapi2"] = pysqlite3.dbapi2
    if action == "prepare":
        import django
        from django.core.management import call_command
        django.setup()
        from teamcomms.dialog.personal import initialize
        personal = ROOT / "personal"
        if (personal.resolve() != personal or personal.stat().st_uid != os.getuid()
                or personal.stat().st_mode & 0o077):
            raise RuntimeError("Expected private development storage")
        os.umask(0o077)
        initialize()
        call_command("collectstatic", interactive=False, verbosity=0)
        call_command("check")
        return
    import uvicorn
    if action == "web":
        from swf_monitor_project.asgi import application
    else:
        from swf_monitor_project.mcp_asgi import application

    async def identified(scope, receive, send):
        async def respond(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).append(
                    (b"x-swf-dev-release", RELEASE.name.encode("ascii")))
            await send(message)
        await application(scope, receive, respond)

    print(action, revisions, flush=True)
    uvicorn.run(identified, host="127.0.0.1", port=PORTS[action], workers=1,
                forwarded_allow_ips="127.0.0.1", timeout_graceful_shutdown=15,
                lifespan="on" if action == "mcp" else "off")


if __name__ == "__main__":
    main(sys.argv[1])
