import sqlite3
import unittest
from unittest.mock import Mock, call, patch

from steam_reviews.services import review_agent


class ReviewAgentLookupTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute('CREATE TABLE games (appid INTEGER PRIMARY KEY, name TEXT)')
        self.settings = object()
        previews = patch.object(review_agent, 'steam_game_cards', side_effect=lambda settings, games: games)
        previews.start()
        self.addCleanup(previews.stop)

    @patch.object(review_agent, 'search_steam_games')
    def test_local_candidate_outside_overview_needs_confirmation(self, steam):
        self.db.execute('INSERT INTO games VALUES (1546990, ?)', ('Grand Theft Auto: Vice City',))
        reply = review_agent.ask_review_agent(self.settings, self.db, {}, '1546990')
        self.assertEqual(reply['choices'], [{'appid': 1546990, 'name': 'Grand Theft Auto: Vice City', 'in_overview': False}])
        steam.assert_not_called()

    @patch.object(review_agent, '_steam_web_appids')
    @patch.object(review_agent, 'search_steam_games')
    def test_steam_matches_keep_versions_and_skip_web_search(self, steam, web):
        steam.return_value = [{'appid': 12110, 'name': 'Grand Theft Auto: Vice City'},
                              {'appid': 1546990, 'name': 'Grand Theft Auto: Vice City – The Definitive Edition'}]
        reply = review_agent._lookup_game(self.settings, self.db, {}, 'Vice City')
        self.assertEqual([game['appid'] for game in reply['choices']], [12110, 1546990])
        web.assert_not_called()

    @patch.object(review_agent, '_deepseek_key', return_value='test-key')
    @patch.object(review_agent.requests, 'post')
    @patch.object(review_agent, 'search_steam_games')
    def test_web_fallback_verifies_only_distinct_official_appids(self, steam, post, _key):
        steam.side_effect = [[{'appid': 1, 'name': 'An unrelated game'}], [],
                             [{'appid': 1546990, 'name': 'Grand Theft Auto: Vice City – The Definitive Edition'}]]
        response = Mock()
        response.json.return_value = {'results': [
            {'url': 'https://example.com/app/2/'},
            {'url': 'https://store.steampowered.com/sub/3/'},
            {'url': 'https://store.steampowered.com/app/12110/'},
            {'url': 'https://store.steampowered.com/app/1546990/'},
            {'url': 'https://store.steampowered.com/app/1546990/?l=english'},
        ]}
        post.return_value = response
        stages = []
        reply = review_agent._lookup_game(self.settings, self.db, {}, '侠盗猎车手罪恶都市', 'Grand Theft Auto: Vice City',
                                          progress=stages.append)
        self.assertEqual(steam.call_args_list, [call(self.settings, '侠盗猎车手罪恶都市'),
                                                call(self.settings, '12110'), call(self.settings, '1546990')])
        self.assertEqual([game['appid'] for game in reply['choices']], [1546990])
        self.assertEqual(stages, ['local', 'steam', 'web', 'verify', 'store_details'])
        self.assertTrue(post.call_args.kwargs['json']['query'].endswith('site:store.steampowered.com'))
