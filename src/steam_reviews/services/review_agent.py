"""Read-only LangChain tools for Steam game lookup and local data summaries."""

import json
import os
import re
import unicodedata
from datetime import date, datetime
from uuid import uuid4

import requests

from ..contracts import ConfigError
from .game_data import BYTES_PER_MB, game_data_overview, review_day_window, review_quota_overview
from .game_import import search_steam_games, steam_game_cards
from .game_queries import game_list
from .review_trash import preview_review_trash
from .similar_games import recommend_similar_games

MODEL = 'deepseek-flash'
SYSTEM = ('你负责查询 Steam AppID 和已入库的游戏评测概况。用户询问或希望加入一款游戏时调用 lookup_game 一次。'
          'game 填用户给出的游戏名或 AppID，去掉问句和平台字样，保留版本；english_title 可填已知的英文正式名，'
          '未知则省略。禁止猜测 AppID。收到「联网查」「再查一下」这类追问时，使用上一轮游戏名。'
          '用户要按日期补采评测时，调用 prepare_backfill 一次。开始和结束日期填 YYYY-MM-DD，'
          '按北京时间和给定的今天换算明确的相对日期。没说清的日期留空，不要擅自补齐。'
          '准备补采只展示预览，用户必须在页面上确认才能入队。'
          '用户要查看存储额度或扩容时，调用 prepare_quota 一次。megabytes 是目标总额度，'
          '例如“提高到 200 MB”填 200；increase_by_mb 表示在当前额度上增加，例如“再加 50 MB”填 50。'
          '统一换算为整数 MB，只有明确说了目标或增量才填相应字段；扩容必须由用户在页面上确认。'
          '用户要求按发表日期删除评测、移入回收站或预览影响时，调用 prepare_trash 一次。'
          '日期规则和补采相同；明确只涉及一天时，起止日期都填当天。没有明确范围就留空。'
          '该工具只读取预览，即使用户在聊天中说确认，也必须在页面上核对条数后点击确认。'
          '用户要求推荐与指定游戏相似的作品时，调用 recommend_similar 一次。'
          '用户说「推荐几款类似的」等追问时，用上一轮游戏名或 AppID；没有参照游戏就不要猜。'
          '如果未指定游戏且没有上一轮游戏名称，或要求其他修改评测或采集任务，则不要调用工具。')
STEAM_APP_URL = re.compile(r'https://store\.steampowered\.com/app/([0-9]{1,10})(?:[/?#].*|$)')
MAX_APPID = 2**32 - 1
MAX_CHOICES = 6
JOB_STATES = {'queued': '等待采集', 'running': '采集中', 'pausing': '正在暂停', 'paused': '已暂停',
              'completed': '采集完成', 'limited': '达到容量上限', 'failed': '采集失败', 'cancelled': '已结束'}


class ReviewAgentError(Exception):
    def __init__(self, message: str, status: int, *, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


def _ignore_progress(_stage):
    pass


def _normalized(name: str) -> str:
    return ''.join(char for char in unicodedata.normalize('NFKC', name).casefold() if char.isalnum())


def _matching_games(db, catalog, query: str, *, included_only=False) -> list[dict]:
    needle = _normalized(query)
    if not needle:
        return []
    names = {row['appid']: row['name'] for row in db.execute('SELECT appid, name FROM games')}
    allowed = catalog.keys() if included_only else catalog.keys() | names.keys()
    if query.isascii() and query.isdecimal():
        appid = int(query)
        if appid not in allowed or not (appid in catalog or names.get(appid)):
            return []
        return [{'appid': appid, 'name': catalog.get(appid, {}).get('name') or names.get(appid) or f'AppID {appid}'}]
    exact, partial = [], []
    for appid in allowed:
        game = catalog.get(appid, {})
        store_name = names.get(appid)
        titles = {_normalized(name) for name in (game.get('name'), game.get('name_en'), store_name) if name}
        item = {'appid': appid, 'name': game.get('name') or store_name or f'AppID {appid}'}
        if needle in titles:
            exact.append(item)
        elif any(needle in title for title in titles):
            partial.append(item)
    return sorted(exact or partial, key=lambda item: (item['name'], item['appid']))[:MAX_CHOICES]


def _overview(settings, db, catalog, game: dict) -> dict:
    appid = game['appid']
    data = game_data_overview(settings, db, appid)
    job = data['job']
    state = JOB_STATES.get(job['status'], '状态未知') if job else game_list(db, catalog, appid)[0]['status']
    dates = '暂无评测'
    if data['first'] is not None and data['last'] is not None:
        first = datetime.fromtimestamp(data['first'], settings.tz).strftime('%Y/%m/%d')
        last = datetime.fromtimestamp(data['last'], settings.tz).strftime('%Y/%m/%d')
        dates = f'{first} 至 {last}（北京时间）'
    storage = f"{data['used_bytes'] / 1_000_000:,.2f} / {data['quota_bytes'] / 1_000_000:g} MB"
    return {'answer': (f"《{game['name']}》（Steam AppID {appid}）\n"
                       f"入库评测：{data['total']:,} 条\n评测覆盖日期：{dates}\n"
                       f'采集状态：{state}\n已用空间 / 额度：{storage}'), 'game': game}


def _deepseek_key(settings):
    key = os.getenv('DEEPSEEK_API_KEY', '').strip()
    if key:
        return key
    env_file = settings.paths.root / '.env.local'
    if env_file.is_file():
        try:
            from dotenv import dotenv_values
        except ImportError:
            raise ReviewAgentError('请安装项目的 agent 扩展后使用 DeepSeek。', 503) from None
        key = (dotenv_values(env_file, interpolate=False).get('DEEPSEEK_API_KEY') or '').strip()
        if key:
            return key
    raise ReviewAgentError('尚未配置 DeepSeek API Key。请在项目根目录的 .env.local 中设置 DEEPSEEK_API_KEY，或设置同名环境变量后重启服务。',
                           503, code='missing_deepseek_api_key')


def _steam_web_appids(settings, query, english_title):
    suffix = ' site:store.steampowered.com'
    terms = query + (' ' + english_title if english_title else '')
    try:
        response = requests.post('https://api.deepseek.com/v1/tools/search',
                                 headers={'Authorization': f'Bearer {_deepseek_key(settings)}'},
                                 json={'query': terms[:128 - len(suffix)] + suffix, 'count': 10}, timeout=12)
        response.raise_for_status()
        results = response.json()['results']
        if not isinstance(results, list):
            raise ValueError
    except (requests.RequestException, KeyError, TypeError, ValueError):
        raise ReviewAgentError('Steam 商店没找到可靠结果，DeepSeek 联网搜索暂不可用。可用英文全名或 Steam 链接重试。', 502) from None

    appids = {}
    for result in results:
        url = result.get('url') if isinstance(result, dict) else None
        match = STEAM_APP_URL.fullmatch(url) if isinstance(url, str) else None
        if match and 0 < int(match[1]) <= MAX_APPID:
            appids.setdefault(int(match[1]), None)
    return list(appids)[:MAX_CHOICES]


def _lookup_game(settings, db, catalog, query: str, english_title: str = '', *, progress=_ignore_progress) -> dict:
    query = unicodedata.normalize('NFKC', query).strip()
    link = STEAM_APP_URL.fullmatch(query)
    if link:
        query = link[1]
    numeric = query.isascii() and query.isdecimal()
    if numeric and not 0 < int(query) <= MAX_APPID:
        return {'answer': '请输入有效的 Steam AppID。'}

    progress('local')
    games = _matching_games(db, catalog, query)
    source = '本地库'
    if not games:
        source = 'Steam 商店'
        progress('steam')
        games = search_steam_games(settings, query)
        if not numeric:
            names = [_normalized(name) for name in (query, english_title) if _normalized(name)]
            games = [game for game in games if any(name in _normalized(game['name']) for name in names)]
            if not games:
                source = '联网搜索，Steam 已核验'
                progress('web')
                web_appids = _steam_web_appids(settings, query, english_title)
                if web_appids:
                    progress('verify')
                for appid in web_appids:
                    games.extend(search_steam_games(settings, str(appid)))

    if not games:
        return {'answer': f'未找到可核验的「{query}」。可以试试英文全名或 Steam 商店链接。', 'query': query}
    if len(games) == 1 and games[0]['appid'] in catalog:
        return {**_overview(settings, db, catalog, games[0]), 'query': query}

    progress('store_details')
    previews = steam_game_cards(settings, games[:MAX_CHOICES])
    choices = [{**game, 'in_overview': game['appid'] in catalog} for game in previews]
    answer = f'从{source}找到以下候选。' if source != '联网搜索，Steam 已核验' else '联网找到以下 Steam 条目，并核验了 AppID。'
    if any(not game['in_overview'] for game in choices):
        answer += '请核对游戏版本，再确认加入游戏清单。'
    return {'answer': answer, 'choices': choices, 'query': query}


def _managed_game_matches(db, catalog, query, progress):
    query = unicodedata.normalize('NFKC', query).strip()
    if match := STEAM_APP_URL.fullmatch(query):
        query = match[1]
    progress('local')
    return query, _matching_games(db, catalog, query, included_only=True)


def _iso_day(value):
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return ''


def prepare_review_quota(settings, db, catalog, query: str, megabytes: int | None = None,
                         increase_by_mb: int | None = None, *, progress=_ignore_progress) -> dict:
    query, games = _managed_game_matches(db, catalog, query, progress)
    if not games:
        return {'answer': f'游戏清单中没找到「{query}」。请先查询 Steam AppID 并确认加入游戏清单。', 'query': query}
    if len(games) > 1:
        return {'answer': '找到多款本地游戏，请先选择要查看额度的一款。', 'query': query, 'choices': games,
                'quota_selection': {'megabytes': megabytes, 'increase_by_mb': increase_by_mb}}

    game = games[0]
    progress('quota_preview')
    quota = review_quota_overview(settings, game['appid'])
    if megabytes is None and increase_by_mb is not None:
        megabytes = (quota['quota_bytes'] + BYTES_PER_MB - 1) // BYTES_PER_MB + increase_by_mb
    return {'answer': '这是该游戏的评测存储情况。核对新额度后，可以确认扩容。', 'query': str(game['appid']),
            'quota': {**game, **quota, 'megabytes': megabytes}}


def prepare_review_backfill(settings, db, catalog, query: str, start: str = '', end: str = '', *, progress=_ignore_progress) -> dict:
    query, games = _managed_game_matches(db, catalog, query, progress)
    if not games:
        return {'answer': f'游戏清单中没找到「{query}」。请先查询 Steam AppID 并确认加入游戏清单。', 'query': query}

    start, end = _iso_day(start), _iso_day(end)
    if len(games) > 1:
        return {'answer': '找到多款本地游戏，请先选择要补采的一款。', 'query': query, 'choices': games,
                'backfill_selection': {'start': start, 'end': end}}

    game = games[0]
    row = db.execute('SELECT name FROM games WHERE appid=?', (game['appid'],)).fetchone()
    if not (row and row['name']):
        return {'answer': f'《{game["name"]}》的商店资料尚未就绪，请先准备商店资料。', 'query': query}
    progress('backfill_preview')
    data = game_data_overview(settings, db, game['appid'])
    coverage = {key: datetime.fromtimestamp(data[key], settings.tz).date().isoformat() if data[key] is not None else None
                for key in ('first', 'last')}
    return {'answer': '请核对现有覆盖范围和这次补采日期。确认后，任务会加入采集队列。', 'query': str(game['appid']),
            'backfill': {**game, **coverage, 'total': data['total'], 'today': data['today'],
                         'start': start, 'end': end, 'request_id': uuid4().hex}}


def prepare_review_trash(settings, db, catalog, query: str, start: str = '', end: str = '', *, progress=_ignore_progress) -> dict:
    query, games = _managed_game_matches(db, catalog, query, progress)
    if not games:
        return {'answer': f'游戏清单中没找到「{query}」。请核对游戏名称或 Steam AppID。', 'query': query}

    dates = {'start': _iso_day(start), 'end': _iso_day(end)}
    if len(games) > 1:
        return {'answer': '找到多款本地游戏，请先选择要处理评测的一款。', 'query': query, 'choices': games,
                'trash_selection': dates}

    game = games[0]
    progress('trash_preview')
    plan = {**game, **dates, 'today': datetime.now(settings.tz).date().isoformat(), 'count': None}
    answer = '请选择开始日期和结束日期，预览受影响的评测。'
    if all(dates.values()):
        try:
            first, last = review_day_window(settings, **dates)
        except ConfigError as exc:
            answer = f'{exc}。请修改日期后重新预览。'
        else:
            plan.update(count=preview_review_trash(db, game['appid'], first, last), request_id=uuid4().hex)
            answer = '请核对日期和条数，再确认移入回收站。' if plan['count'] else '这个日期范围内没有可移入回收站的评测。'
    return {'answer': answer, 'query': str(game['appid']), 'trash': plan}


def recommend_review_games(db, catalog, query: str, *, progress=_ignore_progress) -> dict:
    query, games = _managed_game_matches(db, catalog, query, progress)
    if not games:
        return {'answer': f'游戏清单中没找到「{query}」。请提供已加入清单的游戏名或 Steam AppID。'}
    if len(games) > 1:
        return {'answer': '找到多款本地游戏，请选择用哪一款查找相似游戏。',
                'choices': games, 'similar_selection': True}

    game = games[0]
    progress('similar_reviews')
    result = recommend_similar_games(db, game['appid'], catalog)
    items = result['items']
    name = game['name']
    if items:
        answer = f'根据《{name}》最近 {result["sample_reviews"]:,} 条有效评测的词频，找到 {len(items)} 款相似游戏。'
    elif not result['sample_reviews']:
        answer = f'《{name}》需要至少 {result["minimum_reviews"]} 条有效评测和重复出现的关键词，才能推荐相似游戏。'
    else:
        answer = f'本地暂未找到与《{name}》有共同评测关键词的游戏。'
    return {'answer': answer, 'query': str(game['appid']), 'similar': items}


def ask_review_agent(settings, db, catalog, question: str, *, appid: int | None = None,
                     previous_game: str = '', backfill: dict | None = None,
                     quota: dict | None = None, trash: dict | None = None,
                     similar: bool = False, progress=_ignore_progress) -> dict:
    if appid is not None:
        if backfill is not None:
            return prepare_review_backfill(settings, db, catalog, str(appid), **backfill, progress=progress)
        if quota is not None:
            return prepare_review_quota(settings, db, catalog, str(appid), **quota, progress=progress)
        if trash is not None:
            return prepare_review_trash(settings, db, catalog, str(appid), **trash, progress=progress)
        if similar:
            return recommend_review_games(db, catalog, str(appid), progress=progress)
        return _lookup_game(settings, db, catalog, str(appid), progress=progress)
    direct = unicodedata.normalize('NFKC', question).strip()
    if len(direct) <= 100 and (re.fullmatch(r'[0-9]+', direct) or STEAM_APP_URL.fullmatch(direct)):
        return _lookup_game(settings, db, catalog, direct, progress=progress)
    key = _deepseek_key(settings)
    try:
        from langchain_core.tools import StructuredTool
        from langchain_deepseek import ChatDeepSeek
        from langsmith import tracing_context
        from openai import APIError
    except ImportError:
        raise ReviewAgentError('AI 助手依赖未安装，请安装项目的 agent 扩展。', 503) from None

    def lookup_game(game: str, english_title: str = '') -> dict:
        return _lookup_game(settings, db, catalog, game, english_title, progress=progress)

    def prepare_backfill(game: str, start: str = '', end: str = '') -> dict:
        return prepare_review_backfill(settings, db, catalog, game, start, end, progress=progress)

    def prepare_quota(game: str, megabytes: int | None = None, increase_by_mb: int | None = None) -> dict:
        return prepare_review_quota(settings, db, catalog, game, megabytes, increase_by_mb, progress=progress)

    def prepare_trash(game: str, start: str = '', end: str = '') -> dict:
        return prepare_review_trash(settings, db, catalog, game, start, end, progress=progress)

    def recommend_similar(game: str) -> dict:
        return recommend_review_games(db, catalog, game, progress=progress)

    tools = {tool.name: tool for tool in (
        StructuredTool.from_function(lookup_game, description='查询单款游戏的 Steam AppID 或本地概况。'),
        StructuredTool.from_function(prepare_backfill, description='预览本地游戏按日期补采。start 和 end 为含首尾的日期。'),
        StructuredTool.from_function(prepare_quota, description='读取本地游戏的存储额度并预览扩容。megabytes 为目标总额度，'
                                     'increase_by_mb 为增量，单位都是整数 MB。未指定时省略。'),
        StructuredTool.from_function(prepare_trash, description='只读预览将本地游戏指定发表日期范围的评测移入回收站，'
                                     'start 和 end 为含首尾的日期，缺少日期则留空。'),
        StructuredTool.from_function(recommend_similar, description='根据指定游戏的本地评测词频推荐相似游戏，提供共同关键词和理由。'),
    )}
    model = ChatDeepSeek(model=MODEL, api_key=key, api_base='https://api.deepseek.com', temperature=0,
                         timeout=20, max_retries=0, max_tokens=120, extra_body={'thinking': {'type': 'disabled'}})
    prompt = json.dumps({'北京时间今天': datetime.now(settings.tz).date().isoformat(),
                         '上一轮游戏名称或 AppID': previous_game, '用户提问': question}, ensure_ascii=False)
    with tracing_context(enabled=False):
        try:
            progress('interpret')
            reply = model.bind_tools(list(tools.values())).invoke([('system', SYSTEM), ('human', prompt)])
        except APIError as exc:
            status = getattr(exc, 'status_code', None)
            message = {401: 'DeepSeek 未接受本地密钥，请检查配置。', 402: 'DeepSeek 账户余额不足。',
                       429: 'DeepSeek 请求过于频繁，请稍后再试。'}
            raise ReviewAgentError(message.get(status, 'DeepSeek 暂时无法响应，请稍后再试。'), 502) from None
        if len(reply.tool_calls) == 1:
            call = reply.tool_calls[0]
            args = call['args']
            game = args.get('game')
            tool = tools.get(call['name'])
            if tool and isinstance(game, str) and 0 < len(game.strip()) <= 100:
                if tool.name == 'prepare_quota':
                    amounts = {key: args.get(key) for key in ('megabytes', 'increase_by_mb')}
                    if all(value is None or type(value) is int for value in amounts.values()):
                        return tool.invoke({'game': game.strip(), **amounts})
                    return tool.invoke({'game': game.strip()})
                if tool.name == 'recommend_similar':
                    return tool.invoke({'game': game.strip()})
                keys = ('start', 'end') if tool.name in {'prepare_backfill', 'prepare_trash'} else ('english_title',)
                options = {key: args.get(key, '') for key in keys}
                if all(isinstance(value, str) and len(value) <= 100 for value in options.values()):
                    return tool.invoke({'game': game.strip(), **options})
    return {'answer': '请告诉我游戏名称、Steam AppID 或商店链接。按日期补采或删除评测时，也可以一起提供起止日期。'}
