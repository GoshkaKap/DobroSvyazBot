"""Почасовые резервные копии базы ДоброСВЯЗЬ."""

import argparse
import fcntl
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from app import DEFAULT_DB, copy_database


RETENTION = timedelta(days=14)
BACKUP_NAME = re.compile(r"game-[0-9]{8}T[0-9]{12}Z\.sqlite3")


def backup(source: Path, directory: Path) -> Path:
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    permissions = directory.stat()
    if permissions.st_uid != os.geteuid() or permissions.st_mode & 0o077:
        raise ValueError(f"Папка копий должна принадлежать текущему пользователю и иметь права 700: {directory}")

    with (directory / ".backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = datetime.now(timezone.utc)
        destination = directory / f"game-{now:%Y%m%dT%H%M%S%fZ}.sqlite3"
        with TemporaryDirectory(prefix=".backup-", dir=directory) as temporary:
            draft = Path(temporary) / "game.sqlite3"
            copy_database(source, draft)
            # Публикуем готовую копию одним действием и исключаем перезапись.
            os.link(draft, destination)

        cutoff = (now - RETENTION).timestamp()
        for candidate in directory.iterdir():
            if BACKUP_NAME.fullmatch(candidate.name) and not candidate.is_symlink():
                if candidate.is_file() and candidate.stat().st_mtime < cutoff:
                    candidate.unlink()
        return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Закрытая папка для резервных копий")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        destination = backup(args.db.resolve(), args.directory.resolve())
    except BlockingIOError:
        parser.exit(1, "Резервное копирование уже выполняется или база занята.\n")
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Ошибка резервного копирования: {error}\n")
    print(f"Проверена резервная копия: {destination}")


if __name__ == "__main__":
    main()
