import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path


def verify_support_backup(path: Path) -> tuple[int, list[int]]:
    """Проверяет извлечённую БД и доступность файлов, не открывая рабочую БД."""
    with zipfile.ZipFile(path) as bundle, tempfile.TemporaryDirectory() as temp:
        if bundle.testzip() is not None:
            raise ValueError("Повреждён файл внутри архива")
        root = Path(temp)
        for entry in bundle.infolist():
            name = Path(entry.filename)
            valid_transcript = (
                len(name.parts) == 2 and name.parts[0] == "transcripts"
                and name.stem.isdigit() and name.suffix in (".txt", ".html")
            )
            if entry.filename not in ("tickets.db", "manifest.json") and not valid_transcript:
                raise ValueError("Неожиданный путь внутри архива")
            destination = root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(entry) as source, destination.open("wb") as target:
                shutil.copyfileobj(source, target)
        missing = json.loads((root / "manifest.json").read_text(encoding="utf-8"))["missing_transcripts"]
        db_path = root / "tickets.db"
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as conn:
            if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("Восстановленная SQLite не прошла проверку целостности")
            rows = conn.execute("SELECT transcript_file FROM ticket_history WHERE transcript_file IS NOT NULL AND transcript_file != ''").fetchall()
            for (relative_path,) in rows:
                transcript = (root / relative_path).resolve()
                if not transcript.is_relative_to(root / "transcripts"):
                    raise ValueError("Недопустимый путь к восстановленному транскрипту")
                with transcript.open("rb") as stream:
                    stream.read(1)
            return len(rows), missing


def create_support_backup(snapshot: str, transcripts_dir: str) -> tuple[Path, int, list[int]]:
    source_db = Path(snapshot).resolve()
    destination = source_db.with_suffix(".support.zip")
    transcripts_root = Path(transcripts_dir).resolve()
    with tempfile.TemporaryDirectory(dir=source_db.parent) as temp:
        work = Path(temp)
        portable_db = work / "tickets.db"
        temp_archive = work / "backup.zip"
        shutil.copyfile(source_db, portable_db)
        missing = []
        with zipfile.ZipFile(temp_archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            with closing(sqlite3.connect(portable_db)) as conn:
                rows = conn.execute("SELECT ticket_num, transcript_file FROM ticket_history WHERE transcript_file IS NOT NULL AND transcript_file != ''").fetchall()
                for number, saved_path in rows:
                    path = Path(saved_path).resolve()
                    suffix = path.suffix.lower()
                    relative_path = None
                    if path.is_relative_to(transcripts_root) and path.is_file() and suffix in (".txt", ".html"):
                        relative_path = f"transcripts/{number}{suffix}"
                        bundle.write(path, relative_path)
                    else:
                        missing.append(number)
                    conn.execute("UPDATE ticket_history SET transcript_file = ? WHERE ticket_num = ?", (relative_path, number))
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            bundle.write(portable_db, "tickets.db")
            bundle.writestr("manifest.json", json.dumps({"missing_transcripts": missing}))
        count, missing = verify_support_backup(temp_archive)
        os.replace(temp_archive, destination)

    bundles = sorted(source_db.parent.glob("tickets_*.support.zip"), key=lambda path: path.stat().st_mtime, reverse=True)
    for old in bundles[7:]:
        old.unlink(missing_ok=True)
    return destination, count, missing
