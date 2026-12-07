"""查找 Steam AppID，并在商店资料就绪后发布到本地游戏总览。"""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from html import unescape
from urllib.parse import urlsplit
from uuid import uuid4

from ..catalog import add_appids, validate_appid
from ..contracts import ConfigError, NotFound, ResponseShapeError, SteamError, UpstreamUnavailable
from ..crawlers.client import build_client
from ..crawlers.store import fetch_store_data
from ..settings import GameConfig, Settings
from ..storage.database import connect
from .collection import collect_store
from .review_jobs import add_to_overview

SEARCH_URL = 'https://store.steampowered.com/search/results/'
SEARCH_ROWS = re.compile(
    r'<a\s+href="https://store\.steampowered\.com/app/([0-9]{1,10})/[^"]*"'
    r'[^>]*\bsearch_result_row\b[^>]*>(.*?)</a>',
    re.S,
)
SEARCH_TITLE = re.compile(r'<span class="title">([^<]+)</span>')
SEARCH_LIMIT = 12


def _store_card(*, short_description, release_date, developers, genres, header_image_url, price):
    url = urlsplit(header_image_url or '')
    host = url.hostname or ''
    image = header_image_url if url.scheme == 'https' and not url.username and (
        host.endswith('.steamstatic.com') or host == 'steamcdn-a.akamaihd.net') else None
    return {'description': unescape(short_description or ''), 'release_date': release_date,
            'developers': developers[:3], 'genres': genres[:3], 'image': image, 'price': price}


def _get_steam_game(settings, appid):
    with closing(build_client(settings)) as client:
        game = fetch_store_data(client, appid, region=settings.store.region, language=settings.store.api_language)
    if not (game.available and game.name):
        return None
    return {'appid': appid, 'name': game.name, 'has_cover': False, 'store_ready': False,
            'store': _store_card(short_description=game.short_description,
                                 release_date=game.release_date or game.release_date_raw,
                                 developers=game.developers, genres=game.genres,
                                 header_image_url=game.header_image_url,
                                 price=game.price.to_dict() if game.price else None)}


def steam_game_cards(settings: Settings, games: list[dict]) -> list[dict]:
    """Fill candidate cards with cached or live Steam metadata, without importing them."""
    ids = [game['appid'] for game in games if 'store' not in game]
    if not ids:
        return games
    placeholders = ','.join('?' for _ in ids)
    with closing(connect(settings.paths.database, readonly=True)) as db:
        rows = db.execute(f'''SELECT g.*, p.is_free, p.price_final, p.currency, p.region,
                                p.collected_at AS price_collected_at FROM games g
                             LEFT JOIN game_snapshots p ON p.snapshot_id = (
                                 SELECT snapshot_id FROM game_snapshots WHERE appid = g.appid
                                 ORDER BY collected_at DESC, snapshot_id DESC LIMIT 1
                             ) WHERE g.appid IN ({placeholders}) AND g.name IS NOT NULL''', ids)
        cached = {}
        for row in rows:
            price = dict(is_free=row['is_free'], price_final=row['price_final'], currency=row['currency'],
                         region=row['region'], collected_at=row['price_collected_at']) if row['region'] else None
            genres = json.loads(row['genres'] or '[]')
            cached[row['appid']] = {'has_cover': bool(row['cover_local_path']), 'store': _store_card(
                short_description=row['short_description'], release_date=row['release_date'] or row['release_date_raw'],
                developers=json.loads(row['developers'] or '[]'),
                genres=[genre if isinstance(genre, str) else genre.get('description', '') for genre in genres],
                header_image_url=row['header_image_url'], price=price)}

    def fill(game):
        if 'store' in game:
            return game
        if cached_detail := cached.get(game['appid']):
            return {**game, **cached_detail}
        try:
            detail = _get_steam_game(settings, game['appid'])
        except SteamError:
            detail = None
        return {**game, **detail} if detail else game

    with ThreadPoolExecutor(max_workers=min(4, len(ids))) as pool:
        return list(pool.map(fill, games))


def _stored_games(settings: Settings, appids: list[int]) -> dict:
    if not appids or not settings.paths.database.is_file():
        return {}
    placeholders = ','.join('?' for _ in appids)
    with closing(connect(settings.paths.database, readonly=True)) as db:
        rows = db.execute(
            'SELECT appid, name, cover_local_path FROM games WHERE appid IN (' + placeholders
            + ') AND length(trim(name)) > 0',
            appids,
        )
        return {
            row['appid']: {'appid': row['appid'], 'name': row['name'],
                          'has_cover': bool(row['cover_local_path']), 'store_ready': True}
            for row in rows
        }


def _search_by_name(client, query, settings):
    payload, _ = client.get_json(SEARCH_URL, params={
        'query': '', 'term': query, 'start': 0, 'count': SEARCH_LIMIT, 'category1': 998,
        'cc': settings.store.region, 'l': settings.store.language, 'infinite': 1,
    })
    if not isinstance(payload, dict) or not payload.get('success') or not isinstance(payload.get('results_html'), str):
        raise ResponseShapeError('Steam 商店搜索响应异常')
    results = {}
    for match in SEARCH_ROWS.finditer(payload['results_html']):
        raw_id, row = match.groups()
        appid = int(raw_id)
        title = SEARCH_TITLE.search(row)
        name = unescape(title[1]).strip() if title else ''
        if name and 0 < appid <= 2**32 - 1:
            results.setdefault(appid, name)
        if len(results) == SEARCH_LIMIT:
            break
    return results


def search_steam_games(settings: Settings, query: str) -> list[dict]:
    """查找候选 AppID，并标明本地是否已经存有商店资料。"""
    query = query.strip()
    if not 0 < len(query) <= 100:
        raise ConfigError('请输入 1 至 100 字的游戏名称或 AppID')
    if query.isascii() and query.isdecimal():
        appid = int(query)
        validate_appid(appid)
        existing = _stored_games(settings, [appid]).get(appid)
        if existing:
            return [existing]
        remote = _get_steam_game(settings, appid)
        return [remote] if remote else []

    with closing(build_client(settings)) as client:
        matches = _search_by_name(client, query, settings)
    stored = _stored_games(settings, list(matches))
    return [
        stored.get(appid) or {'appid': appid, 'name': name, 'has_cover': False, 'store_ready': False}
        for appid, name in matches.items()
    ]


def import_steam_game(settings: Settings, appid: int) -> dict:
    """按已选定的 AppID 导入资料并加入总览，可安全重复调用。"""
    validate_appid(appid)
    game = _stored_games(settings, [appid]).get(appid)
    if game is None:
        # 采集成功前只在本次调用中把新 AppID 加入采集器允许范围。
        if appid not in settings.appids:
            settings = replace(settings, games=(*settings.games, GameConfig(appid, str(appid))))
        with closing(build_client(settings)) as client:
            result = collect_store(settings, f'import_{appid}_{uuid4().hex}', [appid], client=client)['games'][0]
        if result['status'] == 'failed':
            raise UpstreamUnavailable('Steam 商店资料采集失败，请稍后重试')
        if result['status'] == 'unavailable' or not result['name']:
            raise NotFound('Steam 商店没有返回该 AppID 的游戏资料')
        game = _stored_games(settings, [appid]).get(appid)
        if game is None:
            raise UpstreamUnavailable('商店资料暂未就绪，请稍后重试')

    add_appids(settings.root, [appid], local=True)
    add_to_overview(settings.paths.database, appid)
    return {**game, 'in_overview': True}
