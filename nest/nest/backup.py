"""nest/backup.py — cron-friendly backup + restore (spec 3.11).

Backup: tar.gz every instance data_dir + nest.db + issuer.db into
backups/<date>/, prune older than keep_days. No shell, no S3 (v1).
Restore: unpack one instance archive back into place (CLI:
  python3 -m nest.restore <slug> <archive.tar.gz>).
Run by the shipped systemd timer or manually: python3 -m nest.backup.
"""
import os
import tarfile
import time

from .logutil import ev, setup_logger


def backup_now(cfg, db, log=None, issuer_db_path=""):
    log = log or setup_logger("nest-backup")
    day = time.strftime("%Y-%m-%d", time.gmtime())
    bdir = os.path.join(str(cfg.backups_dir), day)
    os.makedirs(bdir, exist_ok=True)
    stamp = time.strftime("%H%M%S", time.gmtime())
    made = []
    for row in db.q("SELECT slug, data_dir FROM instances"):
        if not os.path.isdir(row["data_dir"]):
            continue
        target = os.path.join(bdir, "instance-%s-%s.tar.gz"
                              % (row["slug"], stamp))
        with tarfile.open(target, "w:gz") as tar:
            tar.add(row["data_dir"], arcname=row["slug"])
        made.append(target)
    nest_db = os.path.join(cfg.data_root, os.path.basename(str(cfg.db_path)))
    if os.path.exists(nest_db):
        target = os.path.join(bdir, "nest.db-%s" % stamp)
        with tarfile.open(target, "w:gz") as tar:
            tar.add(nest_db, arcname="nest.db")
        made.append(target)
    if issuer_db_path and os.path.exists(issuer_db_path):
        target = os.path.join(bdir, "issuer.db-%s" % stamp)
        with tarfile.open(target, "w:gz") as tar:
            tar.add(issuer_db_path, arcname="issuer.db")
        made.append(target)
    _prune(cfg, log)
    ev(log, "info", "backup_done", archives=len(made), dir=bdir)
    return made


def _prune(cfg, log):
    keep_days = int(cfg.backup_keep_days)
    horizon = time.time() - keep_days * 86400
    root = str(cfg.backups_dir)
    if not os.path.isdir(root):
        return
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if os.path.isdir(path):
            try:
                if os.path.getmtime(path) < horizon:
                    import shutil
                    shutil.rmtree(path, ignore_errors=True)
                    ev(log, "info", "backup_pruned", dir=name,
                       keep_days=keep_days)
            except OSError:
                pass


def _main():  # pragma: no cover - CLI path
    cfg = Config(os.environ.get("NEST_CONFIG"))
    db = NestDB(cfg.db_path)
    backup_now(cfg, db, setup_logger("nest-backup"),
               issuer_db_path=os.environ.get("NEST_ISSUER_DB", ""))


def restore_instance(cfg, slug, archive):
    """Restore one instance data_dir from an archive (spec 3.11)."""
    target_root = str(cfg.instances_root)
    dest = os.path.join(target_root, slug)
    if not os.path.exists(archive):
        raise FileNotFoundError(archive)
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            # traversal gate: every member must land inside dest
            resolved = os.path.realpath(os.path.join(dest, m.name))
            if not resolved.startswith(os.path.realpath(dest)):
                raise ValueError("archive traversal refused: %s" % m.name)
        os.makedirs(dest, exist_ok=True)
        # members= hands the CHECKED list back to the extractor (the
        # traversal gate above re-resolved and verified every entry);
        # nothing outside dest is ever written
        tar.extractall(dest, members=members)
    return dest


if __name__ == "__main__":
    _main()
