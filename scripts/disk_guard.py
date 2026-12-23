#!/usr/bin/env python3
"""ディスク使用率監視(gt7data肥大化の再発防止 / Redmine #124関連)。

2026-09-15: gt7data_rotate.py --apply が50%セーフティで6週連続abortし
続けたが、Discord通知用 `message` CLIもメール送信も未設定でcronから誰にも
届かず、誰も気づかないままgt7dataが73GBまで肥大化しディスクが100%に達し、
openclawゲートウェイまで巻き添えでクラッシュした。

このスクリプトは rotate の成否に依存しない独立系統として、ディスク使用率
そのものを直接監視する(原因がgt7data以外でも検知できる)。

段階的対応:
  - WARN_PCT (85%): アラート通知のみ + 期限切れtrash(trash_days超過分。
    既存ポリシーで承認済みの物理削除)を掃除。
  - EMERGENCY_PCT (90%): アラートを即時発報 + gt7dataの新規対象を
    trashへ退避(50%セーフティは当日の手動対応と同じ手法でバッチ分割して
    回避。ただし物理削除はしない=14日猶予は維持)。
    退避の前に周回の索引を更新する。索引を使えないときはベスト周回を保護できないので、
    退避せず critical で通知する。索引のロックは LOCK_WAIT_S だけ待つ(緊急通知を遅らせない)。
    読めていない記録の大きさは容量の計算に入れず、件数と合計サイズを(新しく増えたときだけ)通知する。
    非期限切れtrashの早期物理削除は本スクリプトでは行わない
    (本家スクリプトの「上書きフラグを意図的に設けない」設計意図を尊重し、
    最終判断は常に人に委ねる)。

監視対象(#557で追加): 「/」に加え、gt7data の実体が載るファイルシステムも監視する。
2026-09-15 以降 gt7data は別マウント(/data)へ移されており、「/」だけを見ていると
gt7data 側の肥大化を検知できないため。閾値の判定は両者のうち高い方で行う。
緊急時の退避(trashへの移動)は、gt7data が載るFSが緊急水準のときだけ行う
(「/」だけが高い場合は、gt7data の退避では空き容量が増えないため、通知のみ)。

週次ジョブの見張り(#632で追加): 週次ローテーション(root cron 日曜 03:00)と予測モデルの
再学習(利用者 cron 日曜 04:00)は、実行されなかったときに何も起きない(crontab の行の消失、
cron の停止、ラッパーの起動失敗)。本スクリプト(4 時間ごとに稼働)が scripts/logs の
各ラッパーが実行のたびに書く目印 .rotate_last_run / .retrain_last_run(ISO 時刻)を見て、
WEEKLY_STALE_DAYS より古ければ通知する。目印が無いときは rotate_*.log / retrain_*.log の
名前の日付で代替する(本家 gt7data_rotate.py は手動の dry-run でもログを書くので、目印の方が確か。
mtime は復元やコピーで変わるので使わない)。どちらも無い種類は見ない(初回の誤報を防ぐ)。
ディスク使用率の判定とは独立に動き、見張りの失敗で使用率の判定・退避を止めない。
"""
import json
import os
import re
import shutil
import sys
from datetime import datetime, timedelta

sys.path.insert(0, "/home/abem/Projects/gt7/gt7_tool/scripts")
from alert_notify import alert
import gt7data_rotate as R

REPO_ROOT = "/home/abem/Projects/gt7/gt7_tool"
DATA_DIR = os.path.join(REPO_ROOT, "gt7data")
TRASH_DIR = os.path.join(REPO_ROOT, "gt7data_trash")
CONFIG_PATH = os.path.join(REPO_ROOT, "config.json")
LOG_DIR = os.path.join(REPO_ROOT, "scripts", "logs")
STATE_FILE = os.path.join(LOG_DIR, "disk_guard_state.json")

WARN_PCT = 85
EMERGENCY_PCT = 90
BATCH = 1200
LOCK_WAIT_S = 60      # 別の索引の更新を待つ上限。超えたら退避せずに通知する
COOLDOWN_HOURS = {"warn": 12, "emergency": 3, "failed": 3, "stale": 24}

# 週次ジョブ: ログ名の接頭辞 → 説明(通知文に使う)。ログ名は <接頭辞>_YYYYMMDD_HHMMSS.log
WEEKLY_STALE_DAYS = 8
WEEKLY_JOBS = {
    "rotate": "週次ローテーション(root cron 日曜 03:00、rotate_cron_wrapper.py)",
    "retrain": "予測モデルの再学習(利用者 abem の cron 日曜 04:00、retrain_cron_wrapper.py)",
}
_LOG_NAME = re.compile(r"^(rotate|retrain)_\d{8}_\d{6}\.log$")


def disk_pct(path="/"):
    du = shutil.disk_usage(path)
    return du.used / du.total * 100, du.free / (1024 ** 3)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    """状態(通知のクールダウン)を書く。書けなくても(「/」が満杯等)監視・退避は続ける。
    その場合は次回も通知が出る(クールダウンが効かない)だけで、通知が消えるよりはよい。"""
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
    except OSError as e:
        print(f"disk_guard: cannot write {STATE_FILE}: {e}")


def should_alert(state, level):
    last = state.get(f"last_alert_{level}")
    if not last:
        return True
    return datetime.now() - datetime.fromisoformat(last) >= timedelta(
        hours=COOLDOWN_HOURS[level])


def mark_alerted(state, level):
    state[f"last_alert_{level}"] = datetime.now().isoformat()
    save_state(state)


class IndexUnusable(Exception):
    """周回の索引を使えない(ベスト周回がどれか分からない)。"""


def emergency_stage_to_trash(retention):
    """新規対象をtrashへ退避する(物理削除はしない)。50%セーフティの
    バッチ回避手法は2026-09-15の手動対応(staged_rotate.py)と同一。"""
    now = datetime.now()
    try:
        R.lapindex.update_index(DATA_DIR, log=print, lock_timeout=LOCK_WAIT_S)
        keep = R.protected_names(DATA_DIR, retention)
        unreadable = R.unreadable_files(DATA_DIR)
    except Exception as e:
        raise IndexUnusable(f"{type(e).__name__}: {e}") from e
    if unreadable:
        print(f"disk_guard: 読み取れない記録 {len(unreadable)} 件は、退避の対象から外します")
    R.notify_unreadable(DATA_DIR, unreadable, LOG_DIR, send=alert)
    dest = os.path.join(TRASH_DIR, now.strftime("%Y%m%d"))
    os.makedirs(dest, exist_ok=True)
    moved_total = 0
    for _ in range(20):  # 暴走防止の上限(candidates全件を回るには十分な回数)
        candidates, _ = R.scan_candidates(DATA_DIR)
        targets, _ = R.select_targets(candidates, keep, retention, now, unreadable)
        if not targets:
            break
        batch = targets[:BATCH]
        for c, _ in batch:
            os.rename(os.path.join(DATA_DIR, c["name"]),
                      os.path.join(dest, c["name"]))
        moved_total += len(batch)
    return moved_total


def data_disk():
    """gt7data の実体が載るFSの (使用率, 空きGB, 「/」と同一FSか)。取得できなければ None。"""
    try:
        same = os.stat(DATA_DIR).st_dev == os.stat("/").st_dev
        pct, free = disk_pct(DATA_DIR)
        return pct, free, same
    except Exception as e:
        print(f"disk_guard: cannot stat {DATA_DIR}: {e}")
        return None


def last_run_age_days(prefix, now):
    """週次ジョブの最後の実行からの経過日数。
    ラッパーが書く目印 .<prefix>_last_run(ISO 時刻)を優先し、無い・壊れているときは
    <prefix>_YYYYMMDD_HHMMSS.log の名前の日付の最新で代替する。どちらも無い・読めないときは None。"""
    marker = os.path.join(LOG_DIR, f".{prefix}_last_run")
    try:
        with open(marker) as f:
            return (now - datetime.fromisoformat(f.read().strip())).total_seconds() / 86400
    except (OSError, ValueError):
        pass
    try:
        names = [n for n in os.listdir(LOG_DIR) if _LOG_NAME.match(n) and n.startswith(prefix + "_")]
    except OSError as e:
        print(f"disk_guard: cannot read {LOG_DIR}: {e}")
        return None
    stamps = []
    for n in names:
        try:
            stamps.append(datetime.strptime(n[len(prefix) + 1:-len(".log")], "%Y%m%d_%H%M%S"))
        except ValueError:
            pass
    if not stamps:
        return None
    return (now - max(stamps)).total_seconds() / 86400


def check_weekly_jobs(state, now=None):
    """週次ジョブのログが古ければ通知する。古いジョブの数を返す。"""
    now = now or datetime.now()
    stale = []
    for prefix, label in WEEKLY_JOBS.items():
        age = last_run_age_days(prefix, now)
        if age is not None and age > WEEKLY_STALE_DAYS:
            stale.append(f"{label}: 最後の実行から {age:.0f} 日")
    if not stale:
        return 0
    print("weekly jobs stale: " + " / ".join(stale))
    if should_alert(state, "stale"):
        alert(
            "週次ジョブが実行されていない (gt7data_guard)",
            "; ".join(stale) + f"。{WEEKLY_STALE_DAYS} 日以内に実行された記録が {LOG_DIR} にありません。"
            "crontab -l(abem)/ sudo crontab -l(root)の行と cron の稼働を確認してください。",
            urgency="normal",
        )
        mark_alerted(state, "stale")
    return len(stale)


def main():
    state = load_state()
    try:
        check_weekly_jobs(state)
    except Exception as e:      # noqa: BLE001  見張りの失敗(状態ファイルの書き込み不能など)で退避を止めない
        print(f"disk_guard: weekly job check failed: {e}")

    root_pct, root_free = disk_pct("/")
    line = (f"{datetime.now():%Y-%m-%d %H:%M:%S} disk / = {root_pct:.1f}% "
            f"(free {root_free:.1f}GB)")
    data = data_disk()
    if data is None or data[2]:
        # gt7data が「/」と同一FS(または取得不能): 従来どおり「/」のみで判定
        data_pct, data_free = root_pct, root_free
    else:
        data_pct, data_free = data[0], data[1]
        line += (f" ; disk {os.path.realpath(DATA_DIR)} = {data_pct:.1f}% "
                 f"(free {data_free:.1f}GB)")
    print(line)

    # 判定は高い方のFSで行う
    if data_pct > root_pct:
        pct, free_gb, hot = data_pct, data_free, os.path.realpath(DATA_DIR)
    else:
        pct, free_gb, hot = root_pct, root_free, "/"
    if pct < WARN_PCT:
        return 0

    retention = R.load_retention_config(CONFIG_PATH)
    purged = R.purge_trash(TRASH_DIR, retention["trash_days"], apply=True,
                            now=datetime.now()) if retention else []
    if purged:
        print(f"purged expired trash: {purged}")

    if pct < EMERGENCY_PCT:
        if should_alert(state, "warn"):
            alert(
                "ディスク使用率 警告 (gt7data_guard)",
                f"{hot} が{pct:.1f}%使用中(空き{free_gb:.1f}GB)。"
                f"gt7data rotateログの確認を推奨します。"
                f"期限切れtrash自動削除: {len(purged)}件。",
                urgency="normal",
            )
            mark_alerted(state, "warn")
        return 0

    # EMERGENCY_PCT 以上
    # 退避は gt7data が載るFSが緊急水準のときだけ(「/」だけが高い場合は空き容量が増えない)
    moved, problem = 0, None
    data_is_hot = data_pct >= EMERGENCY_PCT
    if (data_is_hot and retention and retention.get("enabled")
            and os.access(DATA_DIR, os.W_OK)):
        try:
            moved = emergency_stage_to_trash(retention)
        except IndexUnusable as e:
            problem = f"周回の索引を使えずベスト周回を保護できないため、gt7data は退避していません({e})。"
        except Exception as e:      # noqa: BLE001  失敗しても通知はする
            problem = f"gt7data の退避が途中で失敗しました({type(e).__name__}: {e})。"
        if problem:
            print(f"disk_guard: {problem}")
    pct_after, free_after = disk_pct(hot)
    print(f"emergency: moved {moved} files to trash; "
          f"disk {hot} now {pct_after:.1f}% (free {free_after:.1f}GB)")

    # 退避できなかった通知は、直前の通常の緊急通知のクールダウンに隠されないようにする
    level = "failed" if problem else "emergency"
    if should_alert(state, level):
        if problem:
            detail = problem + "至急確認してください。"
        elif data_is_hot:
            detail = (f"gt7data新規対象{moved}件をtrashへ退避しましたが、"
                      f"trashはディスク上に残るため空き容量はまだ増えていません"
                      f"(現在{pct_after:.1f}%/空き{free_after:.1f}GB)。"
                      f"trashの早期物理削除が必要か至急確認してください。")
        else:
            detail = (f"gt7dataが載るFSは{data_pct:.1f}%で緊急水準ではないため退避していません。"
                      f"{hot} のgt7data以外のデータが原因の可能性があります。至急確認してください。")
        alert(
            "ディスク使用率 緊急 (gt7data_guard)",
            f"{hot} が{pct:.1f}%使用(空き{free_gb:.1f}GB)。{detail}",
            urgency="critical",
        )
        mark_alerted(state, level)
    return 0


if __name__ == "__main__":
    sys.exit(main())
