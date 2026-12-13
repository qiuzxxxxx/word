"""Verify the packaged Windows application with a native WebView and a local SQLite database."""

import argparse
from contextlib import closing
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time


def study_counts(path):
    with closing(sqlite3.connect(path)) as database:
        if database.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise RuntimeError(f"Invalid test database: {path}")
        return tuple(database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                     for table in ("words_word", "words_studyprogress", "words_studyrecord"))


def check_window(executable, directory):
    packaged = directory / "word.exe"
    log = directory / "data" / "launch.log"
    shutil.copyfile(executable, packaged)
    process = subprocess.Popen([str(packaged), "--check-window"], cwd=directory,
                               creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        returncode = process.wait(timeout=240)
    except subprocess.TimeoutExpired as error:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], timeout=10,
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        process.wait(timeout=10)
        detail = log.read_text(encoding="utf-8") if log.exists() else ""
        raise RuntimeError(f"Desktop window startup timed out.\n{detail[-3500:]}") from error
    detail = log.read_text(encoding="utf-8") if log.exists() else ""
    if returncode != 0 or "DESKTOP_WINDOW_READY" not in detail:
        raise RuntimeError(f"Desktop window startup failed with exit code {returncode}.\n{detail[-3500:]}")
    # WebView2 can finish writing its profile after the application closes.
    profile = directory / "data" / "webview2"
    deadline = time.monotonic() + 10
    while profile.exists():
        try:
            shutil.rmtree(profile)
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
    return directory / "data" / "db.sqlite3"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--old-db", type=Path, help="Optional SQLite database to copy and migrate")
    options = parser.parse_args()
    target = options.executable.resolve(strict=True)
    with TemporaryDirectory(prefix="桌面启动验收-", dir=target.parent, ignore_cleanup_errors=True) as temp:
        directory = Path(temp)
        fresh = directory / "首次运行"
        fresh.mkdir()
        packaged_db = check_window(target, fresh)
        if study_counts(packaged_db)[0] == 0:
            raise RuntimeError("The fresh vocabulary database is empty.")
        print("Native Windows window loaded the home page in a Chinese path.", flush=True)

        if options.old_db:
            upgrade = directory / "旧库升级"
            data = upgrade / "data"
            data.mkdir(parents=True)
            copied_db = data / "db.sqlite3"
            source_uri = options.old_db.resolve(strict=True).as_uri() + "?mode=ro"
            with closing(sqlite3.connect(source_uri, uri=True)) as source:
                with closing(sqlite3.connect(copied_db)) as copy:
                    source.backup(copy)
            before = study_counts(copied_db)
            if study_counts(check_window(target, upgrade)) != before:
                raise RuntimeError("Study data counts changed during upgrade.")
            print("The native window loaded the upgraded copy and preserved study data.", flush=True)


if __name__ == "__main__":
    main()
