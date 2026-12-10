"""Serve the local Steam review dashboard and review task controls."""
import argparse
import json
import logging
import re
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from steam_reviews.catalog import load_catalog, validate_appid
from steam_reviews.contracts import ConfigError, NotFound, SteamError, StorageFailure
from steam_reviews.services import review_jobs
from steam_reviews.services.game_import import import_steam_game, search_steam_games
from steam_reviews.services.game_data import (
    game_data_overview, increase_review_quota, queue_review_backfill, resume_after_expansion, review_day_window,
)
from steam_reviews.services.game_queries import ComparisonError, compare_games, game_detail, game_list
from steam_reviews.services.review_agent import ReviewAgentError, ask_review_agent
from steam_reviews.services.review_trash import (
    move_reviews_to_trash, preview_review_trash, purge_expired_reviews, restore_review_trash, trash_revision,
)
from steam_reviews.services.safety import review_storage_bytes
from steam_reviews.services.similar_games import recommend_similar_games
from steam_reviews.services.review_wordcloud import wordclouds
from steam_reviews.services.worker_control import WorkerController, WorkerRuntime
from steam_reviews.settings import load_settings
from steam_reviews.storage.database import connect, init_db
from steam_reviews.storage.lease import LockBusy

WEB = ROOT / 'frontend'
CST = timezone(timedelta(hours=8))
JOB_PATH = re.compile(r'/api/review-jobs/(managed_[a-f0-9]{32})')
WORKER_PATH = '/api/review-worker'
GAME_SEARCH_PATH = '/api/steam-games/search'
GAME_IMPORT_PATH = '/api/steam-games/import'
GAME_DATA_PATH = re.compile(r'/api/games/([0-9]{1,10})/(data|similar|trash-preview)')
REVIEW_AGENT_PATH = '/api/review-agent'
AGENT_STREAM_TYPE = 'application/x-ndjson'


def maintain_review_trash(root, database, stopped):
    """Clean up expired reviews while the dashboard is online."""
    while not stopped.is_set():
        try:
            settings = load_settings(root)
            purge_expired_reviews(replace(settings, paths=replace(settings.paths, database=database)))
        except LockBusy:
            pass
        except Exception:
            logging.getLogger(__name__).exception('评测回收站清理失败，稍后重试')
        stopped.wait(60)


def overview_catalog(root, database, catalog):
    initial = load_catalog(root, include_added=False)
    ids = dict.fromkeys([*initial, 431960, *review_jobs.overview_ids(database)])
    return {appid: catalog[appid] for appid in ids if appid in catalog}


def candidate_list(db, catalog, included, params):
    query = params.get('q', [''])[0].strip().casefold()
    genre = params.get('genre', [''])[0]
    if len(query) > 100 or len(genre) > 100:
        raise ValueError('搜索条件过长')
    items, available_genres = [], set()
    for row in db.execute('''SELECT appid,name,developers,genres,short_description,release_date,
                             release_date_raw,cover_local_path FROM games WHERE name IS NOT NULL'''):
        appid = row['appid']
        if appid not in catalog:
            continue
        game = catalog[appid]
        name = game.get('name') or row['name']
        genres = [item if isinstance(item, str) else item.get('description', '')
                  for item in json.loads(row['genres'] or '[]')]
        genres = [label for label in genres if label]
        available_genres.update(genres)
        if genre and genre not in genres:
            continue
        developers = json.loads(row['developers'] or '[]')
        terms = [name, row['name'], game.get('name_en', ''), str(appid), *developers]
        if query and not any(query in str(item).casefold() for item in terms):
            continue
        items.append({'appid': appid, 'name': name, 'has_cover': bool(row['cover_local_path']),
                      'genres': genres, 'developers': developers, 'short_description': row['short_description'],
                      'release_date': row['release_date'] or row['release_date_raw'], 'in_overview': appid in included})
    order = {appid: index for index, appid in enumerate(catalog)}
    items.sort(key=lambda game: order[game['appid']])
    pages = max(1, (len(items) + 19) // 20)
    page = min(pages, max(1, int(params.get('page', ['1'])[0])))
    return {'items': items[(page-1)*20:page*20], 'page': page, 'pages': pages,
            'total': len(items), 'genres': sorted(available_genres)}


def job_progress(db, settings, job, included):
    job_id, appid = job['id'], job['appid']
    segments = db.execute('''SELECT start_ts,status,pages,inserted,updated FROM crawl_segments
                             WHERE run_id=? AND appid=? ORDER BY updated_at DESC, segment_index''', (job_id, appid)).fetchall()
    task_dir = settings.task_dir(job_id)
    manifest = task_dir / 'manifest.json'
    limit = settings.require_policy().quota_for(appid).max_review_bytes
    if manifest.is_file():
        frozen = json.loads(manifest.read_text(encoding='utf-8')).get('policy', {})
        limit = frozen.get('resolved_quotas', {}).get(str(appid), {}).get('max_review_bytes', limit)
    log_path = task_dir / 'review_job.log'
    logs = []
    if log_path.is_file():
        with log_path.open('rb') as log:
            end = log.seek(0, 2)
            start = max(0, end - 24_576)
            log.seek(start)
            if start:
                log.readline()
            logs = log.read().decode('utf-8', errors='replace').splitlines()[-70:]
    active = next((segment for segment in segments if segment['status'] in ('running', 'paused')), None)
    month = datetime.fromtimestamp(active['start_ts'], settings.tz).strftime('%Y-%m') if active else None
    return {**job, 'in_overview': appid in included, 'logs': logs,
            'progress': {'done': sum(s['status'] == 'completed' for s in segments), 'total': job['segments'],
                         'month': month, 'pages': sum(s['pages'] for s in segments),
                         'inserted': sum(s['inserted'] for s in segments), 'updated': sum(s['updated'] for s in segments),
                         'bytes': review_storage_bytes(settings.review_dir(appid)), 'max_bytes': limit}}


def review_scope(params, catalog):
    def arg(name, default=''):
        return params.get(name, [default])[0]
    where, values = [], []
    if arg('game'):
        appid = int(arg('game'))
        if appid not in catalog:
            raise ValueError('请选择有效的游戏')
        where.append('appid=?')
        values.append(appid)
    if arg('rating'):
        if arg('rating') not in {'0', '1'}:
            raise ValueError('请选择有效的推荐状态')
        where.append('is_recommended=?')
        values.append(int(arg('rating')))
    start, end = (date.fromisoformat(arg(key)) if arg(key) else None for key in ('start', 'end'))
    if start and end and start > end:
        raise ValueError('结束日期应晚于或等于开始日期')
    for day, operator in ((start, '>='), (end + timedelta(days=1) if end else None, '<')):
        if day:
            where.append('created_at ' + operator + ' ?')
            values.append(int(datetime(day.year, day.month, day.day, tzinfo=CST).timestamp()))
    playtime = arg('playtime')
    bands = {'short': 'playtime_at_review < 120',
             'medium': 'playtime_at_review >= 120 AND playtime_at_review < 600',
             'long': 'playtime_at_review >= 600'}
    if playtime:
        if playtime not in bands:
            raise ValueError('请选择有效的游玩时长')
        where.append(bands[playtime])
    return where, values


def cloud_scope(params, catalog):
    if not params.get('game', [''])[0]:
        raise ValueError('请选择一款游戏')
    where, values = review_scope(params, catalog)
    return ' WHERE ' + ' AND '.join(where), values


def reviews(db, params, catalog):
    def arg(name, default=''):
        return params.get(name, [default])[0]
    where, values = review_scope(params, catalog)
    keyword = arg('q').strip()
    if len(keyword) > 100:
        raise ValueError('关键词最多 100 字')
    if keyword:
        where.append("instr(lower(coalesce(content,'')), lower(?)) > 0")
        values.append(keyword)
    clause = ' WHERE ' + ' AND '.join(where) if where else ''
    sort = 'coalesce(helpful_votes,0) DESC, ' if arg('sort') == 'helpful' else ''
    total = db.execute('SELECT COUNT(*) FROM visible_reviews' + clause, values).fetchone()[0]
    pages = max(1, (total + 19) // 20)
    page = max(1, min(int(arg('page', '1')), pages))
    rows = db.execute('''SELECT review_id, appid, content, is_recommended, created_at,
        playtime_at_review, playtime_forever, helpful_votes, developer_response, timestamp_dev_responded FROM visible_reviews'''
        + clause + ' ORDER BY ' + sort + 'created_at DESC, review_id DESC LIMIT 20 OFFSET ?',
        [*values, (page - 1) * 20])
    return {'items': [dict(r) for r in rows], 'total': total, 'page': page, 'pages': pages}


class Handler(BaseHTTPRequestHandler):
    project_root = ROOT
    database = ROOT / 'data/database/steam_reviews.db'

    def send_bytes(self, data, content_type, status=200):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        if content_type.startswith('application/json'):
            self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' https://*.steamstatic.com https://steamcdn-a.akamaihd.net; "
                         "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def json(self, data, status=200):
        self.send_bytes(json.dumps(data, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8', status)

    def project_settings(self):
        settings = load_settings(self.project_root)
        return replace(settings, paths=replace(settings.paths, database=self.database))

    def run_review_agent(self, question, appid, previous_game, **options):
        catalog = overview_catalog(self.project_root, self.database, load_catalog(self.project_root))
        with closing(self.open_database()) as db:
            return ask_review_agent(self.project_settings(), db, catalog, question, appid=appid,
                                    previous_game=previous_game, **options)

    def stream_review_agent(self, question, appid, previous_game, **options):
        self.send_response(200)
        self.send_header('Content-Type', AGENT_STREAM_TYPE + '; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Vary', 'Accept')
        self.send_header('Connection', 'close')
        self.end_headers()

        def write(event):
            self.wfile.write((json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8'))
            self.wfile.flush()

        try:
            try:
                reply = self.run_review_agent(question, appid, previous_game, progress=lambda stage: write({'stage': stage}),
                                              **options)
                event = {'reply': reply}
            except ReviewAgentError as exc:
                event = {'error': str(exc)}
                if exc.code:
                    event['code'] = exc.code
            except (ConnectionResetError, BrokenPipeError):
                return
            except SteamError:
                event = {'error': 'Steam 商店查询暂不可用，请稍后重试'}
            except (sqlite3.Error, OSError, ValueError) as exc:
                self.log_error('助手查询失败: %s', exc)
                event = {'error': '无法查询游戏数据，请稍后重试'}
            write(event)
        except (ConnectionResetError, BrokenPipeError):
            return

    def change_game_data(self, appid, body):
        catalog = load_catalog(self.project_root)
        included = overview_catalog(self.project_root, self.database, catalog)
        if appid not in included:
            raise NotFound('该游戏尚未加入总览')
        settings = self.project_settings()
        action = body.get('action')
        if action == 'backfill':
            with closing(self.open_database()) as db:
                row = db.execute('SELECT name FROM games WHERE appid=? AND name IS NOT NULL', (appid,)).fetchone()
            if row is None:
                raise ConfigError('请先导入该游戏的商店资料')
            job_id = queue_review_backfill(settings, appid, row['name'], body.get('start'), body.get('end'),
                                           request_id=body.get('request_id'))
            return {'id': job_id}
        if action == 'quota':
            return {'quota_bytes': increase_review_quota(settings, appid, body.get('megabytes'))}
        if action == 'resume-limited':
            return {'id': resume_after_expansion(settings, appid)}
        if action == 'trash':
            start, end = review_day_window(settings, body.get('start'), body.get('end'))
            return move_reviews_to_trash(settings, appid, start, end, body.get('count'), request_id=body.get('request_id'))
        if action == 'restore':
            batch = body.get('batch')
            if not isinstance(batch, str) or not re.fullmatch('[a-f0-9]{32}', batch):
                raise ConfigError('请选择有效的回收站批次')
            return {'review_count': restore_review_trash(settings, appid, batch)}
        raise ConfigError('未知的游戏数据操作')

    def do_POST(self):
        url = urlsplit(self.path)
        path = url.path
        match = JOB_PATH.fullmatch(path)
        data_match = GAME_DATA_PATH.fullmatch(path)
        if data_match and data_match[2] != 'data':
            data_match = None
        if path not in {'/api/review-jobs', '/api/review-wordcloud', WORKER_PATH, GAME_IMPORT_PATH, REVIEW_AGENT_PATH} and not (match or data_match):
            self.json({'error': '找不到该页面或数据'}, 404)
            return
        if self.headers.get_content_type() != 'application/json':
            self.json({'error': '只接受 JSON 请求'}, 415)
            return
        hosts = {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}
        host = self.headers.get('Host')
        if host not in hosts or self.headers.get('Origin') not in (None, f'http://{host}'):
            self.json({'error': '请从本地项目页面操作任务'}, 403)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= (4096 if path == REVIEW_AGENT_PATH else 256):
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
            if path == REVIEW_AGENT_PATH:
                previous_game = body.get('previous_game', '')
                backfill = body.get('backfill')
                quota = body.get('quota')
                trash = body.get('trash')
                similar = body.get('similar', False)
                if set(body) in ({'appid'}, {'appid', 'backfill'}, {'appid', 'quota'}, {'appid', 'trash'}, {'appid', 'similar'}):
                    appid = body['appid']
                    validate_appid(appid)
                    for key in ('backfill', 'trash'):
                        if key not in body:
                            continue
                        dates = body[key]
                        if (not isinstance(dates, dict) or set(dates) != {'start', 'end'}
                                or not all(isinstance(value, str) and len(value) <= 10 for value in dates.values())):
                            self.json({'error': '评测日期选项有误'}, 400)
                            return
                    if 'quota' in body and (not isinstance(quota, dict) or set(quota) - {'megabytes', 'increase_by_mb'}
                                            or not all(value is None or type(value) is int for value in quota.values())):
                        self.json({'error': '扩容选项有误'}, 400)
                        return
                    if 'similar' in body and similar is not True:
                        self.json({'error': '相似游戏选项有误'}, 400)
                        return
                    question = ''
                elif (set(body) in ({'question'}, {'question', 'previous_game'})
                      and isinstance(body['question'], str) and 0 < len(body['question'].strip()) <= 300
                      and isinstance(previous_game, str) and len(previous_game) <= 100):
                    question = body['question'].strip()
                    appid = None
                else:
                    self.json({'error': '请输入 1 至 300 字的游戏数据问题'}, 400)
                    return
                options = {'backfill': backfill, 'quota': quota, 'trash': trash, 'similar': similar}
                if self.headers.get('Accept') == AGENT_STREAM_TYPE:
                    self.stream_review_agent(question, appid, previous_game, **options)
                else:
                    self.json(self.run_review_agent(question, appid, previous_game, **options))
                return
            if data_match:
                self.json(self.change_game_data(int(data_match[1]), body))
                return
            if path == GAME_IMPORT_PATH:
                if set(body) != {'appid'} or type(body['appid']) is not int or not 0 < body['appid'] <= 2**32 - 1:
                    self.json({'error': '请选择有效的 Steam AppID'}, 400)
                    return
                self.json(import_steam_game(self.project_settings(), body['appid']))
                return
            if path == WORKER_PATH:
                action = body.get('action')
                if set(body) != {'action'} or action not in ('start', 'stop'):
                    self.json({'error': '无效的采集后端操作'}, 400)
                    return
                self.json(self.worker_controller.change(action))
                return
            if path == '/api/review-wordcloud':
                included = overview_catalog(self.project_root, self.database, load_catalog(self.project_root))
                clause, values = cloud_scope(parse_qs(url.query), included)
                with closing(self.open_database()) as db:
                    revision = trash_revision(db, values[0])
                wordclouds.start(self.database, clause, values, included[values[0]].get('name') or '', revision)
                self.json(wordclouds.get(self.database, clause, values, revision), 202)
                return
            if match:
                job_id = match[1]
                action = body.get('action')
                if not isinstance(action, str):
                    raise ValueError
                review_jobs.change_job(self.database, job_id, action)
            else:
                appid = body.get('appid')
                validate_appid(appid)
                catalog = load_catalog(self.project_root)
                with closing(self.open_database()) as db:
                    row = db.execute('SELECT name FROM games WHERE appid=? AND name IS NOT NULL', (appid,)).fetchone()
                if appid not in catalog or row is None:
                    raise ConfigError('请选择已准备商店资料的候选游戏')
                job_id = review_jobs.enqueue(self.database, appid, catalog[appid].get('name') or row['name'])
            self.json({'id': job_id}, 200 if match else 202)
        except ReviewAgentError as exc:
            error = {'error': str(exc)}
            if exc.code:
                error['code'] = exc.code
            self.json(error, exc.status)
        except (ValueError, OverflowError):
            self.json({'error': '任务请求参数有误'}, 400)
        except ConfigError as exc:
            self.json({'error': str(exc)}, 409)
        except NotFound as exc:
            self.json({'error': str(exc)}, 404)
        except (sqlite3.Error, OSError, StorageFailure) as exc:
            self.log_error('任务变更失败: %s', exc)
            message = {WORKER_PATH: '无法控制采集后端', GAME_IMPORT_PATH: '无法保存游戏资料',
                       REVIEW_AGENT_PATH: '无法查询游戏数据'}
            fallback = '无法更新游戏数据' if data_match else '无法保存任务'
            self.json({'error': message.get(path, fallback) + '，请稍后重试'}, 503)
        except SteamError:
            message = 'Steam 商店查询暂不可用' if path == REVIEW_AGENT_PATH else 'Steam 商店资料采集失败'
            self.json({'error': message + '，请稍后重试'}, 502)

    def open_database(self):
        db = sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        return db

    def do_GET(self):
        url = urlsplit(self.path)
        assets = {'/': ('index.html', 'text/html'), '/style.css': ('style.css', 'text/css'),
                  '/theme.js': ('theme.js', 'text/javascript'),
                  '/app.js': ('app.js', 'text/javascript'),
                  '/game-comparison.css': ('game-comparison.css', 'text/css'),
                  '/game-comparison.js': ('game-comparison.js', 'text/javascript'),
                  '/game-data.js': ('game-data.js', 'text/javascript'),
                  '/review-agent.js': ('review-agent.js', 'text/javascript'),
                  '/compare-reorder.js': ('compare-reorder.js', 'text/javascript'),
                  '/review-tasks.js': ('review-tasks.js', 'text/javascript'),
                  '/review-worker-control.js': ('review-worker-control.js', 'text/javascript'),
                  '/review-worker-control.css': ('review-worker-control.css', 'text/css'),
                  '/review-wordcloud.js': ('review-wordcloud.js', 'text/javascript'),
                  '/assets/steam-thumbsup.png': ('assets/steam-thumbsup.png', 'image/png'),
                  '/assets/steam-thumbsdown.png': ('assets/steam-thumbsdown.png', 'image/png'),
                  '/assets/review-wordcloud-preview.svg': ('assets/review-wordcloud-preview.svg', 'image/svg+xml'),
                  '/vendor/echarts/echarts.min.js': ('vendor/echarts/echarts.min.js', 'text/javascript')}
        if url.path in assets:
            name, content_type = assets[url.path]
            self.send_bytes((WEB / name).read_bytes(), content_type if content_type == 'image/png' else content_type + '; charset=utf-8')
            return
        if url.path == WORKER_PATH:
            try:
                self.json(self.worker_controller.status())
            except (ConfigError, OSError) as exc:
                self.log_error('采集后端状态读取失败: %s', exc)
                self.json({'error': '暂时无法读取采集后端状态'}, 503)
            return
        catalog = load_catalog(self.project_root)
        cover = re.fullmatch(r'/cover/(\d+)', url.path)
        if cover:
            appid = int(cover[1])
            candidates = sorted((self.project_root / 'data/games').glob(f'{appid}_*/header.*')) if appid in catalog else []
            for path in candidates:
                content_type = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
                                '.webp': 'image/webp'}.get(path.suffix.lower())
                if content_type and path.is_file():
                    self.send_bytes(path.read_bytes(), content_type)
                    return
        match = re.fullmatch(r'/api/games/(\d+)', url.path)
        job_match = JOB_PATH.fullmatch(url.path)
        data_match = GAME_DATA_PATH.fullmatch(url.path)
        if url.path not in {'/api/games', '/api/games/compare', '/api/reviews', '/api/candidates',
                            '/api/review-jobs', '/api/review-wordcloud', GAME_SEARCH_PATH} and not (match or job_match or data_match):
            self.json({'error': '找不到该页面或数据'}, 404)
            return
        try:
            included = overview_catalog(self.project_root, self.database, catalog)
            if url.path == GAME_SEARCH_PATH:
                query = parse_qs(url.query).get('q', [''])[0]
                items = search_steam_games(self.project_settings(), query)
                self.json({'items': [{**game, 'in_overview': game['appid'] in included} for game in items]})
                return
            if url.path == '/api/review-wordcloud':
                clause, values = cloud_scope(parse_qs(url.query), included)
                with closing(self.open_database()) as db:
                    revision = trash_revision(db, values[0])
                self.json(wordclouds.get(self.database, clause, values, revision))
                return
            if url.path == '/api/review-jobs':
                result = {'worker_online': self.worker_controller.status()['online'], 'items': [
                    {**job, 'in_overview': job['appid'] in included} for job in review_jobs.list_jobs(self.database)]}
                self.json(result)
                return
            with closing(self.open_database()) as db:
                if data_match:
                    appid, action = int(data_match[1]), data_match[2]
                    if appid not in included:
                        raise NotFound('该游戏尚未加入总览')
                    if action == 'similar':
                        result = recommend_similar_games(db, appid, included)
                    elif action == 'data':
                        result = game_data_overview(self.project_settings(), db, appid)
                    else:
                        params = parse_qs(url.query)
                        start, end = review_day_window(self.project_settings(), params.get('start', [''])[0], params.get('end', [''])[0])
                        result = {'count': preview_review_trash(db, appid, start, end), 'request_id': uuid4().hex}
                elif job_match:
                    result = job_progress(db, load_settings(self.project_root), review_jobs.get_job(self.database, job_match[1]), included)
                    result['worker_online'] = self.worker_controller.status()['online']
                elif match:
                    appid = int(match[1])
                    if appid not in included:
                        self.json({'error': '该游戏尚未加入总览'}, 404)
                        return
                    result = game_detail(db, appid, included)
                elif url.path == '/api/games/compare':
                    requested = parse_qs(url.query, keep_blank_values=True).get('game', [])
                    if any(not re.fullmatch(r'[0-9]{1,10}', appid) for appid in requested):
                        raise ComparisonError('请选择有效的游戏 AppID')
                    result = compare_games(db, [int(appid) for appid in requested], included)
                elif url.path == '/api/games':
                    result = game_list(db, included)
                    settings = load_settings(self.project_root)
                    for game in result:
                        game['review_bytes'] = review_storage_bytes(settings.review_dir(game['appid']))
                elif url.path == '/api/candidates':
                    result = candidate_list(db, catalog, included, parse_qs(url.query))
                else:
                    result = reviews(db, parse_qs(url.query), included)
            self.json(result)
        except NotFound as exc:
            self.json({'error': str(exc)}, 404)
        except ConfigError as exc:
            self.json({'error': str(exc)}, 400 if url.path == GAME_SEARCH_PATH or data_match else 404)
        except ComparisonError as exc:
            self.json({'error': str(exc)}, 400)
        except (ValueError, OverflowError):
            self.json({'error': '筛选参数有误，请检查日期和选项'}, 400)
        except (sqlite3.Error, OSError, StorageFailure) as exc:
            self.log_error('SQLite: %s', exc)
            self.json({'error': '无法读取评测数据库'}, 500)
        except SteamError:
            self.json({'error': '无法搜索 Steam 商店，请稍后重试'}, 502)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--database', type=Path)
    args = parser.parse_args()
    Handler.project_root = args.root.resolve()
    settings = load_settings(Handler.project_root)
    Handler.database = (args.database or settings.paths.database).resolve()
    with closing(connect(Handler.database)) as database:
        init_db(database)
    Handler.worker_controller = WorkerController(
        WorkerRuntime(settings.paths.tasks_dir, Handler.database), Handler.project_root,
        ROOT / 'scripts/review_worker.py', settings.paths.logs_dir / 'review-worker-service.log',
    )
    with ThreadingHTTPServer(('127.0.0.1', args.port), Handler) as server:
        stopped = Event()
        cleanup = Thread(target=maintain_review_trash, args=(Handler.project_root, Handler.database, stopped), daemon=True)
        cleanup.start()
        print(f'http://127.0.0.1:{server.server_port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stopped.set()
            cleanup.join()
