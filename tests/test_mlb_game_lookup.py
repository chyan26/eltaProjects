import unittest
from unittest.mock import patch

from sport_hightlight import mlb_game_lookup
from sport_hightlight.mlb_game_lookup import _team_matches, find_game_pks


class FindGamePksTests(unittest.TestCase):
    def test_short_name_fragments_do_not_match_team_names(self):
        summary = {
            "away": "Atlanta Braves",
            "away_abbr": "ATL",
            "home": "Los Angeles Angels",
            "home_abbr": "LAA",
        }

        self.assertFalse(_team_matches("la", summary, "away"))
        self.assertFalse(_team_matches("la", summary, "home"))
        self.assertTrue(_team_matches("ang", summary, "home"))

    def test_rejects_non_iso_date(self):
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            find_game_pks("2026-9-13")

    def test_schedule_retries_rate_limit_using_retry_after(self):
        limited = mlb_game_lookup.requests.Response()
        limited.status_code = 429
        limited.headers["Retry-After"] = "2"
        success = mlb_game_lookup.requests.Response()
        success.status_code = 200
        success._content = b'{"dates": []}'

        with patch.object(mlb_game_lookup.requests, "get", side_effect=[limited, success]), \
             patch.object(mlb_game_lookup.time, "sleep") as sleep:
            self.assertEqual(mlb_game_lookup._schedule_games({"date": "2026-09-13"}), [])

        sleep.assert_called_once_with(2.0)

    def test_accepts_common_white_sox_and_royals_abbreviations(self):
        game = {
            "gamePk": 824059,
            "officialDate": "2026-09-24",
            "teams": {
                "away": {
                    "team": {
                        "name": "Chicago White Sox",
                        "abbreviation": "CWS",
                    }
                },
                "home": {
                    "team": {
                        "name": "Kansas City Royals",
                        "abbreviation": "KC",
                    }
                },
            },
        }

        with patch("sport_hightlight.mlb_game_lookup._schedule_games", return_value=[game]):
            results = find_game_pks("2026-09-24", ["CHW", "KCR"])

        self.assertEqual([result["game_pk"] for result in results], [824059])

    def test_accepts_aliases_when_team_order_is_reversed(self):
        game = {
            "gamePk": 824059,
            "teams": {
                "away": {
                    "team": {
                        "name": "Chicago White Sox",
                        "abbreviation": "CWS",
                    }
                },
                "home": {
                    "team": {
                        "name": "Kansas City Royals",
                        "abbreviation": "KC",
                    }
                },
            },
        }

        with patch("sport_hightlight.mlb_game_lookup._schedule_games", return_value=[game]):
            results = find_game_pks("2026-09-24", ["KCR", "CHW"])

        self.assertEqual([result["game_pk"] for result in results], [824059])


if __name__ == "__main__":
    unittest.main()
