#!/usr/bin/env python3
"""Create fixed-length training clips from a ground-truth CSV."""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple


MIN_AUDIO_ONSET_STRENGTH = 0.5
MAX_AUDIO_OFFSET_SECONDS = 1.0

X264_PRESETS: Tuple[str, ...] = (
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow",
)

ENCODERS: Tuple[str, ...] = ("libx264", "nvenc", "qsv")


def default_jobs() -> int:
    # libx264 本身已用多執行緒，每 4 個邏輯核心配 1 個 ffmpeg 就足以吃滿 CPU
    return max(1, min(8, (os.cpu_count() or 4) // 4))


def video_codec_args(encoder: str, preset: str) -> List[str]:
    # 硬體編碼器的品質設定已調到與 libx264 veryfast CRF 20 的檔案大小、SSIM 相近。
    # 解碼一律用 CPU：Intel 硬體解碼（-hwaccel qsv）會讓片段固定提早 4 格。
    if encoder == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "hq",
                "-rc", "vbr", "-cq", "26", "-b:v", "0"]
    if encoder == "qsv":
        return ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "22"]
    return ["-c:v", "libx264", "-preset", preset, "-crf", "20"]


def check_encoder(encoder: str, video_args: Sequence[str]) -> None:
    """硬體編碼器先試編 1 格，沒有對應硬體時直接給出明確錯誤。"""
    if encoder == "libx264":
        return
    try:
        run_command([
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=size=320x240:rate=30",
            "-frames:v", "1", *video_args, "-f", "null", "-",
        ])
    except RuntimeError as exc:
        raise RuntimeError(f"這台電腦無法使用 --encoder {encoder}：{exc}") from exc


def parse_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "y"}


def parse_seconds(
    row: Dict[str, str],
    min_audio_strength: float = MIN_AUDIO_ONSET_STRENGTH,
    max_audio_offset_seconds: float = MAX_AUDIO_OFFSET_SECONDS,
) -> Tuple[Optional[float], Optional[str]]:
    decision = audio_calibration_decision(row, min_audio_strength, max_audio_offset_seconds)
    if decision == "accepted":
        value = _finite_float(row.get("audio_calibrated_video_seconds"))
        if value is not None:
            return value, "audio_calibrated_video_seconds"
    value = _finite_float(row.get("predicted_video_seconds"))
    if value is not None:
        return value, "predicted_video_seconds"
    return None, None


def _finite_float(value: Optional[str]) -> Optional[float]:
    try:
        parsed = float((value or "").strip())
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def audio_calibration_decision(
    row: Dict[str, str],
    min_strength: float = MIN_AUDIO_ONSET_STRENGTH,
    max_offset_seconds: float = MAX_AUDIO_OFFSET_SECONDS,
) -> str:
    if _finite_float(row.get("audio_calibrated_video_seconds")) is None:
        return "not_available"
    if parse_bool(row.get("audio_at_window_edge", "")):
        return "rejected_window_edge"
    strength = _finite_float(row.get("audio_onset_strength"))
    if strength is None:
        return "rejected_missing_strength"
    if strength < min_strength:
        return "rejected_low_strength"
    offset = _finite_float(row.get("audio_offset_seconds"))
    if offset is None:
        return "rejected_missing_offset"
    if abs(offset) > max_offset_seconds:
        return "rejected_offset_limit"
    return "accepted"


def run_command(command: Sequence[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"找不到 {command[0]}；請先安裝 ffmpeg 並確認它在 PATH 中"
        ) from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise RuntimeError(f"命令執行失敗：{' '.join(command)}\n{detail}") from exc


def probe_duration(video_path: Path) -> float:
    result = run_command([
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ])
    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise RuntimeError(f"無法取得影片長度：{video_path}") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError(f"影片長度必須是有限的正數：{video_path}")
    return duration


def detect_speech_pauses(
    video_path: Path, noise_db: float, min_pause: float, video_duration: float
) -> List[Tuple[float, float]]:
    """偵測語音頻段（300–3400 Hz）的停頓區間，回傳 (起, 迄) 秒數；沒有音軌時回傳空串列。"""
    audio_stream = run_command([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=index", "-of", "csv=p=0", str(video_path),
    ])
    if not audio_stream.stdout.strip():
        return []
    result = run_command([
        "ffmpeg", "-hide_banner", "-nostats", "-vn", "-i", str(video_path),
        "-map", "0:a:0?",
        "-af", f"highpass=f=300,lowpass=f=3400,silencedetect=n={noise_db}dB:d={min_pause}",
        "-f", "null", "-",
    ])
    pauses: List[Tuple[float, float]] = []
    start: Optional[float] = None
    for line in result.stderr.splitlines():
        match = re.search(r"silence_start:\s*(-?[\d.]+)", line)
        if match:
            start = max(float(match.group(1)), 0.0)
            continue
        match = re.search(r"silence_end:\s*([\d.]+)", line)
        if match and start is not None:
            pauses.append((start, float(match.group(1))))
            start = None
    if start is not None:
        pauses.append((start, video_duration))
    return pauses


def snap_to_pause(
    requested: float,
    pauses: Sequence[Tuple[float, float]],
    low: float,
    high: float,
    margin: float = 0.1,
) -> Optional[float]:
    """回傳落在停頓內、且在 [low, high] 範圍內離 requested 最近的切點；找不到則回傳 None。"""
    best: Optional[float] = None
    for pause_start, pause_end in pauses:
        if pause_end - pause_start <= 2 * margin:
            continue
        point = min(max(requested, pause_start + margin), pause_end - margin)
        if low <= point <= high and (best is None or abs(point - requested) < abs(best - requested)):
            best = point
    return best


TEAM_SIDES = ("away", "home")


def batting_side(half: str) -> str:
    """Away team bats in the top half, home team in the bottom half."""
    return "away" if half.strip().lower() == "top" else "home"


def pitching_side(half: str) -> str:
    return "home" if batting_side(half) == "away" else "away"


def filter_rows(rows: List[Dict[str, str]], args: argparse.Namespace) -> List[Tuple[int, Dict[str, str]]]:
    """Keep rows matching every given filter. Returns (original row number, row) pairs.

    Row numbers stay those of the full CSV so clip names don't change when filters change.
    """
    event_types = set(getattr(args, "event_types", None) or [])
    batting_team = set(getattr(args, "batting_team", None) or [])
    pitching_team = set(getattr(args, "pitching_team", None) or [])
    batters = set(getattr(args, "batters", None) or [])
    pitchers = set(getattr(args, "pitchers", None) or [])
    innings = getattr(args, "innings", None)
    scoring_only = bool(getattr(args, "scoring_only", False))
    official_only = bool(getattr(args, "official_only", False))

    if rows and (batters or pitchers):
        missing = [c for c, wanted in (("batter", batters), ("pitcher", pitchers)) if wanted and c not in rows[0]]
        if missing:
            raise ValueError(
                f"ground truth 沒有 {', '.join(missing)} 欄位；請用新版 mlb_highlight_groundtruth.py 重新產生"
            )

    kept: List[Tuple[int, Dict[str, str]]] = []
    for row_number, row in enumerate(rows, start=1):
        half = row.get("half", "")
        if event_types and row.get("event_type", "") not in event_types:
            continue
        if batting_team and batting_side(half) not in batting_team:
            continue
        if pitching_team and pitching_side(half) not in pitching_team:
            continue
        if batters and row.get("batter", "") not in batters:
            continue
        if pitchers and row.get("pitcher", "") not in pitchers:
            continue
        if innings:
            try:
                inning = int(row.get("inning", ""))
            except ValueError:
                continue
            if not innings[0] <= inning <= innings[1]:
                continue
        if scoring_only and not parse_bool(row.get("is_scoring_play", "")):
            continue
        if official_only:
            status = (row.get("highlight_status") or "").strip().lower()
            if status and status != "matched":
                continue
            if not status and not parse_bool(row.get("is_official_highlight", "")):
                continue
        kept.append((row_number, row))
    return kept


def emit_progress(enabled: bool, **event) -> None:
    if enabled:
        print(json.dumps(event, ensure_ascii=False), file=sys.stderr, flush=True)


def safe_name(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return value.strip("._-") or "event"


def extract_clip(
    video_path: Path,
    output_path: Path,
    start_seconds: float,
    duration_seconds: float,
    video_args: Sequence[str],
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # 先寫到暫存檔，成功才改名；中斷或失敗時不會留下會被當成已完成而略過的殘缺短片
    temp_path = output_path.with_name(f"{output_path.stem}.part{output_path.suffix}")
    try:
        run_command([
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{start_seconds:.3f}",
            "-i",
            str(video_path),
            "-t",
            f"{duration_seconds:.3f}",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            *video_args,
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(temp_path),
        ])
        temp_path.replace(output_path)
    finally:
        temp_path.unlink(missing_ok=True)


def extract_clips(
    video_path: Path,
    clips: Sequence[Tuple[Path, float, float]],
    video_args: Sequence[str],
    jobs: int,
    on_done: Optional[Callable[[Path], None]] = None,
) -> None:
    """平行擷取 (輸出路徑, 起點秒數, 長度秒數)；任一失敗即取消尚未開始的工作。

    on_done 在主執行緒中、每完成一個短片就呼叫一次（完成順序不一定是輸入順序）。
    """
    if not clips:
        return
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        futures = {
            executor.submit(extract_clip, video_path, path, start, duration, video_args): path
            for path, start, duration in clips
        }
        try:
            for future in as_completed(futures):
                future.result()
                if on_done is not None:
                    on_done(futures[future])
        except BaseException:
            for future in futures:
                future.cancel()
            raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="從 ground truth CSV 擷取固定長度的 MLB 事件短片"
    )
    parser.add_argument("--ground-truth", type=Path, required=True, help="ground truth CSV")
    parser.add_argument("--video", type=Path, required=True, help="原始影片")
    parser.add_argument("--out-dir", type=Path, required=True, help="輸出資料集目錄")
    parser.add_argument("--pre-seconds", type=float, default=8.0, help="事件前秒數")
    parser.add_argument("--post-seconds", type=float, default=12.0, help="事件後秒數")
    parser.add_argument(
        "--manifest",
        type=Path,
        help="manifest CSV 路徑；預設為 out-dir/manifest.csv",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="允許覆寫已存在的短片",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=default_jobs(),
        help="同時執行的 ffmpeg 數量；預設為邏輯核心數 / 4，介於 1 到 8（本機為 %(default)s）",
    )
    parser.add_argument(
        "--encoder",
        choices=ENCODERS,
        default="libx264",
        help="影片編碼器：libx264（CPU，預設）、nvenc（NVIDIA 顯卡）、qsv（Intel 內顯）；"
        "硬體編碼較快，檔案大小與畫質與 libx264 veryfast 相近",
    )
    parser.add_argument(
        "--preset",
        choices=X264_PRESETS,
        default="veryfast",
        help="libx264 編碼速度，只對 --encoder libx264 有效；越快檔案越大（預設 veryfast）",
    )
    parser.add_argument(
        "--no-snap-speech",
        action="store_true",
        help="停用語音停頓對齊；預設會把起訖點移到解說員說話的停頓處，避免切斷人聲",
    )
    parser.add_argument("--snap-window", type=float, default=4.0, help="起訖點為避開人聲最多可移動的秒數（預設 4）")
    parser.add_argument("--pause-db", type=float, default=-35.0, help="判定為停頓的語音頻段音量門檻 dB（預設 -35）")
    parser.add_argument("--min-pause", type=float, default=0.3, help="停頓至少持續秒數（預設 0.3）")
    parser.add_argument(
        "--min-audio-onset-strength",
        type=float,
        default=MIN_AUDIO_ONSET_STRENGTH,
        help=f"接受音訊校準的最低上升沿強度（預設 {MIN_AUDIO_ONSET_STRENGTH}）",
    )
    parser.add_argument(
        "--max-audio-offset-seconds",
        type=float,
        default=MAX_AUDIO_OFFSET_SECONDS,
        help=f"接受音訊校準的最大絕對偏移秒數（預設 {MAX_AUDIO_OFFSET_SECONDS}）",
    )
    filters = parser.add_argument_group("篩選（可組合，不同條件需同時符合）")
    filters.add_argument("--event-types", nargs="+", metavar="TYPE", help="只保留這些 event_type，例如 Strikeout \"Home Run\"")
    filters.add_argument("--batting-team", nargs="+", choices=TEAM_SIDES, help="打擊方：away（上半局）或 home（下半局）")
    filters.add_argument("--pitching-team", nargs="+", choices=TEAM_SIDES, help="投球方：away 或 home")
    filters.add_argument("--batters", nargs="+", metavar="NAME", help="只保留這些打者（需要 batter 欄位）")
    filters.add_argument("--pitchers", nargs="+", metavar="NAME", help="只保留這些投手（需要 pitcher 欄位）")
    filters.add_argument("--innings", nargs=2, type=int, metavar=("FROM", "TO"), help="局數範圍，例如 7 9")
    filters.add_argument("--scoring-only", action="store_true", help="只保留得分事件")
    filters.add_argument("--official-only", action="store_true", help="只保留 MLB 官方精華")
    parser.add_argument(
        "--progress-json",
        action="store_true",
        help="每完成一個事件就在 stderr 輸出一行 JSON 進度（供後端讀取）",
    )
    return parser


def make_clips(args: argparse.Namespace) -> int:
    numeric_options = {
        "--pre-seconds": args.pre_seconds,
        "--post-seconds": args.post_seconds,
        "--snap-window": args.snap_window,
        "--pause-db": args.pause_db,
        "--min-pause": args.min_pause,
        "--min-audio-onset-strength": args.min_audio_onset_strength,
        "--max-audio-offset-seconds": args.max_audio_offset_seconds,
    }
    if any(not math.isfinite(value) for value in numeric_options.values()):
        raise ValueError("時間與音訊參數必須是有限數值")
    if args.pre_seconds < 0 or args.post_seconds < 0:
        raise ValueError("--pre-seconds 和 --post-seconds 不可小於 0")
    if args.snap_window < 0 or args.min_pause < 0:
        raise ValueError("--snap-window 和 --min-pause 不可小於 0")
    if args.max_audio_offset_seconds < 0 or args.min_audio_onset_strength < 0:
        raise ValueError("音訊校準門檻不可小於 0")
    if args.jobs < 1:
        raise ValueError("--jobs 至少為 1")
    if not args.video.is_file():
        raise FileNotFoundError(f"找不到影片：{args.video}")
    if not args.ground_truth.is_file():
        raise FileNotFoundError(f"找不到 ground truth：{args.ground_truth}")
    if getattr(args, "innings", None) and args.innings[0] > args.innings[1]:
        raise ValueError("--innings 的 FROM 不可大於 TO")

    video_duration = probe_duration(args.video)
    output_dir = args.out_dir
    manifest_path = args.manifest or output_dir / "manifest.csv"
    output_dir.mkdir(parents=True, exist_ok=True)

    with args.ground_truth.open("r", encoding="utf-8-sig", newline="") as source:
        rows = list(csv.DictReader(source))

    selected = filter_rows(rows, args)
    progress = bool(getattr(args, "progress_json", False))
    total = len(selected)
    finished = 0  # clips done or skipped, in completion order
    emit_progress(progress, event="clips_start", total=total)

    def report(event: str, clip: Optional[Path] = None) -> None:
        nonlocal finished
        finished += 1
        extra = {"clip": clip.as_posix()} if clip is not None else {}
        emit_progress(progress, event=event, index=finished, total=total, **extra)

    snap_speech = not getattr(args, "no_snap_speech", False)
    snap_window = getattr(args, "snap_window", 4.0)
    pauses: List[Tuple[float, float]] = []
    if snap_speech and selected:
        print("分析語音停頓，以避免切斷解說...")
        pauses = detect_speech_pauses(
            args.video, getattr(args, "pause_db", -35.0), getattr(args, "min_pause", 0.3), video_duration
        )

    manifest_rows: List[Dict[str, str]] = []
    pending: List[Tuple[Path, float, float]] = []
    stale_clip_groups: List[Tuple[str, Path]] = []
    skipped = 0
    unlabeled = 0
    video_args = video_codec_args(args.encoder, args.preset)
    for row_number, row in selected:
        highlight_status = (row.get("highlight_status") or "").strip().lower()
        if not highlight_status:
            highlight_status = "matched" if parse_bool(row.get("is_official_highlight", "")) else "unknown"
        if highlight_status not in {"matched", "none"}:
            unlabeled += 1
            report("clip_unlabeled")
            continue

        event_seconds, time_source = parse_seconds(
            row, args.min_audio_onset_strength, args.max_audio_offset_seconds
        )
        if event_seconds is None:
            skipped += 1
            report("clip_skipped")
            continue

        requested_start = event_seconds - args.pre_seconds
        requested_end = event_seconds + args.post_seconds
        clip_start = max(requested_start, 0.0)
        clip_end = min(requested_end, video_duration)
        start_snapped = end_snapped = ""
        if pauses:
            # 起點只能往後移到事件前 1 秒，終點只能往前移到事件後 1 秒，確保事件本身留在片段內
            new_start = snap_to_pause(
                clip_start, pauses, max(clip_start - snap_window, 0.0),
                min(clip_start + snap_window, event_seconds - 1.0),
            )
            new_end = snap_to_pause(
                clip_end, pauses, max(clip_end - snap_window, event_seconds + 1.0),
                min(clip_end + snap_window, video_duration),
            )
            start_snapped = str(new_start is not None)
            end_snapped = str(new_end is not None)
            if new_start is not None:
                clip_start = new_start
            if new_end is not None:
                clip_end = new_end
        clip_duration = clip_end - clip_start
        if clip_duration <= 0:
            skipped += 1
            report("clip_skipped")
            continue

        is_official = highlight_status == "matched"
        label = "positive" if is_official else "hard_negative"
        inning = safe_name(row.get("inning", "unknown"))
        half = safe_name(row.get("half", "unknown"))
        event_type = safe_name(row.get("event_type", "event"))
        game_pk = safe_name(row.get("game_pk", "unknown"))
        video_stat = args.video.stat()
        source_fingerprint = hashlib.sha256(
            f"{args.video.resolve()}:{video_stat.st_size}:{video_stat.st_mtime_ns}".encode("utf-8")
        ).hexdigest()[:8]
        fingerprint_data = {
            "game_pk": game_pk,
            "row_number": row_number,
            "clip_start_seconds": round(clip_start, 3),
            "clip_duration_seconds": round(clip_duration, 3),
            "video_args": list(video_args),
            "video_path": str(args.video.resolve()),
            "video_size": video_stat.st_size,
            "video_mtime_ns": video_stat.st_mtime_ns,
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:10]
        clip_prefix = f"event_{game_pk}_{row_number:04d}_{source_fingerprint}_"
        clip_name = f"{clip_prefix}{inning}{half}_{event_type}_{fingerprint}.mp4"
        clip_path = output_dir / label / clip_name

        stale_clip_groups.append((clip_prefix, clip_path))

        if not clip_path.exists() or args.overwrite:
            pending.append((clip_path, clip_start, clip_duration))
        else:
            report("clip_done", clip_path)  # already cut earlier; kept as is

        # manifest 會進版控，一律用 / 分隔，Windows 產生的檔案在 macOS／Linux 也能用
        manifest_rows.append({
            "clip_path": clip_path.as_posix(),
            "label": label,
            "game_pk": row.get("game_pk", ""),
            "source_video": args.video.name,
            "inning": row.get("inning", ""),
            "half": row.get("half", ""),
            "event_type": row.get("event_type", ""),
            "description": row.get("description", ""),
            "event_seconds": f"{event_seconds:.3f}",
            "event_time_source": time_source or "",
            "audio_calibration_decision": audio_calibration_decision(
                row,
                args.min_audio_onset_strength,
                args.max_audio_offset_seconds,
            ),
            "clip_start_seconds": f"{clip_start:.3f}",
            "clip_end_seconds": f"{clip_end:.3f}",
            "clip_duration_seconds": f"{clip_duration:.3f}",
            "is_official_highlight": str(is_official),
            "highlight_status": highlight_status,
            "official_highlight_title": row.get("official_highlight_title", ""),
            "official_highlight_url": row.get("official_highlight_url", ""),
            "batter": row.get("batter", ""),
            "pitcher": row.get("pitcher", ""),
            "start_snapped_to_pause": start_snapped,
            "end_snapped_to_pause": end_snapped,
        })

    if pending:
        check_encoder(args.encoder, video_args)
        settings = f"--encoder {args.encoder}，--jobs {args.jobs}"
        if args.encoder == "libx264":
            settings += f"，--preset {args.preset}"
        print(f"擷取 {len(pending)} 個短片（{settings}）...")
    extract_clips(args.video, pending, video_args, args.jobs, on_done=lambda path: report("clip_done", path))
    created = len(pending)

    for clip_prefix, current_path in stale_clip_groups:
        for label_dir in (output_dir / "positive", output_dir / "hard_negative"):
            if label_dir.is_dir():
                for old_clip in label_dir.glob(f"{clip_prefix}*.mp4"):
                    if old_clip != current_path:
                        old_clip.unlink()

    manifest_fields = list(manifest_rows[0].keys()) if manifest_rows else [
        "clip_path", "label", "game_pk", "source_video", "inning", "half", "event_type",
        "description", "event_seconds", "event_time_source", "audio_calibration_decision",
        "clip_start_seconds",
        "clip_end_seconds", "clip_duration_seconds", "is_official_highlight",
        "highlight_status",
        "official_highlight_title", "official_highlight_url", "batter", "pitcher",
        "start_snapped_to_pause", "end_snapped_to_pause",
    ]
    with manifest_path.open("w", encoding="utf-8", newline="") as manifest_file:
        writer = csv.DictWriter(manifest_file, fieldnames=manifest_fields)
        writer.writeheader()
        writer.writerows(manifest_rows)

    if len(selected) != len(rows):
        print(f"篩選：{len(rows)} 筆事件中保留 {len(selected)} 筆。")
    print(f"完成：建立/保留 {len(manifest_rows)} 個事件短片，新增 {created} 個。")
    print(f"略過 {skipped} 筆沒有有效影片時間的事件。")
    print(f"排除 {unlabeled} 筆官方精華狀態為 ambiguous/unknown 的事件。")
    print(f"manifest：{manifest_path}")
    return 0


def main() -> int:
    args = build_parser().parse_args()
    try:
        return make_clips(args)
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
