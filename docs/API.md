# GT7 Tool APIドキュメント

> 本書はプロトコルとスキーマ（HTTP/WebSocket API・パケット復号仕様・Python モジュール API）の正（一次情報）です。

## 概要

GT7 Toolは、GT7（グランツーリスモ7）からのテレメトリデータを受信・解析・配信するためのAPIを提供します。システム構成とデータフローは [architecture.md](architecture.md) を参照してください。

## HTTP API

### エンドポイント一覧

| エンドポイント | メソッド | 説明 |
|---------------|---------|------|
| `/` | GET | メインダッシュボード (HTML) |
| `/ws` | GET | WebSocket接続エンドポイント |
| `/api/laps` | GET | 過去ラップの一覧（ファイル名メタのみ・軽量。`include_imported=true`でインポート済み分も混在） |
| `/api/laps/import` | POST | 自前CSVからのラップインポート（#177/#178） |
| `/api/laps/{file}` | GET | 単一ラップの詳細（fields射影・every間引き対応。`format=csv`でCSVダウンロード） |
| `/api/predict/laptime` | GET | ラップタイム予測（品質ゲート済み・MAE≤3%のコース×車種のみ、#434 P5 Stage2） |
| `/{filename}` | GET | 静的ファイル配信 |

### 1. メインダッシュボード `/`

**メソッド:** GET

**説明:** メインのウェブダッシュボードを返します

**レスポンス:**
- **Content-Type:** `text/html`
- **ステータス:** 200 OK

### 2. WebSocketエンドポイント `/ws`

**メソッド:** WebSocket (GET)

**接続の制限（#642）:** ブラウザが送る `Origin` のホスト:ポートがサーバー自身（`Host`）と違う、または `Sec-Fetch-Site: cross-site` の握手は 403 で断ります（LAN のユーザーが開いた外部ページがテレメトリを読んだり、偽のエンジニア指示を流したりできないようにするため）。`Origin` を送らないクライアント（スクリプト等）は従来どおり接続できます。`/ws?role=engineer` で接続した端末だけに `driver_response` が届きます（エンジニア画面 `engineer.js` が付けます。ダッシュボードには届きません）。

**説明:** テレメトリデータのリアルタイムストリームを受信します

**接続例:**
```javascript
const ws = new WebSocket('wss://localhost:8080/ws');

ws.onmessage = (event) => {
    const data = JSON.parse(event.data);
    console.log(data);
};
```

**メッセージ形式 (受信データ):**
```json
{
    "speed_kmh": 150.5,
    "speed_ms": 41.8,
    "rpm": 6500.0,
    "max_rpm": 8500,
    "rpm_alert_min": 7000,
    "gear": 4,
    "suggested_gear": 5,
    "throttle": 128,
    "throttle_pct": 50.2,
    "brake": 0,
    "brake_pct": 0.0,
    "clutch": 0.0,
    "clutch_engagement": 1.0,
    "clutch_gearbox_rpm": 6500.0,
    "tyre_temp": [75.5, 76.2, 78.1, 77.8],
    "susp_height": [0.05, 0.04, 0.06, 0.05],
    "tyre_radius": [0.32, 0.32, 0.32, 0.32],
    "wheel_rps": [25.5, 25.3, 26.1, 25.8],
    "road_plane_x": 0.0,
    "road_plane_y": 1.0,
    "road_plane_z": 0.0,
    "road_plane_distance": 0.33,
    "position_x": 100.5,
    "position_y": 0.0,
    "position_z": -200.3,
    "velocity_x": 10.5,
    "velocity_y": 0.1,
    "velocity_z": -30.2,
    "rotation_pitch": 0.01,
    "rotation_yaw": 1.62,
    "rotation_roll": -0.02,
    "orientation": 0.75,
    "angular_velocity_x": 0.0,
    "angular_velocity_y": 0.1,
    "angular_velocity_z": 0.0,
    "body_height": 0.12,
    "car_max_speed": 320,
    "oil_pressure": 5.2,
    "current_fuel": 45.5,
    "fuel_capacity": 100.0,
    "boost": 0.0,
    "transmission_max_speed": 3.45,
    "gear_ratios": [3.587, 2.022, 1.384, 1.000, 0.861, 0.725, 0.0, 0.0],
    "package_id": 12345,
    "lap_count": 2,
    "total_laps": 5,
    "best_laptime": 90500,
    "last_laptime": 92100,
    "current_laptime": 45230,
    "pre_race_position": 3,
    "num_cars_pre_race": 16,
    "flags": {
        "car_on_track": true,
        "paused": false,
        "loading": false,
        "in_gear": true,
        "has_turbo": true,
        "rev_limiter": false,
        "hand_brake": false,
        "lights": false,
        "high_beams": false,
        "low_beams": false,
        "asm_active": false,
        "tcs_active": false
    },
    "car_id": 2182,
    "course": {
        "id": "suzuka",
        "name": "Suzuka Circuit",
        "name_en": "Suzuka Circuit",
        "name_ja": "鈴鹿サーキット",
        "confidence": 1.0,
        "verified": true,
        "source": "known"
    },
    "wheel_rotation": 0.15,
    "body_accel_sway": 0.3,
    "body_accel_heave": -0.1,
    "body_accel_surge": 0.8,
    "throttle_filtered_pct": 45.0,
    "brake_filtered_pct": 0.0,
    "torque_vector": [100.0, 100.0, 0.0, 0.0],
    "energy_recovery": 0.0,
    "accel_g": 0.5,
    "accel_decel": 0.0,
    "fuel_per_lap": 2.15,
    "fuel_laps_remaining": 21.2,
    "fuel_consumed": 0.03,
    "laps_since_refuel": 2,
    "timestamp": "2026-02-13T16:30:45.123456"
}
```

### 3. 過去ラップ一覧 `/api/laps`

**メソッド:** GET

**説明:** `gt7data/` に記録済みの過去ラップをファイル名メタのみで一覧取得します（REVIEW ビューの一覧・全カード再生の起点）。パース済みデータは含まないため軽量です。

**クエリパラメータ:**

| パラメータ | 型 | 既定値 | 説明 |
|-----------|-----|--------|------|
| `limit` | int | 実装既定値 | 返却件数の上限 |
| `offset` | int | 0 | ページング開始位置 |
| `car_id` | int | なし | 車種IDで絞り込み |
| `date` | string (`YYYY-MM-DD`) | なし | 記録日で絞り込み |
| `include_imported` | string (`true`) | なし（`gt7data/`のみ） | `true`指定時のみ`gt7data_imported/`（#177/#178でインポートしたラップ）も合わせて一覧に含める。各要素の`source`が`"recorded"`/`"imported"`で判別できる |

**レスポンス例:**

```json
{
    "total": 1104,
    "laps": [
        {"file": "2026-07-17_04_05_35_CAR-51_Lap-3.json", "recorded_at": "2026-07-17T04:05:35", "car_id": 51, "lap_number": 3, "size_bytes": 21055629, "source": "recorded"}
    ]
}
```

不正な `date` 形式は 400 を返します。`size_bytes` は展開後の大きさ、`disk_bytes` はディスク上の大きさです。

周回の索引（`lapindex.py`）にある記録には、次の項目も付きます: `course_id`（`layout_N`。未判定は null）、`laptime_ms`（近似）、`distance_m`、`complete`（始点に戻った完全な 1 周か）、`on_track`（false はリプレイ等）。

#### レイアウト `/api/layouts`

- `GET /api/layouts`: 走行軌跡から見つけたレイアウトの一覧（`id` / `course_id` / `name` / `display_name` / `distance_m` / `laps`）。
- 走行中の `course` は、軌跡が 1 つのレイアウトに絞れるまで `id: "unknown"`。確定した後も照合を続け、軌跡が外れたら `unknown` に戻る。ピットやコースアウトから軌跡に戻れば、同じ名前に戻る。
- `POST /api/layouts/{id}`: `{"name": "..."}` で名前を付ける（60 文字まで。空文字で既定の名前に戻す）。別サイトからの要求は 403、無い id は 404。

### 4. ラップインポート `/api/laps/import`

**メソッド:** POST（`multipart/form-data`）

**説明:** 本ツールが出力したCSV（`format=csv`でダウンロードした形式）から、REVIEWの一覧・チャート比較・全カード再生で扱えるラップデータを取り込みます（#177/#178）。取り込んだデータは実記録データ（`gt7data/`）とは物理的に分離した専用ディレクトリ（`gt7data_imported/`）へ、既存のv2スキーマ（JSONサンプル配列）として保存されます。ライブ受信経路（`telemetry.py`/`decoder.py`/WebSocket）には一切影響しません。

**リクエスト:** `file`フィールドに1個のCSVファイルを添付した`multipart/form-data`。

**検証・拒否条件（いずれか一つでも該当すればアップロード全体を拒否・部分取込は行わない）:**
- 越境リクエスト（`Origin` のホスト:ポートがサーバーと違う、`Origin: null`、`Sec-Fetch-Site: cross-site`）→ 403（#642。multipart はプリフライトなしで送れるため、外部ページからユーザーのブラウザ経由で取り込ませない）
- `gt7data_imported/` の合計が `IMPORT_MAX_TOTAL_BYTES`（2GiB）以上 → 507（#642。この置き場はローテーションの対象外）
- ヘッダの列名が本ツールの既知CSV列集合（`CSV_ALL_FIELDS`の展開列）の部分集合でない → 400
- `timestamp`または`car_id`列が無い、あるいはいずれかの行で値が空 → 400
- いずれかの行で数値列の型変換に失敗 → 400
- アップロードサイズが100MB（`IMPORT_MAX_UPLOAD_BYTES`）を超過 → 413

**ファイル名の割当:** アップロードされたファイル自体の名前は一切使用しません（パストラバーサル対策）。サンプルデータ自身の`timestamp`/`car_id`/`lap_count`から、既存の保存命名規則（`{timestamp}_CAR-{car_id}_Lap-{lap_num}.json`）に従って自己導出し、既存ファイルとの衝突時はラップ番号をインクリメントして再試行します。

**レスポンス例（成功時、201）:**

```json
{"file": "2026-07-18_10_00_00_CAR-3529_Lap-0.json", "samples": 1234}
```

**レスポンス例（拒否時、400/413）:**

```json
{"error": "missing required column: timestamp"}
```

### 5. ラップ詳細 `/api/laps/{file}`

**メソッド:** GET

**説明:** 単一ラップの記録データを取得します。`fields` によるフィールド射影・`every` による間引きに対応し、大容量ファイル（実測最大84MB）でも軽量な応答に調整できます。ファイル名は保存時の命名規則（`{timestamp}_CAR-{car_id}_Lap-{lap_num}.json`）に一致するもののみ有効です。

**仮想フィールド `aids`（#628）:** `fields` に `aids` を含めると、各サンプルに運転支援の作動ビット（TCS=1 / ASM=2 / ABS=4）を付けて返す。TCS/ASM はパケットの旗、ABS は推定（ペダル値より ABS 補正後の制動が 3% 以上弱い、または制動中の車輪のスリップが 5% 以上。`lapstore.aid_bits`）。`flags`・`wheel_rps` 等をそのまま返すより応答が小さい（実測: 既定 303KB に対し生の項目を足すと 829KB、`aids` なら +約 10KB）。`every` で間引くときは、飛ばしたサンプルの作動も OR で残すサンプルに畳み込む（短い作動が消えない）。REVIEW はこれでペダル入力チャートの帯と区間レポートの作動距離を出す。

**複数コースの混在（#617）:** 応答の `meta.courses` はコース id ごとのサンプル数、`meta.multi_course` は 10 サンプル超のコースが 2 つ以上あるとき true（セッションをまたいで記録された古いファイル）。REVIEW の一覧に印を出し、ラップ推移・過去ベスト・予測の参照距離の候補から外す。2026-10-15 以降の記録は、ラップ数の減少・位置の瞬間移動（300m 超かつ車速ではあり得ない距離）・受信の 60 秒超の中断で別ファイルに分かれる。

**時刻の扱い（#602）:** 各サンプルの `timestamp` はサーバーの受信時刻です。古い記録では、ラップ切替時の保存中に止まった分のパケットがほぼ同じ時刻で記録されています（先頭の 1 秒に最大 200 件超）。本 API は、間引く前の全サンプルで、その区間を本来の間隔（正の差の中央値の 95% 以上）で並べ直してから返します。ラップ所要時間の近似（`laptime_ms_approx`）も並べ直した時刻で求めます（ゲームのラップタイムとの差は 0.1 秒程度）。

**クエリパラメータ:**

| パラメータ | 型 | 既定値 | 説明 |
|-----------|-----|--------|------|
| `fields` | string（カンマ区切り） | 既定フィールド集合（`format=csv`/`format=fastf1`時は既定が異なる。下記参照） | 返却するサンプルのフィールドを絞り込み。名前は英数字と `_` だけ（それ以外は 400。#643: CSV の列見出しにそのまま出るため） |
| `every` | int | 実装既定値 | Nフレームごとに1件間引き |
| `format` | string（`json`/`csv`/`fastf1`） | `json` | `csv`指定でCSVダウンロード応答、`fastf1`指定でFastF1互換CSVダウンロード応答に切替（`csv`は#174/#175、`fastf1`は#434 P2） |

**レスポンス（`format=json`、既定）**: `samples`（射影・間引き済みサンプル配列）、`samples_total`/`samples_returned`（元の総件数/返却件数）、`schema`（`v1`/`v2`。`lap_count` の有無で判定）、`course`（コース情報、旧形式データでは省略）等のメタ情報。

存在しないファイル・命名規則不一致は404、破損ファイルは500を返します。`format`に`json`/`csv`/`fastf1`以外の値を指定した場合は400を返します。

#### CSVエクスポート（`format=csv`）

`?format=csv`を指定すると、応答がCSVファイルのダウンロードに切り替わります。REVIEW一覧の各行にある`⬇ CSV`ボタンから利用できます（[USER_GUIDE](USER_GUIDE.md#review-ビュー過去ラップレビュー)参照）。

- **前提**: 自前記録データの単純CSV出力であり、MoTeC（.ld）/RaceChrono/iRacing（.ibt）等の他ソフトウェア形式への変換・互換性は未検証・未保証です。
- **`fields`の既定値**: `format=csv`時は`fields`省略時の既定が`CSV_ALL_FIELDS`（記録済み全フィールド）になります（`format=json`時の既定=REVIEW距離チャート用の最小集合とは別枠）。`fields`を明示すれば絞り込みも可能です。
- **配列/辞書フィールドの列展開**: `tyre_temp`/`susp_height`/`wheel_rps`/`tyre_radius`/`torque_vector`は`_fl`/`_fr`/`_rl`/`_rr`の4列へ、`gear_ratios`は`_1`〜`_8`の8列へ、`flags`は`flag_*`（12列）へ、`course`は`course_*`（`id`/`name_ja`/`name_en`/`confidence`/`verified`/`source`の6列）へ展開されます。
- **レスポンスヘッダ**: `Content-Type: text/csv; charset=utf-8`、`Content-Disposition: attachment; filename="<元ファイル名の拡張子を.csvに置換>"`。
- **エンコーディング**: UTF-8 with BOM（Windows版Excelでの文字化け回避）。区切り文字はカンマ、1行目はヘッダ行。
- **数式の無害化（#643）**: 文字列のセルが `=` `+` `-` `@` タブ CR で始まるときは先頭に `'` を付けます（`format=fastf1` も同じ）。インポートした CSV 由来の文字列（コース名・2 行目以降の `timestamp`）が、エクスポートを開いた人の表計算ソフトで数式として動かないようにするためです。数値には付きません。

#### FastF1互換エクスポート（`format=fastf1`）

`?format=fastf1`を指定すると、Pythonの[FastF1](https://github.com/theOehrly/Fast-F1)ライブラリのTelemetry/Laps DataFrameが用いる列名・単位規約に合わせたCSVをダウンロードできます（#434 P2）。`pandas.read_csv()`で読み込めば、FastF1向けに書かれた汎用の解析・可視化コードをそのまま再利用しやすくなります。ダウンロードUIは無く、URLに`?format=fastf1`を付けて直接アクセスします。

- **前提（部分互換）**: 本ツールは自車1台分のテレメトリのみを受信するため、複数ドライバー前提のFastF1設計とは構造的に非対応の列があります。対応できるのはCar Data/Position Data相当の列のみです。
- **列マッピング**:

| 本ツールのフィールド | FastF1列名 | 変換内容 |
|---|---|---|
| `timestamp` | `Date` | そのまま |
| `speed_kmh` | `Speed` | 単位一致（km/h） |
| `rpm` | `RPM` | そのまま |
| `gear` | `nGear` | そのまま |
| `throttle_pct` | `Throttle` | 単位一致（0-100%） |
| `brake_pct` | `Brake` | `0%`超を`True`、それ以外を`False`（連続値→bool、情報量は落ちる） |
| `position_x`/`y`/`z` | `X`/`Y`/`Z` | メートル→1/10m単位へ換算（×10）。座標軸は本ツール側の慣習（`position_y`=高さ）をそのまま踏襲し、FastF1側の軸慣習との厳密な整合は行っていません |
| `flags.car_on_track` | `Status` | `True`→`"OnTrack"`、`False`→`"OffTrack"` |
| `lap_count` | `LapNumber` | そのまま |
| `last_laptime` | `LapTime` | そのまま（`current_laptime`は既知の誤用フィールドのため使用しません） |

- **非対応列（FastF1側にのみ存在）**: `DRS`（GT7にDRS相当システムなし）・`Compound`/`TyreLife`/`Stint`（タイヤコンパウンド・スティント情報がGT7テレメトリに存在しない）・`DriverAhead`/`DistanceToDriverAhead`（他車の位置情報を本ツールは持たない）。
- **`fields`の既定値**: `format=fastf1`時は`fields`省略時の既定が上表の対応済みフィールド集合（`FASTF1_FIELDS`）になります。`format=csv`の既定（`CSV_ALL_FIELDS`、記録済み全フィールド）とは別枠です。
- **レスポンスヘッダ**: `Content-Type: text/csv; charset=utf-8`、`Content-Disposition: attachment; filename="<元ファイル名の拡張子を_fastf1.csvに置換>"`（`format=csv`の出力ファイルとは別名になり、混同を避けられます）。
- **エンコーディング**: UTF-8 with BOM。区切り文字はカンマ、1行目はFastF1列名のヘッダ行。
- **MoTeC（.ld）連携について**: #434では MoTeC i2 互換エクスポートも検討されましたが、MoTeC社が.ld形式の公式仕様を公開しておらず、かつ本チーム内にMoTeC i2の実機・ライセンスが無く出力の実機検証ができないため、本Phaseでは実装を見送りました。

### 6. ラップタイム予測 `/api/predict/laptime`

**メソッド:** GET

**説明:** `train_laptime_model.py`（オフライン学習パイプライン、#434 P5 Stage1）が学習したコース×車種別モデルを用いて、走行中の部分特徴量からそのラップの最終タイム（ms）を予測します。**品質ゲート（MAE≤3%）を満たすコース×車種の組み合わせのみ**対応し、それ以外は404を返します（中間帯の個別許容なし、采指示2026-08-02厳守）。フロントエンドは `laptime-predict.js`（#434 P5 Stage3）が1秒ごとに呼び出し、STRATEGY カードの PRED に、予測タイムと MAE・学習ラップ数を表示します。

**クエリパラメータ（すべて必須）:**

| パラメータ | 型 | 説明 |
|-----------|-----|------|
| `course` | string | コースID（`course.id`。例: `goodwood`） |
| `car_id` | int | 車種ID |
| `progress` | float（0.0-1.0） | ラップ進行度（距離基準の割合） |
| `avg_speed_kmh` | float | 進行度時点までの平均速度(km/h) |
| `max_speed_kmh` | float | 進行度時点までの最高速度(km/h) |
| `avg_throttle_pct` | float（0-100） | 進行度時点までの平均スロットル開度(%) |
| `avg_brake_pct` | float（0-100） | 進行度時点までの平均ブレーキ踏力(%) |
| `avg_tyre_temp` | float | 進行度時点までの4輪平均タイヤ温度 |

**レスポンス（200、品質ゲート適合時）:**

```json
{
  "course": "goodwood",
  "car_id": 345,
  "predicted_laptime_ms": 112295.7,
  "mae_ms": 940.6,
  "mae_pct": 0.84,
  "n_laps": 99,
  "algorithm": "random_forest",
  "trained_at": "2026-09-30T15:57:12"
}
```

- `mae_ms`/`mae_pct`/`n_laps`/`algorithm`は、Stage1のオフライン検証結果（`models/gated_groups.json`由来）をそのまま返します。フロントエンド（Stage3）で予測値の前提条件（検証精度・学習データ量）をユーザーに明示するための情報です。

**レスポンス（404、品質ゲート対象外）:**

```json
{"error": "no quality-gated model for this course/car_id combination"}
```

学習データ不足・MAE>3%・未学習の組み合わせは全てこの404になります（対応済みコース×車種の一覧は`models/gated_groups.json`、2026-09-30の再学習時点で15組み合わせ）。

**品質ゲートと妥当性チェック（#560）:**
- 学習は、同じコース×車種の中央値から走行距離（±10%）・ラップタイム（±30%）が外れる記録（途中で切れた記録・複数周回を含む記録）を除いて行います。
- 検証は、古い周回で学習し、**最も新しい周回**（全体の20%、最低3本）で評価する時系列の分割です。MAE≤3%の判定はこの評価で行い、`mae_ms`/`mae_pct` もこの評価値です。保存されるモデルは、全周回で学習し直したものです。
- `gated_groups.json` の各組には、`median_laptime_ms`（学習時のラップタイム中央値）・`median_distance_m`・`n_test_laps`・`trained_at` が入ります。
- 予測値が `median_laptime_ms` から**±30%を超えて外れる**場合、または NaN/inf の場合は、モデルが今の記録に合っていない（記録の入れ替わり・コース識別の食い違い等）とみなし、**422**を返します（`{"error": "prediction is implausible for this course/car_id combination"}`）。「モデル無し」の404とは別にしているのは、フロントが404を受けると5分間問い合わせを止めるためです。序盤の進行度など、学習時の範囲外の入力で1回だけ外れても、その回の表示が「--」になるだけです。`median_laptime_ms` の無い旧形式の許可リストでは、範囲の確認は行いません（NaN/inf の拒否は常に行います）。
- 品質ゲートの `mae_ms`/`mae_pct` は、古い周回で学習したモデルを最新の周回で評価した値です。保存されるモデルは、同じ方式を全周回で学習し直したもので、それ自体は再評価していません（評価済みの方式・設定の再学習であり、最新の周回の傾向も反映するための選択です）。また、方式（Ridge/RandomForest）の選択も同じ評価用の周回で行うため、値はわずかに楽観的です。
- 記録が入れ替わったら、`train_laptime_model.py` を再実行してモデルを更新してください（モデルはファイルの更新を検知して読み込み直すため、サーバーの再起動は不要です、#573）。学習パイプライン本体（`train_laptime_model.py`）とその共有定義（`lapstore.py`、#574で新設）はイメージに含まれない（trainer非同梱）ため、再学習時はビルド済みイメージへ両ファイルをマウントして実行します。

```bash
docker compose run --rm --no-deps \
  -v "$PWD/train_laptime_model.py:/app/train_laptime_model.py:ro" \
  -v "$PWD/lapstore.py:/app/lapstore.py:ro" \
  -v "$PWD/lapindex.py:/app/lapindex.py:ro" \
  gt7_tool python train_laptime_model.py
```

**レスポンス（422、予測が非現実的）:**

```json
{"error": "prediction is implausible for this course/car_id combination"}
```

**レスポンス（400、パラメータ不正）:**

```json
{"error": "missing required query parameter: avg_speed_kmh"}
```

必須パラメータの欠落・非数値・範囲外（`progress`は0.0-1.0、`avg_throttle_pct`/`avg_brake_pct`は0-100）はすべて400を返します。

**前提・制約**:
- 本エンドポイントは読み取り専用で、`gt7data/`・`decoder.py`・`telemetry.py`・ライブ受信/配信経路（`telemetry_background_task`/`broadcast_to_clients`/`broadcast_consumer_task`）には一切触れません。
- モデルのロード（`joblib.load`）は`asyncio.to_thread`でオフロードされ、他のリクエスト処理をブロックしません。
- モデル自体は`gt7data/`の蓄積状況に応じて`train_laptime_model.py`の再実行でのみ更新されます（本APIはライブ学習を行いません）。

### 7. 診断ログ `/api/diag`（#558）

**メソッド:** POST

**説明:** ブラウザ（REVIEW の全カード再生）の計測値を、ホストの診断ログへ追記します。「再生が実際より速く見える」のような、操作者のブラウザ環境でしか再現しない問題の原因調査用です。ブラウザ側の `replay-diag.js` が、**再生中だけ**、5秒ごとにまとめて送ります（テレメトリの走行データそのものは送りません）。

**リクエスト:** `Content-Type: application/json`、JSON オブジェクト（例: `{"v":1,"sid":"ab12cd","records":[{"ev":"sample","ratio":1.0,...}]}`）。上限 32KB。

**レスポンス:** 204（追記した）／ 400（JSON でない、またはオブジェクトでない）／ 403（越境リクエスト。#642）／ 413（32KB 超）／ 429（同一IPから0.5秒未満の連続送信）／ 500（書き込み失敗）。

**保存先:** `logs/replay_diag.jsonl`（コンテナ内 `/app/logs`。`docker-compose.yml` でホストの `./logs` にマウント）。1行1レコード（JSON Lines）で、`received_at`・`ip`・`data` を持ちます。5MB を超えると `replay_diag.jsonl.1` へ世代交代し、最大約10MBです。文字列は300文字、リスト・辞書は200要素、ネストは5階層に切り詰めます。書き込み先は固定で、クライアントはパスを指定できません。既存のテレメトリの受信・記録・配信には触れません。

**主な `ev`（イベント種別）:** `env`（ブラウザ・CPU・画面）、`replay_start`／`replay_end`、`change`（一時停止・倍速・再生種類などの変化）、`sample`（1秒ごと。`ratio`＝再生位置の進み÷実時間、`fps`、`lagMax`（タイマーの最大の遅れ ms）、`longTasks`、`clockSkew`、`dispSpeed`／`dataSpeed` など）。

### データフィールド詳細

#### 基本データ (Packet A: 296 bytes)

| フィールド | 型 | オフセット | 説明 |
|-----------|------|-----------|------|
| `speed_ms` | float | 0x4C | 速度 (m/s) |
| `speed_kmh` | float | 計算値 | 速度 (km/h) = speed_ms * 3.6 |
| `rpm` | float | 0x3C | エンジン回転数 |
| `max_rpm` | uint16 | 0x8A | RPMアラート上限 (レブリミッター警告) |
| `rpm_alert_min` | uint16 | 0x88 | RPMアラート下限 (シフトインジケーター開始) |
| `gear` | byte | 0x90 (下位4bit) | ギア位置 (0=R, 1-8) |
| `suggested_gear` | byte | 0x90 (上位4bit) | 推奨ギア (0xF=なし) |
| `throttle` | byte | 0x91 | スロットル生値 (0-255) |
| `throttle_pct` | float | 計算値 | スロットル% (0-100) |
| `brake` | byte | 0x92 | ブレーキ生値 (0-255) |
| `brake_pct` | float | 計算値 | ブレーキ% (0-100) |
| `clutch` | float | 0xF4 | クラッチペダル (0.0-1.0) |
| `clutch_engagement` | float | 0xF8 | クラッチ接続度 (0.0-1.0) |
| `clutch_gearbox_rpm` | float | 0xFC | クラッチ後RPM |
| `tyre_temp` | float[4] | 0x60-0x6C | タイヤ温度 [FL,FR,RL,RR] (degC) |
| `road_plane_x/y/z` | float | 0x94-0x9C | 路面法線ベクトル |
| `road_plane_distance` | float | 0xA0 | 路面からの距離 |
| `wheel_rps` | float[4] | 0xA4-0xB0 | ホイール回転速度 [FL,FR,RL,RR] (rad/s) |
| `tyre_radius` | float[4] | 0xB4-0xC0 | タイヤ半径 [FL,FR,RL,RR] (m) |
| `susp_height` | float[4] | 0xC4-0xD0 | サスペンション高さ [FL,FR,RL,RR] |
| `position_x/y/z` | float | 0x04-0x0C | ワールド座標 (m) |
| `velocity_x/y/z` | float | 0x10-0x18 | 速度ベクトル (m/s) |
| `rotation_pitch/yaw/roll` | float | 0x1C-0x24 | 真のオイラー角 (rad)。パケット生値は単位クォータニオン (x,y,z,w=0x28) で、decoder が変換して送出（pitch 正=機首上げ / yaw=世界ヘディング ±π・0=北 / roll 正=右ロール） |
| `orientation` | float | 0x28 | クォータニオン w 成分 = cos(θ/2)（1.0=北, 0.0=南）。方角表示には `rotation_yaw` を使用 |
| `angular_velocity_x/y/z` | float | 0x2C-0x34 | 角速度 (rad/s) |
| `body_height` | float | 0x38 | 車体高さ |
| `car_max_speed` | uint16 | 0x8C | 車両最高速度 (km/h) |
| `oil_pressure` | float | 0x54 | 油圧 (bar) |
| `current_fuel` | float | 0x44 | 燃料残量 (L) |
| `fuel_capacity` | float | 0x48 | 燃料タンク容量 (L) |
| `boost` | float | 0x50 | ブースト圧 (raw値 - 1.0) |
| `transmission_max_speed` | float | 0x100 | トランスミッション最高速度ギア比 |
| `gear_ratios` | float[8] | 0x104-0x120 | ギア比 [1st-8th] (0=未使用) |
| `package_id` | int32 | 0x70 | パッケージID (重複検出用) |
| `lap_count` | int16 | 0x74 | 現在のラップ数 |
| `total_laps` | int16 | 0x76 | 総ラップ数 |
| `best_laptime` | int32 | 0x78 | ベストラップタイム (ms, -1=未設定) |
| `last_laptime` | int32 | 0x7C | 前回ラップタイム (ms, -1=未設定) |
| `current_laptime` | int32 | 0x80 | 現在ラップ経過時間 (ms) |
| `pre_race_position` | int16 | 0x84 | スタート順位 (レース前のみ、開始後null) |
| `num_cars_pre_race` | int16 | 0x86 | レース前参加台数 (開始後null) |
| `flags` | uint16 | 0x8E | フラグビットマスク (下記参照) |
| `car_id` | int32 | 0x124 | 車種ID |

#### 拡張データ (Packet B: 316 bytes, ハートビート `B`)

| フィールド | 型 | オフセット | 説明 |
|-----------|------|-----------|------|
| `wheel_rotation` | float | 0x128 | ステアリング回転角 (rad) |
| `body_accel_sway` | float | 0x130 | 横方向加速度 (m/s²) |
| `body_accel_heave` | float | 0x134 | 上下方向加速度 (m/s²) |
| `body_accel_surge` | float | 0x138 | 前後方向加速度 (m/s²) |

#### 拡張データ (Packet ~: 344 bytes, ハートビート `~`)

| フィールド | 型 | オフセット | 説明 |
|-----------|------|-----------|------|
| `throttle_filtered_pct` | float（生バイト値をPEDAL_PCT_DIVISORで除算した計算値） | 0x13C | TCS補正後スロットル% |
| `brake_filtered_pct` | float（生バイト値をPEDAL_PCT_DIVISORで除算した計算値） | 0x13D | ABS補正後ブレーキ% |
| `torque_vector` | float[4] | 0x140-0x14C | トルクベクタリング |
| `energy_recovery` | float | 0x150 | 回生エネルギー (EV/ハイブリッド) |

#### サーバー側計算フィールド

| フィールド | 型 | 説明 |
|-----------|------|------|
| `accel_g` | float | 加速G (速度差分から計算) |
| `accel_decel` | float | 減速G (速度差分から計算) |
| `fuel_per_lap` | float | 1周あたりの燃料消費量 (L) |
| `fuel_laps_remaining` | float | 残り周回数 (燃料ベース) |
| `fuel_consumed` | float | 直近更新時の燃料消費量 (L、給油検出時は0にリセット) |
| `laps_since_refuel` | int | 最後の給油からの経過ラップ数 |
| `course` | object | コース推定結果 |
| `timestamp` | string | ISO 8601形式の受信時刻（UDP の受信コールバックで付ける。#602）。`/api/laps/{file}` の応答では、保存中に止まって詰まった区間を本来の間隔で並べ直した値（`lapstore.repace_timestamps`） |

#### フラグビットマスク (0x8E)

| ビット | マスク | フラグ名 | 説明 |
|-------|--------|---------|------|
| 0 | 0x0001 | car_on_track | 車がトラック上にいる |
| 1 | 0x0002 | paused | 一時停止中 |
| 2 | 0x0004 | loading | ロード中 |
| 3 | 0x0008 | in_gear | ギアが入っている |
| 4 | 0x0010 | has_turbo | ターボ搭載車 |
| 5 | 0x0020 | rev_limiter | レブリミッター作動中 |
| 6 | 0x0040 | hand_brake | ハンドブレーキ作動中 |
| 7 | 0x0080 | lights | ヘッドライト点灯 |
| 8 | 0x0100 | high_beams | ハイビーム |
| 9 | 0x0200 | low_beams | ロービーム |
| 10 | 0x0400 | asm_active | ASM作動中 |
| 11 | 0x0800 | tcs_active | TCS作動中 |

#### 注意事項

- **セクタータイム**: GT7のテレメトリパケットにセクター情報（S1/S2/S3）は含まれない。ラップタイムは `best_laptime` / `last_laptime` / `current_laptime` のみ。ダッシュボードの S1/S2/S3 は、同じコース×車種の過去の記録の走行距離を 3 等分した**仮想**の区間タイム（`sector-time.js`、#436 B4）で、GT7 公式のセクターとは一致しない。
- **タイヤ空気圧**: GT7のテレメトリパケットにタイヤ空気圧データは存在しない。オフセット0x94は路面法線ベクトル。
- **レース順位**: パケットにリアルタイムのレース順位は含まれない。0x84はレース前のスタート順位のみで、レース開始後はnull(JSON)になる。
- **水温・油温**: 常に固定値（水温≈85, 油温≈110）のため表示から除外。
- **ギア比**: 8速を超えるギアを持つ車両ではcar_id (0x124) が上書きされる可能性がある。

## PythonモジュールAPI

### GT7TelemetryClientクラス

**ファイル:** `telemetry.py`

GT7からのUDP通信を非同期で管理するクラスです（`asyncio.DatagramProtocol` ベース）。

**コンストラクタ:**
```python
def __init__(self, ip: str, send_port: int = 33739,
             receive_port: int = 33740, heartbeat_interval: int = 10,
             heartbeat_type: bytes = b'~')
```

**引数:**
- `ip`: PS5のIPアドレス
- `send_port`: 送信ポート (デフォルト: 33739)
- `receive_port`: 受信ポート (デフォルト: 33740)
- `heartbeat_interval`: ハートビート間隔 (秒)。間隔制御は呼び出し側（`_heartbeat_loop`）が担う
- `heartbeat_type`: ハートビートタイプ (`b'A'`, `b'B'`, `b'~'`)
  - `b'A'`: 基本パケット (296 bytes)
  - `b'B'`: 拡張パケット (316 bytes) - ステアリング・車体加速度追加
  - `b'~'`: 全フィールドパケット (344 bytes) - フィルタ入力・トルクベクタリング・回生追加

**メソッド（非同期 API）:**

| メソッド | 説明 | 戻り値 |
|---------|------|--------|
| `async connect()` | UDP エンドポイントを作成し受信開始（`__init__` ではなくループ上で呼ぶ） | None |
| `async send_heartbeat()` | PS5にハートビートを1つ送信（間隔制御なし・呼ばれるたびに送信） | None |
| `async receive()` | パケット到着まで待機し1件受信（`CancelledError` は re-raise） | bytes or None |
| `close()` | トランスポートを閉じる | None |

> 受信キューは `asyncio.Queue`（上限256件）。溢れ時は古いパケットから破棄し、60秒に1回・累積ドロップ数を警告ログ出力。

### GT7Decoderクラス

**ファイル:** `decoder.py`

GT7テレメトリパケットの復号と解析を行うクラスです。

**コンストラクタ:**
```python
def __init__(self, heartbeat_type: bytes = b'~')
```

**引数:**
- `heartbeat_type`: ハートビートタイプ（復号用XOR値の初期値の決定に使用）

**ハートビートタイプとXOR値:**

| タイプ | XOR値 | パケットサイズ |
|-------|-------|--------------|
| `b'A'` | 0xDEADBEAF | 296 bytes |
| `b'B'` | 0xDEADBEEF | 316 bytes |
| `b'~'` | 0x55FABB4F | 344 bytes |

復号時にマジックナンバー検証が失敗した場合、他のXOR値へ自動フォールバックする。

> 注: `_try_decrypt` 内で `from Crypto.Cipher import Salsa20` を遅延 import する。これにより Crypto 未導入環境でも `import decoder` が成功し、`CourseEstimator` 単体のテストが可能。

**メソッド:**

| メソッド | 説明 | 戻り値 |
|---------|------|--------|
| `decrypt(data: bytes)` | Salsa20でパケットを復号 | bytes (復号失敗時は空) |
| `parse(decrypted_data: bytes)` | 復号データを解析 | dict or None |

**使用例（非同期）:**
```python
import asyncio
from telemetry import GT7TelemetryClient
from decoder import GT7Decoder

async def main():
    client = GT7TelemetryClient("192.168.1.10")
    decoder = GT7Decoder()
    await client.connect()
    await client.send_heartbeat()
    raw_data = await client.receive()
    if raw_data:
        decrypted = decoder.decrypt(raw_data)
        if decrypted:
            parsed = decoder.parse(decrypted)
            print(f"Speed: {parsed['speed_kmh']:.1f} km/h")
            print(f"Gear: {parsed['gear']}, Ratios: {parsed['gear_ratios']}")
            print(f"Course: {parsed['course']['name']}")
    client.close()

asyncio.run(main())
```

### CourseEstimatorクラス

> サーバーはこのクラスを使っていません（2026-12-23〜。コースは `lapindex.py` が走行軌跡で判定します）。

**ファイル:** `decoder.py`

位置座標からコースを推定するクラスです。

**メソッド:**

| メソッド | 説明 | 戻り値 |
|---------|------|--------|
| `estimate_course(x, z)` | 座標からコースを推定 | dict |
| `update_database_from_data(data_points, course_id, course_name)` | データからコース情報を更新 | None |
| `save_database(db_file)` | コースデータベースを保存 | None |

## パケット復号仕様

GT7のテレメトリパケットはSalsa20で暗号化されています。

**暗号化キー:** `Simulator Interface Packet GT7 ver 0.0` (先頭32バイトを使用)

**IV生成方法:**
```python
# Seed IV is at offset 0x40
oiv = data[0x40:0x44]
iv1 = int.from_bytes(oiv, byteorder='little')
# XOR値はハートビートタイプにより異なる
iv2 = iv1 ^ xor_value  # A: 0xDEADBEAF, B: 0xDEADBEEF, ~: 0x55FABB4F
iv = iv2.to_bytes(4, 'little') + iv1.to_bytes(4, 'little')
```

**マジックナンバー:** `0x47375330` ("G7S0", リトルエンディアン)

## 設定ファイル

### config.json

```json
{
    "ps5_ip": "192.168.1.10",
    "send_port": 33739,
    "receive_port": 33740,
    "http_port": 8080,
    "heartbeat_interval": 10,
    "ssl_cert": "ssl/server-cert.pem",
    "ssl_key": "ssl/server-key.pem",
    "recording_enabled": true,
    "recording_gzip": true,
    "recording_off_track": false,
    "telemetry_accept_any_source": false,
    "data_retention": {
        "enabled": true,
        "max_total_gb": 20,
        "max_age_days": 180,
        "keep_best_laps": 3,
        "trash_days": 14
    }
}
```

- `recording_enabled`: `false` にすると受信・ライブ表示は継続したまま `gt7data/` へのファイル保存のみ停止する（反映には再ビルドが必要）。
- `recording_gzip`: 既定 `true`。記録を `.json.gz` で保存する。`recording_off_track`: 既定 `false`。`true` にするとリプレイ等も記録する（どちらも反映には再ビルドが必要）。
- `data_retention.keep_best_laps`: 車種×レイアウトごとに、速い順で自動削除から守る本数（既定 3、0 で無効）。
- `telemetry_accept_any_source`: 既定 `false`。`false` のとき `ps5_ip` 以外の送信元からの UDP は受け付けない（#641。拒否は 1 分に 1 回 `Telemetry from unexpected source ... rejected` と記録）。別のホストから記録を流し込むときだけ `true` にする（反映には再ビルドが必要）。
- `data_retention`: `scripts/gt7data_rotate.py` の保存ポリシー設定。ソースコードの既定値は安全側の `enabled: false`（`--apply` を拒否）だが、上記は**本ツールの現在の運用設定値**（`enabled: true`。cronで週1回自動実行中）。詳細は [README の「記録データの保存ポリシー」](../README.md#記録データの保存ポリシーローテーション)を参照。

**環境変数による設定上書き**（環境変数優先・config.jsonフォールバック）:

| 環境変数 | 説明 |
|---------|------|
| `PS5_IP` | PS5のIPアドレス |
| `SEND_PORT` | 送信ポート（デフォルト33739） |
| `RECEIVE_PORT` | 受信ポート（デフォルト33740） |
| `HTTP_PORT` | HTTP/WebSocketポート（デフォルト8080） |
| `HEARTBEAT_INTERVAL` | ハートビート間隔秒（デフォルト10） |

> SSL証明書パス（`ssl_cert` / `ssl_key`）は config.json のみで設定。証明書が未配置の場合は平文 HTTP にフォールバック。

## 参考資料

パケット構造の解析は以下のプロジェクトを参考にしています:
- [Nenkai/PDTools](https://github.com/Nenkai/PDTools) - オリジナルのリバースエンジニアリング
- [granturismo PyPI package](https://pypi.org/project/granturismo/) - Python実装
- [snipem/gt7dashboard](https://github.com/snipem/gt7dashboard) - ダッシュボード実装

---

**最終更新**: 2026-10-15
