import argparse
import contextlib
import csv
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from sport_hightlight import mlb_events
from sport_hightlight import mlb_highlight_groundtruth as groundtruth
from highlight_builder.runner import load_make_clip


ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "tests" / "fixtures" / "mlb_game_snapshot.json"


class SnapshotRegressionTests(unittest.TestCase):
    def test_fixed_snapshot_matches_official_highlight(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            shutil.copyfile(SNAPSHOT, Path(temp_dir) / "900001.json")
            data = mlb_events.load_game_data(900001, temp_dir)

        self.assertEqual(data.game_state, "Final")
        self.assertIsNotNone(data.game_start_time)
        self.assertEqual(len(data.events), 1)
        self.assertEqual(data.events[0].highlight_status, "matched")
        self.assertEqual(data.events[0].highlight.title, "Jordan Walker homers")

    def test_game_start_time_does_not_depend_on_half_inning_metadata(self):
        feed = {
            "liveData": {
                "plays": {
                    "allPlays": [
                        {
                            "about": {"inning": 1, "startTime": "2026-10-28T19:00:00Z"},
                            "result": {"event": "Strikeout"},
                            "playEvents": [],
                        }
                    ]
                }
            }
        }

        self.assertEqual(
            mlb_events.extract_game_start_time(feed).isoformat(),
            "2026-10-28T19:00:00+00:00",
        )

        with patch("builtins.print"):
            self.assertEqual(mlb_events.extract_events(feed), [])

    def test_game_start_time_does_not_fall_forward_to_a_later_play(self):
        feed = {
            "liveData": {
                "plays": {
                    "allPlays": [
                        {"about": {}},
                        {"about": {"startTime": "2026-10-28T19:05:00Z"}},
                    ]
                }
            }
        }

        with patch("builtins.print"):
            self.assertIsNone(mlb_events.extract_game_start_time(feed))

    def test_transient_api_status_honors_retry_after(self):
        rate_limited = mlb_events.requests.Response()
        rate_limited.status_code = 429
        rate_limited.headers["Retry-After"] = "3"
        success = mlb_events.requests.Response()
        success.status_code = 200
        success._content = b'{"ok": true}'

        with patch.object(mlb_events.requests, "get", side_effect=[rate_limited, success]), \
             patch.object(mlb_events.time, "sleep") as sleep:
            self.assertEqual(mlb_events._get_json("https://example.test"), {"ok": True})

        sleep.assert_called_once_with(3.0)


class GroundTruthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.make_clip = load_make_clip()

    def test_alignment_converts_api_event_time_to_video_seconds(self):
        snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        event = mlb_events.extract_events(snapshot["feed"])[0]
        game_start_time = mlb_events.extract_game_start_time(snapshot["feed"])
        args = argparse.Namespace(
            game_pk=900001, video="game.mp4", audio_calibrate=False, game_offset_seconds=10.0,
        )
        with patch("builtins.print"):
            alignment = groundtruth.compute_alignment(
                args,
                argparse.Namespace(game_start_time=game_start_time),
            )
        video = groundtruth.VideoInfo("game.mp4", 100, 30.0, 3000, 100.0)

        row = groundtruth.build_rows(args, [event], alignment, video)[0]

        self.assertEqual(row["predicted_video_seconds"], "25.00")
        self.assertEqual(row["in_video_range"], True)

    def test_groundtruth_cli_requires_full_game_offset_and_rejects_half_mode(self):
        parser = groundtruth.build_parser()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["--game-pk", "900001", "--video", "game.mp4"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args([
                "--game-pk", "900001", "--video", "game.mp4",
                "--game-offset-seconds", "10", "--clip-inning", "2",
            ])

    def test_pause_snap_respects_bounds_and_margin(self):
        mc = self.make_clip
        self.assertEqual(
            mc.snap_to_pause(5.0, [(4.0, 6.0)], 4.5, 5.5, margin=0.1),
            5.0,
        )
        self.assertIsNone(
            mc.snap_to_pause(4.0, [(4.0, 4.15)], 3.0, 5.0, margin=0.1)
        )

    def test_audio_calibration_fails_clearly_without_audio_track(self):
        with patch.object(groundtruth, "_has_audio_stream", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "沒有音軌"):
                groundtruth.calibrate_event_with_audio("silent.mp4", 10.0)


class ClipDatasetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.make_clip = load_make_clip()

    def test_nonfinite_timestamps_and_untrusted_audio_fall_back_to_prediction(self):
        mc = self.make_clip
        self.assertEqual(
            mc.parse_seconds({
                "audio_calibrated_video_seconds": "20",
                "audio_onset_strength": "0.9",
                "audio_offset_seconds": "5",
                "audio_at_window_edge": "false",
                "predicted_video_seconds": "19",
            }),
            (19.0, "predicted_video_seconds"),
        )
        self.assertEqual(
            mc.parse_seconds({
                "audio_calibrated_video_seconds": "nan",
                "predicted_video_seconds": "inf",
            }),
            (None, None),
        )

    def test_unconfirmed_events_are_excluded_and_clip_names_are_fingerprinted(self):
        mc = self.make_clip
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            video = root / "source.mp4"
            video.write_bytes(b"test video")
            source_csv = root / "events.csv"
            with source_csv.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=[
                    "game_pk", "inning", "half", "event_type", "description",
                    "predicted_video_seconds", "is_official_highlight", "highlight_status",
                ])
                writer.writeheader()
                writer.writerows([
                    {
                        "game_pk": "900001", "inning": "1", "half": "top",
                        "event_type": "Home Run", "description": "confirmed",
                        "predicted_video_seconds": "20", "is_official_highlight": "True",
                        "highlight_status": "matched",
                    },
                    {
                        "game_pk": "900001", "inning": "1", "half": "bottom",
                        "event_type": "Strikeout", "description": "negative",
                        "predicted_video_seconds": "30", "is_official_highlight": "False",
                        "highlight_status": "none",
                    },
                    {
                        "game_pk": "900001", "inning": "2", "half": "top",
                        "event_type": "Single", "description": "ambiguous",
                        "predicted_video_seconds": "40", "is_official_highlight": "False",
                        "highlight_status": "ambiguous",
                    },
                    {
                        "game_pk": "900001", "inning": "2", "half": "bottom",
                        "event_type": "Walk", "description": "unknown",
                        "predicted_video_seconds": "50", "is_official_highlight": "False",
                        "highlight_status": "unknown",
                    },
                ])

            args = mc.build_parser().parse_args([
                "--ground-truth", str(source_csv), "--video", str(video),
                "--out-dir", str(root / "dataset"), "--no-snap-speech",
            ])

            def fake_extract(*extract_args, on_done=None):
                clips = extract_args[1]
                for clip_path, _, _ in clips:
                    clip_path.parent.mkdir(parents=True, exist_ok=True)
                    clip_path.write_bytes(b"clip")
                    if on_done:
                        on_done(clip_path)

            with patch.object(mc, "probe_duration", return_value=100.0), \
                 patch.object(mc, "extract_clips", side_effect=fake_extract):
                mc.make_clips(args)

            with (root / "dataset" / "manifest.csv").open(encoding="utf-8", newline="") as stream:
                manifest = list(csv.DictReader(stream))

            self.assertEqual([row["highlight_status"] for row in manifest], ["matched", "none"])
            self.assertEqual([row["label"] for row in manifest], ["positive", "hard_negative"])
            self.assertTrue(all(Path(row["source_video"]).name == row["source_video"] for row in manifest))
            self.assertTrue(all("event_900001_" in row["clip_path"] for row in manifest))
            self.assertEqual(
                {row["audio_calibration_decision"] for row in manifest},
                {"not_available"},
            )

            old_clip_paths = [Path(row["clip_path"]) for row in manifest]
            args.pre_seconds = 9.0
            with patch.object(mc, "probe_duration", return_value=100.0), \
                 patch.object(mc, "extract_clips", side_effect=fake_extract):
                mc.make_clips(args)
            with (root / "dataset" / "manifest.csv").open(encoding="utf-8", newline="") as stream:
                updated_manifest = list(csv.DictReader(stream))
            self.assertTrue(all(not path.exists() for path in old_clip_paths))
            self.assertTrue(
                all(new["clip_path"] != old["clip_path"] for new, old in zip(updated_manifest, manifest))
            )

    def test_speech_pause_detection_returns_empty_when_video_has_no_audio(self):
        mc = self.make_clip
        with patch.object(
            mc, "run_command",
            return_value=CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ) as run_command:
            self.assertEqual(mc.detect_speech_pauses(Path("silent.mp4"), -35, 0.3, 10), [])

        self.assertEqual(run_command.call_count, 1)


if __name__ == "__main__":
    unittest.main()
