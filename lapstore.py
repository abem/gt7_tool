#!/usr/bin/env python3
"""ラップファイル・予測特徴量の共有定義(#574)。

main.py(推論API)とtrain_laptime_model.py(オフライン学習パイプライン)の双方が
同じ定義を参照するための、標準ライブラリのみに依存する軽量モジュール。

#560(train/serve mismatch)の再発防止: PREDICT_FEATURE_COLUMNS(main.py側の手書き
コピー)がFEATURE_COLUMNS(train_laptime_model.py)と食い違う余地を無くすため、
列の並びと名前はここで単一定義し、両モジュールはここからimportする。

main.pyはこのモジュール経由でpandas/sklearn/joblib等の重い依存をimportしないこと
(main.pyの起動コストに影響するため)。このファイル自身がstdlibのみに依存することは
tests/test_lapstore.pyのサブプロセス検証で保証する。
"""

import gzip
import json
import re
from datetime import datetime

# save_lap_to_file(main.py)の命名形式に完全一致するファイルのみを対象にする
# (許可リスト方式: パス区切り・別拡張子・BU等の変則名は正規表現の時点で排除)。
# main.py/train_laptime_model.pyの双方で同一のregexオブジェクトを共有する(#574)。
LAP_FILE_RE = re.compile(
    r'^(\d{4})-(\d{2})-(\d{2})_(\d{2})_(\d{2})_(\d{2})_CAR-(\d+)_Lap-(\d+)\.json(?:\.gz)?$'
)


def lap_stem(name):
    """記録のファイル名から .json / .json.gz を除いたもの(圧縮しても変わらない、記録の識別子)。"""
    return re.sub(r'\.json(?:\.gz)?$', '', name)


def open_lap(path):
    """記録をテキストで開く(.json.gz は展開しながら)。"""
    if path.endswith('.gz'):
        return gzip.open(path, 'rt', encoding='utf-8')
    return open(path, 'r', encoding='utf-8')


def read_lap(path):
    """記録の全サンプル。配列でなければ ValueError。壊れた gzip も ValueError にする。"""
    try:
        with open_lap(path) as f:
            data = json.load(f)
    except (EOFError, gzip.BadGzipFile) as e:
        raise ValueError(f"broken gzip: {e}") from e
    if not isinstance(data, list):
        raise ValueError("lap file is not a sample array")
    return data


# ラップタイム予測の特徴量列(train_laptime_model.pyの学習時の列順 = main.pyの
# 推論時の列順)。この並びがモデルの入力列順そのものであり、食い違うと#560と同種の
# train/serve mismatchになる。両モジュールはこのタプルをそのまま使う(手書きコピー禁止)。
FEATURE_COLUMNS = (
    "progress_fraction", "avg_speed_kmh", "max_speed_kmh",
    "avg_throttle_pct", "avg_brake_pct", "avg_tyre_temp",
)

# /api/predict/laptime のクエリパラメータ名(FEATURE_COLUMNSの各列に対応)。
# progress_fractionだけクエリ名が"progress"(フロントエンドのlaptime-predict.jsと
# 既存の互換のため)で、他は列名とクエリ名が同一。
FEATURE_QUERY_PARAMS = {
    "progress_fraction": "progress",
    "avg_speed_kmh": "avg_speed_kmh",
    "max_speed_kmh": "max_speed_kmh",
    "avg_throttle_pct": "avg_throttle_pct",
    "avg_brake_pct": "avg_brake_pct",
    "avg_tyre_temp": "avg_tyre_temp",
}


class PaceModel:
    """ラップタイム予測の単純な基準: ここまでに掛かった時間 + いつもの残り時間。

    経過時間は特徴量から戻せる(平均速度は時間平均なので、経過時間 ∝ 進行度 / 平均速度)。学習では、
    進行度ごとの「経過時間の指標」の中央値と、ラップタイムの中央値だけを覚える。
    scikit-learn の部品と同じ fit / predict / get_params を持ち、joblib で保存できる。
    """

    def __init__(self):
        self.median_ = None
        self.usual_ = []        # [(進行度, その地点での経過時間の指標の中央値)]

    def get_params(self, deep=True):
        return {}

    def set_params(self, **params):
        return self

    @staticmethod
    def _index(row):
        return float(row[0]) / max(float(row[1]), 1.0)     # 進行度 / 平均速度

    def fit(self, X, y):
        self.median_ = _median([float(v) for v in y])
        groups = {}
        for row in X:
            groups.setdefault(round(float(row[0]), 4), []).append(self._index(row))
        self.usual_ = [(p, _median(g)) for p, g in sorted(groups.items())]
        return self

    def predict(self, X):
        return [self._one(row) for row in X]

    def _one(self, row):
        p = min(1.0, max(0.0, float(row[0])))
        # いつもの経過時間の指標(進行度 0 で 0。学習した進行度の間は直線、最後より先は比例)
        usual, prev = None, (0.0, 0.0)
        for q, idx in self.usual_:
            if p <= q:
                usual = prev[1] + (idx - prev[1]) * (p - prev[0]) / (q - prev[0])
                break
            prev = (q, idx)
        if usual is None:
            usual = prev[1] * p / prev[0]
        if usual <= 0:
            return self.median_
        # 経過時間の差 = (指標の比 − 1) × いつもの経過時間。いつもの経過時間 ≒ 進行度 × 中央値
        return self.median_ + (self._index(row) / usual - 1.0) * p * self.median_


# ---------------------------------------------------------------- 受信時刻の並べ直し(#602)

def _median(values):
    a = sorted(values)
    n = len(a)
    return a[n // 2] if n % 2 else (a[n // 2 - 1] + a[n // 2]) / 2.0


PACE_MIN_SAMPLES = 10     # 本来の間隔(中央値)を決めるのに要る、正の差の個数
PACE_MIN_SPACING = 0.95   # 隣り合うサンプルの間隔の下限(本来の間隔に対する割合。受信の揺らぎは許す)


def repace_timestamps(ts, gap_s):
    """記録の受信時刻(絶対秒。無いものは None)の、詰まった区間を本来の間隔で並べ直す(#602)。

    サーバーは受信時刻を付ける。保存などで一時的に止まった直後は、たまったパケットが
    ほぼ同じ時刻で記録される(ラップの先頭で 1〜3.5 秒ぶん)。そのままだと、再生がその区間だけ
    数倍速になり、ラップ時間の近似も短くなる。
    受信時刻は「遅れる」ことはあっても「早まる」ことはない。そこで末尾(止まりが終わった、最も
    信用できる時刻)から前へ向かい、各サンプルを「次のサンプルより本来の間隔(正の差の中央値 ×
    PACE_MIN_SPACING)以上前」まで戻す。詰まっていない所は変わらず、詰まった塊は本来の間隔で
    前へ広がる(途中の短い止まりは、その前の空きへ収まる)。
    間引く前の全サンプル(60Hz)で行うこと(間引いた後では塊の大きさが分からない)。
    @return 並べ直した絶対秒の一覧(無いものは None のまま)。
    """
    n = len(ts)
    valid = [i for i in range(n) if ts[i] is not None]
    dts = []
    for k in range(1, len(valid)):
        dt = ts[valid[k]] - ts[valid[k - 1]]
        if 0 < dt < gap_s:
            dts.append(dt)
    adj = list(ts)
    if len(dts) < PACE_MIN_SAMPLES:
        return adj
    min_dt = _median(dts) * PACE_MIN_SPACING
    for k in range(len(valid) - 2, -1, -1):
        i, nxt = valid[k], valid[k + 1]
        if adj[nxt] - adj[i] >= gap_s:
            continue                       # 記録の中断はそのまま
        limit = adj[nxt] - min_dt
        if adj[i] > limit:
            adj[i] = limit
    return adj


def pace_timestamps(ts, gap_s):
    """repace_timestamps のうえで、各サンプルの経過秒を作る。

    差が gap_s 以上は記録の中断とみなし、経過秒に加えない(その位置を gaps に入れる)。
    @return (t, gaps): t[i] は経過秒(受信時刻の無いサンプルは直前の値)。
    """
    adj = repace_timestamps(ts, gap_s)
    t = [0.0] * len(ts)
    gaps = []
    clock = 0.0
    prev_adj = None
    for i, a in enumerate(adj):
        if a is not None:
            if prev_adj is not None:
                dt = a - prev_adj
                if dt >= gap_s:
                    gaps.append(i)
                elif dt > 0:
                    clock += dt
            prev_adj = a
        t[i] = clock
    return t, gaps


# 受信時刻差がこれ以上のサンプル間は「記録の中断」(メニュー放置・一時停止等)とみなし、所要時間に
# 入れない。実測: 83,926 秒の単一ギャップがある記録で、除いた値(268.9s)がサンプル数/60Hz(270s)と一致。
LAP_DURATION_GAP_S = 2.0


def lap_duration_ms(data):
    """ラップ所要時間の近似(ms)。詰まった受信時刻を並べ直した(#602)うえで、中断を除いて足す。"""
    ts = []
    for s in data:
        raw = s.get("timestamp") if isinstance(s, dict) else None
        try:
            ts.append(datetime.fromisoformat(raw).timestamp() if isinstance(raw, str) and raw else None)
        except ValueError:
            ts.append(None)
    t, _gaps = pace_timestamps(ts, LAP_DURATION_GAP_S)
    return round(t[-1] * 1000) if t and t[-1] > 0 else None


# ---------------------------------------------------------------- 運転支援の作動(#628)
AID_TCS = 1
AID_ASM = 2
AID_ABS = 4
ABS_FILTER_DIFF_PCT = 3.0        # ペダル値より ABS 補正後の制動がこれ以上弱い[%]
ABS_SLIP_MIN = 0.05              # 制動中の車輪のスリップ(1 − 車輪速/車速)がこれ以上
ABS_MIN_SPEED_MS = 10 / 3.6      # この車速未満ではスリップを見ない


def aid_bits(s):
    """1 サンプルの運転支援の作動をビットで返す(TCS=1 / ASM=2 / ABS=4)。

    TCS / ASM はパケットの旗。ABS は旗が無いため推定(driving-aids.js と同じ規則):
    制動中に、ペダル値より ABS 補正後の制動が ABS_FILTER_DIFF_PCT 以上弱い、または
    車輪のスリップが ABS_SLIP_MIN 以上。/api/laps/{file} の仮想フィールド `aids` に使う。
    """
    bits = 0
    flags = s.get("flags")
    if isinstance(flags, dict):
        if flags.get("tcs_active"):
            bits |= AID_TCS
        if flags.get("asm_active"):
            bits |= AID_ASM
    brake = s.get("brake_pct") or 0
    if brake > 0:
        filtered = s.get("brake_filtered_pct")
        if isinstance(filtered, (int, float)) and brake - filtered >= ABS_FILTER_DIFF_PCT:
            bits |= AID_ABS
        else:
            v = s.get("speed_ms")
            if v is None:
                v = (s.get("speed_kmh") or 0) / 3.6
            rps = s.get("wheel_rps")
            rad = s.get("tyre_radius")
            if v >= ABS_MIN_SPEED_MS and isinstance(rps, list) and isinstance(rad, list) \
                    and len(rps) >= 4 and len(rad) >= 4:
                for i in range(4):
                    wheel = abs(rps[i] or 0) * (rad[i] or 0)
                    if 1 - wheel / v >= ABS_SLIP_MIN:
                        bits |= AID_ABS
                        break
    return bits
