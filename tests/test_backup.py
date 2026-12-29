"""The off-box bundle: it holds every key, so it must never sit in the clear."""

from __future__ import annotations

import subprocess
import time

import pytest

from onionvault import backup


@pytest.fixture()
def configured(state, tmp_path):
    state.settings.set_many(
        {
            "backup_enabled": True,
            "backup_interval_minutes": 60,
            "backup_push": 0,
            "backup_keep_local": 2,
            "backup_passphrase": "a-long-enough-passphrase",
            "backup_dir": str(tmp_path / "backups"),
        }
    )
    return state


def _work(state):
    return backup.work_dir(state.db, state.settings) / "backups"


def test_due_reads_the_utc_stamp_as_utc(configured, monkeypatch):
    """The stamp is UTC; time.mktime read it as local time."""
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        configured.settings.set("backup_last_at", now)
        assert backup.due(configured.settings) is False, "a stamp from now is never due"

        # Nine hours old is inside the interval either way, so the timezone
        # cannot be what decides it.
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 90 * 60))
        configured.settings.set("backup_last_at", old)
        assert backup.due(configured.settings) is True
    finally:
        monkeypatch.delenv("TZ", raising=False)
        time.tzset()


def test_a_failed_encryption_leaves_no_plaintext_bundle(configured, monkeypatch):
    """settings.json holds every hoster key, and the plain bundle stayed behind."""

    def refuse(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "openssl")

    monkeypatch.setattr(backup.subprocess, "run", refuse)

    with pytest.raises(subprocess.CalledProcessError):
        backup.build(configured.db, configured.settings)

    work = _work(configured)
    assert list(work.glob("*.tar.gz")) == [], "the plaintext bundle was left on disk"
    assert list(work.glob("*.enc")) == []


def test_a_stray_plaintext_bundle_is_pruned(configured):
    work = _work(configured)
    work.mkdir(parents=True, exist_ok=True)
    stray = work / "onionvault-20200101T000000Z.tar.gz"
    stray.write_bytes(b"not a backup")

    backup._prune(work, 3)

    assert not stray.exists(), "an old plain bundle must not survive a pass"


def test_the_restore_note_names_the_variable_the_command_uses(configured, monkeypatch):
    """The note told the operator to set OV_BACKUP_PASSPHRASE; the command reads
    OV_BACKUP_KEY, so a restore done as the note says decrypted nothing."""
    import tarfile

    def capture(args, **kwargs):
        plain = args[args.index("-in") + 1]
        out = args[args.index("-out") + 1]
        with open(plain, "rb") as src, open(out, "wb") as dest:
            dest.write(src.read())

        class Done:
            returncode = 0

        return Done()

    monkeypatch.setattr(backup.subprocess, "run", capture)
    info = backup.build(configured.db, configured.settings)

    with tarfile.open(info["path"], "r:gz") as tar:
        note = tar.extractfile("README.txt").read().decode()
    assert "OV_BACKUP_KEY" in note
    assert "OV_BACKUP_PASSPHRASE" not in note


def test_the_digest_is_the_hash_of_the_file(configured, monkeypatch):
    def capture(args, **kwargs):
        plain = args[args.index("-in") + 1]
        out = args[args.index("-out") + 1]
        with open(plain, "rb") as src, open(out, "wb") as dest:
            dest.write(src.read())

        class Done:
            returncode = 0

        return Done()

    monkeypatch.setattr(backup.subprocess, "run", capture)
    info = backup.build(configured.db, configured.settings)
    import hashlib
    from pathlib import Path

    assert info["sha256"] == hashlib.sha256(Path(info["path"]).read_bytes()).hexdigest()
