# MLB 精華影片剪輯與旗幟遮罩

這個 repository 維護兩個影片處理領域：MLB 精華影片剪輯，以及旗幟遮罩。另有本機網頁介面串接精華剪輯流程，並可呼叫遮罩工具。

MLB 資料工具整合 `/feed/live` 與 `/content` API，將逐球事件換算成影片時間並標記官方精華，產生 CSV ground truth。事件切片與 `highlight_editor` 負責從片段裁切、合併輸出；`highlight_builder` 提供本機網頁與流程編排。旗幟遮罩工具使用 Grounding DINO 偵測中國國旗、SAM 2 產生遮罩，再將目標模糊或像素化。

`/feed/live` 提供逐球時間；`/content` 提供官方精華標題、長度與播放 URL。ground truth 程式預設輸出所有事件，官方精華只作為標籤，不會過濾掉普通事件；它不是影片分類模型。

## 專案結構
```text
.
├── docs/
│   ├── api/                          # 網頁 API 與剪輯資料格式
│   ├── highlight-editor-integration.md
│   └── superpowers/                  # 設計規格與實作計畫
├── highlight_builder/                # 本機伺服器、CLI 與流程編排
├── highlight_editor/                 # 影格精準裁切、驗證與影片合併
│   ├── tests/
│   ├── README.md
│   └── openapi.yaml
├── sport_hightlight/                 # MLB ground truth 與事件短片產生
│   ├── csv_data/                     # ground truth CSV
│   ├── dataset/                      # 事件短片與 manifest
│   ├── mlb_game_lookup.py            # 依日期/球隊查詢 game_pk
│   ├── mlb_events.py                 # MLB 事件資料（不需要影片）
│   ├── mlb_highlight_groundtruth.py  # 將事件時間對齊轉播影片
│   ├── make_clip.py
│   └── ...
├── target_mask/                      # 國旗偵測與遮罩
│   └── mask_flags.py
├── tests/                            # 網頁後端與工作流程測試
├── web/                              # 首頁與工具頁
└── video/                            # 輸入影片（Git LFS）
```

網頁操作路徑為 `web/` → `highlight_builder/` → MLB 工具、`highlight_editor/` 或 `target_mask/`。`highlight_editor` 也可透過 CLI 或 Python API 獨立使用。

影片使用 Git LFS 管理。實際下載影片前，請先安裝並執行：

```bash
git lfs install
git lfs pull
```

## 安裝依賴

建議使用虛擬環境：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install requests opencv-python numpy
```

音訊校準另外需要系統已安裝 `ffmpeg`：

```bash
ffmpeg -version
```

影片遮罩另外需要 PyTorch、Transformers、Pillow、SAM 2，以及系統 `ffmpeg`。請先依照 [PyTorch 官方安裝指引](https://pytorch.org/get-started/locally/)安裝適用於目前平台的 `torch` 和 `torchvision`，再安裝其餘套件：

```bash
python -m pip install transformers pillow
python -m pip install git+https://github.com/facebookresearch/sam2.git
```

程式會透過 Hugging Face 載入 Grounding DINO 與 SAM 2 預訓練模型，第一次執行時需要網路連線並下載模型權重。`--device auto` 依序使用 NVIDIA 顯卡（CUDA）、Apple Silicon 的 MPS，都沒有時使用 CPU；也可用 `--device cuda`、`--device mps` 或 `--device cpu` 指定裝置。使用 CUDA 時，請安裝支援 CUDA 的 PyTorch 版本。

若出現 `Warning: You are sending unauthenticated requests to the HF Hub`，請在目前 shell 設定 `HF_TOKEN`，或執行 `hf auth login`。例如：

```bash
export HF_TOKEN="hf_..."
python target_mask/mask_flags.py video/input.mp4 video/masked.mp4
```

token 應保留在環境變數或 Hugging Face CLI 的本機設定中，不要寫入程式、命令紀錄或 repository。未登入仍可下載這兩個公開模型，只是會有此警告及較低的 API rate limit。

## MLB 程式執行順序

若不知道比賽的 `game_pk`，先用日期與對戰隊伍查詢；雙重賽可能會列出多場，請選擇正確的 `game_pk`：

```bash
python sport_hightlight/mlb_game_lookup.py \
  --date 2026-09-13 --teams reds brewers
```

`mlb_events.py` 可獨立輸出不含影片時間的事件 CSV，不是影片剪輯流程的必要步驟：

```bash
python sport_hightlight/mlb_events.py \
  --game-pk 823734 \
  --out sport_hightlight/csv_data/823734_events.csv
```

要產生事件短片時，執行順序是：

1. `mlb_highlight_groundtruth.py`：用 `game_pk`、來源影片及 anchor 設定產生含 `predicted_video_seconds` 的 ground truth CSV。此程式會自行載入 MLB 資料（可沿用 `mlb_events.py` 的快取），不必先執行 `mlb_events.py`。
2. `make_clip.py`：將該 ground truth CSV 與同一支來源影片一起輸入，產生短片和 `manifest.csv`。

`mlb_events.py` 的輸出只有 UTC 事件時間，沒有 `predicted_video_seconds`，不能直接當作 `make_clip.py --ground-truth` 的輸入。下方「全場 ground truth」及「產生短片資料集」有完整指令範例。

## 全場 ground truth

`--game-offset-seconds` 是全場第一個打席開始在影片中的秒數，程式用這個時間和 MLB API 的全場第一個打席時間計算單一偏移量，再換算整場事件時間。

```bash
python sport_hightlight/mlb_highlight_groundtruth.py \
  --game-pk 823734 \
  --video video/eltaMax10_Reds_Brewers_0913_full.mp4 \
  --game-offset-seconds 150.5 \
  --audio-calibrate \
  --out sport_hightlight/csv_data/full_game_ground_truth.csv
```

`--audio-calibrate` 會在事件附近找音訊能量上升沿，並新增：

- `audio_calibrated_video_seconds`：音訊校準後的影片秒數
- `audio_offset_seconds`：相對於 `predicted_video_seconds` 的校正量

原始 API 預測值會保留，方便比較音訊校準前後的差異。搜尋範圍可用
`--audio-search-before` 和 `--audio-search-after` 調整。

## 事件模式

預設輸出全場所有事件。若只需要得分或關鍵字事件，可加入 `--key-events-only`：

```bash
python sport_hightlight/mlb_highlight_groundtruth.py \
  --game-pk 823734 \
  --video video/eltaMax10_Reds_Brewers_0913_full.mp4 \
  --game-offset-seconds 150.5 \
  --key-events-only \
  --out sport_hightlight/csv_data/full_game_key_events.csv
```

事件配對主要依官方精華的 `id`（多半是 play 描述，或「投手-in-play-打者」）、打者與投手姓名、關鍵字中的球員，以及標題內有出現時的局數/半局；同分無法判定時不標記，同一個 play 有多支精華（如 ABS 挑戰）只保留一支。官方精華 URL 是 MLB 提供的剪輯影片，不是本地完整轉播影片中的時間位置。

## CSV 欄位

- `game_pk`、`video`：比賽與來源影片
- `inning`：局數
- `half`：`top` 或 `bottom`
- `event_type`：事件類型，例如 `Home Run`
- `description`：MLB API 的事件描述
- `is_scoring_play`：是否為得分事件
- `predicted_video_seconds`：事件在影片中的預測秒數
- `audio_calibrated_video_seconds`：音訊校準後的時間
- `is_official_highlight`：是否配對到 MLB 官方精華
- `official_highlight_title`、`official_highlight_duration`、`official_highlight_url`：官方精華資訊
- `batter`、`pitcher`：打者與投手（新版才有；舊 CSV 沒有這兩欄）

## 產生短片資料集

使用 [make_clip.py](sport_hightlight/make_clip.py) 讀取 ground truth，預設擷取事件前 8 秒、後 12 秒，並建立 `positive`、`hard_negative` 與 `manifest.csv`：

```bash
python sport_hightlight/make_clip.py \
  --ground-truth sport_hightlight/csv_data/full_game_ground_truth.csv \
  --video video/eltaMax10_Reds_Brewers_0913_full.mp4 \
  --out-dir sport_hightlight/dataset/full_game
```

需要系統安裝 `ffmpeg` 與 `ffprobe`。只有 `highlight_status=matched` 會放進 `positive`，只有 `highlight_status=none` 會放進 `hard_negative`；`ambiguous`、`unknown` 或缺少狀態的事件會排除，避免把尚未確認的事件污染成負樣本。舊版 CSV 若缺少 `highlight_status`，請重新產生 ground truth。短片不進版控（見 `.gitignore`），只保留 `manifest.csv`。

音訊校準值預設只有在上升沿強度至少為 `0.5`、峰值不在搜尋視窗邊緣，且絕對偏移不超過 `1` 秒時才會用來剪片；否則退回 API 預測時間。可用 `--min-audio-onset-strength` 與 `--max-audio-offset-seconds` 調整門檻。manifest 的 `event_time_source` 與 `audio_calibration_decision` 會記錄實際時間來源和接受/退回原因；`source_video` 只記錄檔名，不寫入本機完整路徑。

每個事件短片是獨立的 ffmpeg 工作，會平行擷取：`--jobs` 控制同時執行的數量（預設為邏輯核心數 / 4，介於 1 到 8），`--preset` 是 libx264 編碼速度（預設 `veryfast`）。libx264 本身已用多執行緒，所以 `--jobs` 開太大不會再變快；`--preset` 越快、檔案越大。在 32 執行緒 CPU（i9-13980HX）上從 1080p 整場影片切 72 段，預設值（`--jobs 8 --preset veryfast`）約 4~5 分鐘，舊設定（`--jobs 1 --preset fast`）約 8~9 分鐘；兩次冷啟動測試分別快 1.98 倍與 1.77 倍（筆電 CPU 滿載會降頻，數字會浮動）；manifest 相同、每段 frame 數相同，總大小從 1.38 GB 降到 1.18 GB。解析度越低，平行的效果越明顯（540p 片段約快 2.8 倍）。短片先寫成 `*.part.mp4`，完成才改名，中斷時不會留下會被略過的殘缺檔。

有 NVIDIA 顯卡或 Intel 內顯時，可用 `--encoder` 改用硬體編碼；品質設定已調到檔案大小、畫質與 libx264 `veryfast` 相近。以下為 i9-13980HX + RTX 4070 Laptop 的實測，SSIM 為抽 4 段與原始影片比較：

| `--encoder` | 需要的硬體 | 速度（相對 libx264 `veryfast`） | SSIM | 說明 |
| --- | --- | --- | --- | --- |
| `libx264`（預設） | 任何 CPU | 1× | 0.9791 | 不同電腦輸出一致，最容易重現 |
| `nvenc` | NVIDIA 顯卡 | 約 2.5×（整場冷啟動 294 → 117 秒） | 0.9773 | `-cq 26`，整場總大小 1.17 GB |
| `qsv` | Intel 內顯 | 約 1.5×（24 段）；整場約 122 秒 | 0.9771 | `-global_quality 22`，整場總大小 1.24 GB，CPU 使用率約 40% |

解碼一律使用 CPU：Intel 硬體解碼（`-hwaccel qsv`）會讓片段固定提早 4 格，NVIDIA／Intel 硬體解碼搭配 libx264 也沒有比較快。`--preset` 只對 libx264 有效。指定的硬體編碼器無法使用時，程式會先試編 1 格並直接報錯。硬體編碼的輸出可能因顯卡或驅動版本略有差異。Apple M 系列的 VideoToolbox 尚未支援，需要先在 Mac 上校正品質設定。

整場資料集的短片視窗可能互相重疊，訓練/驗證切分應以 `game_pk` 為單位，避免同場相鄰片段洩漏到兩邊。`manifest.csv` 除了標籤與時間，也記錄 `game_pk` 與來源影片檔名。短片檔名包含 `game_pk`、原始列號及依切片時間、編碼設定和影片檔案資訊計算的指紋；只有指紋相同的片段會續用，參數或標籤改變時會移除該事件的舊版本。需要強制重切仍可加 `--overwrite`。

### 篩選事件

`make_clip.py` 可以只剪符合條件的事件；不同條件需同時符合，同一條件內的多個值是「任一符合」。片段檔名中的編號仍是 CSV 原本的列號，改變篩選不會讓檔名變動。

| 參數 | 說明 |
|---|---|
| `--event-types Strikeout "Home Run"` | 只保留這些 `event_type` |
| `--batting-team away` / `--pitching-team home` | 依打擊方或投球方篩選；客隊（away）在上半局打擊 |
| `--batters NAME ...` / `--pitchers NAME ...` | 依打者或投手篩選，需要 CSV 有 `batter`、`pitcher` 欄位 |
| `--innings 7 9` | 局數範圍 |
| `--scoring-only`、`--official-only` | 只保留得分事件、只保留 MLB 官方精華 |
| `--progress-json` | 每處理一個事件就在 stderr 輸出一行 JSON 進度，供後端讀取 |

```bash
python sport_hightlight/make_clip.py \
  --ground-truth sport_hightlight/csv_data/full_game_ground_truth.csv \
  --video video/eltaMax10_Reds_Brewers_0913_full.mp4 \
  --out-dir sport_hightlight/dataset/823734_reds_strikeout_homerun \
  --event-types Strikeout "Home Run" --batting-team away
```

## 網頁介面（Highlight Builder）

`web/` 是挑選事件並產生片段的網頁，`highlight_builder/` 是它的本機後端。瀏覽器本身不能啟動 Python，因此由本機 HTTP 伺服器提供網頁，並把 API 呼叫轉成 `python -m highlight_builder <指令>` 子程序：結果以一個 JSON 物件輸出到 stdout，進度以 JSON Lines 輸出到 stderr，exit code `0` 成功、`1` 輸入錯誤、`2` 工具錯誤。剪輯輸出由 `highlight_builder` 呼叫 `highlight_editor` 完成。

```bash
python3 -m highlight_builder.server          # http://localhost:8787，工具頁在 /app
python3 -m highlight_builder.server --demo   # 強制示範模式
python3 -m highlight_builder.server --real   # 強制實際執行
```

### 網頁剪輯流程

```mermaid
flowchart TD
  A[啟動本機伺服器] --> B[開啟 localhost:8787/app]
  B --> C[選擇影片並輸入 game_pk]
  C --> D[載入比賽事件]
  D --> E[篩選事件並預覽工作]
  E --> F[執行 ground truth 與事件切片]
  F --> G[產生片段與 manifest]
  G --> H[播放、裁切與排序片段]
  H --> I[驗證剪輯專案並輸出影片]
  I --> J[播放 out/ 中的成品]
```

目前頁面不會自動列出所有可用比賽；載入比賽時需手動輸入 `game_pk`。片段清單會在事件切片工作完成後載入。示範模式只模擬流程，不會建立可播放的片段或成品。

- **示範模式**：沒有安裝 ffmpeg、或 `video/` 裡只有 Git LFS 佔位檔時會自動啟用。執行時走過相同步驟、回報進度，但不呼叫工具、不寫任何檔案，頁面上會標示「示範」。
- **實際執行**：需要 `git lfs pull` 取得影片、安裝 ffmpeg，以及工具用的 Python 套件（`requests`、`opencv-python`、`numpy`）。後端會自動用專案的 `.venv` 執行工具；要用別的 Python 可設定 `HIGHLIGHT_BUILDER_PYTHON=/path/to/python`。
- **API 規格**：`docs/api/highlight-builder.openapi.yaml`（OpenAPI 3.1）。後端拒絕未知的工具、未知的參數，以及超出專案資料夾的路徑，而且不透過 shell 執行。
- **剪輯輸出**：頁面可裁切、排序片段並輸出最終影片；`highlight_editor` 負責影格精準剪輯與合併，整合方式見 [docs/highlight-editor-integration.md](docs/highlight-editor-integration.md)。

CLI 也可以直接使用：

```bash
python3 -m highlight_builder game 823734            # 隊伍、球員、每個打席
python3 -m highlight_builder commands job.json      # 列出會執行的指令
python3 -m highlight_builder run job.json --demo    # 執行（示範模式）
python3 -m unittest discover -s tests -t .           # 測試
```

## 全場影片流程

整場錄影是連續錄影時，影片時間與 API 時間的偏移量在全場近乎固定，所以用一個 `--game-offset-seconds`（第一個打席在影片中的秒數）換算全部事件。完整流程（在專案根目錄執行）：

```bash
cd /Users/chyan/Projects/eltaProjects
conda activate base

# 1. 產生整場 ground truth
python sport_hightlight/mlb_highlight_groundtruth.py \
  --game-pk 823734 \
  --video video/eltaMax10_Reds_Brewers_0913_full.mp4 \
  --game-offset-seconds 150.5 \
  --out sport_hightlight/csv_data/full_game_ground_truth.csv

# 2. 刪除舊的短片資料集（避免舊分類殘留）
rm -rf sport_hightlight/dataset/full_game

# 3. 依 ground truth 從整場影片平行切出短片（i9-13980HX 約 4~5 分鐘）
python sport_hightlight/make_clip.py \
  --ground-truth sport_hightlight/csv_data/full_game_ground_truth.csv \
  --video video/eltaMax10_Reds_Brewers_0913_full.mp4 \
  --out-dir sport_hightlight/dataset/full_game

# 4. 檢查結果（預期 72 筆、16 個 positive、56 個 hard_negative）
python - <<'EOF'
import csv
rows = list(csv.DictReader(open("sport_hightlight/csv_data/full_game_ground_truth.csv")))
print(len(rows), sum(r["is_official_highlight"] == "True" for r in rows))
EOF
ls sport_hightlight/dataset/full_game/positive | wc -l
ls sport_hightlight/dataset/full_game/hard_negative | wc -l
```

第 2 步的 `rm -rf` 會永久刪除 `dataset/full_game/`，執行前請確認路徑。官方精華標記改變時，`positive` 與 `hard_negative` 的分類會跟著改變，所以重跑前需要先刪除舊資料夾；只加 `--overwrite` 的話，舊分類資料夾中的短片不會被移動。

這支影片的值是用已知片段的音訊互相關求得：bottom2 為 151.0 秒、top6 為 150.5 秒，相隔約 3,350 秒仍只差 0.5 秒。輸出的全壘打時間（bottom2：2029.4、top6：5401.5）與獨立量測一致。

求得偏移量的方式：有已知片段時，將片段音訊與整場音訊互相關，得到片段在整場的起點，再依該片段 anchor 與 MLB API 事件時間換算全場偏移量。若錄影中有剪接或廣告，單一偏移量可能不適用。

## 目前限制

- 時間對齊以全場第一個打席和單一時間偏移量為基準；若錄影中有剪接或廣告，需先確保輸入的 offset 適用於全場。
- 程式使用 API 產生標籤，不會直接從影片畫面辨識事件。
- 音訊校準找的是音量上升沿，可能對應播報、觀眾聲或撞擊聲，不保證就是球棒擊球瞬間；應搭配人工抽查與驗證集評估。
- `game-pk` 必須對應到影片中的同一場比賽。

## 影片國旗遮罩

`target_mask/mask_flags.py` 是獨立於 ground truth 流程的影片處理工具。預設以 Grounding DINO 對整幀縮圖同時搜尋人物及「帶五顆黃色星的中國國旗」，並用紅色比例、黃色比例、框面積與標籤類型篩選候選框；SAM 2 再依候選框產生像素級遮罩。不包含 `flag` 的純星星偵測，以及包含 `emblem`、`armband`、`badge`、`coat` 或 `jacket` 的衣物類標籤會直接排除。完全位於人物框內、且面積小於該人物 12% 的小型旗幟圖樣會視為胸章排除，較大的旗幟不受此規則影響。若需要提高小物件召回率，可加上 `--tiles` 啟用重疊的全解析度 tile，但每次偵測在 1080p 影片約會執行 7 次 DINO，速度會明顯變慢。程式比較縮小後的灰階畫面與上次偵測畫面，變化達到門檻或至少每 6 幀時重新執行模型；略過偵測時以 optical flow 追蹤遮罩，明顯場景切換時則清除舊遮罩。

一般像素化輸出：

```bash
python target_mask/mask_flags.py \
  video/input.mp4 \
  video/masked.mp4 \
  --mode pixelate
```

預設 `--mode blur` 會模糊遮罩區域。可先輸出短片並檢查偵測框：

```bash
python target_mask/mask_flags.py \
  video/input.mp4 \
  video/mask_debug.mp4 \
  --mode debug \
  --max-frames 300
```

`debug` 模式會在遮罩區域加上綠色效果，並以黃色框和分數標示偵測結果；`--max-frames 300` 限制處理前 300 幀，0（預設值）則處理整部影片。輸出影片使用 H.264 編碼，只使用來源的第一個音訊串流。MXF 輸入以 FFmpeg 解碼，對標記為交錯掃描的影格使用 `bwdif` 反交錯，輸出為逐行影像、每個輸入影格產生一個輸出影格；不會保留交錯格式。MXF 輸入輸出成 MP4 或 M4V 時，第一個音訊串流會轉成 AAC，其他情況則複製音訊串流。請確認系統已安裝 `ffmpeg`。若來源有多個音訊串流，其他串流不會包含在輸出中。

常用參數如下：

| 參數 | 預設值 | 用途 |
| --- | --- | --- |
| `--mode` | `blur` | 遮罩效果：`blur`、`pixelate` 或 `debug` |
| `--prompt` | 人物 + 帶五顆黃色星的中國國旗 | Grounding DINO 文字提示；保留 `person` 才能排除衣物上的小型胸章 |
| `--device` | `auto` | 運算裝置：`auto`、`cuda`、`mps` 或 `cpu` |
| `--box-thr`、`--text-thr` | `0.10`、`0.10` | 偵測框與文字分數門檻 |
| `--det-width` | `960` | 整圖偵測使用的縮圖寬度 |
| `--hold` | `6` | 遮罩在重新偵測之間保留與衰減的影格時間尺度 |
| `--scene-change-threshold` | `0.08` | 與上次偵測畫面的平均灰階差異達此值（0–1）時才重新偵測；設為 `0` 可每幀偵測 |
| `--scene-cut-threshold` | `0.15` | 平均灰階差異達此值時清除舊遮罩，以免跨場景殘留 |
| `--dilate` | `15` | 全尺寸遮罩膨脹像素數；設為 0 可停用 |
| `--max-boxes` | `5` | 每幀最多處理的偵測框數 |
| `--detect-every` | `6` | 即使畫面變化不大，至少每隔幾幀偵測一次 |
| `--tiles` | 關閉 | 啟用重疊 tile，提高小物件召回率，但每次偵測會增加為 7 次 DINO |

偵測門檻也可用 `--min-aspect`、`--min-red-ratio`、`--min-yellow-ratio` 與 `--max-area-ratio` 調整。場景變化使用縮小灰階影格相對於上次模型偵測影格的平均絕對差異；若旗幟移動但全畫面變化仍低於門檻，程式會沿用舊遮罩直到差異累積到門檻，因此仍可能短暫錯位。不同旗幟、徽章、畫面色彩或轉播版型可能需要調整 prompt 和門檻，請先用 `debug` 模式抽查結果。

## 下一步

使用整場比賽的 ground truth 開發與驗證；資料切分應以 `game_pk` 為單位，將不同比賽分到訓練集與驗證集，避免同場片段洩漏。
