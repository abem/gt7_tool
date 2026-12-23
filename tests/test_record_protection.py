"""記録の保護(#2373): .rotate_keep と圧縮、索引の読み取り失敗と大きさの上限、圧縮の中断、緊急退避。

    python -m pytest tests/test_record_protection.py
"""
import fcntl
import gzip
import importlib.util
import json
import os
import sys
import threading
import time

import pytest

from test_lapindex import REPO, lap, ring, rotate, write

import lapindex
import lapstore

SCRIPTS = os.path.join(REPO, "scripts")


def _load(name):
    sys.path.insert(0, SCRIPTS)
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


compress = _load("compress_laps")
guard = _load("disk_guard")

BEST_1 = {"keep_best_laps": 1}


@pytest.fixture
def d(tmp_path):
    p = tmp_path / "gt7data"
    p.mkdir()
    return p


# ---------------------------------------------------------------- 指摘1: .rotate_keep と圧縮

@pytest.mark.parametrize("listed_gz", [False, True])
def test_keep_list_matches_regardless_of_compression(d, listed_gz):
    name = write(d, 1, lap(ring(400, 300), dt=0.2), gz=not listed_gz)   # 実ファイルは、一覧と違う拡張子
    listed = lapstore.lap_stem(name) + (".json.gz" if listed_gz else ".json")
    (d / ".rotate_keep").write_text("# pin\n" + listed + "\n")
    assert name in rotate.protected_names(str(d), BEST_1)


def test_keep_list_survives_compress_laps(d):
    name = write(d, 1, lap(ring(400, 300), dt=0.2), gz=False)
    (d / ".rotate_keep").write_text(name + "\n")
    compress.compress_one(str(d / name))
    assert name + ".gz" in rotate.protected_names(str(d), BEST_1)


# ---------------------------------------------------------------- 指摘3: 読み取りの失敗

def _failing_reader(monkeypatch, exc):
    calls = []

    def boom(path):
        calls.append(path)
        raise exc
    monkeypatch.setattr(lapstore, "read_lap", boom)
    return calls


@pytest.mark.parametrize("exc", [OSError(5, "Input/output error"), MemoryError()])
def test_transient_read_failure_is_retried(d, monkeypatch, exc):
    name = write(d, 1, lap(ring(400, 300)))
    real = lapstore.read_lap
    _failing_reader(monkeypatch, exc)
    for _ in range(5):                                  # 環境の失敗は、何回続いても諦めない
        lapindex.update_index(str(d))
    monkeypatch.setattr(lapstore, "read_lap", real)
    assert lapindex.update_index(str(d)) == (1, 0)
    assert lapindex.lap_rows(str(d))[lapstore.lap_stem(name)]["complete"] is True
    assert lapindex.unreadable(str(d)) == {}


def test_broken_recording_is_not_reread_forever(d, monkeypatch):
    bad = d / "2026-12-01_11_00_00_CAR-63_Lap-2.json.gz"
    bad.write_bytes(b"\x1f\x8bbroken")
    real, calls = lapstore.read_lap, []
    monkeypatch.setattr(lapstore, "read_lap", lambda p: (calls.append(p), real(p))[1])
    for _ in range(10):
        lapindex.update_index(str(d))
    assert len(calls) == lapindex.MAX_PARSE_ATTEMPTS
    bad.write_bytes(gzip.compress(json.dumps(lap(ring(400, 300))).encode()))    # 直された記録は読み直す
    assert lapindex.update_index(str(d)) == (1, 0)
    assert lapindex.unreadable(str(d)) == {}


def test_unreadable_recording_is_never_a_rotation_target(d, tmp_path, monkeypatch, caplog):
    for i in range(1, 4):
        write(d, i, lap(ring(400, 300)))
    bad = d / "2026-12-01_11_00_00_CAR-63_Lap-2.json.gz"
    bad.write_bytes(b"\x1f\x8bbroken")
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"data_retention": {"enabled": True, "max_age_days": 0, "keep_best_laps": 3}}))
    monkeypatch.setattr(sys, "argv", ["x", "--apply", "--data-dir", str(d), "--config", str(cfg),
                                      "--log-dir", str(tmp_path / "l")])
    with caplog.at_level("INFO"):
        assert rotate.main() == 0
    assert bad.exists()
    assert "読み取れない記録 1 件" in caplog.text


# ---------------------------------------------------------------- 指摘7: 大きさの上限

@pytest.mark.parametrize("gz", [False, True])
def test_oversized_recording_is_skipped_without_reading_and_kept(d, monkeypatch, gz):
    name = write(d, 1, lap(ring(400, 300)), gz=gz)
    real = lapstore.read_lap
    calls = _failing_reader(monkeypatch, AssertionError("読んではいけない"))
    monkeypatch.setattr(lapindex, "MAX_RECORD_BYTES", 1000, raising=False)
    lapindex.update_index(str(d))
    lapindex.update_index(str(d))
    assert calls == []
    assert "上限" in lapindex.unreadable(str(d))[lapstore.lap_stem(name)]
    assert name in rotate.protected_names(str(d), BEST_1)
    monkeypatch.setattr(lapstore, "read_lap", real)     # 上限を上げれば、次の更新で取り込む
    monkeypatch.setattr(lapindex, "MAX_RECORD_BYTES", 10 ** 9)
    assert lapindex.update_index(str(d)) == (1, 0)


# ---------------------------------------------------------------- 指摘5: 圧縮の中断

def _interrupted(d, gz_body=None):
    name = write(d, 1, lap(ring(400, 300)), gz=False)
    raw = (d / name).read_bytes()
    (d / (name + ".gz")).write_bytes(gzip.compress(raw) if gz_body is None else gz_body)
    return d / name, d / (name + ".gz"), raw


def test_compress_finishes_an_interrupted_run(d):
    src, out, raw = _interrupted(d)
    assert compress.compress_one(str(src)) == out.stat().st_size
    assert not src.exists() and gzip.decompress(out.read_bytes()) == raw


@pytest.mark.parametrize("body", [gzip.compress(b"[]"), b"\x1f\x8bbroken", gzip.compress(b"[1, 2]")[:-9]])
def test_compress_keeps_both_when_they_differ(d, body, monkeypatch, capsys):
    src, out, raw = _interrupted(d, body)
    os.utime(src, (1_700_000_000, 1_700_000_000))
    monkeypatch.setattr(sys, "argv", ["x", "--apply", "--data-dir", str(d)])
    monkeypatch.setattr(compress.os, "nice", lambda n: 0)
    assert compress.main() == 1
    assert src.read_bytes() == raw and out.read_bytes() == body
    assert src.name in capsys.readouterr().err


# ---------------------------------------------------------------- 指摘2: 緊急退避

@pytest.fixture
def emergency(tmp_path, d, monkeypatch):
    """disk_guard.main() を、使用率 95% で実際に退避させる(通知と使用率だけ差し替える)。"""
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"data_retention": {"enabled": True, "max_age_days": 0, "keep_best_laps": 1}}))
    alerts = []
    for name, value in (("DATA_DIR", str(d)), ("TRASH_DIR", str(tmp_path / "trash")), ("CONFIG_PATH", str(cfg)),
                        ("LOG_DIR", str(tmp_path / "logs")), ("STATE_FILE", str(tmp_path / "state.json"))):
        monkeypatch.setattr(guard, name, value)
    monkeypatch.setattr(guard, "disk_pct", lambda p: (95.0, 1.0))
    monkeypatch.setattr(guard, "data_disk", lambda: (95.0, 1.0, False))
    monkeypatch.setattr(guard, "alert", lambda *a, **k: not alerts.append((a, k)))

    def run():
        assert guard.main() == 0
        return {n for n in os.listdir(d) if not n.startswith(".")}, alerts
    return run


def test_emergency_protects_best_without_an_index(d, emergency):
    best = write(d, 1, lap(ring(400, 300), dt=0.09))
    write(d, 2, lap(ring(400, 300), dt=0.12))
    assert emergency()[0] == {best}


def test_emergency_updates_a_stale_index_first(d, emergency):
    write(d, 1, lap(ring(400, 300), dt=0.12))
    lapindex.update_index(str(d))
    best = write(d, 2, lap(ring(400, 300), dt=0.09))
    assert emergency()[0] == {best}


@pytest.mark.parametrize("damage", ["corrupt", "update_fails"])
def test_emergency_does_not_stage_without_a_usable_index(d, emergency, monkeypatch, damage):
    names = {write(d, 1, lap(ring(400, 300))), write(d, 2, lap(ring(400, 300)))}
    if damage == "corrupt":
        (d / lapindex.INDEX_NAME).write_bytes(b"garbage" * 1000)
    else:
        def broken(*a, **k):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(guard.R.lapindex, "update_index", broken)
    left, alerts = emergency()
    assert left == names
    assert len(alerts) == 1 and alerts[0][1]["urgency"] == "critical"
    assert "退避していません" in alerts[0][0][1] and "索引" in alerts[0][0][1]


def test_emergency_index_failure_is_not_hidden_by_an_earlier_alert(d, emergency):
    write(d, 1, lap(ring(400, 300)))
    emergency()                                              # 通常の緊急通知(クールダウン開始)
    (d / lapindex.INDEX_NAME).write_bytes(b"garbage" * 1000)
    _left, alerts = emergency()
    assert len(alerts) == 2 and "索引" in alerts[1][0][1]


def test_emergency_keeps_unreadable_recordings(d, emergency, capsys):
    bad = "2026-12-01_11_00_00_CAR-63_Lap-2.json.gz"
    (d / bad).write_bytes(b"\x1f\x8bbroken")
    write(d, 1, lap(ring(400, 300), dt=0.09))
    write(d, 2, lap(ring(400, 300), dt=0.12))
    assert bad in emergency()[0]
    assert "読み取れない記録 1 件" in capsys.readouterr().out


# ---------------------------------------------------------------- 読めていない記録と容量(レビュー A)

@pytest.fixture
def over_cap(d):
    """読める周回 4 本と、大きすぎて読めない古い記録 1 本。容量の上限は、読める分が収まる大きさ。"""
    readable = {write(d, i, lap(ring(400, 300), dt=0.09 + i / 100), gz=False) for i in range(1, 5)}
    big = "2026-11-01_10_00_00_CAR-63_Lap-2.json"
    size = sum((d / n).stat().st_size for n in readable)
    (d / big).write_bytes(b"x" * size * 3)
    return readable, big, {"enabled": True, "max_age_days": 99999, "keep_best_laps": 1,
                           "max_total_gb": size * 1.5 / 1024 ** 3}


@pytest.fixture
def alerts(monkeypatch):
    sys.path.insert(0, SCRIPTS)
    import alert_notify
    sent = []
    monkeypatch.setattr(alert_notify, "alert", lambda *a, **k: not sent.append((a, k)))
    return sent


def test_rotation_does_not_count_unreadable_recordings(d, tmp_path, monkeypatch, over_cap, alerts):
    readable, big, retention = over_cap
    monkeypatch.setattr(lapindex, "MAX_RECORD_BYTES", (d / big).stat().st_size - 1)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"data_retention": retention}))
    monkeypatch.setattr(sys, "argv", ["x", "--apply", "--data-dir", str(d), "--config", str(cfg),
                                      "--log-dir", str(tmp_path / "l")])
    assert rotate.main() == 0
    assert readable | {big} <= set(os.listdir(d))
    assert len(alerts) == 1 and "1 件" in alerts[0][0][1] and "GB" in alerts[0][0][1]
    assert rotate.main() == 0
    assert len(alerts) == 1                              # 同じ記録は、二度は通知しない
    (d / "2026-11-02_10_00_00_CAR-63_Lap-2.json").write_bytes(b"broken")
    assert rotate.main() == 0
    assert len(alerts) == 2 and "2 件" in alerts[1][0][1]  # 増えたら通知する


def test_emergency_does_not_count_unreadable_recordings(d, emergency, monkeypatch, over_cap):
    readable, big, retention = over_cap
    monkeypatch.setattr(lapindex, "MAX_RECORD_BYTES", (d / big).stat().st_size - 1)
    with open(guard.CONFIG_PATH, "w") as f:
        json.dump({"data_retention": retention}, f)
    left, sent = emergency()
    assert left == readable | {big}
    assert any("読み取れない記録" in a[0][0] and "1 件" in a[0][1] for a in sent)


# ---------------------------------------------------------------- 索引のロック待ち(レビュー C)

def test_emergency_alert_is_not_blocked_by_the_index_lock(d, emergency, monkeypatch):
    names = {write(d, 1, lap(ring(400, 300))), write(d, 2, lap(ring(400, 300)))}
    monkeypatch.setattr(guard, "LOCK_WAIT_S", 1, raising=False)
    holder = open(d / lapindex.LOCK_NAME, "w")
    fcntl.flock(holder, fcntl.LOCK_EX)
    release = threading.Timer(8, holder.close)           # 期限が無ければ、ここまで待ってしまう
    release.start()
    try:
        started = time.monotonic()
        left, sent = emergency()
        assert time.monotonic() - started < 5
    finally:
        release.cancel()
        holder.close()
    assert left == names
    assert len(sent) == 1 and sent[0][1]["urgency"] == "critical" and "退避していません" in sent[0][0][1]


# ---------------------------------------------------------------- 通知が届かなかったとき

@pytest.mark.parametrize("file_ok,desktop,delivered", [
    (True, 1, True), (False, 0, True), (False, 1, False), (False, OSError("no runuser"), False)])
def test_alert_reports_whether_it_was_delivered(tmp_path, monkeypatch, file_ok, desktop, delivered):
    import subprocess
    import types
    import alert_notify

    def run(cmd, **k):
        if cmd[0] == "runuser" and isinstance(desktop, Exception):
            raise desktop
        return subprocess.CompletedProcess(cmd, desktop if cmd[0] == "runuser" else 0)
    monkeypatch.setattr(alert_notify, "ALERT_FILE", str(tmp_path / ("a" if file_ok else "missing/a")))
    monkeypatch.setattr(alert_notify, "subprocess", types.SimpleNamespace(run=run))
    assert alert_notify.alert("t", "b") is delivered


def test_undelivered_unreadable_notice_is_sent_again(d, tmp_path):
    name = write(d, 1, lap(ring(400, 300)))
    sent, delivered = [], [False]

    def send(*a, **k):
        sent.append(a)
        return delivered[0]
    for _ in range(2):                                   # 届かない間は、毎回送り直す
        rotate.notify_unreadable(str(d), {name: "x"}, str(tmp_path / "l"), send=send)
    assert len(sent) == 2
    delivered[0] = True
    for _ in range(2):                                   # 届いたら、同じ記録は送らない
        rotate.notify_unreadable(str(d), {name: "x"}, str(tmp_path / "l"), send=send)
    assert len(sent) == 3
