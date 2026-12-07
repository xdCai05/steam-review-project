"""Content similarity from the same term counts used by review word clouds."""

from collections import Counter
from math import log, sqrt

from .review_wordcloud import summarize

REVIEWS_PER_GAME = 1500
MIN_REVIEWS = 10


def recommend_similar_games(db, appid: int, catalog) -> dict:
    details = {row['appid']: row for row in db.execute('SELECT appid,name,cover_local_path FROM games')}
    samples = {}
    for game_id, game in catalog.items():
        stored = details.get(game_id)
        name = game.get('name') or (stored and stored['name']) or f'AppID {game_id}'
        rows = db.execute('''SELECT created_at,content FROM visible_reviews WHERE appid=?
            AND content IS NOT NULL AND trim(content)!='' ORDER BY created_at DESC, review_id DESC LIMIT ?''',
                          (game_id, REVIEWS_PER_GAME)).fetchall()
        if len(rows) < MIN_REVIEWS:
            continue
        summary = summarize(rows, name)
        if summary['reviews'] >= MIN_REVIEWS and summary['words']:
            samples[game_id] = (name, summary['reviews'],
                                {item['word']: item['reviews'] for item in summary['words']})

    if appid not in samples:
        return {'sample_reviews': 0, 'minimum_reviews': MIN_REVIEWS, 'items': []}
    documents = Counter(word for _, _, words in samples.values() for word in words)
    vectors = {}
    for game_id, (_, _, words) in samples.items():
        weighted = {word: (1 + log(hits)) * (1 + log((len(samples) + 1) / (documents[word] + 1)))
                    for word, hits in words.items()}
        norm = sqrt(sum(value * value for value in weighted.values()))
        vectors[game_id] = {word: value / norm for word, value in weighted.items()}

    source = vectors[appid]
    source_words = samples[appid][2]
    items = []
    for game_id, vector in vectors.items():
        if game_id == appid:
            continue
        shared = {word: source[word] * value for word, value in vector.items() if word in source}
        if shared:
            name, reviews, words = samples[game_id]
            keywords = sorted(shared, key=lambda word: (-shared[word], word))[:5]
            strongest = keywords[0]
            reason = (f'「{strongest}」在共同关键词中权重最高。原游戏有 {source_words[strongest]:,} 条、'
                      f'这款游戏有 {words[strongest]:,} 条样本评测提到它。')
            stored = details.get(game_id)
            items.append({'appid': game_id, 'name': name, 'sample_reviews': reviews,
                          'score': sum(shared.values()), 'keywords': keywords, 'reason': reason,
                          'has_cover': bool(stored and stored['cover_local_path'])})
    items.sort(key=lambda item: (-item['score'], item['appid']))
    return {'sample_reviews': samples[appid][1], 'minimum_reviews': MIN_REVIEWS, 'items': items[:5]}
