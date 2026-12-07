"""Review trash with a fixed seven-day restore window."""

import re
import time
from contextlib import closing
from uuid import uuid4

from ..contracts import ConfigError, StorageFailure
from ..processing.normalize import to_jsonl_line
from ..settings import Settings
from ..storage.database import connect, transaction
from ..storage.lease import collection_write_lock
from ..storage.review_files import atomic_bytes, read_records, recover_pending

RETENTION_SECONDS = 7 * 24 * 60 * 60


def preview_review_trash(db, appid: int, start_ts: int, end_ts: int) -> int:
    return db.execute('''SELECT COUNT(*) FROM visible_reviews
        WHERE appid=? AND created_at>=? AND created_at<?''', (appid, start_ts, end_ts)).fetchone()[0]


def move_reviews_to_trash(settings: Settings, appid: int, start_ts: int, end_ts: int, expected_count: int,
                          *, request_id: str | None = None) -> dict:
    settings.ensure_appid(appid)
    if start_ts >= end_ts or type(expected_count) is not int or expected_count < 1:
        raise ConfigError('请先预览有效日期范围内的评测')
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch('[a-f0-9]{32}', request_id)):
        raise ConfigError('预览已失效，请重新预览')
    batch_id = request_id or uuid4().hex
    with collection_write_lock(settings), closing(connect(settings.paths.database)) as db, transaction(db):
        batch = db.execute('SELECT appid,start_ts,end_ts,review_count,expires_at FROM review_trash_batches WHERE id=?',
                           (batch_id,)).fetchone()
        if batch is not None:
            if (batch['appid'], batch['start_ts'], batch['end_ts'], batch['review_count']) != (appid, start_ts, end_ts, expected_count):
                raise ConfigError('预览已失效，请重新预览')
            return {'id': batch_id, 'review_count': batch['review_count'], 'expires_at': batch['expires_at']}
        count = preview_review_trash(db, appid, start_ts, end_ts)
        if count != expected_count:
            raise ConfigError('评测数量已变化，请重新预览')
        deleted_at = int(time.time())
        expires_at = deleted_at + RETENTION_SECONDS
        db.execute('''INSERT INTO review_trash_batches
            (id,appid,start_ts,end_ts,review_count,deleted_at,expires_at) VALUES (?,?,?,?,?,?,?)''',
                   (batch_id, appid, start_ts, end_ts, count, deleted_at, expires_at))
        db.execute('''INSERT INTO review_trash_members(review_id,batch_id)
            SELECT review_id,? FROM visible_reviews WHERE appid=? AND created_at>=? AND created_at<?''',
                   (batch_id, appid, start_ts, end_ts))
    return {'id': batch_id, 'review_count': count, 'expires_at': expires_at}


def list_review_trash(db, appid: int) -> list[dict]:
    return [dict(row) for row in db.execute('''SELECT id,start_ts,end_ts,review_count,deleted_at,expires_at
        FROM review_trash_batches WHERE appid=? AND restored_at IS NULL AND purged_at IS NULL
        ORDER BY deleted_at DESC, rowid DESC''', (appid,))]


def trash_revision(db, appid: int) -> str:
    created, restored = db.execute('SELECT COUNT(*),COUNT(restored_at) FROM review_trash_batches WHERE appid=?',
                                  (appid,)).fetchone()
    return f'{created}:{restored}' if created else ''


def restore_review_trash(settings: Settings, appid: int, batch_id: str) -> int:
    settings.ensure_appid(appid)
    with collection_write_lock(settings), closing(connect(settings.paths.database)) as db, transaction(db):
        now = int(time.time())
        batch = db.execute('''SELECT review_count FROM review_trash_batches
            WHERE id=? AND appid=? AND expires_at>? AND restored_at IS NULL AND purged_at IS NULL''',
                           (batch_id, appid, now)).fetchone()
        if batch is None:
            raise ConfigError('该批评测已到期或已经恢复，请刷新回收站')
        db.execute('DELETE FROM review_trash_members WHERE batch_id=?', (batch_id,))
        db.execute('UPDATE review_trash_batches SET restored_at=? WHERE id=?', (now, batch_id))
        return batch['review_count']


def _remove_from_files(folder, ids):
    folder = folder.resolve()
    for path in folder.glob('*/*.jsonl'):
        target = path.resolve()
        if folder not in target.parents:
            raise StorageFailure('评测分片路径越界')
        records = read_records(target)
        remaining = [record for record in records if record['review_id'] not in ids]
        if len(remaining) == len(records):
            continue
        if remaining:
            atomic_bytes(target, ''.join(to_jsonl_line(record) + '\n' for record in remaining).encode('utf-8'))
        else:
            target.unlink(missing_ok=True)


def purge_expired_reviews(settings: Settings) -> int:
    database = settings.paths.database
    if not database.is_file():
        return 0
    with closing(connect(database, readonly=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='review_trash_batches'").fetchone() is None:
            return 0
        now = int(time.time())
        due = db.execute('''SELECT id,appid FROM review_trash_batches
            WHERE expires_at<=? AND restored_at IS NULL AND purged_at IS NULL ORDER BY expires_at''', (now,)).fetchall()
    if not due:
        return 0

    with collection_write_lock(settings), closing(connect(database)) as db:
        for pending in settings.paths.tasks_dir.glob('*/pending_page.json'):
            recover_pending(settings, db, pending.parent.name)
        purged = 0
        for batch in due:
            active = db.execute('SELECT purged_at,restored_at FROM review_trash_batches WHERE id=?', (batch['id'],)).fetchone()
            if active['purged_at'] is not None or active['restored_at'] is not None:
                continue
            ids = {row[0] for row in db.execute('SELECT review_id FROM review_trash_members WHERE batch_id=?',
                                                (batch['id'],))}
            # Keep the expired batch and its IDs until every file replacement succeeds.
            # A retry can filter the same IDs again even after an interrupted rewrite.
            _remove_from_files(settings.review_dir(batch['appid']), ids)
            with transaction(db):
                db.execute('DELETE FROM review_locations WHERE review_id IN (SELECT review_id FROM review_trash_members WHERE batch_id=?)',
                           (batch['id'],))
                db.execute('DELETE FROM reviews WHERE review_id IN (SELECT review_id FROM review_trash_members WHERE batch_id=?)',
                           (batch['id'],))
                db.execute('UPDATE review_trash_batches SET purged_at=? WHERE id=?', (int(time.time()), batch['id']))
            purged += len(ids)
        return purged
