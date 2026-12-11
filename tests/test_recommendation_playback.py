"""Run directly with python3 -m unittest discover -s tests -p test_recommendation_playback.py."""
import json
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from types import SimpleNamespace
from playback_service import (
    update, preference, WINDOW, merge_records, from_records,
    build_preference_snapshot, recommendation_refresh_due, records_fingerprint,
)
from recommendation_service import RecommendationService
from trending_repository import validate, TrendingRepository, DEFAULT_FILE
from unittest.mock import patch

NOW = 1800000000
CMD = 'sleep.pure_music.babbling_brook'
def event(played=900, **extra):
    payload = dict(event='playback_progress', session_id='s1', device_id='d1', cmd=CMD,
                   started_at=NOW-1000, played_seconds=played, target_seconds=900,
                   state='ended', end_reason='natural_end')
    payload.update(extra)
    return [NOW, payload]

class PlaybackTests(unittest.TestCase):
    def test_repeat_and_out_of_order(self):
        state = update({}, [event()], NOW)
        again = update(state, [event(), event(100, state='playing')], NOW)
        self.assertEqual(state, again)
        self.assertEqual(preference(again)[0]['completed_count'], 1)
    def test_stop_and_threshold(self):
        state = update({}, [event(299, end_reason='manual_stop')], NOW)
        self.assertEqual(state['counts'][CMD]['valid_count'], 0)
        self.assertEqual(preference(state), [])
        state = update(state, [event(300, end_reason='manual_stop')], NOW)
        self.assertEqual(state['counts'][CMD]['valid_count'], 1)
    def test_window_and_replay(self):
        state = update({}, [event()], NOW)
        state = update(state, [event()], NOW+WINDOW)
        self.assertEqual(state['counts'], {})
    def test_legacy_not_completed(self):
        state = update({}, [[NOW-10, {'event':'sop_start', 'cmd': CMD, 'duration':900}]], NOW)
        self.assertEqual(state['counts'][CMD]['valid_count'], 1)
        self.assertEqual(preference(state), [])
    def test_records_are_single_source(self):
        records = merge_records({}, [event()], NOW)
        self.assertEqual(from_records(records, NOW)['counts'][CMD]['completed_count'], 1)
        self.assertEqual(records, merge_records(records, [event(), event(100, state='playing')], NOW))
        self.assertEqual(merge_records(records, [event()], NOW + WINDOW), {})

    def test_upgrade_legacy_pair(self):
        records = merge_records({CMD: [(NOW-1000, 500)]}, [event()], NOW)
        self.assertEqual(len(records[CMD]), 1)
        self.assertTrue(records[CMD][0][2]['completed'])

    def test_daily_snapshot_served_until_next_refresh(self):
        records = merge_records({}, [event()], NOW)
        profile = SimpleNamespace(playback_recommendations={"dirty": True})
        self.assertTrue(recommendation_refresh_due(profile, NOW))
        profile.playback_recommendations = build_preference_snapshot(records, NOW)

        newer = merge_records(records, [event(session_id="s2")], NOW)
        self.assertNotEqual(records_fingerprint(records), records_fingerprint(newer))
        profile.playback_recommendations["dirty"] = True
        self.assertFalse(recommendation_refresh_due(profile, NOW))
        self.assertTrue(recommendation_refresh_due(profile, NOW + 86400))

        result = RecommendationService().query(profile, category="preference", limit=3)
        self.assertEqual(result["items"][0]["completed_count"], 1)
        profile.playback_recommendations = build_preference_snapshot(newer, NOW + 86400)
        result = RecommendationService().query(profile, category="preference", limit=3)
        self.assertEqual(result["items"][0]["completed_count"], 2)

    def test_builtin_and_invalid(self):
        validate(json.loads(DEFAULT_FILE.read_text()))
        with patch.dict('os.environ', {'TRENDING_SOURCE_MODE':'file_only'}):
            self.assertEqual(TrendingRepository().get()['source'], 'builtin')
        with self.assertRaises(ValueError):
            validate({'schema_version': 7})

if __name__ == '__main__':
    unittest.main()
