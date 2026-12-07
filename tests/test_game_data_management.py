"""Regression coverage for restorable review data and capped job continuation."""

import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

from test_capacity_policy import APPID_A, APPID_B, FakeClient, _page, _raw, make_settings
from scripts import review_worker, serve_frontend
from steam_reviews.collection_policy import CollectionPolicy
from steam_reviews.contracts import CollectionRequest, ConfigError, StorageFailure
from steam_reviews.services import review_jobs, review_trash
from steam_reviews.services.collection import collect_reviews, collect_reviews_locked
from steam_reviews.services.game_data import increase_review_quota, queue_review_backfill, resume_after_expansion, review_day_window
from steam_reviews.services.review_agent import (
    ask_review_agent, prepare_review_backfill, prepare_review_quota, recommend_review_games,
)
from steam_reviews.services.similar_games import recommend_similar_games
from steam_reviews.storage.database import connect, init_db
from steam_reviews.storage.lease import collection_write_lock
from steam_reviews.storage.review_files import read_records


class GameDataManagementTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = make_settings(Path(folder.name), policy=CollectionPolicy(max_review_bytes_per_game=2_000))
        self.database = self.settings.paths.database
        self.timestamp = self.settings.window_start_ts + 100
        self.first = _raw('first', '战斗系统很有趣', self.timestamp)
        self.second = _raw('second', '手柄操作很顺手', self.timestamp + 10)

    def collect(self, run_id, rows):
        request = CollectionRequest(run_id=run_id, appids=[APPID_A], segment_indexes=[0])
        return collect_reviews(self.settings, request, client=FakeClient({APPID_A: [_page(rows, 'next')]}))

    def ids(self, table):
        with closing(connect(self.database, readonly=True)) as db:
            return [row[0] for row in db.execute(f'SELECT review_id FROM {table} ORDER BY review_id')]

    def test_trash_restores_until_expiry_and_retry_finishes_an_interrupted_purge(self):
        self.collect('seed', [self.first, self.second])
        shard, = self.settings.review_dir(APPID_A).glob('*/*.jsonl')
        interval = (APPID_A, self.timestamp, self.timestamp + 1)
        with self.assertRaises(ConfigError):
            review_trash.move_reviews_to_trash(self.settings, *interval, 2)
        batch = review_trash.move_reviews_to_trash(self.settings, *interval, 1)
        self.assertEqual(self.ids('visible_reviews'), ['second'])
        self.assertCountEqual([record['review_id'] for record in read_records(shard)], ['first', 'second'])
        self.assertEqual(review_trash.restore_review_trash(self.settings, APPID_A, batch['id']), 1)
        self.assertEqual(self.ids('visible_reviews'), ['first', 'second'])
        batch = review_trash.move_reviews_to_trash(self.settings, *interval, 1)
        with patch.object(review_trash.time, 'time', return_value=batch['expires_at'] - 1):
            self.assertEqual(review_trash.purge_expired_reviews(self.settings), 0)

        write = review_trash.atomic_bytes

        def interrupt_after_write(path, payload):
            write(path, payload)
            raise StorageFailure('fixture interruption')

        with patch.object(review_trash.time, 'time', return_value=batch['expires_at']):
            with self.assertRaises(ConfigError):
                review_trash.restore_review_trash(self.settings, APPID_A, batch['id'])
            with patch.object(review_trash, 'atomic_bytes', side_effect=interrupt_after_write):
                with self.assertRaises(StorageFailure):
                    review_trash.purge_expired_reviews(self.settings)
            self.assertEqual(self.ids('reviews'), ['first', 'second'])
            self.assertEqual(self.ids('visible_reviews'), ['second'])
            self.assertEqual(review_trash.purge_expired_reviews(self.settings), 1)
            self.assertEqual(review_trash.purge_expired_reviews(self.settings), 0)
        self.collect('again', [self.first])
        self.assertEqual(self.ids('reviews'), ['second'])
        self.assertEqual([record['review_id'] for record in read_records(shard)], ['second'])

    def test_agent_backfill_preview_is_read_only_and_confirmation_is_repeatable(self):
        self.collect('seed', [self.first])
        day = self.settings.window_start.date().isoformat()
        catalog = {APPID_A: {'name': '样例游戏'}}
        with closing(connect(self.database)) as db:
            db.execute('''INSERT INTO games(appid,name,collected_at) VALUES (?,?,?)
                ON CONFLICT(appid) DO UPDATE SET name=excluded.name''', (APPID_A, '样例游戏', self.timestamp))
            db.commit()
            preview = prepare_review_backfill(self.settings, db, catalog, '样例游戏', day, day)['backfill']
        self.assertEqual((preview['first'], preview['last'], preview['total']), (day, day, 1))
        self.assertEqual((preview['start'], preview['end']), (day, day))
        self.assertEqual(review_jobs.list_jobs(self.database), [])
        job_id = queue_review_backfill(self.settings, APPID_A, '样例游戏', day, day, request_id=preview['request_id'])
        alternate_id = 'a' * 32
        self.assertEqual(queue_review_backfill(self.settings, APPID_A, '样例游戏', day, day, request_id=alternate_id), job_id)
        job = review_jobs.claim_job(self.database, self.settings)
        self.assertEqual(job['window_end'] - job['window_start'], 86400)
        review_jobs.finish_job(self.database, job, 'completed')
        for request_id in (preview['request_id'], alternate_id):
            self.assertEqual(queue_review_backfill(self.settings, APPID_A, '样例游戏', day, day, request_id=request_id), job_id)
        self.assertEqual(len(review_jobs.list_jobs(self.database)), 1)

    def test_agent_trash_preview_only_counts_visible_reviews_and_confirmation_can_be_retried(self):
        self.collect('seed', [self.first])
        day = self.settings.window_start.date().isoformat()
        dates = {'start': day, 'end': day}
        catalog = {APPID_A: {'name': '样例游戏'}}

        def preview(dates):
            with closing(connect(self.database, readonly=True)) as db:
                return ask_review_agent(self.settings, db, catalog, '', appid=APPID_A, trash=dates)['trash']

        self.assertIsNone(preview({'start': day, 'end': ''})['count'])
        plan = preview(dates)
        self.assertEqual((plan['name'], plan['start'], plan['end'], plan['count']), ('样例游戏', day, day, 1))
        self.assertEqual(self.ids('visible_reviews'), ['first'])
        self.collect('added-after-preview', [self.second])
        interval = review_day_window(self.settings, **dates)

        def confirm(plan):
            return review_trash.move_reviews_to_trash(self.settings, APPID_A, *interval, plan['count'],
                                                     request_id=plan['request_id'])

        with self.assertRaisesRegex(ConfigError, '评测数量已变化'):
            confirm(plan)
        plan = preview(dates)
        batch = confirm(plan)
        self.assertEqual(batch['review_count'], 2)
        self.assertEqual(confirm(plan), batch)
        self.assertEqual(preview(dates)['count'], 0)
        self.assertEqual(review_trash.restore_review_trash(self.settings, APPID_A, batch['id']), 2)
        self.assertEqual(confirm(plan), batch)
        self.assertEqual(self.ids('visible_reviews'), ['first', 'second'])

    def test_dashboard_cleans_up_expired_trash_without_a_collection_worker(self):
        self.collect('seed', [self.first])
        batch = review_trash.move_reviews_to_trash(self.settings, APPID_A, self.timestamp, self.timestamp + 1, 1)
        stopped = Event()
        with (patch.object(serve_frontend, 'load_settings', return_value=self.settings),
              patch.object(stopped, 'wait', side_effect=lambda _: stopped.set()),
              patch.object(review_trash.time, 'time', return_value=batch['expires_at'])):
            serve_frontend.maintain_review_trash(self.settings.root, self.database, stopped)
        self.assertEqual(self.ids('reviews'), [])
        self.assertEqual(list(self.settings.review_dir(APPID_A).glob('*/*.jsonl')), [])

    def test_custom_window_and_quota_continue_the_same_checkpoint(self):
        start = self.settings.window_start.date().isoformat()
        job_id = queue_review_backfill(self.settings, APPID_A, '样例游戏', start, start)
        job = review_jobs.claim_job(self.database, self.settings)
        self.assertEqual(job['segments'], 1)
        self.assertEqual(job['window_end'] - job['window_start'], 86400)
        long_review = _raw('long', '长评' * 1600, self.timestamp + 10)
        initial = FakeClient({APPID_A: [_page([self.first], 'saved-page'), _page([long_review], None)]})
        self.run_job(job, initial)
        self.assertEqual(review_jobs.get_job(self.database, job_id)['status'], 'limited')
        self.assertEqual(self.ids('visible_reviews'), ['first'])
        with self.assertRaises(ConfigError):
            increase_review_quota(self.settings, APPID_A, 501)
        with patch('steam_reviews.services.game_data._disk_free', return_value=1):
            with self.assertRaises(ConfigError):
                increase_review_quota(self.settings, APPID_A, 1)
        with patch('steam_reviews.services.game_data._disk_free', return_value=10**10):
            increase_review_quota(self.settings, APPID_A, 1)
        self.assertEqual(resume_after_expansion(self.settings, APPID_A), job_id)
        resumed = review_jobs.claim_job(self.database, self.settings)
        self.assertEqual(resumed['window_end'], job['window_end'])
        followup = FakeClient({APPID_A: [_page([long_review], 'finish-page')]})
        self.run_job(resumed, followup)
        self.assertEqual(followup.calls[0], (APPID_A, 'saved-page'))
        self.assertEqual(self.ids('visible_reviews'), ['first', 'long'])

    def test_agent_quota_preview_reads_usage_and_leaves_quota_unchanged(self):
        self.collect('seed', [self.first])
        catalog = {APPID_A: {'name': '样例游戏'}}
        with closing(connect(self.database, readonly=True)) as db:
            preview = prepare_review_quota(self.settings, db, catalog, '样例游戏', 200)['quota']
            self.assertEqual(preview['quota_bytes'], 2_000)
            self.assertGreater(preview['used_bytes'], 0)
            self.assertEqual(preview['max_quota_mb'], 500)
            self.assertEqual(preview['megabytes'], 200)
            unchanged = prepare_review_quota(self.settings, db, catalog, '样例游戏')['quota']
            self.assertEqual(unchanged['quota_bytes'], preview['quota_bytes'])
            self.assertIsNone(unchanged['megabytes'])
            with patch('steam_reviews.services.game_data._disk_free', return_value=10**10):
                increase_review_quota(self.settings, APPID_A, 200)
            after = prepare_review_quota(self.settings, db, catalog, '样例游戏', increase_by_mb=50)['quota']
            self.assertEqual(after['quota_bytes'], 200_000_000)
            self.assertEqual(after['megabytes'], 250)

    def run_job(self, job, client):
        def collect(settings, request, **kwargs):
            return collect_reviews_locked(settings, request, client=client, **kwargs)

        with patch.object(review_worker, 'collect_reviews_locked', side_effect=collect), collection_write_lock(self.settings):
            review_worker.run_claimed(self.settings, job, Event())

    def test_similarity_uses_visible_samples_and_explains_shared_terms(self):
        with closing(connect(self.database)) as db:
            init_db(db)
            db.executemany("""INSERT INTO reviews(review_id,appid,created_at,content,collected_at,crawl_run_id,
                first_seen_at,last_seen_at) VALUES (?,?,?,?,0,'sample',0,0)""", [
                    (f'{appid}-{index}', appid, self.timestamp, '战斗系统 开放世界 手柄')
                    for appid in (APPID_A, APPID_B) for index in range(12)
                ])
            db.commit()
            catalog = {APPID_A: {'name': '系列 甲'}, APPID_B: {'name': '系列 乙'}, 123: {'name': '无评测游戏'}}
            result = recommend_similar_games(db, APPID_A, catalog)
            self.assertEqual([item['appid'] for item in result['items']], [APPID_B])
            self.assertIn('战斗系统', result['items'][0]['keywords'])
            self.assertIn(f'「{result["items"][0]["keywords"][0]}」', result['items'][0]['reason'])
            self.assertIn('原游戏有 12 条、这款游戏有 12 条', result['items'][0]['reason'])
            choices = recommend_review_games(db, catalog, '系列')
            self.assertTrue(choices['similar_selection'])
            self.assertEqual({game['appid'] for game in choices['choices']}, {APPID_A, APPID_B})
            stages = []
            reply = ask_review_agent(self.settings, db, catalog, '', appid=APPID_A, similar=True, progress=stages.append)
            self.assertEqual(reply['similar'], result['items'])
            self.assertEqual(reply['query'], str(APPID_A))
            self.assertEqual(stages, ['local', 'similar_reviews'])
            insufficient = ask_review_agent(self.settings, db, catalog, '', appid=123, similar=True)
            self.assertIn('至少 10 条有效评测', insufficient['answer'])
            self.assertEqual(insufficient['similar'], [])
            review_trash.move_reviews_to_trash(self.settings, APPID_B, self.timestamp, self.timestamp + 1, 12)
            self.assertEqual(ask_review_agent(self.settings, db, catalog, '', appid=APPID_A, similar=True)['similar'], [])
