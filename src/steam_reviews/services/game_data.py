"""Read and manage one game's local review data."""

import json
import re
import shutil
import time
from datetime import date, datetime, time as midnight, timedelta

from ..contracts import ConfigError
from ..settings import Settings
from . import review_jobs
from .review_trash import list_review_trash
from .safety import DISK_HEADROOM_BYTES, review_storage_bytes

BYTES_PER_MB = 1_000_000


def review_day_window(settings: Settings, start: str, end: str) -> tuple[int, int]:
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError) as exc:
        raise ConfigError('请选择有效的开始日期和结束日期') from exc
    if first > last or last > datetime.now(settings.tz).date():
        raise ConfigError('开始日期须早于或等于结束日期，结束日期不能晚于今天')
    return (int(datetime.combine(first, midnight.min, settings.tz).timestamp()),
            int(datetime.combine(last + timedelta(days=1), midnight.min, settings.tz).timestamp()))


def managed_quota(settings: Settings, appid: int, amount: int | None) -> int:
    base = settings.require_policy().quota_for(appid).max_review_bytes
    return max(base, amount or 0)


def quota_override(settings: Settings, appid: int) -> int | None:
    with review_jobs.job_db(settings.paths.database) as db:
        row = db.execute('SELECT bytes FROM review_quotas WHERE appid=?', (appid,)).fetchone()
    return row['bytes'] if row else None


def review_quota_overview(settings: Settings, appid: int) -> dict:
    settings.ensure_appid(appid)
    return {'used_bytes': review_storage_bytes(settings.review_dir(appid)),
            'quota_bytes': managed_quota(settings, appid, quota_override(settings, appid)),
            'max_quota_mb': settings.require_policy().managed_quota_ceiling_bytes // BYTES_PER_MB}


def _disk_free(settings: Settings, appid: int) -> int:
    folder = settings.review_dir(appid)
    while not folder.exists():
        folder = folder.parent
    return shutil.disk_usage(folder).free


def increase_review_quota(settings: Settings, appid: int, megabytes: int) -> int:
    settings.ensure_appid(appid)
    policy = settings.require_policy()
    if type(megabytes) is not int or not 0 < megabytes <= policy.managed_quota_ceiling_bytes // BYTES_PER_MB:
        raise ConfigError(f'请输入 1 至 {policy.managed_quota_ceiling_bytes // BYTES_PER_MB} MB 的整数额度')
    requested = megabytes * BYTES_PER_MB
    with review_jobs.job_db(settings.paths.database) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT bytes FROM review_quotas WHERE appid=?', (appid,)).fetchone()
        current = managed_quota(settings, appid, row['bytes'] if row else None)
        if requested == current:
            return current
        if requested < current:
            raise ConfigError('新额度须高于当前额度')
        used = review_storage_bytes(settings.review_dir(appid))
        reserve = policy.min_free_disk_bytes + DISK_HEADROOM_BYTES
        if _disk_free(settings, appid) < reserve + max(0, requested - used):
            raise ConfigError('磁盘剩余空间不足，无法在保留安全余量的情况下提高额度')
        db.execute('INSERT INTO review_quotas VALUES (?,?) ON CONFLICT(appid) DO UPDATE SET bytes=excluded.bytes',
                   (appid, requested))
    return requested


def frozen_quota(settings: Settings, job_id: str, appid: int) -> int | None:
    manifest = settings.task_dir(job_id) / 'manifest.json'
    if not manifest.is_file():
        return None
    policy = json.loads(manifest.read_text(encoding='utf-8')).get('policy', {})
    return policy.get('resolved_quotas', {}).get(str(appid), {}).get('max_review_bytes')


def queue_review_backfill(settings: Settings, appid: int, name: str, start: str, end: str, *, request_id=None) -> str:
    settings.ensure_appid(appid)
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id)):
        raise ConfigError('补采确认无效，请重新预览')
    window = review_day_window(settings, start, end)
    return review_jobs.enqueue(settings.paths.database, appid, name, window=window,
                               job_id='managed_' + request_id if request_id else None)


def _resumable(settings, appid, job, quota):
    if not job or job['status'] != 'limited':
        return False
    previous = frozen_quota(settings, job['id'], appid)
    return previous is not None and previous < quota


def resume_after_expansion(settings: Settings, appid: int) -> str:
    settings.ensure_appid(appid)
    database = settings.paths.database
    job = review_jobs.latest_game_job(database, appid)
    quota = managed_quota(settings, appid, quota_override(settings, appid))
    if not _resumable(settings, appid, job, quota):
        raise ConfigError('请先提高该任务的存储额度')
    review_jobs.requeue_limited_job(database, job['id'], appid)
    return job['id']


def game_data_overview(settings: Settings, db, appid: int) -> dict:
    quota = review_quota_overview(settings, appid)
    counts = db.execute('''SELECT COUNT(*) AS total, MIN(created_at) AS first, MAX(created_at) AS last
        FROM visible_reviews WHERE appid=?''', (appid,)).fetchone()
    job = review_jobs.latest_game_job(settings.paths.database, appid)
    return {**dict(counts), **quota, 'job': job, 'can_resume': _resumable(settings, appid, job, quota['quota_bytes']),
            'today': datetime.now(settings.tz).date().isoformat(),
            'server_time': int(time.time()), 'trash': list_review_trash(db, appid)}
