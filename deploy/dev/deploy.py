#!/usr/bin/python3.11 -I
"""Build and switch only the development monitor on pandaserver02."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path("/data/wenauseic/swf-dev")
SOURCE = ROOT / "src"
GITHUB = Path("/data/wenauseic/github")
MONITOR = GITHUB / "swf-monitor"
CONFIG = MONITOR / "deploy/dev"
VENV = ROOT / "venv"
RELEASES = ROOT / "releases"
CURRENT = ROOT / "current"
PREVIOUS = ROOT / "previous"
UNIT = "swf-monitor-dev@.service"
INSTALLED = Path("/etc/systemd/system") / UNIT
SERVICES = ("swf-monitor-dev@web.service", "swf-monitor-dev@mcp.service")
PINNED = {"rucio-eic-mcp-server", "site-canary", "snapper-ai", "swf-analysis",
          "swf-common-lib", "swf-epicprod", "swf-testbed"}
CLEAN = {"PATH": "/usr/bin:/bin", "HOME": "/eic/u/wenauseic", "LANG": "en_US.UTF-8"}
SOURCES = {name: SOURCE / name for name in sorted(PINNED)}
SOURCES.update({"swf-monitor": MONITOR, "teamcomms-ai": GITHUB / "teamcomms-ai"})


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def command(*args, cwd=MONITOR, output=False):
    result = subprocess.run(args, check=True, cwd=cwd, env=CLEAN, text=True,
                            stdout=subprocess.PIPE if output else None)
    if output:
        return result.stdout.strip()


def git(repo, *args):
    return command("git", *args, cwd=repo, output=True)


def check_sources():
    require(Path.cwd() == MONITOR and Path(__file__).resolve() == CONFIG / "deploy.py",
            f"Run from {MONITOR} using its own deploy/dev/deploy.py")
    require(socket.gethostname().split(".")[0] == "pandaserver02" and
            os.getuid() == ROOT.stat().st_uid != 0, "Wrong host or account")
    for path in (ROOT, SOURCE, VENV, RELEASES, ROOT / "tmp"):
        require(path.resolve() == path, f"Unexpected path: {path}")
    pins = json.loads((CONFIG / "revisions.json").read_text())
    require(set(pins) == PINNED | {"teamcomms-ai"}, "Unexpected dependency inventory")
    require(all(re.fullmatch(r"[0-9a-f]{40}", value) for value in pins.values()),
            "Expected full Git revisions in deploy/dev/revisions.json")
    requirements = (MONITOR / "requirements.txt").read_text()
    pin = re.search(r"^wrangle-ai @ git\+[^\n]+@([0-9a-f]{40})$", requirements, re.M)
    require(pin, "Missing pinned dependency: wrangle-ai")
    pins["wrangle-ai"] = pin[1]
    branches = git(MONITOR, "branch", "-r", "--format=%(refname:short)", "--sort=-version:refname",
                   "--list", "origin/infra/baseline-v*").splitlines()
    baseline = next((ref.removeprefix("origin/") for ref in branches
                     if re.fullmatch(r"origin/infra/baseline-v[0-9]+", ref)), None)
    require(baseline, "No monitor baseline in origin")
    for name, path in SOURCES.items():
        common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        require(path.resolve() == path and Path(common).resolve() == GITHUB / name / ".git"
                and git(path, "rev-parse", "--show-toplevel") == str(path), f"Wrong worktree: {path}")
        expected = {"swf-monitor": baseline, "teamcomms-ai": "main"}.get(name, "")
        require(git(path, "branch", "--show-current") == expected, f"Wrong branch: {name}")
        require(not git(path, "status", "--porcelain"), f"Uncommitted work in {path}")
        head = git(path, "rev-parse", "HEAD")
        if expected:
            require(head == git(path, "rev-parse", "refs/remotes/origin/" + expected),
                    f"Push {name} to {expected} before deploying")
        if name == "swf-monitor":
            pins[name] = head
        elif name == "teamcomms-ai":
            require(git(path, "merge-base", pins[name], "origin/main") == pins[name],
                    "The TeamComms development pin must be on origin/main")
        else:
            require(head == pins[name], f"Wrong dependency revision: {name}")
    return pins


def check_services():
    require(INSTALLED.resolve() == INSTALLED and INSTALLED.read_bytes() == (CONFIG / UNIT).read_bytes(),
            "Install the matching development unit first")
    for service in SERVICES:
        fields = command("systemctl", "show", service, "-p", "FragmentPath", "-p", "DropInPaths",
                         "-p", "NeedDaemonReload", "-p", "Id", "-p", "WorkingDirectory",
                         "-p", "User", output=True)
        actual = dict(line.split("=", 1) for line in fields.splitlines())
        require(actual == dict(Id=service, FragmentPath=str(INSTALLED), DropInPaths="",
                               NeedDaemonReload="no", User="wenauseic", WorkingDirectory=str(CURRENT)),
                f"Unexpected service definition: {actual}")


def seed():
    packages = Path("lib/python3.11/site-packages")
    source = GITHUB / "swf-testbed/.venv" / packages
    require(source.resolve() == source and source.is_dir() and not VENV.exists(),
            "Expected the testbed dependency source and an unused dev venv path")
    command("/usr/bin/python3.11", "-m", "venv", "--without-pip", VENV)
    # No editable loaders, external symlinks or entry points from the shared checkout.
    command("rsync", "-a", "--safe-links", "--exclude=*.pth", "--exclude=*.egg-link",
            "--exclude=__editable__*", "--exclude=_editable_impl_*", "--exclude=__pycache__",
            str(source) + "/", str(VENV / packages))
    for path in (ROOT / "tmp", RELEASES):
        path.mkdir(mode=0o700, exist_ok=True)


def check_runtime():
    packages = VENV / "lib/python3.11/site-packages"
    require((VENV / "bin/python").resolve() == Path("/usr/bin/python3.11")
            and packages.is_dir() and packages.resolve() == packages
            and not any(packages.glob("*.pth")) and not any(packages.glob("*.egg-link")),
            "Wrong development interpreter or dependency path")


def build(pins):
    release = RELEASES / (pins["swf-monitor"][:12] + "-" + uuid.uuid4().hex[:8])
    release.mkdir(mode=0o700)
    for name, path in SOURCES.items():
        dest = release / name
        dest.mkdir()
        with subprocess.Popen(["git", "archive", pins[name]], cwd=path,
                              env=CLEAN, stdout=subprocess.PIPE) as archive:
            subprocess.run(["tar", "-xf", "-", "-C", dest], stdin=archive.stdout,
                           env=CLEAN, check=True)
            require(archive.wait() == 0, f"Could not export {name}")
    (release / "revisions.json").write_text(json.dumps(pins, indent=2, sort_keys=True) + "\n")
    command(VENV / "bin/python", "-IB", "swf-monitor/deploy/dev/run.py", "prepare", cwd=release)
    (release / "ready").touch()
    return release


def target(link):
    if not link.is_symlink():
        require(not link.exists(), f"Unexpected target: {link}")
        return None
    path = link.resolve(strict=True)
    require(path.parent == RELEASES and (path / "ready").is_file(), f"Invalid release: {path}")
    return path


def switch(link, release):
    temporary = ROOT / (".switch-" + uuid.uuid4().hex)
    temporary.symlink_to(release)
    temporary.replace(link)


def health(release):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for port, path in ((8010, "/swf-monitor-dev/api/mcp-health/"), (8011, "/health")):
        deadline = time.monotonic() + 35
        while True:
            try:
                with opener.open(f"http://127.0.0.1:{port}{path}", timeout=3) as response:
                    require(response.status == 200 and response.headers.get("X-SWF-Dev-Release") == release.name,
                            f"Unexpected worker on {port}")
                    print(port, release.name, response.read().decode(), flush=True)
                break
            except (urllib.error.URLError, TimeoutError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)


def activate(release):
    switch(CURRENT, release)
    command("sudo", "-n", "systemctl", "restart", *SERVICES)
    health(release)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["seed", "check", "deploy", "rollback"])
    action = parser.parse_args().action
    os.umask(0o077)
    pins = check_sources()
    with (ROOT / ".deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if action == "seed":
            seed()
            return
        check_runtime()
        check_services()
        old = target(CURRENT)
        prior = target(PREVIOUS)
        if action == "check":
            print(json.dumps(pins, indent=2))
            return
        if action == "rollback":
            require(prior and old, "No previous development release")
            release = prior
            previous_pins = json.loads((release / "revisions.json").read_text())
            require(previous_pins["wrangle-ai"] == pins["wrangle-ai"],
                    "Rollback needs another environment for wrangle-ai")
        else:
            release = build(pins)
        require(check_sources() == pins, "Sources changed during deployment")
        check_runtime()
        check_services()
        try:
            activate(release)
        except (Exception, KeyboardInterrupt):
            if old:
                activate(old)
            else:
                command("sudo", "-n", "systemctl", "stop", *SERVICES)
            raise
        if old:
            switch(PREVIOUS, old)


if __name__ == "__main__":
    main()
