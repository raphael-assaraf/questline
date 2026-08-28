"""qa doctor — verify this machine can do what it is installed to do.

There are two installs. The base one is the cloud client: it needs
python, the network, and an account, and it has no browser to check.
The --local install adds the recorder, which a page behind a login
needs; qa film reaches everything else, localhost included. Checking
the local stack on a cloud install reported three failures and told
the user to reinstall a machine that was working, so the shape is
detected first.

  bin/qa doctor
"""

from __future__ import annotations

import importlib
import os
import shutil
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Installed as a package there is no repo above the module; the optional
# extras below simply report absent.
IN_REPO = (ROOT / "pyproject.toml").exists() and (ROOT / "runner").is_dir()
from runner.chrome import CHROME


def _port_free_or_chrome(port: int) -> tuple[bool, str]:
    s = socket.socket()
    s.settimeout(0.4)
    try:
        s.connect(("localhost", port))
        s.close()
        import json
        import urllib.request

        try:
            v = json.load(urllib.request.urlopen(f"http://localhost:{port}/json/version", timeout=2))
            return True, f"in use by {v.get('Browser', 'a debuggable browser')}"
        except Exception:
            return False, "in use by something that is not a debuggable Chrome"
    except OSError:
        return True, "free"
    finally:
        try:
            s.close()
        except OSError:
            pass


def _local_stack() -> tuple[bool, list[str]]:
    """Which capture modules are importable. All three or none, in
    practice: they arrive together with the [local] extra."""
    missing = []
    for mod in ("websockets", "PIL", "playwright"):
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(mod)
    return (not missing), missing


def main() -> None:
    checks: list[tuple[str, bool, str]] = []
    have_local, missing = _local_stack()

    ok = sys.version_info >= (3, 12)
    checks.append(("python 3.12+", ok, f"{sys.version_info.major}.{sys.version_info.minor}"))

    # The cloud client's one hard dependency is reaching us.
    import urllib.error
    import urllib.request

    base = os.environ.get("QA_CLOUD_BASE", "https://app.questline.ai").rstrip("/")
    try:
        urllib.request.urlopen(f"{base}/install.sh", timeout=8).read(1)
        checks.append(("questline reachable", True, base))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        checks.append(("questline reachable", False, f"{base} did not answer ({e})"))

    # The account row used to pass no matter what, so doctor printed
    # "ready to film" on a machine where film would refuse in half a
    # second. Doctor is what a stuck reader runs; it has to agree.
    cred = Path.home() / ".qa-agent" / "credentials.json"
    account_ok = True
    if cred.exists():
        try:
            import json

            stored = json.loads(cred.read_text())
            who = stored.get("email", "an account")
            detail = f"signed in as {who}"
            if cred.stat().st_mode & 0o077:
                detail += " — readable by other users; run chmod 600"
            # A stored token that the server no longer accepts looks
            # identical to a good one until something uses it.
            try:
                req = urllib.request.Request(
                    f"{base}/api/auth/get-session",
                    headers={"Authorization": f"Bearer {stored.get('token','')}"},
                )
                with urllib.request.urlopen(req, timeout=8) as r:
                    if not (r.read() or b"").strip(b"null \n"):
                        account_ok = False
                        detail = f"{who}: the stored sign-in expired. Run qa login."
            except urllib.error.HTTPError:
                account_ok = False
                detail = f"{who}: the stored sign-in expired. Run qa login."
            except (urllib.error.URLError, TimeoutError, OSError):
                detail += " (not checked: could not reach questline)"
        except Exception:
            account_ok = False
            detail = "present but unreadable — run qa login again"
    else:
        detail = "not yet — the first qa film asks for one approval"
    checks.append(("account", account_ok, detail))

    free_gb = shutil.disk_usage(Path.cwd()).free / 1e9
    checks.append(("disk space", free_gb > 2, f"{free_gb:.0f} GB free"))

    # Everything below belongs to the local recorder. On a cloud
    # install it is absent by design, so it reports and never fails.
    if not have_local:
        checks.append((
            "local recorder (optional)", True,
            "not installed, and not needed. qa film covers deployed "
            "addresses, previews, and localhost. Only a page behind a "
            "login needs it: install.sh | sh -s -- --local",
        ))
    else:
        ok = os.path.exists(CHROME)
        checks.append(("google chrome", ok,
                       CHROME if ok else "not found; set QA_CHROME to the browser binary"))

        pw_ff = list(Path.home().glob("Library/Caches/ms-playwright/ffmpeg-*/ffmpeg-mac"))
        checks.append(("film encoder (ffmpeg)", bool(pw_ff),
                       str(pw_ff[-1]) if pw_ff
                       else "missing — run: playwright install ffmpeg"))

        full_ff = ROOT / "tools" / "bin" / "ffmpeg"
        checks.append(("full ffmpeg (optional)", True,
                       str(full_ff) if full_ff.exists()
                       else "absent — only the motion demo needs it"))

        for port, label in ((9223, "watch chrome port"), (9222, "headed chrome port")):
            port_ok, detail = _port_free_or_chrome(port)
            checks.append((f"{label} :{port}", port_ok, detail))

    gh = shutil.which("gh")
    if gh:
        import subprocess

        res = subprocess.run([gh, "auth", "status"], capture_output=True, timeout=20)
        detail = "authenticated" if res.returncode == 0 else "installed, not signed in — run gh auth login"
    else:
        detail = "absent — qa pr needs the GitHub CLI"
    checks.append(("github cli (optional)", True, detail))

    required_failed = 0
    for name, ok, detail in checks:
        mark = "ok " if ok else "FAIL"
        print(f"[doctor] {mark} {name}: {detail}")
        if not ok and "optional" not in name:
            required_failed += 1

    if required_failed:
        print(f"[doctor] {required_failed} required check(s) failed")
        sys.exit(1)
    print("[doctor] ready to film" + ("" if have_local else " in the cloud"))


if __name__ == "__main__":
    main()
