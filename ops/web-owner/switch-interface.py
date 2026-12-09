#!/usr/bin/env python3
"""Switch or restore only the HTML entry point of the installed owner cabinet."""
import argparse
import fcntl
import getpass
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

HOST = "app.wish-bot.ru"
STATIC = Path("/srv/botmax-web-owner")
ENTRY = Path("closed-account/index.html")
STATE = Path("/var/lib/botmax-web-owner-deploy")
PUBLIC_LOCK = Path("/var/lib/wish-app-public-deploy/deploy.lock")
ROOT = Path(__file__).resolve().parent
PUBLIC = ("/", "/robots.txt", "/sitemap.xml")
CABINET = ("/account", "/account?section=services", "/account/orders", "/account/works",
           "/account/balance", "/account?section=settings", "/account/linking", "/account/admin")
ASSET = re.compile(r"/account/(assets/index-[a-zA-Z0-9_-]+\.(?:css|js))")
SHA = re.compile(r"[a-f0-9]{64}")


class Refused(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def checksum(data):
    return hashlib.sha256(data).hexdigest()


class HtmlAssets(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.files = []
        self.feed(html.decode("utf-8"))

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == "script" or (tag == "link" and attributes.get("rel") == "stylesheet"):
            target = ASSET.fullmatch(attributes.get("src" if tag == "script" else "href") or "")
            require(target is not None, "Unexpected script or stylesheet in the HTML entry")
            self.files.append(target[1])


def checked_dir(path, mode):
    info = path.lstat()
    require(path.resolve() == path and stat.S_ISDIR(info.st_mode) and info.st_uid == 0
            and stat.S_IMODE(info.st_mode) == mode, f"Unexpected directory {path}")


def checked_file(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
            and info.st_mode & 0o022 == 0, f"Unexpected file {path}")
    return path.read_bytes()


def atomic_write(path, data, mode):
    fd, temporary = tempfile.mkstemp(prefix=".interface-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_release(root, expected):
    require(isinstance(expected, dict) and len(expected) == 3 and ENTRY.as_posix() in expected,
            "Expected one HTML entry and two hashed assets")
    html = checked_file(root / ENTRY)
    assets = HtmlAssets(html).files
    require(len(assets) == 2 and {Path(name).suffix for name in assets} == {".css", ".js"}
            and set(expected) == {ENTRY.as_posix(), *assets}, "HTML asset references differ from the manifest")
    files = {ENTRY.as_posix(): html, **{name: checked_file(root / name) for name in assets}}
    for name, data in files.items():
        require(checksum(data) == expected[name], f"SHA-256 mismatch: {name}")
    return files


def https(path, password=None):
    command = ["curl", "-q", "--noproxy", "*", "--silent", "--show-error", "--max-time", "5",
               "--max-filesize", "2097152", "--resolve", f"{HOST}:443:127.0.0.1", "--proto", "=https",
               "--include", f"https://{HOST}{path}"]
    config = None
    if password is not None:
        command += ["--config", "-"]
        config = ("user = " + json.dumps("owner:" + password) + "\n").encode()
    result = subprocess.run(command, input=config, capture_output=True, timeout=7)
    require(result.returncode == 0, f"HTTPS {path}: curl {result.returncode}")
    headers, _, body = result.stdout.partition(b"\r\n\r\n")
    return int(headers.split()[1]), headers.lower(), body


def public_snapshot(probe):
    snapshot = {}
    for path in PUBLIC:
        status, headers, body = probe(path)
        require(status == 200 and b"noindex" not in headers, f"Public page {path}: HTTP {status}")
        snapshot[path] = checksum(body)
    return snapshot


def verify_release(probe, password, files, public):
    html = files[ENTRY.as_posix()]
    for path in CABINET:
        status, headers, body = probe(path, password)
        require(status == 200 and b"noindex" in headers and b"no-store" in headers and body == html,
                f"Cabinet {path}: HTTP {status}, HTML or private headers differ")
    for name, expected in files.items():
        if name != ENTRY.as_posix():
            status, headers, body = probe("/account/" + name, password)
            require(status == 200 and b"noindex" in headers and b"no-store" in headers and body == expected,
                    f"Cabinet asset {name}: HTTP {status}, content or private headers differ")
    status, headers, _ = probe("/account")
    require(status == 401 and b"www-authenticate: basic " in headers and b"noindex" in headers,
            f"Basic Auth: HTTP {status}")
    status, headers, _ = probe("/api/v1/me", password)
    require(status == 401 and b"www-authenticate: basic " not in headers,
            f"Application session protection: HTTP {status}")
    require(public_snapshot(probe) == public, "Public pages changed during verification")


def verify_ready(probe, password, files, public):
    for delay in (0, 0.4, 0.8):
        time.sleep(delay)
        try:
            verify_release(probe, password, files, public)
            return
        except (Refused, subprocess.TimeoutExpired):
            if delay == 0.8:
                raise


def change(action, meta, password, probe=https):
    entry = STATIC / ENTRY
    backup = STATE / f"interface-{meta['candidate_commit']}.before.html"
    shipped = read_release(ROOT, meta["files"])
    current = checked_file(entry)
    if action == "rollback":
        require(checksum(current) == meta["files"][ENTRY.as_posix()], "The candidate is not the active interface")
        old_html = checked_file(backup)
        old_assets = {name: checked_file(STATIC / name) for name in HtmlAssets(old_html).files}
        previous = {ENTRY.as_posix(): old_html, **old_assets}
        require({name: checksum(data) for name, data in previous.items()} == meta["previous"],
                "Saved HTML or previous assets do not match the baseline")
        atomic_write(entry, old_html, 0o644)
        try:
            public = public_snapshot(probe)
            verify_ready(probe, password, previous, public)
        except Exception as error:
            raise Refused(f"Previous HTML restored. HTTPS verification failed: {error}") from error
    else:
        previous = read_release(STATIC, meta["previous"])
        public = public_snapshot(probe)
        verify_ready(probe, password, previous, public)
        if backup.exists() or backup.is_symlink():
            require(checked_file(backup) == current, "Existing backup differs from the baseline")
        else:
            atomic_write(backup, current, 0o600)
        for name, data in shipped.items():
            if name == ENTRY.as_posix():
                continue
            path = STATIC / name
            if path.exists() or path.is_symlink():
                require(checked_file(path) == data, f"Existing asset content differs: {name}")
            else:
                atomic_write(path, data, 0o644)
        try:
            atomic_write(entry, shipped[ENTRY.as_posix()], 0o644)
            verify_ready(probe, password, shipped, public)
        except BaseException as error:
            atomic_write(entry, current, 0o644)
            try:
                verify_ready(probe, password, previous, public)
            except Exception as restored_error:
                raise Refused(f"Update failed ({error}). Previous HTML restored, HTTPS check failed: {restored_error}") from error
            raise Refused(f"Update failed ({error}). Previous interface restored and verified.") from error
    print(f"PASS: {action} verified; saved original entry: {backup}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("apply", "rollback"))
    args = parser.parse_args()
    require(os.geteuid() == 0, "Run this command as root")
    for directory in (STATIC, STATIC / ENTRY.parent, STATIC / "assets"):
        checked_dir(directory, 0o755)
    checked_dir(STATE, 0o700)
    for lock in (PUBLIC_LOCK, STATE / "deploy.lock"):
        checked_file(lock)
    meta = json.loads(checked_file(ROOT / "release.json"))
    require(re.fullmatch(r"[a-f0-9]{40}", meta["candidate_commit"]), "Invalid candidate commit")
    require(all(isinstance(digest, str) and SHA.fullmatch(digest)
                for key in ("previous", "files") for digest in meta[key].values()), "Invalid SHA-256 manifest")
    password = getpass.getpass("Basic Auth password for owner: ")
    require(bool(password) and password.isascii() and password.isprintable(), "Invalid Basic Auth password")
    with PUBLIC_LOCK.open("rb") as public_lock, (STATE / "deploy.lock").open("rb") as account_lock:
        for lock in (public_lock, account_lock):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        change(args.action, meta, password)


if __name__ == "__main__":
    try:
        main()
    except (Refused, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        sys.exit(f"Interface update stopped: {error}")
