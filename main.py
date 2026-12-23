import asyncio
import csv
import gzip
import io
import json
import math
import os
import re
import ssl
import struct
import sys
import logging
import threading
import time
import aiohttp
import joblib
from datetime import datetime
from aiohttp import web
from yarl import URL
from telemetry import GT7TelemetryClient
import lapindex
from decoder import GT7Decoder
from lapstore import (LAP_DURATION_GAP_S, LAP_FILE_RE, FEATURE_COLUMNS, FEATURE_QUERY_PARAMS, aid_bits,
                      lap_stem, read_lap, repace_timestamps)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)


# ================================================================
#  再読み込みキャッシュ (#573)
#
#  毎リクエストのファイル再読み込み・モデル再ロードを避けるための小さなヘルパー群。
#  いずれも「ファイルの変更(mtime/size)を鍵に含める」方式で、再起動不要の自動更新を
#  実現する(再学習・記録の入れ替わり後も次回リクエストで新しい内容が使われる)。
# ================================================================

class _StatCache:
    """キー付きの値を少数件だけ保持するLRUキャッシュ(#573)。

    gated_groups.json・joblibモデルのように「毎回ファイルを開く必要はなく、
    (path, mtime_ns, size)等の“版”が変わった時だけ読み直せばよい」用途向け。
    get_or_load の外側(呼び出し元)で stat() を行い、変化していなければ loader
    (重いI/O)を呼ばずに既存値を返す。asyncio.to_thread から並行に呼ばれても
    安全(ロードはロック外で行い、格納のみロックで保護する。同時ロードが競合しても
    結果は同じ版の値なので安全側)。
    """

    def __init__(self, maxsize):
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._entries = {}   # key -> (version, value)
        self._order = []     # 古い順のkey一覧(LRU)

    def get_or_load(self, key, version, loader):
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None and cached[0] == version:
                self._touch(key)
                return cached[1]
        value = loader()
        with self._lock:
            self._entries[key] = (version, value)
            self._touch(key)
            while len(self._order) > self._maxsize:
                oldest = self._order.pop(0)
                self._entries.pop(oldest, None)
        return value

    def _touch(self, key):
        if key in self._order:
            self._order.remove(key)
        self._order.append(key)


class _ByteBoundedLRUCache:
    """合計バイト数で上限を切るLRUキャッシュ(#573、/api/laps/{file}の最終応答用)。

    単一エントリが max_entry_bytes を超える場合は保持しない(大型ラップの保持で
    メモリを圧迫しないため)。キーに版情報(mtime_ns/size等)を含めることで、
    ファイルが変わった場合は別キーとなり自然にミスする(古いエントリはLRUで
    いずれ追い出される)。
    """

    def __init__(self, total_bytes, max_entry_bytes):
        self._total_bytes = total_bytes
        self._max_entry_bytes = max_entry_bytes
        self._lock = threading.Lock()
        self._entries = {}   # key -> (size, value)
        self._order = []     # 古い順のkey一覧(LRU)
        self._bytes_used = 0

    def get(self, key):
        with self._lock:
            if key not in self._entries:
                return None
            self._touch(key)
            return self._entries[key][1]

    def put(self, key, value, size):
        if size > self._max_entry_bytes:
            return
        with self._lock:
            if key in self._entries:
                self._evict(key)
            self._entries[key] = (size, value)
            self._order.append(key)
            self._bytes_used += size
            while self._bytes_used > self._total_bytes and self._order:
                self._evict(self._order[0])

    def _touch(self, key):
        self._order.remove(key)
        self._order.append(key)

    def _evict(self, key):
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes_used -= entry[0]
        if key in self._order:
            self._order.remove(key)


# 物理計算・燃料計算で使う定数
KMH_TO_MS = 3.6
GRAVITY_MS2 = 9.81
MAX_ACCEL_G = 5.0
MIN_TIME_DELTA = 0.001
REFUEL_JUMP_FRACTION = 0.5

# ネットワーク/設定のデフォルト値
DEFAULT_SEND_PORT = 33739
DEFAULT_RECEIVE_PORT = 33740
DEFAULT_HTTP_PORT = 8080
DEFAULT_HEARTBEAT_INTERVAL = 10


def _int_env(name, default):
    """環境変数を整数で取得。未設定・空・非整数なら default を返す(後方互換)。"""
    value = os.getenv(name)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        logger.warning(f"Invalid integer for {name}={value!r}; using default {default}")
        return default


def load_config():
    """config.json を読み、環境変数があれば上書きする(env 優先・config.json フォールバック)。

    .env / docker-compose の環境変数で PS5_IP と各ポートを一元管理できる。
    env 未設定の項目は config.json(無ければ defaults)の値を使う。
    """
    defaults = {
        "ps5_ip": "192.168.1.100",
        "send_port": DEFAULT_SEND_PORT,
        "receive_port": DEFAULT_RECEIVE_PORT,
        "http_port": DEFAULT_HTTP_PORT,
        "heartbeat_interval": DEFAULT_HEARTBEAT_INTERVAL,
        "ssl_cert": "ssl/server-cert.pem",
        "ssl_key": "ssl/server-key.pem"
    }
    try:
        with open('config.json', 'r') as f:
            cfg = json.load(f)
    except FileNotFoundError:
        logger.warning("config.json not found, using defaults")
        cfg = defaults
    except json.JSONDecodeError as e:
        logger.error(f"Invalid JSON in config.json: {e}, using defaults")
        cfg = defaults

    if os.getenv("PS5_IP"):
        cfg["ps5_ip"] = os.getenv("PS5_IP")
    cfg["send_port"] = _int_env("SEND_PORT", cfg.get("send_port", DEFAULT_SEND_PORT))
    cfg["receive_port"] = _int_env("RECEIVE_PORT", cfg.get("receive_port", DEFAULT_RECEIVE_PORT))
    cfg["http_port"] = _int_env("HTTP_PORT", cfg.get("http_port", DEFAULT_HTTP_PORT))
    cfg["heartbeat_interval"] = _int_env("HEARTBEAT_INTERVAL", cfg.get("heartbeat_interval", DEFAULT_HEARTBEAT_INTERVAL))
    # 送信元フィルタの解除(#641)は JSON の真偽値だけを受け付ける。"false" のような文字列は
    # bool() で True になり、気づかないうちにフィルタが外れる(レビュー指摘)
    accept_any = cfg.get("telemetry_accept_any_source", False)
    if not isinstance(accept_any, bool):
        logger.warning(f"config telemetry_accept_any_source must be true/false, got {accept_any!r}; using false")
        accept_any = False
    cfg["telemetry_accept_any_source"] = accept_any
    return cfg


CONFIG = load_config()

# アプリケーション状態: 接続中のWebSocketクライアント一覧
websocket_clients = set()
# エンジニア端末(/ws?role=engineer)のソケット(#642)。driver_response はここにだけ送る
# (ダッシュボードに届くと、テレメトリとして処理されて解析状態がリセットされる)
engineer_clients = set()


def _cross_site_request(request):
    """ブラウザからの越境リクエストか(#642)。

    Origin のホスト:ポートが自分(Host)と違う、または Sec-Fetch-Site が cross-site なら True。
    ヘッダが無い(curl・スクリプト・同一オリジンの GET)は False。LAN のユーザーが開いた
    外部ページから /ws・/api/laps/import・/api/diag を叩かれるのを防ぐ。
    """
    if request.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
        return True
    origin = request.headers.get("Origin")
    if not origin:
        return False
    if origin == "null":
        return True
    try:
        o = URL(origin)
    except Exception:
        return True
    return (o.host, o.port) != (request.url.host, request.url.port)


def _log_path(request):
    """ログに書く path。制御文字(改行など)を「\\xNN」に置き換え、1 リクエスト 1 行を守る(#642)。"""
    return re.sub(r'[\x00-\x1f\x7f]', lambda m: '\\x%02x' % ord(m.group()), request.path)

# 配信専用キュー(#434 P1-b): telemetry_background_taskの受信ループから配信I/O
# (broadcast_to_clients、低速/無応答クライアントで最大1秒/クライアントの遅延あり)を
# 分離するためのバッファ。telemetry.py側の受信キュー(#434 P1予備調査(b)で確認済み)と
# 同じ「最新優先」ポリシー(満杯時は最古を破棄して最新を積む)を踏襲する。
BROADCAST_QUEUE_MAXSIZE = 16
broadcast_queue = asyncio.Queue(maxsize=BROADCAST_QUEUE_MAXSIZE)

# アプリケーション状態: テレメトリ監視タスク（on_cleanup でキャンセルするため保持）
_telemetry_supervisor_task = None

LOG_DIR = "gt7data"

# インポートしたラップの保存先(#177/#178)。実記録データ(LOG_DIR)とは物理的に
# 完全分離する(実データへの意図しない混入防止)。
IMPORT_LOG_DIR = "gt7data_imported"

# CSVインポートのアップロードサイズ上限(#178)。実測エクスポート比率
# (169.6MB JSON→74MB CSV、#175検証)を踏まえ、実測最大級ラップの全件CSVでも
# 収まるよう100MBを上限としたDoS対策(具体的な悪用防止のための上限値)。
IMPORT_MAX_UPLOAD_BYTES = 100 * 1024 * 1024

# インポート置き場(IMPORT_LOG_DIR)の総量上限(#642)。ローテーション(gt7data_rotate.py)の
# 対象外なので、上限なしだとアップロードの繰り返しでホストのディスクを埋められる
IMPORT_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024


def _import_dir_bytes():
    """IMPORT_LOG_DIR にあるファイルの合計サイズ(無ければ 0)。"""
    total = 0
    try:
        with os.scandir(IMPORT_LOG_DIR) as it:
            for e in it:
                if e.is_file(follow_symlinks=False):
                    total += e.stat().st_size
    except FileNotFoundError:
        pass
    return total

# 診断ログ(#558): ブラウザ(REVIEW の再生)から送られる計測値を、ホストで読めるログ
# ファイルへ追記する。目的は、操作者のブラウザ環境でしか再現しない問題(再生が実際より
# 速く見える等)の原因調査。実データ(LOG_DIR)とは分離した専用ディレクトリへ、
# 1行1レコード(JSON Lines)で書く。docker-compose.yml で ./logs をホストへマウントする。
DIAG_LOG_DIR = "logs"
DIAG_LOG_NAME = "replay_diag.jsonl"
DIAG_MAX_BODY_BYTES = 32 * 1024         # 1リクエストの上限(超過は413)
DIAG_MAX_LOG_BYTES = 5 * 1024 * 1024    # ログ1ファイルの上限。超えたら .1 へ世代交代(最大約10MB)
DIAG_MIN_INTERVAL_S = 0.5               # 同一IPからの最小リクエスト間隔(書込み過多の防止)
DIAG_CLIP_STR = 300                     # 文字列の最大長(ログ汚染・肥大化の防止)
DIAG_CLIP_ITEMS = 200                   # リスト・辞書の最大要素数
DIAG_CLIP_DEPTH = 5                     # ネストの最大深さ
_diag_last_ts = {}                      # ip -> 最後に受理した time.monotonic()

# 保存失敗時の退避先(#434 P1)。実データ(LOG_DIR)とは物理的に分離し、再試行後も
# なお書込みに失敗したラップをここへ退避する。ファイル名にLAP_FILE_REと一致しない
# 接尾辞を付けるため、/api/laps一覧走査(_scan_lap_files)には混入しない。
LOG_DIR_FAILED = "gt7data_failed"

# 進行中ラップの周期チェックポイント保存先・間隔(#434 P1)。固定ファイル名1本を
# 上書きすることで、SIGKILL/OOM等でfinally節を経ずに終了した場合の未保存データを
# 一定間隔ごとに縮小する。ファイル名はLAP_FILE_REと一致しない固定名のため
# /api/laps一覧走査には現れない。
CHECKPOINT_FILE = f"{LOG_DIR}/.checkpoint_current_lap.jsonl"       # 増分追記(#621)。1行目 {"lap_num": N}、以降1サンプル1行
CHECKPOINT_FILE_LEGACY = f"{LOG_DIR}/.checkpoint_current_lap.json"  # 旧形式(全体を書き直す方式)。残っていれば消す
CHECKPOINT_INTERVAL_SEC = 5.0

# save_lap_to_file の書込み失敗時リトライ回数・待機秒数(#434 P1)。
SAVE_RETRY_COUNT = 3
SAVE_RETRY_DELAY_SEC = 0.5

# コース推定ロックインの多数決window件数(#436 B4フォローアップ)。約60Hzで167ms相当。
COURSE_LOCK_VOTE_WINDOW = 10


def ensure_log_dir():
    if not os.path.exists(LOG_DIR):
        os.makedirs(LOG_DIR)
        logger.info(f"Created log directory: {LOG_DIR}")


def save_lap_to_file(lap_parts, lap_num, car_id=0):
    """ラップの全サンプルを1つの JSON 配列として保存する。

    lap_parts は、配信用に json.dumps 済みのサンプル文字列の一覧(#602)。ここでは結合して
    書くだけで、出力は json.dump(list) と byte 単位で同一。ラップ全体を改めて json.dump すると
    (18MB で 0.5 秒超)受信ループが止まり、その間のパケットの受信時刻が詰まっていた。
    """
    # 記録ON/OFF(P1 B案 #124): config.json の recording_enabled (既定 true=従来どおり)。
    # 入口の1分岐のみで、受信・復号・WS配信(ライブ表示)には影響しない。
    if not CONFIG.get("recording_enabled", True):
        return
    timestamp = datetime.now().strftime("%Y-%m-%d_%H_%M_%S")
    # 圧縮(既定): 大きさは約 1/5。zlib は処理中に GIL を離すので、受信ループを止めない
    compress = CONFIG.get("recording_gzip", True)
    ext = "json.gz" if compress else "json"
    filename = f"{LOG_DIR}/{timestamp}_CAR-{car_id}_Lap-{lap_num}.{ext}"
    body = ("[" + ", ".join(lap_parts) + "]").encode("utf-8")   # json.dump(list) の既定の区切り(", ")と同じ
    if compress:
        body = gzip.compress(body, 1)

    # 書込み失敗時の再試行(#434 P1): 一時的なI/Oエラーの自己解消を想定し、
    # 短い待機を挟んで規定回数まで再試行してから退避処理へ進む。
    last_error = None
    for attempt in range(1, SAVE_RETRY_COUNT + 1):
        try:
            # 一時名で書いてから名前を変える。索引の更新が、書きかけの記録を読まないように
            with open(filename + ".tmp", 'wb') as f:
                f.write(body)
            os.replace(filename + ".tmp", filename)
            logger.info(f"Saved lap data: {filename} ({len(lap_parts)} samples)")
            return
        except Exception as e:
            last_error = e
            logger.warning(
                f"Save attempt {attempt}/{SAVE_RETRY_COUNT} failed for {filename}: {e}"
            )
            if attempt < SAVE_RETRY_COUNT:
                time.sleep(SAVE_RETRY_DELAY_SEC)

    # 全リトライ失敗 → 退避ディレクトリへ(#434 P1)。実データ(LOG_DIR)とは物理分離し、
    # 単純破棄していた旧挙動から変更する。
    try:
        os.makedirs(LOG_DIR_FAILED, exist_ok=True)
        failed_filename = f"{LOG_DIR_FAILED}/{timestamp}_CAR-{car_id}_Lap-{lap_num}_failed.{ext}"
        with open(failed_filename, 'wb') as f:
            f.write(body)
        logger.error(
            f"Saved lap data to fallback after {SAVE_RETRY_COUNT} failed attempts: "
            f"{failed_filename} ({len(lap_parts)} samples). Last error: {last_error}"
        )
    except Exception as e:
        logger.error(
            f"Lap data LOST: primary and fallback save both failed for lap {lap_num} "
            f"(car_id={car_id}, {len(lap_parts)} samples). "
            f"primary_error={last_error} fallback_error={e}",
            exc_info=True
        )


def _append_checkpoint(lap_parts, lap_num, written):
    """進行中ラップのチェックポイントへ、前回以降のサンプルだけを追記する(#434 P1、#621)。

    ラップ境界保存(save_lap_to_file)とは独立した安全網(SIGKILL/OOM 等で finally を経ずに
    終了したときの未保存分を減らす)。以前はラップ全体(18MB)を 5 秒ごとに書き直していた。
    形式: 1 行目 {"lap_num": N}、以降は 1 サンプル 1 行(json)。読み手は無い(手作業の復旧用)。
    lap_parts は json.dumps 済みのサンプル文字列(#602)。written は書き込み済みの件数。
    失敗してもロギングのみ行い、次回の間隔で再試行する。
    @return 新しい書き込み済みの件数。
    """
    end = len(lap_parts)          # 先に数える(受信ループが同時に追加しても、その分は次回に回る)
    if end <= written:
        return written
    try:
        with open(CHECKPOINT_FILE, 'a' if written > 0 else 'w') as f:
            if written == 0:
                f.write('{"lap_num": %d}\n' % lap_num)
            f.write("\n".join(lap_parts[written:end]) + "\n")
        return end
    except Exception as e:
        logger.warning(f"Checkpoint save failed: {e}")
        return written


def _clear_checkpoint():
    """チェックポイントファイルを削除する(#434 P1)。

    ラップ境界での正規保存成功時・正常シャットダウン時に呼び、既に完全保存済み
    ラップの残骸をチェックポイントとして誤認しないようにする。
    """
    for path in (CHECKPOINT_FILE, CHECKPOINT_FILE_LEGACY):
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception as e:
            logger.warning(f"Checkpoint clear failed: {e}")


# 記録の区切り(#617): ラップ数が増えた時だけ保存していたため、セッション再開(ラップ 1 に戻る)や
# 別コースでの走り直しが同じファイルに混ざっていた(直近 300 本中 55 本)。
RECORD_SPLIT_JUMP_M = 300.0     # 位置がこれ以上飛び、かつ車速×経過時間の 3 倍を超えたら別の走行(ピットへ戻す・コース変更)
RECORD_SPLIT_GAP_S = 60.0       # 受信がこれ以上途切れたら別の走行
RECORD_MIN_SAMPLES = 120        # これ未満の断片(約 2 秒)は保存しない
RECORD_MAX_SAMPLES = 60 * 60 * 30   # 1 つの記録の上限(30 分)。超えたら保存して続きを新しい記録にする
RECORD_IDLE_S = 60.0            # 停車がこれ以上続いたら、動き出すまで記録しない(95 分の放置が 914MB になった)
RECORD_IDLE_KMH = 1.0


def _recordable(sample, idle_s):
    """このサンプルを記録に入れるか(画面への配信には影響しない)。

    リプレイ・メニュー(car_on_track=false)、一時停止・ロード中、長い停車は入れない。リプレイは
    同じ周回が同じタイムで 2 本目として残り、ラップ番号 -1 の記録は一覧にも整理の対象にも入らなかった。
    config.json の recording_off_track を true にすると、リプレイも従来どおり記録する。
    """
    flags = sample.get("flags") or {}
    if flags.get("paused") or flags.get("loading"):
        return False
    if not flags.get("car_on_track", True) and not CONFIG.get("recording_off_track", False):
        return False
    return idle_s < RECORD_IDLE_S


def _flush_recording(parts, lap_number, car_id, reason):
    """蓄積を 1 つの記録として保存する(ワーカースレッドで呼ぶ)。

    RECORD_MIN_SAMPLES 未満の断片は捨てる。区切り(#617)でもラップ境界(#641)でも同じ扱い。
    戻り値は保存したかどうか。
    """
    if not parts:
        return False
    if len(parts) >= RECORD_MIN_SAMPLES:
        save_lap_to_file(parts, lap_number, car_id)
        return True
    logger.info(f"Dropped short recording fragment: {len(parts)} samples (reason={reason})")
    return False


def _record_split_reason(last_pos, sample, lap_count, current_lap_number, dt_s):
    """新しい記録を始めるべき理由を返す(無ければ None)。

    'lap_reset': ラップ数が減った(セッション再開)
    'gap':       受信が RECORD_SPLIT_GAP_S 以上途切れた
    'jump':      位置が RECORD_SPLIT_JUMP_M 超、かつその車速ではあり得ない距離を飛んだ(パケットロスは除く)
    """
    if current_lap_number > 0 and lap_count < current_lap_number:
        return "lap_reset"
    if dt_s is not None and dt_s >= RECORD_SPLIT_GAP_S:
        return "gap"
    x = sample.get("position_x")
    z = sample.get("position_z")
    if last_pos and last_pos[0] is not None and last_pos[1] is not None and x is not None and z is not None:
        moved = math.hypot(x - last_pos[0], z - last_pos[1])
        speed_ms = sample.get("speed_ms")
        if speed_ms is None:
            speed_ms = (sample.get("speed_kmh") or 0) / 3.6
        possible = 3.0 * max(abs(speed_ms), 1.0) * max(dt_s or 0.0, 0.0)
        if moved > RECORD_SPLIT_JUMP_M and moved > possible:
            return "jump"
    return None


def calculate_acceleration(speed_kmh, last_speed_kmh, time_delta):
    """速度差分から加速G/減速Gを計算"""
    if time_delta <= MIN_TIME_DELTA:
        return 0.0, 0.0

    speed_delta_ms = (speed_kmh - last_speed_kmh) / KMH_TO_MS
    accel_g = max(-MAX_ACCEL_G, min(MAX_ACCEL_G, speed_delta_ms / time_delta / GRAVITY_MS2))

    if accel_g > 0:
        return accel_g, 0.0
    else:
        return 0.0, abs(accel_g)


class FuelTracker:
    """燃料消費の追跡"""

    def __init__(self):
        self.last_fuel = None
        self.total_consumed = 0.0
        self.laps_at_refuel = 0

    def update(self, current_fuel, fuel_capacity, current_lap):
        """燃料データを更新し、計算結果を返す"""
        result = {}

        if current_fuel is None or fuel_capacity <= 0:
            self.last_fuel = current_fuel
            return result

        fuel_consumed = 0.0
        if self.last_fuel is not None:
            fuel_consumed = self.last_fuel - current_fuel
            if fuel_consumed > 0:
                self.total_consumed += fuel_consumed
            # 給油検出（燃料が急増した場合）
            if fuel_consumed < -(fuel_capacity * REFUEL_JUMP_FRACTION):
                self.total_consumed = 0.0
                self.laps_at_refuel = current_lap

        laps_since_refuel = current_lap - self.laps_at_refuel
        fuel_per_lap = self.total_consumed / laps_since_refuel if laps_since_refuel > 0 else 0

        result["fuel_consumed"] = round(fuel_consumed, 2)
        result["fuel_per_lap"] = round(fuel_per_lap, 2)
        result["laps_since_refuel"] = laps_since_refuel
        result["fuel_laps_remaining"] = round(current_fuel / fuel_per_lap, 1) if fuel_per_lap > 0 else 0

        self.last_fuel = current_fuel
        return result


async def broadcast_to_clients(message, targets=None):
    """WebSocketクライアントにメッセージを配信。targets で宛先の集合を絞れる(#642)"""
    clients = websocket_clients if targets is None else targets
    if not clients:
        return

    disconnected = set()
    # list() スナップショット: 送信の await 中に websocket_handler が
    # websocket_clients を変更しても RuntimeError にならないようにする
    for ws in list(clients):
        try:
            # タイムアウト付き送信: 1クライアントの停滞が全体の配信を止めるのを防ぐ。
            # タイムアウトしたクライアントは切断扱いにして close を試みる。
            await asyncio.wait_for(ws.send_str(message), timeout=1.0)
        except asyncio.TimeoutError:
            disconnected.add(ws)
            try:
                await asyncio.wait_for(ws.close(), timeout=1.0)
            except Exception:
                pass
        except Exception:
            disconnected.add(ws)

    if disconnected:
        websocket_clients.difference_update(disconnected)
        engineer_clients.difference_update(disconnected)
        logger.info(f"Removed {len(disconnected)} disconnected client(s). Active: {len(websocket_clients)}")


async def _heartbeat_loop(client):
    """ハートビート送信を独立周期で回すタスク。

    受信ループから分離することで、パケット未着時でも定期送信を維持し、
    かつ受信処理がハートビート間隔に引きずられないようにする。
    """
    interval = client.heartbeat_interval
    # try は while の内側に置く: 想定外例外でこのループ自体が死ぬと GT7 が
    # テレメトリ送信を止め、恒久的なサイレント停止になるため、
    # 例外はログして interval 秒後に再試行し続ける（CancelledError のみ終了）。
    while True:
        try:
            await client.send_heartbeat()
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Heartbeat loop error: {e}; retrying in {interval}s", exc_info=True)
            await asyncio.sleep(interval)


async def broadcast_consumer_task():
    """配信キューを消費しWebSocketクライアントへ配信する専用タスク(#434 P1-b)。

    telemetry_background_taskの受信ループから配信I/O(broadcast_to_clients)を
    切り離すことで、低速/無応答クライアントによる配信遅延が受信ループ
    (→telemetry.py内部キューの溢れ)へ波及しないようにする。
    """
    while True:
        message = await broadcast_queue.get()
        try:
            await broadcast_to_clients(message)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Broadcast consumer error: {e}", exc_info=True)


# ================================================================
#  周回の索引(lapindex.py)
# ================================================================

COURSE_UNKNOWN = {"id": "unknown", "name": "", "name_en": "", "name_ja": "", "confidence": 0,
                  "verified": False, "source": "layout"}
_live_layouts = []          # ライブの判定に使うレイアウト。索引を更新するたびに新しい list へ差し替える
_index_task = None
_index_requested = False


def _read_live_layouts():
    if not os.path.exists(os.path.join(LOG_DIR, lapindex.INDEX_NAME)):
        return []
    with lapindex.connect(LOG_DIR) as con:
        return lapindex.load_layouts(con, confirmed_only=True)


async def _reload_live_layouts():
    global _live_layouts
    try:
        _live_layouts = await asyncio.to_thread(_read_live_layouts)
    except Exception as e:
        logger.error(f"Lap index read failed: {e}")


async def _index_loop():
    """索引の更新を別プロセスで行う。記録の解析は GIL を 0.3 秒ほど占有し、受信を止めるため。"""
    global _index_requested
    await _reload_live_layouts()
    while _index_requested:
        _index_requested = False
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, lapindex.__file__, "--data-dir", LOG_DIR,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await proc.communicate()
            text = out.decode("utf-8", "replace").strip()
            if proc.returncode != 0:
                logger.error(f"Lap index update failed (exit={proc.returncode}): {text[-500:]}")
            else:
                logger.info(f"Lap index updated: {text.splitlines()[-1] if text else ''}")
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        except Exception as e:
            logger.error(f"Lap index update failed: {e}")
        await _reload_live_layouts()


def request_index_update():
    """索引の更新を頼む(実行中なら、終わった後にもう一度だけ走る)。"""
    global _index_task, _index_requested
    _index_requested = True
    if _index_task is None or _index_task.done():
        _index_task = asyncio.create_task(_index_loop())


_index_rows_cache = _StatCache(maxsize=2)


def _index_rows():
    """stem -> 索引の要約。索引が無い・読めないときは空(API は索引なしでも従来どおり動く)。to_thread で呼ぶ。"""
    path = os.path.join(LOG_DIR, lapindex.INDEX_NAME)
    try:
        st = os.stat(path)
        return _index_rows_cache.get_or_load(path, (st.st_mtime_ns, st.st_size), lambda: lapindex.lap_rows(LOG_DIR))
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.error(f"Lap index read failed: {e}")
        return {}


async def telemetry_background_task():
    """バックグラウンドでGT7からのテレメトリデータを受信し続けるタスク。

    受信は asyncio.DatagramProtocol ベースの await client.receive() で待機する。
    旧実装の asyncio.sleep(0.01) ポーリングは廃止し、パケット到着時のみ処理する。
    ハートビートは _heartbeat_loop に独立タスク化して受信ループから分離。
    """
    client = GT7TelemetryClient(
        CONFIG["ps5_ip"],
        CONFIG.get("send_port", DEFAULT_SEND_PORT),
        CONFIG.get("receive_port", DEFAULT_RECEIVE_PORT),
        CONFIG["heartbeat_interval"],
        # 送信元を ps5_ip に限定する(#641)。別ホストから流すときだけ config で true にする
        accept_any_source=CONFIG.get("telemetry_accept_any_source", False),
    )
    decoder = GT7Decoder()
    course_live = lapindex.LiveMatcher(_live_layouts)
    course_layouts = _live_layouts      # course_live が使っている一覧(索引の更新で差し替わる)
    fuel_tracker = FuelTracker()

    ensure_log_dir()
    logger.info(f"Logging enabled. Data will be saved to: {os.path.abspath(LOG_DIR)}/")

    last_package_id = 0
    last_speed_kmh = 0.0
    last_time = datetime.now()
    current_lap_parts = []      # 進行中ラップのサンプル(配信用に json.dumps 済みの文字列。#602)
    current_lap_car_id = 0      # 進行中ラップの先頭サンプルの car_id(保存ファイル名に使う)
    current_lap_number = 0
    checkpoint_written = 0      # チェックポイントへ書き込み済みのサンプル数(#621)
    last_pos = None             # 直前のサンプルの位置(x, z)。記録の区切り(瞬間移動)の判定に使う(#617)
    course_carried = None       # 前のラップで確定したレイアウト。今のラップで確定するまで引き継ぐ(#618)
    idle_since = None           # 停車が始まった時刻
    # パケットロス計測(#434 P1): 受理されなかった/破棄されたパケットの累積カウント。
    packet_loss_count = 0
    # 周期的チェックポイント保存(#434 P1): 前回チェックポイントからの経過時間追跡。
    last_checkpoint_time = datetime.now()
    # 配信キュー溢れ計測(#434 P1-b): telemetry.py側のパケットドロップ(packet_loss_count)
    # とは別に、配信側の遅延蓄積(broadcast_queue満杯による最古メッセージ破棄)を計測する。
    broadcast_drop_count = 0
    logged_loss = logged_drop = 0       # 最後に警告へ出した値(増えたときだけ警告する)

    await client.connect()  # UDP エンドポイント作成（イベントループ上で必要）

    # ハートビート送信を独立タスクで駆動
    heartbeat_task = asyncio.create_task(_heartbeat_loop(client))
    # 配信専用タスクを独立起動(#434 P1-b): 受信ループから配信I/Oを分離する
    broadcast_task = asyncio.create_task(broadcast_consumer_task())

    try:
        while True:
            # パケット到着までイベントループを阻塞せずに待機。
            # 旧 settimeout(1.0) 相当の生存確認は heartbeat_task が担うため不要。
            raw_data = await client.receive()

            if raw_data:
                decrypted = decoder.decrypt(raw_data)
                if not decrypted:
                    # パケットロス計測(#434 P1): 受信したが復号できなかったパケット
                    packet_loss_count += 1
                    continue

                parsed = decoder.parse(decrypted)
                if parsed is None:
                    # パケットロス計測(#434 P1): 復号はできたが解析できなかったパケット
                    packet_loss_count += 1
                    continue

                pid = parsed.get("package_id", 0)
                # 受理条件: 通常は単調増加のみ（重複・順序逆転パケットを除外）。
                # ただしゲーム再起動で package_id が 0 付近にリセットされると
                # 「pid > last_package_id」を二度と満たせず全パケットが弾かれて
                # 無言で固まるため、大幅な後退（1000 超）はリセットとみなして受理する。
                if not (pid > last_package_id or pid < last_package_id - 1000):
                    # パケットロス計測(#434 P1): 受理されなかったパケット
                    # (重複・順序逆転。リセット扱いでもない)
                    packet_loss_count += 1
                    continue

                # パケットロス計測(#434 P1): 単調増加区間で生じた欠番(gap)を損失として
                # 計上する。リセット(大幅後退)直後はgap計算をスキップする(誤検知防止)。
                if last_package_id > 0:
                    gap = pid - last_package_id - 1
                    if gap > 0:
                        packet_loss_count += gap
                last_package_id = pid

                # 受信時刻は UDP の受信コールバックで付けたもの(#602)。ここで now() を取ると、
                # 保存などで待っていた間に届いたパケットが、まとめて同じ時刻になる
                recv_ts = getattr(client, "last_recv_ts", None)
                current_time = datetime.fromtimestamp(recv_ts) if recv_ts else datetime.now()
                parsed["timestamp"] = current_time.isoformat()

                # 加速度計算
                time_delta = (current_time - last_time).total_seconds()
                accel_g, decel_g = calculate_acceleration(
                    parsed["speed_kmh"], last_speed_kmh, time_delta
                )
                parsed["accel_g"] = accel_g
                parsed["accel_decel"] = decel_g
                last_speed_kmh = parsed["speed_kmh"]
                last_time = current_time

                # ラップ境界検知(コース推定ロックインの判定にも使うため、lap_count
                # 変化検知より前に前倒しで取得する。値自体は従来どおり)
                lap_count = parsed.get("lap_count", 1)

                # 記録の区切り(#617): ラップ数の減少(セッション再開)・位置の瞬間移動(ピットへ
                # 戻す・コース変更)・受信の長い中断では、それまでの蓄積を別の記録として保存し、
                # このサンプルから新しい記録を始める(短すぎる断片は捨てる)。
                split_reason = _record_split_reason(
                    last_pos, parsed, lap_count, current_lap_number, time_delta
                ) if current_lap_parts else None
                if split_reason:
                    await asyncio.to_thread(_flush_recording, current_lap_parts,
                                            current_lap_number, current_lap_car_id, split_reason)
                    await asyncio.to_thread(_clear_checkpoint)
                    request_index_update()
                    current_lap_parts = []
                    checkpoint_written = 0
                    last_checkpoint_time = current_time
                    fuel_tracker = FuelTracker()    # 燃料の集計も別の走行として始める(ラップ数が戻っても負にならない)
                    logger.info(f"Recording split: reason={split_reason}, lap {current_lap_number} -> {lap_count}")
                    current_lap_number = lap_count

                # コース: 走行軌跡を既知のレイアウトと照合する(lapindex)。候補が 1 つに絞れるまでは
                # unknown にし、誤った名前を出さない。ラップが変わっても位置が連続なら前の結果を引き継ぎ、
                # 新しいラップの照合で違うと分かれば置き換える。区切りと、蓄積の無い間の瞬間移動では白紙に戻す
                jumped = split_reason or _record_split_reason(
                    last_pos, parsed, lap_count, current_lap_number, time_delta)
                if jumped or lap_count != current_lap_number:
                    course_carried = None if jumped else (course_live.result or course_carried)
                    course_live.reset()
                if course_layouts is not _live_layouts and course_live.result is None:
                    course_layouts = _live_layouts
                    course_live.set_layouts(course_layouts)
                layout = course_live.add(parsed.get("position_x"), parsed.get("position_z")) or course_carried
                parsed["course"] = layout.as_course() if layout else dict(COURSE_UNKNOWN)

                # 燃料計算
                fuel_data = fuel_tracker.update(
                    parsed.get("current_fuel"),
                    parsed.get("fuel_capacity", 100),
                    current_lap_number
                )
                parsed.update(fuel_data)

                # ラップデータ蓄積・保存(lap_count変化検知)。配信用の JSON 文字列をそのまま貯める(#602)
                part = json.dumps(parsed)
                if abs(parsed.get("speed_kmh") or 0) >= RECORD_IDLE_KMH:
                    idle_since = None
                elif idle_since is None:
                    idle_since = current_time
                idle_s = (current_time - idle_since).total_seconds() if idle_since else 0.0
                if _recordable(parsed, idle_s):
                    if not current_lap_parts:
                        current_lap_car_id = parsed.get("car_id", 0)
                    current_lap_parts.append(part)
                last_pos = (parsed.get("position_x"), parsed.get("position_z"))

                # 周期的チェックポイント保存(#434 P1): ラップ境界を待たず一定間隔で
                # current_lap_parts を中間保存する。SIGKILL/OOM等でfinally節を経ずに
                # 終了した場合の未保存データを縮小する安全網。既存のラップ保存と同じく
                # ワーカースレッドへオフロードし、受信ループ(イベントループ)を塞がない。
                if (current_time - last_checkpoint_time).total_seconds() >= CHECKPOINT_INTERVAL_SEC:
                    checkpoint_written = await asyncio.to_thread(
                        _append_checkpoint, current_lap_parts, current_lap_number, checkpoint_written)
                    if packet_loss_count > logged_loss:
                        logger.warning(f"Packet loss: +{packet_loss_count - logged_loss} (cumulative: {packet_loss_count})")
                        logged_loss = packet_loss_count
                    if broadcast_drop_count > logged_drop:
                        # 配信キュー溢れ計測(#434 P1-b): packet_loss_countとは別指標として明示
                        logger.warning(f"Broadcast queue full, dropped: +{broadcast_drop_count - logged_drop} "
                                       f"(cumulative: {broadcast_drop_count})")
                        logged_drop = broadcast_drop_count
                    last_checkpoint_time = current_time

                # ラップ境界検出：lap_countが変化したら保存
                # 書込はワーカースレッドへ(結合と write だけ。json.dump はしない。#602)。
                # 旧リストは保存スレッドに渡し切り、以後はここで新リストへ差し替えるので
                # 書込み中のリストが変更されることはない。
                over_limit = len(current_lap_parts) >= RECORD_MAX_SAMPLES
                if (lap_count > current_lap_number and current_lap_number > 0) or over_limit:
                    # 短い断片は区切り(#617)と同じく捨てる(#641: 偽パケット 1 個で lap_count を
                    # 進められても、1 パケット 1 ファイルにはならない)
                    await asyncio.to_thread(_flush_recording, current_lap_parts, current_lap_number,
                                            current_lap_car_id, "max_length" if over_limit else "lap_boundary")
                    await asyncio.to_thread(_clear_checkpoint)
                    request_index_update()
                    current_lap_parts = []
                    checkpoint_written = 0
                    last_checkpoint_time = current_time
                current_lap_number = lap_count

                # WebSocket配信(#434 P1-b): 受信ループを配信I/Oから切り離すため、
                # 直接awaitせず非ブロッキングでbroadcast_queueへ積む。実際の送信は
                # broadcast_consumer_taskが独立して行う。満杯時は最古を破棄して
                # 最新を積む(telemetry.py:50-55と同じ「最新優先」ポリシー)。
                message = part
                try:
                    broadcast_queue.put_nowait(message)
                except asyncio.QueueFull:
                    try:
                        broadcast_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                    broadcast_drop_count += 1
                    try:
                        broadcast_queue.put_nowait(message)
                    except asyncio.QueueFull:
                        pass

    except Exception as e:
        logger.error(f"Telemetry task error: {e}", exc_info=True)
    finally:
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
        broadcast_task.cancel()
        try:
            await broadcast_task
        except asyncio.CancelledError:
            pass
        if current_lap_parts:
            save_lap_to_file(current_lap_parts, current_lap_number, current_lap_car_id)
            _clear_checkpoint()
        client.close()


# バーチャルピットウォール(#434 P4): エンジニア役からのメッセージ本文の長さ上限。
MAX_ENGINEER_MESSAGE_LEN = 200
# 既知のseverity値(未知値はnoticeへフォールバック)。既存の.engineer-alert CSS分類
# (styles.css、good/warning/serious/critical)と、通常の指示メッセージ用に新設した
# noticeで揃える(フロント側のクラス名と1対1対応させ、表示側で追加の変換をしない)。
ENGINEER_MESSAGE_SEVERITIES = frozenset(("notice", "good", "warning", "serious", "critical"))

# ドライバーレスポンスタップボタン(#436 T2): DRIVE view上のタップボタンから送る
# 許可された応答値(#436原文の例に準拠、3種固定)。
DRIVER_RESPONSE_VALUES = frozenset(("OK", "COPY", "RE-PLAN"))


async def websocket_handler(request):
    """WebSocket接続を処理。?role=engineer はエンジニア端末(driver_response の宛先、#642)"""
    if _cross_site_request(request):
        # ブラウザは別オリジンへの WebSocket を CORS なしで張れる(#642)。外部ページが
        # テレメトリを読んだり偽のエンジニア指示を流したりできないよう、握手の前に断る
        logger.warning(f"WebSocket from foreign origin rejected: {request.headers.get('Origin')!r}")
        return web.json_response({"error": "forbidden origin"}, status=403)

    ws = web.WebSocketResponse()
    await ws.prepare(request)

    is_engineer = request.query.get("role") == "engineer"
    logger.info(f"WebSocket client connected ({'engineer' if is_engineer else 'dashboard'}). "
                f"Total: {len(websocket_clients) + 1}")
    websocket_clients.add(ws)
    if is_engineer:
        engineer_clients.add(ws)

    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                # バーチャルピットウォール(#434 P4 / #436 T2): エンジニア↔ドライバーの
                # メッセージ受信。テレメトリ配信(broadcast_queue、P1-b)とは別経路で
                # 直接配信する(低頻度・欠落厳禁のため、高頻度テレメトリ向けの
                # 「最新優先」破棄ポリシーを持つbroadcast_queueは経由しない)。
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    continue
                msg_type = data.get("type")
                if msg_type == "engineer_message":
                    text = str(data.get("text", "")).strip()[:MAX_ENGINEER_MESSAGE_LEN]
                    if not text:
                        continue
                    severity = data.get("severity")
                    if severity not in ENGINEER_MESSAGE_SEVERITIES:
                        severity = "notice"
                    await broadcast_to_clients(json.dumps({
                        "type": "engineer_message",
                        "text": text,
                        "severity": severity,
                    }))
                elif msg_type == "driver_response":
                    # #436 T2: ドライバー→エンジニアの応答(OK/COPY/RE-PLANの3種固定)。
                    response = data.get("response")
                    if response not in DRIVER_RESPONSE_VALUES:
                        continue
                    # エンジニア端末にだけ送る(#642)。ダッシュボードはこの型のフレームを
                    # 受け取る必要がなく、受け取るとテレメトリとして処理してしまう
                    await broadcast_to_clients(json.dumps({
                        "type": "driver_response",
                        "response": response,
                    }), targets=engineer_clients)
            elif msg.type == aiohttp.WSMsgType.ERROR:
                logger.warning(f"WebSocket error: {ws.exception()}")
                break
    except Exception as e:
        logger.error(f"WebSocket handler error: {e}", exc_info=True)
    finally:
        websocket_clients.discard(ws)
        engineer_clients.discard(ws)
        logger.info(f"WebSocket client disconnected. Remaining: {len(websocket_clients)}")

    return ws


async def index_handler(request):
    """メインダッシュボードを配信"""
    # no-cache: ブラウザは ETag で必ず再検証する（デプロイ後に古い JS/HTML を掴み続けるのを防ぐ）
    return web.FileResponse('index.html', headers={'Cache-Control': 'no-cache'})


async def engineer_handler(request):
    """バーチャルピットウォール(#434 P4): エンジニア役端末向けページを配信。

    index_handlerと同じパターン(専用ルートで固定ファイルを返す)。static_handler
    (.js/.css許可リスト方式)は.htmlを配信しない設計のため、engineer.html配信専用の
    ルートをここに新設する(static_handlerの許可リスト自体は変更しない)。
    """
    return web.FileResponse('engineer.html', headers={'Cache-Control': 'no-cache'})


async def static_handler(request):
    """静的ファイル（CSS, JS等）を配信"""
    filename = request.match_info['filename']

    if filename == 'favicon.ico':
        return web.Response(status=204)

    # 意図: リポジトリ直下の UI アセットのみ配信（鍵・設定・ソースの漏えい防止）。
    # 許可リスト方式: パス区切りを含まず、拡張子が .js / .css のものだけを配信し、
    # ssl 秘密鍵・config.json・Python ソース・gt7data 等へのアクセスを遮断する。
    if '/' in filename or not filename.endswith(('.js', '.css')):
        return web.Response(status=404, text="File not found")

    filepath = filename

    if not os.path.isfile(filepath):
        return web.Response(status=404, text="File not found")

    # no-cache: ブラウザは ETag で必ず再検証する（デプロイ後に古い JS/CSS を掴み続けるのを防ぐ）
    return web.FileResponse(filepath, headers={'Cache-Control': 'no-cache'})


# ================================================================
#  過去ラップ読み出しAPI (P1-3 A案)
#
#  ライブ配信(/ws)とは完全に分離した読み取り専用エンドポイント。
#  gt7data/ への書込・削除は一切行わない。仕様は
#  docs/P1詳細計画書_セッションレビューと保存ポリシー_20260716.md §2.1。
# ================================================================

# save_lap_to_file の命名形式に完全一致するファイルのみをAPIの対象にする
# (許可リスト方式: パス区切り・別拡張子・BU等の変則名は正規表現の時点で排除)
# LAP_FILE_RE: lapstore.pyからimport(train_laptime_model.pyと同一のregexオブジェクトを共有、#574)。

# 詳細APIの既定射影: REVIEWビューの距離基準比較に必要な最小フィールド集合
DEFAULT_LAP_FIELDS = (
    "timestamp", "current_laptime", "speed_kmh", "throttle_pct", "brake_pct",
    "position_x", "position_z", "gear", "lap_count", "last_laptime"
)

# fields クエリに許す名前(#643)
_FIELD_NAME_RE = re.compile(r'^[A-Za-z0-9_]+$')

API_LAPS_LIMIT_DEFAULT = 200
API_LAPS_LIMIT_MAX = 1000
API_LAPS_EVERY_DEFAULT = 6   # 60Hz記録を約10Hzへ間引き
API_LAPS_EVERY_MAX = 60

# /api/laps/{file} の最終応答(decimated+projected済みのsamples)キャッシュ(#573)。
# 解析済みの全サンプル配列(実測最大約84MB)そのものは保持しない。保持するのは
# every/fields/format適用後の最終payloadのみで、バイト数も小さい(縮小後のため)。
# キーに (filepath, mtime_ns, size) を含めるため、ファイルが変わる(再記録・再インポート)と
# 自然にキャッシュミスする。
LAP_RESPONSE_CACHE_TOTAL_BYTES = 64 * 1024 * 1024
LAP_RESPONSE_CACHE_MAX_ENTRY_BYTES = 8 * 1024 * 1024
_lap_detail_cache = _ByteBoundedLRUCache(
    LAP_RESPONSE_CACHE_TOTAL_BYTES, LAP_RESPONSE_CACHE_MAX_ENTRY_BYTES
)

# CSVエクスポート(#174/#175)の既定射影: 記録済み全フィールド(実サンプルの実測キー一覧に基づく)。
# JSON応答の既定(DEFAULT_LAP_FIELDS、REVIEW距離チャート用の最小集合)とは別に、
# CSVは「表示されていない値も含め外部ツールで独自集計したい」という用途のため全件を既定とする。
CSV_ALL_FIELDS = ("timestamp",) + tuple(sorted((
    "accel_decel", "accel_g", "angular_velocity_x", "angular_velocity_y", "angular_velocity_z",
    "best_laptime", "body_accel_heave", "body_accel_surge", "body_accel_sway", "body_height",
    "boost", "brake", "brake_filtered_pct", "brake_pct", "car_id", "car_max_speed",
    "clutch", "clutch_engagement", "clutch_gearbox_rpm", "course", "current_fuel",
    "current_laptime", "energy_recovery", "flags", "fuel_capacity", "fuel_consumed",
    "fuel_laps_remaining", "fuel_per_lap", "gear", "gear_ratios", "lap_count",
    "laps_since_refuel", "last_laptime", "max_rpm", "num_cars_pre_race", "oil_pressure",
    "orientation", "package_id", "position_x", "position_y", "position_z",
    "pre_race_position", "road_plane_distance", "road_plane_x", "road_plane_y", "road_plane_z",
    "rotation_pitch", "rotation_roll", "rotation_yaw", "rpm", "rpm_alert_min",
    "speed_kmh", "speed_ms", "suggested_gear", "susp_height", "throttle",
    "throttle_filtered_pct", "throttle_pct", "torque_vector", "total_laps",
    "transmission_max_speed", "tyre_radius", "tyre_temp", "velocity_x", "velocity_y",
    "velocity_z", "wheel_rotation", "wheel_rps",
)))

# CSV変換(#174仕様書§2)における配列/辞書フィールドの列展開ルール
CSV_WHEEL_FIELDS = ("tyre_temp", "susp_height", "wheel_rps", "tyre_radius", "torque_vector")
CSV_WHEEL_SUFFIXES = ("fl", "fr", "rl", "rr")
CSV_FLAG_KEYS = (
    "car_on_track", "paused", "loading", "in_gear", "has_turbo", "rev_limiter",
    "hand_brake", "lights", "high_beams", "low_beams", "asm_active", "tcs_active",
)
CSV_COURSE_KEYS = ("id", "name_ja", "name_en", "confidence", "verified", "source")


def _csv_columns(fields):
    """CSV列名一覧を、要求フィールド順を保ちつつ配列/辞書型を展開して生成する(#174仕様書§2)。"""
    columns = []
    for name in fields:
        if name in CSV_WHEEL_FIELDS:
            columns.extend(f"{name}_{suf}" for suf in CSV_WHEEL_SUFFIXES)
        elif name == "gear_ratios":
            columns.extend(f"gear_ratios_{i}" for i in range(1, 9))
        elif name == "flags":
            columns.extend(f"flag_{k}" for k in CSV_FLAG_KEYS)
        elif name == "course":
            columns.extend(f"course_{k}" for k in CSV_COURSE_KEYS)
        else:
            columns.append(name)
    return columns


# スプレッドシートが数式として評価する先頭文字(#643)。インポートした文字列をそのまま
# CSV に書き戻すと、開いた人の PC で数式が動く(CSV injection)。' を前置して文字列にする
_CSV_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


def _csv_cell(v):
    """文字列セルの数式プレフィックスを無害化する(#643)。数値・None はそのまま。"""
    if isinstance(v, str) and v.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + v
    return v


def _csv_row(sample, fields):
    """1サンプルをCSV列順の値リストへ変換する(欠損時は空文字)。"""
    row = []
    for name in fields:
        v = sample.get(name)
        if name in CSV_WHEEL_FIELDS:
            if isinstance(v, list) and len(v) == 4:
                row.extend(v)
            else:
                row.extend([""] * 4)
        elif name == "gear_ratios":
            if isinstance(v, list):
                vals = (list(v) + [""] * 8)[:8]
                row.extend(vals)
            else:
                row.extend([""] * 8)
        elif name == "flags":
            if isinstance(v, dict):
                row.extend(int(bool(v.get(k))) for k in CSV_FLAG_KEYS)
            else:
                row.extend([""] * len(CSV_FLAG_KEYS))
        elif name == "course":
            if isinstance(v, dict):
                row.extend(_csv_cell(v.get(k, "")) for k in CSV_COURSE_KEYS)
            else:
                row.extend([""] * len(CSV_COURSE_KEYS))
        else:
            row.append(_csv_cell(v) if v is not None else "")
    return row


def _samples_to_csv(samples, fields):
    """射影済みサンプル一覧をCSV文字列(UTF-8 BOM付き)へ変換する(#174仕様書§2/§3準拠)。"""
    buf = io.StringIO()
    buf.write('﻿')  # UTF-8 BOM(Excelでの文字化け回避)
    writer = csv.writer(buf)
    columns = _csv_columns(fields)
    writer.writerow(columns)
    for s in samples:
        writer.writerow(_csv_row(s, fields))
    return buf.getvalue()


# FastF1連携(#434 P2)の既定フィールド集合。FastF1のCar Data/Position Data列
# (Speed/RPM/nGear/Throttle/Brake/X/Y/Z/Date/Status/LapNumber/LapTime)に
# 改名・単位変換で対応できるフィールドのみを含む(部分互換方針、予備調査報告§(b)参照)。
# CSV_ALL_FIELDSとは独立(既存format=csvの列構成に影響を与えないため)。
FASTF1_FIELDS = (
    "timestamp", "speed_kmh", "rpm", "gear", "throttle_pct", "brake_pct",
    "position_x", "position_y", "position_z", "flags", "lap_count", "last_laptime",
)

# GT7の position_x/y/z(メートル)をFastF1のX/Y/Z単位(1/10m)へ揃える倍率。
FASTF1_POSITION_UNIT_SCALE = 10

# FastF1列名への対応。座標軸(X/Y/Z)は本ツール側の慣習(position_y=高さ)を
# そのまま踏襲し、F1側の軸慣習との厳密な整合は行わない(予備調査報告の質問事項3、
# 計承認2026-08-02。本Phaseのスコープ外)。
_FASTF1_COLUMN_NAMES = {
    "timestamp": "Date",
    "speed_kmh": "Speed",
    "rpm": "RPM",
    "gear": "nGear",
    "throttle_pct": "Throttle",
    "brake_pct": "Brake",
    "position_x": "X",
    "position_y": "Y",
    "position_z": "Z",
    "flags": "Status",
    "lap_count": "LapNumber",
    "last_laptime": "LapTime",
}


def _fastf1_columns(fields):
    """FastF1列名一覧を、要求フィールド順を保ちつつ生成する(#434 P2)。"""
    return [_FASTF1_COLUMN_NAMES.get(name, name) for name in fields]


def _fastf1_row(sample, fields):
    """1サンプルをFastF1列規約の値リストへ変換する(#434 P2、予備調査報告§(b)の対応表準拠)。

    Brake: 連続値(0-100%)をFastF1のbool規約(0%超=True)へ変換(情報量は落ちる、部分互換)。
    X/Y/Z: メートル→1/10m単位へ換算。
    Status: flags.car_on_track(bool)をOnTrack/OffTrack文字列へ変換。
    """
    row = []
    for name in fields:
        v = sample.get(name)
        if name == "brake_pct":
            row.append("True" if (v or 0) > 0 else "False")
        elif name in ("position_x", "position_y", "position_z"):
            row.append(v * FASTF1_POSITION_UNIT_SCALE if isinstance(v, (int, float)) else "")
        elif name == "flags":
            row.append("OnTrack" if isinstance(v, dict) and v.get("car_on_track") else "OffTrack")
        else:
            row.append(_csv_cell(v) if v is not None else "")
    return row


def _samples_to_fastf1_csv(samples, fields):
    """射影済みサンプル一覧をFastF1互換CSV文字列(UTF-8 BOM付き)へ変換する(#434 P2)。"""
    buf = io.StringIO()
    buf.write('﻿')  # UTF-8 BOM(Excelでの文字化け回避)
    writer = csv.writer(buf)
    writer.writerow(_fastf1_columns(fields))
    for s in samples:
        writer.writerow(_fastf1_row(s, fields))
    return buf.getvalue()


# _csv_row では素通し(str(v))される整数フィールド。CSVからの逆変換時、これらは
# decoder.py上の型(int)を保つため float() ではなく int(float()) で復元する
# (car_id/lap_count等はファイル名導出・#177調査報告§2にも使うため型の正確性が必要)。
_CSV_INT_FIELDS = frozenset((
    "gear", "suggested_gear", "throttle", "brake", "rpm_alert_min", "max_rpm",
    "car_max_speed", "package_id", "lap_count", "total_laps", "best_laptime",
    "last_laptime", "current_laptime", "pre_race_position", "num_cars_pre_race",
    "car_id", "laps_since_refuel",
))


def _valid_csv_columns():
    """本ツールがエクスポートし得る全CSV列名の集合(アップロードのヘッダ検証用、#178)。"""
    return set(_csv_columns(CSV_ALL_FIELDS))


def _csv_num(v):
    """CSV文字列値をfloatへ変換する(空文字は欠損としてNone)。"""
    if v is None or v == "":
        return None
    return float(v)


def _csv_row_to_sample(row):
    """CSVの1行(列名→文字列値の辞書、csv.DictReader形式)を、_csv_row/_csv_columns の
    変換規則を反転してサンプル辞書へ復元する(#178)。値の型変換に失敗した場合は
    ValueError/TypeErrorがそのまま伝播し、呼び出し元(_parse_and_convert_csv)で
    ファイル全体の拒否につながる(部分取込は行わない、#177調査報告§4)。
    """
    sample = {}
    consumed = set()

    for name in CSV_WHEEL_FIELDS:
        cols = [f"{name}_{suf}" for suf in CSV_WHEEL_SUFFIXES]
        if all(c in row for c in cols):
            sample[name] = [_csv_num(row[c]) for c in cols]
            consumed.update(cols)

    gear_cols = [f"gear_ratios_{i}" for i in range(1, 9)]
    if all(c in row for c in gear_cols):
        sample["gear_ratios"] = [_csv_num(row[c]) for c in gear_cols]
        consumed.update(gear_cols)

    flag_cols = {k: f"flag_{k}" for k in CSV_FLAG_KEYS}
    if all(c in row for c in flag_cols.values()):
        sample["flags"] = {k: row[col] not in ("", "0") for k, col in flag_cols.items()}
        consumed.update(flag_cols.values())

    course_cols = {k: f"course_{k}" for k in CSV_COURSE_KEYS}
    if all(c in row for c in course_cols.values()):
        course = {}
        for k, col in course_cols.items():
            v = row[col]
            if k == "confidence":
                course[k] = _csv_num(v)
            elif k == "verified":
                course[k] = v not in ("", "0", "False", "false")
            else:
                course[k] = v
        sample["course"] = course
        consumed.update(course_cols.values())

    for col, v in row.items():
        if col is None or col in consumed:
            continue
        if col == "timestamp":
            sample["timestamp"] = v
        elif v is None or v == "":
            continue
        elif col in _CSV_INT_FIELDS:
            sample[col] = int(float(v))
        else:
            sample[col] = float(v)

    return sample


def _parse_and_convert_csv(text):
    """CSVテキスト(本ツールが出力した#174/#175形式)を検証しつつサンプル配列へ変換する
    (#178)。ヘッダの列名が既知のCSV列集合の部分集合であること・timestamp/car_id列が
    存在すること・各行の値変換が成功することを要求し、いずれか一つでも満たさない場合は
    ファイル全体をValueErrorで拒否する(#177調査報告§4のリスク対策を実装)。
    to_thread で実行すること(大型CSVのパースがイベントループを塞ぎ得るため)。
    """
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ValueError("empty CSV: no header row")

    header = set(reader.fieldnames)
    unknown = header - _valid_csv_columns()
    if unknown:
        raise ValueError(f"unknown CSV column(s): {', '.join(sorted(unknown))}")
    if "timestamp" not in header:
        raise ValueError("missing required column: timestamp")
    if "car_id" not in header:
        raise ValueError("missing required column: car_id")

    samples = []
    for i, row in enumerate(reader):
        try:
            sample = _csv_row_to_sample(row)
        except (ValueError, TypeError) as e:
            raise ValueError(f"row {i + 2}: {e}") from e
        if not sample.get("timestamp"):
            raise ValueError(f"row {i + 2}: missing timestamp value")
        if sample.get("car_id") is None:
            raise ValueError(f"row {i + 2}: missing car_id value")
        samples.append(sample)

    if not samples:
        raise ValueError("CSV has no data rows")
    return samples


def _write_imported_lap(samples):
    """検証済みサンプル配列を IMPORT_LOG_DIR へ書き込み、割当てたファイル名を返す。

    ファイル名はクライアント指定(元アップロードファイル名)を一切使わず、サンプル自身の
    timestamp/car_id/lap_count から導出したうえで LAP_FILE_RE に自己適合させる
    (パストラバーサル対策、#177調査報告§4)。衝突時は Lap 番号をインクリメントして
    再試行する。to_thread で実行すること(json.dumpsが大型ファイルで重いため)。
    """
    first = samples[0]
    ts = datetime.fromisoformat(first["timestamp"])
    car_id = max(int(first.get("car_id") or 0), 0)
    lap_num = max(int(first.get("lap_count") or 0), 0)
    base = ts.strftime("%Y-%m-%d_%H_%M_%S")

    os.makedirs(IMPORT_LOG_DIR, exist_ok=True)
    for attempt in range(1000):
        filename = f"{base}_CAR-{car_id}_Lap-{lap_num + attempt}.json"
        if not LAP_FILE_RE.match(filename):
            continue
        filepath = os.path.join(IMPORT_LOG_DIR, filename)
        if os.path.exists(filepath):
            continue
        with open(filepath, 'w') as f:
            json.dump(samples, f)
        return filename
    return None


def _parse_lap_filename(name):
    """ラップファイル名をメタデータへ解釈する。形式不一致は None。"""
    m = LAP_FILE_RE.match(name)
    if not m:
        return None
    y, mo, d, h, mi, s, car, lap = m.groups()
    return {
        "file": name,
        "recorded_at": f"{y}-{mo}-{d}T{h}:{mi}:{s}",
        "car_id": int(car),
        "lap_number": int(lap),
    }


def _int_query(request, name, default, lo, hi):
    """整数クエリを検証つきで取得する。範囲外・非整数は ValueError。"""
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    value = int(raw)  # 非整数は ValueError をそのまま上げる
    if value < lo or value > hi:
        raise ValueError(f"{name} out of range [{lo},{hi}]: {value}")
    return value


_raw_size_cache = {}


def _raw_size(path, st):
    """展開後のバイト数。画面は「読み込みの重さ」の目安(再生の間引き・候補から外す基準)に使う。

    gzip の末尾 4 バイトが展開後の大きさ。同じ版のファイルは開き直さない。
    """
    if not path.endswith(".gz"):
        return st.st_size
    key = (st.st_mtime_ns, st.st_size)
    hit = _raw_size_cache.get(path)
    if hit is None or hit[0] != key:
        try:
            with open(path, "rb") as f:
                f.seek(-4, os.SEEK_END)
                hit = (key, struct.unpack("<I", f.read(4))[0])
        except (OSError, struct.error):
            return st.st_size
        if len(_raw_size_cache) > 20000:
            _raw_size_cache.clear()
        _raw_size_cache[path] = hit
    return hit[1]


def _scan_lap_files(date_filter, car_id_filter, log_dir=LOG_DIR, source="recorded"):
    """log_dir を走査しメタデータ一覧を返す(内容は読まない。to_thread で実行)。
    log_dir/source は#177/#178のインポート一覧統合用(既定はgt7data/・recordedで従来どおり)。
    """
    entries = []
    try:
        with os.scandir(log_dir) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                meta = _parse_lap_filename(entry.name)
                if meta is None:
                    continue
                if date_filter and not entry.name.startswith(date_filter):
                    continue
                if car_id_filter is not None and meta["car_id"] != car_id_filter:
                    continue
                st = entry.stat()
                meta["size_bytes"] = _raw_size(entry.path, st)
                meta["disk_bytes"] = st.st_size
                meta["source"] = source
                entries.append(meta)
    except FileNotFoundError:
        # ディレクトリ未作成は初回起動直後の正常状態 → 空一覧
        return []
    entries.sort(key=lambda m: m["recorded_at"], reverse=True)
    return entries


async def api_laps_list_handler(request):
    """GET /api/laps — 過去ラップの一覧(ファイル名メタのみ・軽量)。
    include_imported=true(#177/#178)指定時のみ gt7data_imported/ も合わせて走査する
    (既定は従来どおり gt7data/ のみ。既存呼び出し元の挙動は無変更)。
    """
    try:
        limit = _int_query(request, "limit", API_LAPS_LIMIT_DEFAULT, 1, API_LAPS_LIMIT_MAX)
        offset = _int_query(request, "offset", 0, 0, 10**9)
        car_id = _int_query(request, "car_id", None, 0, 10**9) if request.query.get("car_id") else None
        date_filter = request.query.get("date")
        if date_filter and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date_filter):
            raise ValueError(f"invalid date: {date_filter}")
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)

    include_imported = request.query.get("include_imported") == "true"
    entries = await asyncio.to_thread(_scan_lap_files, date_filter, car_id, LOG_DIR, "recorded")
    if include_imported:
        imported = await asyncio.to_thread(
            _scan_lap_files, date_filter, car_id, IMPORT_LOG_DIR, "imported"
        )
        entries = entries + imported
        entries.sort(key=lambda m: m["recorded_at"], reverse=True)

    laps = entries[offset:offset + limit]
    rows = await asyncio.to_thread(_index_rows)
    for lap in laps:
        row = rows.get(lap_stem(lap["file"])) if lap["source"] == "recorded" else None
        if row:
            # 索引にある記録だけに付く。画面は、全文を読まずに候補を絞るのに使う
            lap.update({"laptime_ms": row["laptime_ms"], "distance_m": row["distance_m"],
                        "complete": row["complete"], "on_track": row["on_track"],
                        "course_id": row["course"]["id"] if row["course"] else None})
    return web.json_response(
        {"total": len(entries), "laps": laps},
        headers={'Cache-Control': 'no-cache'}
    )


def _load_lap_file(path, fields, every, output_format='json'):
    """ラップJSONを読み、間引き+射影した samples を指定形式の文字列で返す。

    to_thread で実行する。大型ファイル(実測最大84MB)では json の parse も
    dumps(またはCSV変換)もイベントループを塞ぎ得るため、直列化までこの関数内で済ませる。
    output_format: 'json'(既定、従来どおり)・'csv'(#174/#175)・'fastf1'(#434 P2)。
    """
    data = read_lap(path)
    _repace_timestamps(data)   # #602: 詰まった受信時刻を並べ直す(間引きの前に、全サンプルで)
    want_aids = "aids" in fields   # 仮想フィールド(#628): 運転支援の作動ビット(flags 等を送るより小さい)
    samples = []
    for i in range(0, len(data), every):
        s = data[i]
        if not isinstance(s, dict):
            continue
        o = {k: s[k] for k in fields if k in s}
        if want_aids:
            # 間引きで飛ばすサンプルの作動も OR で拾う(短い ABS/TCS の作動が消えないように。レビュー指摘)
            bits = 0
            for t in data[i:i + every]:
                if isinstance(t, dict):
                    bits |= aid_bits(t)
            o["aids"] = bits
        samples.append(o)
    first = data[0] if data and isinstance(data[0], dict) else {}
    duration_ms = _lap_duration_approx_ms(data)
    courses = _course_counts(data)
    if output_format == 'csv':
        body = _samples_to_csv(samples, fields)
    elif output_format == 'fastf1':
        body = _samples_to_fastf1_csv(samples, fields)
    else:
        body = json.dumps(samples)
    return body, len(samples), len(data), first, duration_ms, courses


MULTI_COURSE_MIN_SAMPLES = 10   # これ以下のサンプルしか無いコースは、推定の揺れとみなして混在に数えない


def _course_counts(data):
    """コース id ごとのサンプル数(#617)。記録が複数コースを含むか(multi_course)の判定に使う。"""
    counts = {}
    for s in data:
        course = s.get("course") if isinstance(s, dict) else None
        cid = course.get("id") if isinstance(course, dict) else None
        cid = cid or "unknown"
        counts[cid] = counts.get(cid, 0) + 1
    return counts


def _is_multi_course(courses):
    # unknown は「まだ判定できていない区間」で、別のコースではない
    return sum(1 for cid, n in courses.items() if cid != "unknown" and n > MULTI_COURSE_MIN_SAMPLES) > 1


def _lap_duration_approx_ms(data):
    """ラップ所要時間の近似(ms)を受信 timestamp のクランプ付き差分合計で求める。

    注意: decoder.py が current_laptime に格納する値(パケット 0x80)は実際には
    「ゲーム内時刻の進行 ms」でありラップ経過時間ではない(実データで機械確認:
    全サンプル定数 or 日時起点の単調増加。2026-07-16 計承認の是正案(a))。
    そのため v1/v2 共通で受信時刻 dt(< LAP_DURATION_GAP_S)の合計を使う。
    ラップ確定値(次ラップの last_laptime)ではない点は「approx」の名で明示する。
    _load_lap_file と同じワーカースレッド内で呼ぶこと(全サンプル走査のため)。
    受信時刻が詰まった区間は _repace_timestamps で並べ直してから呼ぶ(#602)。
    """
    total_s = 0.0
    prev = None
    for s in data:
        if not isinstance(s, dict):
            continue
        raw = s.get("timestamp")
        if not raw:
            continue
        try:
            t = datetime.fromisoformat(raw)
        except ValueError:
            continue
        if prev is not None:
            dt = (t - prev).total_seconds()
            if 0 < dt < LAP_DURATION_GAP_S:
                total_s += dt
        prev = t
    return round(total_s * 1000) if total_s > 0 else None


def _repace_timestamps(data):
    """受信時刻が詰まった区間(保存中に止まった分。#602)の timestamp を、本来の間隔で並べ直した
    値に書き換える(間引く前の全サンプルで行う)。再生・REVIEW・CSV・ラップ時間の近似が、
    そのまま正しい時刻軸を受け取る。書き換えた件数を返す。"""
    ts = []
    for s in data:
        raw = s.get("timestamp") if isinstance(s, dict) else None
        try:
            ts.append(datetime.fromisoformat(raw).timestamp() if isinstance(raw, str) and raw else None)
        except ValueError:
            ts.append(None)
    adj = repace_timestamps(ts, LAP_DURATION_GAP_S)
    changed = 0
    for s, raw, a in zip(data, ts, adj):
        if raw is not None and a is not None and abs(a - raw) > 1e-6:
            s["timestamp"] = datetime.fromtimestamp(a).isoformat()
            changed += 1
    return changed


async def api_lap_detail_handler(request):
    """GET /api/laps/{file} — 単一ラップの取得(fields射影+every間引き)。
    format=csv(#174/#175)・format=fastf1(#434 P2)指定時はCSVダウンロード応答
    (既定json応答・format=csvの列構成は無変更)。
    """
    name = request.match_info["file"]
    meta = _parse_lap_filename(name)
    if meta is None:
        return web.json_response({"error": "not found"}, status=404)
    filepath = os.path.join(LOG_DIR, name)
    if not os.path.isfile(filepath):
        # gt7data/ に無ければインポート分(#177/#178)を探す(一覧でオプトイン
        # 表示されたインポート済みラップの詳細取得・CSV変換・再生に必要)
        filepath = os.path.join(IMPORT_LOG_DIR, name)
        if not os.path.isfile(filepath):
            return web.json_response({"error": "not found"}, status=404)

    try:
        every = _int_query(request, "every", API_LAPS_EVERY_DEFAULT, 1, API_LAPS_EVERY_MAX)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)

    output_format = request.query.get("format", "json")
    if output_format not in ("json", "csv", "fastf1"):
        return web.json_response({"error": f"invalid format: {output_format}"}, status=400)

    fields_raw = request.query.get("fields")
    if fields_raw:
        # 未知フィールド名はエラーにせず単に無視される(前方互換: 射影で自然に落ちる)。
        # ただし名前は英数字と _ だけ(#643: CSV の列見出しにそのまま出るので、数式などを書かせない)
        fields = tuple(f.strip() for f in fields_raw.split(',') if f.strip())
        if any(not _FIELD_NAME_RE.match(f) for f in fields):
            return web.json_response({"error": "invalid fields"}, status=400)
    elif output_format == "csv":
        fields = CSV_ALL_FIELDS  # CSV既定は全件(#174仕様書§2)。JSON既定(DEFAULT_LAP_FIELDS)とは別枠
    elif output_format == "fastf1":
        fields = FASTF1_FIELDS  # FastF1互換列のみ(#434 P2、予備調査報告§(b)の対応表準拠)
    else:
        fields = DEFAULT_LAP_FIELDS

    try:
        st = os.stat(filepath)
    except OSError:
        return web.json_response({"error": "not found"}, status=404)
    cache_key = (filepath, st.st_mtime_ns, st.st_size, fields, every, output_format)
    cached = _lap_detail_cache.get(cache_key)
    if cached is not None:
        body_data, samples_returned, samples_total, first, duration_ms, courses = cached
    else:
        try:
            result = await asyncio.to_thread(
                _load_lap_file, filepath, fields, every, output_format
            )
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
            logger.error(f"Corrupt lap file {name}: {e}")
            return web.json_response({"error": "corrupt file"}, status=500)
        body_data, samples_returned, samples_total, first, duration_ms, courses = result
        # 単一エントリがLAP_RESPONSE_CACHE_MAX_ENTRY_BYTESを超える場合は put() 内部で
        # 保持されない(大型ラップでメモリを圧迫しないため)。
        _lap_detail_cache.put(cache_key, result, len(body_data.encode('utf-8')))

    if output_format == "csv":
        csv_name = lap_stem(name) + '.csv'
        return web.Response(
            text=body_data, content_type='text/csv', charset='utf-8',
            headers={
                'Cache-Control': 'no-cache',
                'Content-Disposition': f'attachment; filename="{csv_name}"',
            }
        )

    if output_format == "fastf1":
        # #434 P2: FastF1互換CSV(既存csvダウンロードと別枠、ファイル名で区別)
        fastf1_name = lap_stem(name) + '_fastf1.csv'
        return web.Response(
            text=body_data, content_type='text/csv', charset='utf-8',
            headers={
                'Cache-Control': 'no-cache',
                'Content-Disposition': f'attachment; filename="{fastf1_name}"',
            }
        )

    # スキーマ世代: 2026-07系(v2)は lap_count を持つ。2026-02系(v1)は持たない。
    schema = "v2" if "lap_count" in first else "v1"
    course = None
    course_raw = first.get("course")
    if isinstance(course_raw, dict):
        course = {k: course_raw.get(k) for k in ("id", "name_ja", "name_en")}
    multi_course = _is_multi_course(courses)
    row = None
    if os.path.dirname(filepath) == LOG_DIR:
        row = (await asyncio.to_thread(_index_rows)).get(lap_stem(name))
    if row and row["course"]:
        # 走行軌跡で決めたレイアウトを優先する。記録に書かれた旧来の名前は、開始位置だけで決めた不正確なもの
        course = {k: row["course"][k] for k in ("id", "name_ja", "name_en")}
        multi_course = False

    meta.update({
        "samples_total": samples_total,
        "samples_returned": samples_returned,
        "every": every,
        "schema": schema,
        "course": course,
        "laptime_ms_approx": duration_ms,
        # #617: 記録が複数のコースを含むか(セッションをまたいだ古い記録)。REVIEW の一覧に印を出し、
        # ラップ推移・過去ベスト・予測の参照距離の候補から外す
        "courses": courses,
        "multi_course": multi_course,
        "on_track": row["on_track"] if row else None,
    })
    # samples は to_thread 内で直列化済み。meta だけここで dumps して結合する
    body = '{"meta": ' + json.dumps(meta) + ', "samples": ' + body_data + '}'
    return web.Response(
        text=body, content_type='application/json',
        headers={'Cache-Control': 'no-cache'}
    )


async def api_laps_import_handler(request):
    """POST /api/laps/import — 自前CSV(#174/#175形式)からラップをインポートする(#178)。

    multipart/form-data の "file" パートを受け取り、検証+逆変換(_parse_and_convert_csv)を
    to_thread で実行後、既存v2スキーマ(JSONサンプル配列)として IMPORT_LOG_DIR
    (gt7data_imported/)へ保存する。実記録データ(LOG_DIR)には一切書き込まない
    (#177調査報告§4のリスク対策)。ライブ受信経路(telemetry.py/decoder.py/websocket)には
    一切触れない。
    """
    if _cross_site_request(request):
        # multipart/form-data は CORS のプリフライトなしで送れる(#642)。外部ページから
        # ユーザーのブラウザ経由で取り込ませない
        return web.json_response({"error": "forbidden origin"}, status=403)
    if await asyncio.to_thread(_import_dir_bytes) >= IMPORT_MAX_TOTAL_BYTES:
        return web.json_response(
            {"error": f"import storage full (max {IMPORT_MAX_TOTAL_BYTES} bytes in {IMPORT_LOG_DIR})"},
            status=507)
    try:
        reader = await request.multipart()
    except Exception:
        return web.json_response({"error": "invalid multipart request"}, status=400)

    field = None
    async for part in reader:
        if part.name == "file":
            field = part
            break
    if field is None:
        return web.json_response({"error": "missing 'file' field"}, status=400)

    chunks = []
    total = 0
    while True:
        chunk = await field.read_chunk(size=65536)
        if not chunk:
            break
        total += len(chunk)
        if total > IMPORT_MAX_UPLOAD_BYTES:
            return web.json_response(
                {"error": f"file too large (max {IMPORT_MAX_UPLOAD_BYTES} bytes)"}, status=413
            )
        chunks.append(chunk)

    try:
        text = b"".join(chunks).decode("utf-8-sig")
    except UnicodeDecodeError:
        return web.json_response({"error": "file is not valid UTF-8"}, status=400)

    try:
        samples = await asyncio.to_thread(_parse_and_convert_csv, text)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)

    filename = await asyncio.to_thread(_write_imported_lap, samples)
    if filename is None:
        return web.json_response({"error": "could not allocate a unique filename"}, status=500)

    logger.info(f"Imported lap data: {IMPORT_LOG_DIR}/{filename} ({len(samples)} samples)")
    return web.json_response({"file": filename, "samples": len(samples)}, status=201)


# ================================================================
#  ラップタイム予測ライブ推論API (#434 P5 Stage2)
#
#  train_laptime_model.py(オフライン学習パイプライン)が生成した学習済みモデルを
#  用いた読み取り専用の推論エンドポイント。ライブ受信経路(decoder.py/telemetry.py/
#  telemetry_background_task/broadcast_to_clients/broadcast_consumer_task、
#  P1/P1-b実装分)には一切触れない、独立したモジュールレベル関数。
#
#  品質ゲート(采指示2026-08-02厳守): MAE%が QUALITY_GATE_MAE_PCT(train_laptime_model.py
#  で定義、既定3.0)を超えるコース×車種の組み合わせは本APIから一切提供しない
#  (中間帯の個別許容なし)。閾値判定はtrain_laptime_model.py側で完結しており、
#  models/gated_groups.json に事前フィルタ済みの許可リストとして書き出される。
#  本APIはそのリストに存在する組み合わせのみを扱う(ここで閾値を再判定しない)。
# ================================================================

PREDICT_MODEL_DIR = "models"
PREDICT_GATED_GROUPS_FILE = os.path.join(PREDICT_MODEL_DIR, "gated_groups.json")
PREDICT_PLAUSIBLE_FRAC = 0.30   # 予測が学習時のラップタイム中央値から±30%超なら提供しない(#560)

# PREDICT_FEATURE_COLUMNS: lapstore.FEATURE_COLUMNSのalias(train_laptime_model.pyの
# FEATURE_COLUMNSと同一オブジェクトのため、手書きコピーによる食い違い(#560と同種の
# train/serve mismatch)が構造的に起きない、#574)。
PREDICT_FEATURE_COLUMNS = FEATURE_COLUMNS

# 各特徴量列(PREDICT_FEATURE_COLUMNS)に対応する /api/predict/laptime のクエリパラメータ名。
# progress_fractionのみクエリ名が"progress"(laptime-predict.jsとの既存互換)。
PREDICT_FEATURE_QUERY_PARAMS = FEATURE_QUERY_PARAMS

# 各クエリパラメータの妥当値範囲(lo, hi)。Noneは下限/上限なし。既存の検証ルールを維持する。
PREDICT_FEATURE_RANGES = {
    "progress": (0.0, 1.0),
    "avg_speed_kmh": (0.0, None),
    "max_speed_kmh": (0.0, None),
    "avg_throttle_pct": (0.0, 100.0),
    "avg_brake_pct": (0.0, 100.0),
    "avg_tyre_temp": (None, None),
}


LAYOUT_NAME_MAX = 60


async def api_layouts_handler(request):
    """GET /api/layouts — 走行軌跡から見つけたレイアウトの一覧。"""
    def load():
        return [{"id": lay.id, "course_id": "layout_%d" % lay.id, "name": lay.name,
                 "display_name": lay.display_name(), "distance_m": round(lay.distance), "laps": lay.laps}
                for lay in _read_live_layouts()]
    return web.json_response({"layouts": await asyncio.to_thread(load)}, headers={'Cache-Control': 'no-cache'})


async def api_layout_rename_handler(request):
    """POST /api/layouts/{id} {"name": "..."} — レイアウトに名前を付ける(空文字で既定の名前に戻す)。"""
    if _cross_site_request(request):
        return web.json_response({"error": "cross-site request rejected"}, status=403)
    try:
        layout_id = int(request.match_info["id"])
        name = (await request.json())["name"]
        if not isinstance(name, str):
            raise TypeError("name must be a string")
    except (ValueError, KeyError, TypeError):
        return web.json_response({"error": "body must be {\"name\": string}"}, status=400)
    name = re.sub(r'[\x00-\x1f\x7f]', '', name).strip()
    if len(name) > LAYOUT_NAME_MAX:
        return web.json_response({"error": f"name is too long (max {LAYOUT_NAME_MAX})"}, status=400)
    if not os.path.exists(os.path.join(LOG_DIR, lapindex.INDEX_NAME)) or \
            not await asyncio.to_thread(lapindex.rename_layout, LOG_DIR, layout_id, name):
        return web.json_response({"error": "not found"}, status=404)
    await _reload_live_layouts()
    return web.json_response({"id": layout_id, "name": name})


# gated_groups.json の解析済み内容のキャッシュ(#573、(mtime_ns, size)がキー)。
# 1秒ごとに呼ばれるAPIのため、ファイルが変わっていない間は毎回のopen+json.loadを避ける。
_gated_groups_cache = _StatCache(maxsize=1)


def _load_gated_groups():
    """品質ゲート済みグループ一覧(models/gated_groups.json)を読み込む(#434 P5 Stage2)。

    train_laptime_model.pyが生成する小さな許可リストファイル。ファイル不在・破損時は
    空dict(=全リクエストが404、安全側にフォールバック)。再学習でファイルが更新された
    場合も、次回呼び出しで(mtime_ns, size)の変化を検知し読み直す(サーバー再起動不要、#573)。
    """
    try:
        st = os.stat(PREDICT_GATED_GROUPS_FILE)
    except OSError:
        return {}

    def loader():
        try:
            with open(PREDICT_GATED_GROUPS_FILE) as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load {PREDICT_GATED_GROUPS_FILE}: {e}")
            return {}

    return _gated_groups_cache.get_or_load(
        PREDICT_GATED_GROUPS_FILE, (st.st_mtime_ns, st.st_size), loader
    )


def _float_query_required(request, name, lo=None, hi=None):
    """必須の浮動小数点クエリパラメータを取得する(#434 P5 Stage2)。

    欠落・非数値・非有限値(NaN/inf)・範囲外はValueError(呼び出し元で400に変換する)。
    """
    raw = request.query.get(name)
    if raw is None or raw == "":
        raise ValueError(f"missing required query parameter: {name}")
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"invalid float for {name}: {raw!r}")
    if not math.isfinite(value):
        # NaN は「lo より小さい/hi より大きい」がどちらも偽になり、範囲チェックを素通りするため拒否する
        raise ValueError(f"{name} must be finite: {raw!r}")
    if lo is not None and value < lo or hi is not None and value > hi:
        raise ValueError(f"{name} out of range [{lo},{hi}]: {value}")
    return value


# ロード済みjoblibモデルのキャッシュ(#573、(path, mtime_ns, size)がキー)。本APIは
# 1秒ごとに呼ばれるため、モデルファイルが変わっていない間はjoblib.loadの
# デシリアライズコストを避ける。再学習でファイルが置き換わった場合も、次回呼び出しで
# (mtime_ns, size)の変化を検知し読み直す(サーバー再起動不要)。
# 複数のコース×車種を同時に推論し得るため、少数件のLRUで複数モデルを保持する。
PREDICT_MODEL_CACHE_MAXSIZE = 32
_model_cache = _StatCache(maxsize=PREDICT_MODEL_CACHE_MAXSIZE)


def _predict_laptime(model_path, feature_values):
    """joblibモデルをロードし推論する(#434 P5 Stage2、同期関数)。

    joblib.load()のデシリアライズコストがイベントループを塞がないよう、
    呼び出し元は必ずasyncio.to_thread経由で呼ぶこと(既存の_load_lap_fileと同じ方針)。
    ロード済みモデルは_model_cacheで(path, mtime_ns, size)をキーに再利用する(#573)。
    _StatCache.get_or_loadはasyncio.to_thread経由の並行呼び出しに対して安全。
    """
    st = os.stat(model_path)  # 不在時はFileNotFoundError(呼び出し元が500へ変換、従来どおり)
    model = _model_cache.get_or_load(
        model_path, (st.st_mtime_ns, st.st_size), lambda: joblib.load(model_path)
    )
    prediction = model.predict([feature_values])
    return float(prediction[0])


def _diag_clip(value, depth=0):
    """診断ログへ書く値を、長さ・要素数・深さで切り詰める(受け取った値は信用しない)。"""
    if depth >= DIAG_CLIP_DEPTH:
        return None
    if isinstance(value, str):
        return value[:DIAG_CLIP_STR]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_diag_clip(v, depth + 1) for v in value[:DIAG_CLIP_ITEMS]]
    if isinstance(value, dict):
        return {str(k)[:DIAG_CLIP_STR]: _diag_clip(v, depth + 1)
                for k, v in list(value.items())[:DIAG_CLIP_ITEMS]}
    return str(value)[:DIAG_CLIP_STR]


def _diag_append(line):
    """診断ログへ1行追記する(同期I/O。to_thread から呼ぶ)。上限超過で .1 へ世代交代。"""
    os.makedirs(DIAG_LOG_DIR, exist_ok=True)
    path = os.path.join(DIAG_LOG_DIR, DIAG_LOG_NAME)
    try:
        if os.path.getsize(path) > DIAG_MAX_LOG_BYTES:
            os.replace(path, path + ".1")
    except FileNotFoundError:
        pass
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)


async def api_diag_handler(request):
    """POST /api/diag: ブラウザの計測値(JSON オブジェクト)を診断ログへ追記する(#558)。

    書き込み先は固定(DIAG_LOG_DIR/DIAG_LOG_NAME)で、クライアントはパスを指定できない。
    サイズ・頻度・長さを制限し、既存のテレメトリ受信・記録・配信には一切触れない。
    """
    if _cross_site_request(request):
        return web.json_response({"error": "forbidden origin"}, status=403)
    ip = request.remote or "?"
    now = time.monotonic()
    if now - _diag_last_ts.get(ip, -1e9) < DIAG_MIN_INTERVAL_S:
        return web.json_response({"error": "too many requests"}, status=429)

    body = await request.content.read(DIAG_MAX_BODY_BYTES + 1)
    if len(body) > DIAG_MAX_BODY_BYTES:
        return web.json_response({"error": "payload too large"}, status=413)
    try:
        payload = json.loads(body)
    except Exception:
        return web.json_response({"error": "invalid json"}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "json object required"}, status=400)

    if len(_diag_last_ts) > 1000:
        _diag_last_ts.clear()          # IP の記録が際限なく増えないようにする
    _diag_last_ts[ip] = now

    record = {
        "received_at": datetime.now().isoformat(timespec="milliseconds"),
        "ip": ip,
        "data": _diag_clip(payload),
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        await asyncio.to_thread(_diag_append, line)
    except OSError as e:
        logging.warning("diag log write failed: %s", e)
        return web.json_response({"error": "write failed"}, status=500)
    return web.Response(status=204)


async def api_predict_laptime_handler(request):
    """GET /api/predict/laptime — 品質ゲート済み(MAE<=3%)グループのみラップタイムを
    推論する(#434 P5 Stage2)。

    クエリ: course, car_id(組み合わせの特定) / progress, avg_speed_kmh, max_speed_kmh,
    avg_throttle_pct, avg_brake_pct, avg_tyre_temp(train_laptime_model.pyと同じ特徴量)。
    品質ゲート対象外(MAE>3%・未学習の組み合わせ)は404。
    """
    course = request.query.get("course")
    car_id_raw = request.query.get("car_id")
    if not course or not car_id_raw:
        return web.json_response({"error": "course and car_id are required"}, status=400)

    gated = _load_gated_groups()
    key = f"{course}__{car_id_raw}"
    group = gated.get(key)
    if group is None:
        return web.json_response(
            {"error": "no quality-gated model for this course/car_id combination"},
            status=404,
        )

    try:
        # PREDICT_FEATURE_COLUMNS(= lapstore.FEATURE_COLUMNS、学習時の列順)を
        # そのまま辿って特徴量ベクトルを組むため、推論側の列順が学習側と自然に一致する
        # (手書きの並び替えで食い違う余地を無くす、#574)。検証ルール・範囲・エラー
        # メッセージは以前と同一(PREDICT_FEATURE_RANGESに列ごとの範囲を集約)。
        feature_values = [
            _float_query_required(
                request, PREDICT_FEATURE_QUERY_PARAMS[column],
                lo=PREDICT_FEATURE_RANGES[PREDICT_FEATURE_QUERY_PARAMS[column]][0],
                hi=PREDICT_FEATURE_RANGES[PREDICT_FEATURE_QUERY_PARAMS[column]][1],
            )
            for column in PREDICT_FEATURE_COLUMNS
        ]
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)

    try:
        predicted_ms = await asyncio.to_thread(_predict_laptime, group["model_path"], feature_values)
    except Exception as e:
        logger.error(f"Prediction failed for {key}: {e}", exc_info=True)
        return web.json_response({"error": "prediction failed"}, status=500)

    # #560: 学習時の周回の分布から大きく外れる予測は、モデルが今の記録に合っていない
    # (記録の入れ替わり・コース識別の食い違い等)とみなし、提供しない。
    # 「モデルが無い」(404、フロントは5分間問い合わせを止める)とは別の422にする: 序盤の
    # 進行度など、学習時の範囲外の入力で1回だけ外れた場合に、健全なモデルの表示を止めないため。
    # 非有限値(NaN/inf)も、比較が常に偽になって素通りしないよう、同じく提供しない。
    median_ms = group.get("median_laptime_ms")
    if not math.isfinite(predicted_ms) or (
            median_ms and abs(predicted_ms - median_ms) / median_ms > PREDICT_PLAUSIBLE_FRAC):
        logger.warning(
            f"Implausible prediction withheld for {key}: {predicted_ms!r}ms vs median {median_ms!r}ms"
        )
        return web.json_response(
            {"error": "prediction is implausible for this course/car_id combination"},
            status=422,
        )

    return web.json_response(
        {
            "course": course,
            "car_id": group.get("car_id", car_id_raw),
            "predicted_laptime_ms": round(predicted_ms, 1),
            "mae_ms": group["mae_ms"],
            "mae_pct": group["mae_pct"],
            "n_laps": group["n_laps"],
            "algorithm": group.get("algorithm"),
            "trained_at": group.get("trained_at"),   # 学習した日時(ISO)。画面で「学習 N 日前」に使う(#626)
        },
        headers={'Cache-Control': 'no-cache'},
    )


@web.middleware
async def logging_middleware(request, handler):
    start_time = datetime.now()
    try:
        response = await handler(request)
        duration = (datetime.now() - start_time).total_seconds()
        logger.info(f"{request.method} {_log_path(request)} -> {response.status} ({duration:.3f}s)")
        return response
    except web.HTTPException as e:
        duration = (datetime.now() - start_time).total_seconds()
        logger.warning(f"{request.method} {_log_path(request)} -> {e.status} ({duration:.3f}s)")
        raise
    except Exception as e:
        duration = (datetime.now() - start_time).total_seconds()
        logger.error(f"{request.method} {_log_path(request)} -> ERROR ({duration:.3f}s): {e}", exc_info=True)
        raise


async def telemetry_supervisor():
    """telemetry_background_task を監視し、異常終了時に再起動する安全網。

    従来構造では telemetry_background_task が例外で終了するとテレメトリ受信が
    完全に停止し、かつそれに気づく手段がなかった（asyncio.create_task は一度きり）。
    本関数はタスク終了を検知し、バックオフ付きで再起動する。

    再起動ポリシー:
      - 連続失敗が続く場合は指数バックオフ（最大60秒）で再試行
      - CancelledError は再起動せずそのまま終了（シャットダウン時）
    """
    backoff = 1.0
    max_backoff = 60.0
    while True:
        task = asyncio.create_task(telemetry_background_task())
        try:
            await task
        except asyncio.CancelledError:
            # サーバーシャットダウン等の正常キャンセル → 再起動しない
            logger.info("Telemetry task cancelled, supervisor exiting.")
            raise
        except Exception:
            # telemetry_background_task 内で catch されなかった例外（通常は catch 済みで
            # タスクは正常終了するが、念のためここでも捕捉）
            logger.exception(
                f"Telemetry task crashed, restarting in {backoff:.0f}s..."
            )
        else:
            # 正常終了（finally まで到達）した場合も再起動
            logger.warning(
                f"Telemetry task ended unexpectedly, restarting in {backoff:.0f}s..."
            )

        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, max_backoff)


async def on_startup(app):
    """アプリ起動時にテレメトリ監視タスクを開始する。

    生成した supervisor タスクは _telemetry_supervisor_task に保持し、
    on_cleanup で明示的にキャンセル・待機してクリーンに終了させる。
    """
    global _telemetry_supervisor_task
    logger.info("Starting telemetry background task (supervised)...")
    _telemetry_supervisor_task = asyncio.create_task(telemetry_supervisor())
    request_index_update()      # 索引に無い記録を足す(初回は全記録。別プロセスで低い優先度)


async def on_cleanup(app):
    """アプリ終了時にテレメトリ監視タスクをキャンセルしてクリーンアップする。

    telemetry_supervisor は CancelledError を「正常なシャットダウン」として扱い、
    そのまま終了する設計。本フックがそのキャンセルを発火する唯一の経路。
    プロセス終了時の asyncio の暗黙タスク破棄に頼らない明示的な終了処理。
    """
    global _telemetry_supervisor_task
    if _telemetry_supervisor_task is not None and not _telemetry_supervisor_task.done():
        _telemetry_supervisor_task.cancel()
        try:
            await _telemetry_supervisor_task
        except asyncio.CancelledError:
            pass
        logger.info("Telemetry supervisor shut down.")
    _telemetry_supervisor_task = None
    if _index_task is not None and not _index_task.done():
        _index_task.cancel()
        try:
            await _index_task
        except asyncio.CancelledError:
            pass


def build_ssl_context():
    """設定された証明書/鍵が存在すればSSLコンテキストを構築する。無ければNone（平文HTTP）。"""
    cert = CONFIG.get("ssl_cert")
    key = CONFIG.get("ssl_key")
    if not cert or not key:
        return None
    if not (os.path.isfile(cert) and os.path.isfile(key)):
        logger.warning(f"SSL cert/key not found (cert={cert}, key={key}); falling back to HTTP")
        return None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


def build_app(with_telemetry=True):
    """HTTP/WS のルートを登録したアプリを返す(#622)。

    with_telemetry=False では UDP の受信(telemetry_supervisor)を起動しない。テスト
    (tests/test_http_api.py)が HTTP の挙動だけを確かめるために使う。
    """
    app = web.Application(middlewares=[logging_middleware])
    # 読み出しAPIはワイルドカード静的ルート(/{filename})より前に登録する
    app.router.add_get('/api/laps', api_laps_list_handler)
    app.router.add_post('/api/laps/import', api_laps_import_handler)
    app.router.add_get('/api/laps/{file}', api_lap_detail_handler)
    app.router.add_get('/api/layouts', api_layouts_handler)
    app.router.add_post('/api/layouts/{id:\\d+}', api_layout_rename_handler)
    app.router.add_get('/api/predict/laptime', api_predict_laptime_handler)
    app.router.add_post('/api/diag', api_diag_handler)
    app.router.add_get('/', index_handler)
    app.router.add_get('/engineer', engineer_handler)
    app.router.add_get('/ws', websocket_handler)
    app.router.add_get('/{filename:.*}', static_handler)
    if with_telemetry:
        app.on_startup.append(on_startup)
        app.on_cleanup.append(on_cleanup)
    return app


def main():
    port = CONFIG.get("http_port", 8080)
    ssl_context = build_ssl_context()
    scheme = "https" if ssl_context else "http"
    ws_scheme = "wss" if ssl_context else "ws"

    app = build_app()

    logger.info(f"Starting GT7 Dashboard Server on port {port}...")
    logger.info(f"{scheme.upper()}: {scheme}://0.0.0.0:{port}")
    logger.info(f"WebSocket: {ws_scheme}://0.0.0.0:{port}/ws")

    # access_log=None: アクセスログは logging_middleware が出すため、
    # aiohttp デフォルトの access log と二重出力になるのを抑止する
    web.run_app(app, host='0.0.0.0', port=port, ssl_context=ssl_context, access_log=None)


if __name__ == "__main__":
    main()
