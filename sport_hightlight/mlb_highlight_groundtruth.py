#!/usr/bin/env python3
"""
mlb_highlight_groundtruth.py

【影片端 + 串接】把 mlb_events.py 整理好的事件（UTC 時間）對到轉播影片的秒數，輸出最終 CSV。

分工：
    mlb_events.py                  資料端。抓 API、存快照、整理事件、配對官方精華、篩選事件。
                                   不依賴 cv2 / numpy，本身就能輸出一份不含影片資訊的事件表。
    mlb_highlight_groundtruth.py   影片端（本檔）。使用全場起始時間計算時間偏移量，
                                   再把事件換算成影片秒數；可選擇用音訊校準。

流程：
    1. 載入 MLB 資料（優先用快取快照，結果可重現）。
    2. 用 --game-offset-seconds 指定全場第一個打席在影片中的秒數。
    3. 用同一個全場時間偏移量換算所有事件；--audio-calibrate 可再用音訊上升沿校準。
    4. 套用事件篩選（--pitcher / --batter / --strikeouts / --key-events-only），輸出 CSV，
       並在旁邊存一份 <out>.alignment.json 記錄這次對齊用的 offset 與影片資訊。

需求套件：
  pip install requests opencv-python numpy

完整轉播使用方式：
  python mlb_highlight_groundtruth.py \\
      --game-pk 823734 \\
      --video video/eltaMax10_Reds_Brewers_0913.mp4 \\
      --game-offset-seconds 150.5 \\
      --out sport_hightlight/csv_data/823734_ground_truth.csv

只要某投手的三振、或某個投打對決，也可以加上以下篩選：
  ... --pitcher Skenes --strikeouts
  ... --pitcher Skenes --batter Alonso
"""

import argparse
import functools
import os
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import List, Optional

import cv2
import numpy as np

if __package__:
    from .mlb_events import (
        DEFAULT_CACHE_DIR,
        GameData,
        GameEvent,
        add_selection_args,
        ensure_parent_dir,
        format_iso,
        load_game_data,
        select_from_args,
        write_csv_atomic,
        write_json_atomic,
    )
else:
    from mlb_events import (
        DEFAULT_CACHE_DIR,
        GameData,
        GameEvent,
        add_selection_args,
        ensure_parent_dir,
        format_iso,
        load_game_data,
        select_from_args,
        write_csv_atomic,
        write_json_atomic,
    )


# --------------------------------------------------------------------------
# 1. 音訊校準
# --------------------------------------------------------------------------

@dataclass
class AudioCalibration:
    seconds: float         # 校準後的影片秒數
    strength: float        # 上升沿強度（log-RMS 增量）；越大越明顯，太小代表可能只是雜訊
    at_window_edge: bool   # 峰值落在搜尋視窗邊緣：真正的事件可能在視窗之外，請存疑


@functools.lru_cache(maxsize=32)
def _has_audio_stream(video_path: str) -> bool:
    command = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=index", "-of", "csv=p=0", video_path,
    ]
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise RuntimeError("音訊檢查需要可執行的 ffprobe") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise RuntimeError(f"無法檢查影片音軌：{detail}") from exc
    return bool(result.stdout.strip())


def calibrate_event_with_audio(
    video_path: str,
    predicted_seconds: float,
    search_before: float = 2.0,
    search_after: float = 2.0,
    sample_rate: int = 16000,
) -> Optional[AudioCalibration]:
    """在 API 預測時間附近尋找音訊能量上升沿；找不到任何上升沿時回傳 None。"""
    if not _has_audio_stream(video_path):
        raise RuntimeError(f"影片沒有音軌，無法執行音訊校準：{video_path}")
    start_seconds = max(predicted_seconds - search_before, 0.0)
    duration_seconds = search_before + search_after
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{start_seconds:.3f}",
        "-i",
        video_path,
        "-t",
        f"{duration_seconds:.3f}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        result = subprocess.run(command, check=True, capture_output=True)
    except FileNotFoundError as exc:
        raise RuntimeError("音訊校準需要可執行的 ffmpeg") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg 音訊校準失敗：{detail}") from exc

    samples = np.frombuffer(result.stdout, dtype=np.int16).astype(np.float32)
    if samples.size < sample_rate // 10:
        return None

    frame_size = max(sample_rate // 20, 1)
    hop_size = max(sample_rate // 100, 1)
    frame_count = 1 + (samples.size - frame_size) // hop_size
    frames = np.lib.stride_tricks.as_strided(
        samples,
        shape=(frame_count, frame_size),
        strides=(samples.strides[0] * hop_size, samples.strides[0]),
        writeable=False,
    )
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    log_rms = np.log(rms + 1e-6)
    onset = np.maximum(np.diff(log_rms, prepend=log_rms[0]), 0.0)
    peak_index = int(np.argmax(onset))
    strength = float(onset[peak_index])
    if strength <= 0.0:
        return None  # 視窗內完全沒有上升沿（例如靜音）：不要回傳一個假的峰值

    peak_seconds = start_seconds + (peak_index * hop_size + frame_size / 2) / sample_rate
    window_end = start_seconds + samples.size / sample_rate
    edge_margin = 0.1
    at_edge = (peak_seconds - start_seconds) < edge_margin or (window_end - peak_seconds) < edge_margin
    return AudioCalibration(seconds=peak_seconds, strength=strength, at_window_edge=at_edge)


@dataclass
class VideoInfo:
    path: str
    size_bytes: int
    fps: float
    frame_count: int
    duration_seconds: Optional[float]


@dataclass
class Alignment:
    method: str
    anchor_video_seconds: float
    anchor_api_time: datetime
    offset_seconds: float


def probe_video(video_path: str) -> VideoInfo:
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError(f"無法開啟影片：{video_path}")
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    cap.release()
    duration = frame_count / fps if fps > 0 and frame_count > 0 else None
    return VideoInfo(
        path=video_path,
        size_bytes=os.path.getsize(video_path),
        fps=fps,
        frame_count=frame_count,
        duration_seconds=duration,
    )


def compute_alignment(args: argparse.Namespace, data: GameData) -> Alignment:
    if data.game_start_time is None:
        raise RuntimeError("MLB API 資料缺少全場第一個打席的 startTime，無法對齊")
    print(f"[2/4] 全場模式：第一個打席位於影片 {args.game_offset_seconds:.1f} 秒")
    print("[3/4] 使用單一全場時間偏移量...")
    offset = args.game_offset_seconds - data.game_start_time.timestamp()
    return Alignment(
        "manual-full", args.game_offset_seconds, data.game_start_time, offset
    )


# --------------------------------------------------------------------------
# 4. 輸出
# --------------------------------------------------------------------------

# 前 16 欄與原版相同（順序不變），其餘為新增欄位
OUTPUT_FIELDS = [
    "game_pk", "video", "inning", "half", "event_type", "description",
    "is_scoring_play", "predicted_video_seconds",
    "audio_calibrated_video_seconds", "audio_offset_seconds",
    "is_official_highlight", "official_highlight_title",
    "official_highlight_duration", "official_highlight_url",
    "batter", "pitcher",
    # 新增
    "at_bat_index", "batter_id", "pitcher_id",
    "event_time_utc", "time_source",
    "offset_seconds", "alignment_method", "in_video_range",
    "audio_onset_strength", "audio_at_window_edge",
    "highlight_status",
]


def build_rows(
    args: argparse.Namespace,
    events: List[GameEvent],
    alignment: Alignment,
    video: VideoInfo,
) -> List[dict]:
    rows = []
    for event in events:
        offset = alignment.offset_seconds
        predicted = event.event_time.timestamp() + offset

        in_range = ""
        if video.duration_seconds is not None:
            in_range = 0.0 <= predicted <= video.duration_seconds

        audio = None
        if args.audio_calibrate and in_range is not False:
            audio = calibrate_event_with_audio(
                args.video,
                predicted,
                search_before=args.audio_search_before,
                search_after=args.audio_search_after,
            )

        highlight = event.highlight
        rows.append({
            "game_pk": args.game_pk,
            "video": args.video,
            "inning": event.inning,
            "half": event.half,
            "event_type": event.event_type,
            "description": event.description,
            "is_scoring_play": event.is_scoring_play,
            "predicted_video_seconds": f"{predicted:.2f}" if predicted is not None else "",
            "audio_calibrated_video_seconds": f"{audio.seconds:.2f}" if audio is not None else "",
            "audio_offset_seconds": (
                f"{audio.seconds - predicted:.2f}" if audio is not None and predicted is not None else ""
            ),
            "is_official_highlight": event.highlight_status == "matched",
            "official_highlight_title": highlight.title if highlight is not None else "",
            "official_highlight_duration": (
                f"{highlight.duration_seconds:.1f}"
                if highlight is not None and highlight.duration_seconds is not None
                else ""
            ),
            "official_highlight_url": highlight.playback_url if highlight is not None else "",
            "batter": event.batter,
            "pitcher": event.pitcher,
            "at_bat_index": "" if event.at_bat_index is None else event.at_bat_index,
            "batter_id": "" if event.batter_id is None else event.batter_id,
            "pitcher_id": "" if event.pitcher_id is None else event.pitcher_id,
            "event_time_utc": format_iso(event.event_time),
            "time_source": event.time_source,
            "offset_seconds": f"{offset:.3f}",
            "alignment_method": alignment.method,
            "in_video_range": in_range,
            "audio_onset_strength": f"{audio.strength:.3f}" if audio is not None else "",
            "audio_at_window_edge": audio.at_window_edge if audio is not None else "",
            "highlight_status": event.highlight_status,
        })
    return rows


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="自動產生棒球轉播影片的精華事件 ground truth 時間軸")
    parser.add_argument("--game-pk", type=int, required=True, help="MLB Stats API 的 game_pk（例如 823734）；可用 mlb_game_lookup.py 由日期與球隊查詢")
    parser.add_argument("--video", type=str, required=True, help="轉播影片檔案路徑")
    parser.add_argument(
        "--game-offset-seconds",
        type=float,
        required=True,
        help="全場第一個打席開始在影片中的秒數，用來對齊所有事件",
    )
    parser.add_argument(
        "--audio-calibrate",
        action="store_true",
        help="在 API 預測事件附近用音訊能量上升沿校準時間；需要 ffmpeg",
    )
    parser.add_argument(
        "--audio-search-before",
        type=float,
        default=2.0,
        help="音訊校準搜尋事件前幾秒（預設 2）",
    )
    parser.add_argument(
        "--audio-search-after",
        type=float,
        default=2.0,
        help="音訊校準搜尋事件後幾秒（預設 2）",
    )
    parser.add_argument("--cache-dir", type=str, default=DEFAULT_CACHE_DIR, help="原始 API 快照目錄（預設 mlb_cache）")
    parser.add_argument("--refresh", action="store_true", help="忽略快取，重新向 API 抓取並覆寫快照")
    add_selection_args(parser)
    parser.add_argument("--out", type=str, default="ground_truth.csv", help="輸出 CSV 路徑")
    return parser


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.audio_calibrate:
        missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
        if missing:
            parser.error(f"--audio-calibrate 需要 {', '.join(missing)}，但在 PATH 中找不到")


def main():
    parser = build_parser()
    args = parser.parse_args()
    validate_args(parser, args)
    if args.audio_calibrate and not _has_audio_stream(args.video):
        parser.error(f"影片沒有音軌，無法使用 --audio-calibrate：{args.video}")

    # 先做便宜的檢查：影片打不開、輸出路徑建不起來，都不要等到跑完才發現
    ensure_parent_dir(args.out)
    video = probe_video(args.video)

    print(f"[1/4] 載入 game_pk={args.game_pk} 的 MLB 資料...")
    data = load_game_data(args.game_pk, args.cache_dir, args.refresh)

    alignment = compute_alignment(args, data)

    events = select_from_args(data.events, args)

    print(f"[4/4] 套用偏移量，換算 {len(events)} 筆事件的影片秒數，輸出至 {args.out} ...")
    rows = build_rows(args, events, alignment, video)
    write_csv_atomic(args.out, OUTPUT_FIELDS, rows)

    sidecar = os.path.splitext(args.out)[0] + ".alignment.json"
    write_json_atomic(sidecar, {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "argv": sys.argv[1:],
        "game_pk": args.game_pk,
        "api_snapshot_fetched_at": data.fetched_at,
        "api_game_state": data.game_state,
        "video": asdict(video),
        "alignment": {
            "method": alignment.method,
            "anchor_video_seconds": alignment.anchor_video_seconds,
            "anchor_api_time_utc": format_iso(alignment.anchor_api_time),
            "offset_seconds": alignment.offset_seconds,
        },
        "audio_calibrate": {
            "enabled": args.audio_calibrate,
            "search_before": args.audio_search_before,
            "search_after": args.audio_search_after,
        },
        "selection": {
            "pitcher": args.pitcher,
            "batter": args.batter,
            "strikeouts": args.strikeouts,
            "key_events_only": args.key_events_only,
            "keywords": args.keywords,
        },
        "rows": len(rows),
    })

    matched = sum(1 for r in rows if r["predicted_video_seconds"])
    out_of_range = sum(1 for r in rows if r["in_video_range"] is False)
    print(f"完成！共輸出 {len(rows)} 筆事件，{matched} 筆成功換算出影片秒數。")
    if out_of_range:
        print(f"      警告：{out_of_range} 筆事件的預測秒數落在影片長度之外，請檢查 offset 是否正確。")
    if args.audio_calibrate:
        calibrated = sum(1 for r in rows if r["audio_calibrated_video_seconds"])
        edge = sum(1 for r in rows if r["audio_at_window_edge"] is True)
        print(f"      音訊校準完成 {calibrated} 筆事件（其中 {edge} 筆峰值落在搜尋視窗邊緣，建議存疑）。")
    print(f"      對齊資訊已存至 {sidecar}")


if __name__ == "__main__":
    main()
