#!/usr/bin/env python3
"""ラップタイム予測MLパイプライン(#434 P5 Stage1)。

コース×車種(course.id × car_id)の組み合わせごとに、ラップ進行度の複数チェックポイント
(25/50/75%時点)における走行特徴量から、最終ラップタイム(last_laptime)を予測する回帰
モデルを学習・検証する。

#560 の是正: 学習データは、同じコース×車種の中央値から走行距離・ラップタイムが外れる記録
(途中で切れた記録・複数周回を含む記録)を除き、検証は「古い周回で学習し、最も新しい周回で
評価する」時系列の分割で行う(ランダム分割では、記録の入れ替わりで分布が変わったモデルが
高精度に見えてしまうため)。品質ゲートはこの時系列の評価で判定する。

このスクリプトはgt7data/(既存の実測ラップデータ)を読み取り専用で走査するだけで、
ライブ受信経路(decoder.py/telemetry.py/main.pyのtelemetry_background_task/
broadcast_to_clients/broadcast_consumer_task)には一切触れない、独立実行のオフライン
学習パイプラインである(#434 P5指示書の大原則)。

使い方:
    python3 train_laptime_model.py [--log-dir gt7data] [--model-dir models]
                                    [--min-group-size 10] [--summary-out <path>]

出力:
    models/<course_id>__<car_id>.joblib  … 学習済みモデル(コース×車種別、gt7dataとは
                                            物理分離。.gitignoreでGit管理対象外)
    標準出力・戻り値としてのサマリ辞書(件数・MAE/RMSE・使用アルゴリズム等)
"""

import argparse
import json
import math
import os
from collections import defaultdict
from datetime import datetime, timezone

import joblib
import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.ensemble import RandomForestRegressor
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, mean_squared_error
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

import lapindex
from lapstore import LAP_FILE_RE, FEATURE_COLUMNS, PaceModel, lap_stem, read_lap

# review-view.js/telemetry-analysis.js/replay-mode.jsと同じ閾値(precedent踏襲)。
# 1フレーム弦長がこれ超は瞬間移動(pit/respawn)とみなし距離加算をスキップする。
DISCONTINUITY_M = 120

# ラップタイム(last_laptime、ms)の妥当性範囲。実データ調査(#434 P5予備調査時)で
# 868,933サンプル(通常ラップの100倍超)の異常ファイルを確認済みのため、
# 明らかに非現実的な値を持つラップはラベルとして採用しない。
MIN_LAPTIME_MS = 5_000
MAX_LAPTIME_MS = 1_800_000

# ラップ進行度チェックポイント。各ラップから複数の学習サンプルを生成する
# (Stage2のライブ推論=走行中の逐次予測を模した設計。予備調査(a)で提案した方式)。
CHECKPOINT_FRACTIONS = (0.25, 0.5, 0.75)

# FEATURE_COLUMNS: lapstore.pyからimport(main.pyの推論側と列順を共有、#574)。

# 品質ゲート閾値(#434 P5 Stage2、采指示2026-08-02厳守): MAE%がこの値を超えるグループは
# ライブ推論API(main.py: api_predict_laptime_handler)から一切提供しない(中間帯の個別許容なし)。
QUALITY_GATE_MAE_PCT = 3.0

GATED_GROUPS_FILENAME = "gated_groups.json"

# 学習データの整合(#560)。同じコース×車種の単独周回は、走行距離・ラップタイムがほぼ揃う。
# 途中で切れた記録や複数周回を含む記録(Lap-1等)は、目標値(最後の1周のタイム)と、特徴量の
# 進行度(ファイル全体の距離に対する割合)が対応しないため、グループの中央値から外れるものを除く。
GROUP_DIST_TOLERANCE = 0.10       # 走行距離が中央値から±10%超なら除外
GROUP_LAPTIME_TOLERANCE = 0.30    # ラップタイムが中央値から±30%超なら除外
# 時系列の検証(#560): 最も新しい周回を検証に、それより古い周回を学習に使う。
TEST_LAP_FRACTION = 0.2
MIN_TEST_LAPS = 3
MIN_TRAIN_LAPS = 5


def _write_gated_groups(model_dir, group_results):
    """品質ゲート(MAE<=QUALITY_GATE_MAE_PCT)を満たすグループのみを抽出し、
    ライブ推論API(main.py)が参照する許可リストファイル(gated_groups.json)へ書き出す
    (#434 P5 Stage2)。閾値判定はこの1箇所に一元化し、main.py側では再判定しない。
    """
    gated = {}
    for key, result in group_results.items():
        if "error" in result:
            continue
        # 境界値バグ是正(#434 P5是正、査sa指摘2026-08-02): result["mae_pct"]は表示用に
        # round()済みのため、3.001〜3.005%等がround()で3.00%となり閾値を誤通過し得る。
        # round()は表示専用に限定し、判定は生のmae_ms/mean_laptime_ms比で行う。
        mae_pct_raw = result["mae_ms"] / result["mean_laptime_ms"] * 100
        if mae_pct_raw <= QUALITY_GATE_MAE_PCT:
            gated[key] = {
                "course_id": result["course_id"],
                "car_id": result["car_id"],
                "model_path": result["model_path"],
                "mae_ms": result["mae_ms"],
                "mae_pct": result["mae_pct"],  # 表示用(丸め済み)。判定はmae_pct_rawで実施済み
                "n_laps": result["n_laps"],
                "algorithm": result["algorithm"],
                # #560: 推論API(main.py)の妥当性チェックと、モデルの世代の把握に使う
                "median_laptime_ms": result["median_laptime_ms"],
                "median_distance_m": result["median_distance_m"],
                "n_test_laps": result["n_test_laps"],
                "validation": "time_holdout",
                "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
    path = os.path.join(model_dir, GATED_GROUPS_FILENAME)
    with open(path, "w") as f:
        json.dump(gated, f, indent=2, ensure_ascii=False)
    return gated


def _iter_lap_files(log_dir):
    for fn in sorted(os.listdir(log_dir)):
        if LAP_FILE_RE.match(fn):
            yield fn, os.path.join(log_dir, fn)


def _cumulative_distance(samples):
    """position_x/position_zの前フレーム差分から累積距離(m)を計算する。

    DISCONTINUITY_M超のフレームは瞬間移動(pit/respawn)とみなし距離加算をスキップする
    (review-view.js等と同じ方針)。位置情報が欠損するサンプルは直前の累積値を維持する。
    """
    dist = []
    total = 0.0
    prev = None
    for s in samples:
        x = s.get("position_x")
        z = s.get("position_z")
        if x is None or z is None:
            dist.append(total)
            continue
        if prev is not None:
            dx = x - prev[0]
            dz = z - prev[1]
            chord = (dx * dx + dz * dz) ** 0.5
            if chord <= DISCONTINUITY_M:
                total += chord
        prev = (x, z)
        dist.append(total)
    return dist


def _extract_checkpoint_rows(file_id, samples, course_id, car_id, last_laptime):
    """1ラップから、進行度チェックポイントごとの特徴量行を生成する。"""
    if len(samples) < 10:
        return []
    cum_dist = _cumulative_distance(samples)
    total_dist = cum_dist[-1] if cum_dist else 0.0
    if total_dist <= 0:
        return []

    rows = []
    for frac in CHECKPOINT_FRACTIONS:
        target_dist = total_dist * frac
        idx = 0
        for i, d in enumerate(cum_dist):
            if d <= target_dist:
                idx = i
            else:
                break
        window = samples[:idx + 1]
        if len(window) < 5:
            continue

        speeds = [w.get("speed_kmh") or 0.0 for w in window]
        throttles = [w.get("throttle_pct") or 0.0 for w in window]
        brakes = [w.get("brake_pct") or 0.0 for w in window]
        tyre_temp_means = []
        for w in window:
            tt = w.get("tyre_temp")
            if isinstance(tt, list) and len(tt) == 4 and all(isinstance(v, (int, float)) for v in tt):
                tyre_temp_means.append(sum(tt) / 4)

        rows.append({
            "file": file_id,
            "course_id": course_id,
            "car_id": car_id,
            "progress_fraction": frac,
            "avg_speed_kmh": float(np.mean(speeds)),
            "max_speed_kmh": float(np.max(speeds)),
            "avg_throttle_pct": float(np.mean(throttles)),
            "avg_brake_pct": float(np.mean(brakes)),
            "avg_tyre_temp": float(np.mean(tyre_temp_means)) if tyre_temp_means else np.nan,
            "last_laptime": float(last_laptime),
            "total_dist_m": float(total_dist),
        })
    return rows


def build_dataset(log_dir):
    """gt7data/を走査し、特徴量DataFrameと除外件数の内訳を返す(読み取り専用)。"""
    rows = []
    skipped = defaultdict(int)
    total_files = 0
    # 重複stale-labelフィルタ(#434 P5是正、2026-08-02采判断): 同一(course_id, car_id)内で
    # last_laptimeが完全一致するファイル群は、ラップ境界と無関係な固定間隔保存(旧形式、
    # 2026-02-11〜13、30秒固定間隔・n_samples=1800固定)由来のstale値による重複ラベルの
    # 疑いがあるため、最初に出現した1件のみを採用する。_iter_lap_filesはファイル名
    # (=タイムスタンプ)昇順のため、最も古いファイルが採用される。
    seen_laptime_keys = set()

    # 索引があれば、走行軌跡で決めたレイアウトをコースとして使い、完全な 1 周だけを学習に使う。
    # 記録に書かれた旧来のコース名は開始位置だけで決めたもので、別のコースが同じ名前になっている
    index = lapindex.lap_rows(log_dir)

    for fn, path in _iter_lap_files(log_dir):
        total_files += 1
        row = index.get(lap_stem(fn))
        if index and not (row and row["course"] and row["complete"] and row["on_track"]):
            skipped["not_a_complete_lap"] += 1
            continue
        try:
            data = read_lap(path)
        except Exception:
            skipped["parse_error"] += 1
            continue
        if not isinstance(data, list) or len(data) < 10:
            skipped["too_short"] += 1
            continue

        first = data[0] if isinstance(data[0], dict) else {}
        last = data[-1] if isinstance(data[-1], dict) else {}

        course = first.get("course")
        course_id = course.get("id") if isinstance(course, dict) else None
        if row:
            course_id = row["course"]["id"]
        if not course_id or course_id == "unknown":
            skipped["unknown_course"] += 1
            continue

        car_id = first.get("car_id")
        if car_id is None:
            skipped["missing_car_id"] += 1
            continue

        llt = last.get("last_laptime")
        if not isinstance(llt, (int, float)) or not (MIN_LAPTIME_MS <= llt <= MAX_LAPTIME_MS):
            skipped["invalid_laptime"] += 1
            continue

        dedup_key = (course_id, car_id, llt)
        if dedup_key in seen_laptime_keys:
            skipped["duplicate_laptime"] += 1
            continue
        seen_laptime_keys.add(dedup_key)

        lap_rows = _extract_checkpoint_rows(fn, data, course_id, car_id, llt)
        if not lap_rows:
            skipped["feature_extraction_failed"] += 1
            continue
        rows.extend(lap_rows)

    df = pd.DataFrame(rows)
    if not df.empty and df["avg_tyre_temp"].isna().any():
        df["avg_tyre_temp"] = df["avg_tyre_temp"].fillna(df["avg_tyre_temp"].median())
    return df, dict(skipped), total_files


def filter_group_outliers(df_group):
    """同じコース×車種のラップのうち、走行距離・ラップタイムが中央値から大きく外れる記録を除く(#560)。

    途中で切れた記録・複数周回を含む記録は、目標値(最後の1周のタイム)と特徴量の進行度が
    対応しないため、学習・検証の双方から除外する。
    Returns: (絞り込み後のDataFrame, 除外内訳 {"distance": n, "laptime": n})
    """
    per_file = df_group.groupby("file").agg(
        dist=("total_dist_m", "first"), laptime=("last_laptime", "first")
    )
    dropped = {"distance": 0, "laptime": 0}
    if len(per_file) < 3:
        return df_group, dropped
    med_dist = float(per_file["dist"].median())
    med_lap = float(per_file["laptime"].median())
    keep = []
    for fn, row in per_file.iterrows():
        if med_dist > 0 and abs(row["dist"] - med_dist) / med_dist > GROUP_DIST_TOLERANCE:
            dropped["distance"] += 1
        elif med_lap > 0 and abs(row["laptime"] - med_lap) / med_lap > GROUP_LAPTIME_TOLERANCE:
            dropped["laptime"] += 1
        else:
            keep.append(fn)
    return df_group[df_group["file"].isin(keep)], dropped


def _time_ordered_split(df):
    """時系列の分割(#560): ファイル名(=記録時刻)の昇順で、最も新しい周回を検証に使う。

    検証は、学習に使った周回より後の周回だけで行う。ラップ数が足りなければ ValueError。
    """
    files = sorted(df["file"].unique())
    n_test = max(MIN_TEST_LAPS, int(math.ceil(len(files) * TEST_LAP_FRACTION)))
    if len(files) - n_test < MIN_TRAIN_LAPS:
        raise ValueError(
            f"not enough laps for a time-ordered split ({len(files)} laps, "
            f"need >= {MIN_TRAIN_LAPS + n_test})"
        )
    test_files = set(files[-n_test:])
    is_test = df["file"].isin(test_files)
    return df[~is_test], df[is_test]


def train_and_evaluate_group(df_group):
    """1つのコース×車種グループについて、Ridge/RandomForest/単純な基準(PaceModel)を比較し、
    MAEの最も小さいものを採用する。"""
    n_laps = df_group["file"].nunique()
    train_df, test_df = _time_ordered_split(df_group)

    X_train = train_df[list(FEATURE_COLUMNS)].values
    y_train = train_df["last_laptime"].values
    X_test = test_df[list(FEATURE_COLUMNS)].values
    y_test = test_df["last_laptime"].values

    candidates = {
        "ridge": Pipeline([("scale", StandardScaler()), ("model", Ridge(alpha=1.0))]),
        "random_forest": RandomForestRegressor(
            n_estimators=200, max_depth=4, min_samples_leaf=2, random_state=42
        ),
        # 基準: 「ここまでの時間 + いつもの残り時間」。これに勝てないモデルは使う意味が無い
        "pace": PaceModel(),
    }

    best = None
    for name, model in candidates.items():
        model.fit(X_train, y_train)
        pred = model.predict(X_test)
        mae = float(mean_absolute_error(y_test, pred))
        rmse = float(mean_squared_error(y_test, pred) ** 0.5)
        result = {"algorithm": name, "model": model, "mae_ms": mae, "rmse_ms": rmse}
        if best is None or mae < best["mae_ms"]:
            best = result

    # 評価に使った分割で選んだ方式を、全ラップ(学習+検証)で学習し直して保存する
    # (最新の周回の傾向も反映するため。評価値は上の時系列の検証のもの)
    final_model = clone(candidates[best["algorithm"]])
    final_model.fit(df_group[list(FEATURE_COLUMNS)].values, df_group["last_laptime"].values)

    per_file = df_group.groupby("file").agg(
        dist=("total_dist_m", "first"), laptime=("last_laptime", "first")
    )
    return {
        "n_laps": int(n_laps),
        "n_train_rows": int(len(train_df)),
        "n_test_rows": int(len(test_df)),
        "n_test_laps": int(test_df["file"].nunique()),
        "algorithm": best["algorithm"],
        "mae_ms": best["mae_ms"],
        "rmse_ms": best["rmse_ms"],
        # MAE%の分母は、検証に使った(最新の)周回のラップタイム平均
        "mean_laptime_ms": float(test_df["last_laptime"].mean()),
        "median_laptime_ms": float(per_file["laptime"].median()),
        "median_distance_m": float(per_file["dist"].median()),
        "_model": final_model,
    }


def run(log_dir, model_dir, min_group_size, summary_out=None):
    df, skipped, total_files = build_dataset(log_dir)
    os.makedirs(model_dir, exist_ok=True)

    if df.empty:
        return {
            "total_files_scanned": total_files, "skipped": skipped,
            "groups": {}, "note": "no usable data",
        }

    # #560: グループごとに、中央値から外れる記録(途中切れ・複数周回)を除いてから数える
    cleaned = []
    group_dropped = {}
    for (course_id, car_id), sub in df.groupby(["course_id", "car_id"]):
        kept, dropped = filter_group_outliers(sub)
        if kept.empty:
            # 中央値から外れる周回だけでグループが空になった場合も、要約から消えないよう記録する
            dropped = dict(dropped, all_dropped=True)
        if dropped["distance"] or dropped["laptime"]:
            group_dropped[f"{course_id}__{car_id}"] = dropped
        cleaned.append(kept)
    df = pd.concat(cleaned, ignore_index=True)

    group_sizes = df.groupby(["course_id", "car_id"])["file"].nunique()
    trainable_groups = group_sizes[group_sizes >= min_group_size].index.tolist()
    excluded_groups = group_sizes[group_sizes < min_group_size].to_dict()

    group_results = {}
    for course_id, car_id in trainable_groups:
        key = f"{course_id}__{car_id}"
        sub = df[(df["course_id"] == course_id) & (df["car_id"] == car_id)]
        try:
            result = train_and_evaluate_group(sub)
        except ValueError as e:
            # 時系列の分割(_time_ordered_split)が、ラップ数不足で成り立たない等
            group_results[key] = {"error": str(e)}
            continue
        model = result.pop("_model")
        model_path = os.path.join(model_dir, f"{key}.joblib")
        joblib.dump(model, model_path)
        result["model_path"] = model_path
        result["course_id"] = course_id
        result["car_id"] = car_id
        result["mae_pct"] = round(result["mae_ms"] / result["mean_laptime_ms"] * 100, 2)
        group_results[key] = result

    gated_groups = _write_gated_groups(model_dir, group_results)

    summary = {
        "total_files_scanned": total_files,
        "skipped": skipped,
        "min_group_size": min_group_size,
        "checkpoint_fractions": list(CHECKPOINT_FRACTIONS),
        "feature_columns": list(FEATURE_COLUMNS),
        "trained_groups": group_results,
        "excluded_groups_below_threshold": {
            f"{c}__{car}": n for (c, car), n in excluded_groups.items()
        },
        "quality_gate_mae_pct": QUALITY_GATE_MAE_PCT,
        "gated_groups_count": len(gated_groups),
        "group_outliers_dropped": group_dropped,
    }

    if summary_out:
        with open(summary_out, "w") as f:
            json.dump(summary, f, indent=2, ensure_ascii=False)

    return summary


def main():
    parser = argparse.ArgumentParser(description="GT7 ラップタイム予測MLパイプライン(#434 P5 Stage1)")
    parser.add_argument("--log-dir", default="gt7data")
    parser.add_argument("--model-dir", default="models")
    parser.add_argument("--min-group-size", type=int, default=10)
    parser.add_argument("--summary-out", default="models/training_summary.json")
    args = parser.parse_args()

    summary = run(args.log_dir, args.model_dir, args.min_group_size, args.summary_out)
    print(json.dumps(
        {k: v for k, v in summary.items()}, indent=2, ensure_ascii=False
    ))


if __name__ == "__main__":
    main()
