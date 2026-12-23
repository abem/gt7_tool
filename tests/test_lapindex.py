"""周回の索引とレイアウト判定(lapindex.py)、圧縮、記録の対象、ベストの保護、単純な予測の基準。

    python -m pytest tests/test_lapindex.py
"""
import asyncio
import gzip
import importlib.util
import json
import math
import os
import sys
from datetime import datetime, timedelta

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

import lapindex  # noqa: E402
import lapstore  # noqa: E402
import main  # noqa: E402

_spec = importlib.util.spec_from_file_location("gt7data_rotate", os.path.join(REPO, "scripts", "gt7data_rotate.py"))
rotate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rotate)


def ring(rx, rz, n=600, reverse=False, offset=0.0, part=1.0):
    """楕円のコース 1 周分の位置。"""
    pts = []
    for i in range(int(n * part) + 1):
        a = 2 * math.pi * i / n * (-1 if reverse else 1)
        pts.append(((rx + offset) * math.cos(a), (rz + offset) * math.sin(a)))
    return pts


def lap(pts, on_track=True, dt=0.1, car=63, lap_no=2):
    base = datetime(2026, 12, 1, 10, 0, 0)
    return [{"timestamp": (base + timedelta(seconds=i * dt)).isoformat(), "position_x": x, "position_z": z,
             "speed_kmh": 150.0, "car_id": car, "lap_count": lap_no, "last_laptime": 60000,
             "course": {"id": "goodwood", "name_ja": "グッドウッド", "name_en": "Goodwood"},
             "flags": {"car_on_track": on_track, "paused": False, "loading": False}} for i, (x, z) in enumerate(pts)]


def write(d, minute, data, car=63, no=2, gz=True):
    name = "2026-12-01_10_%02d_00_CAR-%d_Lap-%d.json" % (minute, car, no)
    if gz:
        (d / (name + ".gz")).write_bytes(gzip.compress(json.dumps(data).encode()))
        return name + ".gz"
    (d / name).write_text(json.dumps(data))
    return name


@pytest.fixture
def data(tmp_path):
    """同じ旧コース名の 2 コース(A は 3 周、B は 2 周)と、A の逆走・途中まで・リプレイ。"""
    d = tmp_path / "gt7data"
    d.mkdir()
    names = {
        "a1": write(d, 1, lap(ring(400, 300))), "a2": write(d, 2, lap(ring(400, 300, offset=6), dt=0.09), gz=False),
        "a3": write(d, 3, lap(ring(400, 300, offset=-6), dt=0.11)),
        "b1": write(d, 4, lap(ring(700, 200))), "b2": write(d, 5, lap(ring(700, 200, offset=5))),
        "r1": write(d, 6, lap(ring(400, 300, reverse=True))), "r2": write(d, 7, lap(ring(400, 300, reverse=True))),
        "part": write(d, 8, lap(ring(400, 300, part=0.6)), no=1),
        "replay": write(d, 9, lap(ring(400, 300), on_track=False, dt=0.05)),
    }
    lapindex.update_index(str(d))
    return d, names


def course_of(d, name):
    c = lapindex.lap_rows(str(d))[lapstore.lap_stem(name)]["course"]
    return c and c["id"]


def test_layouts_are_told_apart_by_path_and_direction(data):
    d, n = data
    a = course_of(d, n["a1"])
    assert a and course_of(d, n["a2"]) == a and course_of(d, n["a3"]) == a
    b, r = course_of(d, n["b1"]), course_of(d, n["r1"])
    assert course_of(d, n["b2"]) == b and course_of(d, n["r2"]) == r
    assert len({a, b, r}) == 3
    assert course_of(d, n["part"]) == a                   # 途中までの走行も、候補が 1 つなら決まる
    rows = lapindex.lap_rows(str(d))
    assert rows[lapstore.lap_stem(n["part"])]["complete"] is False
    assert rows[lapstore.lap_stem(n["replay"])]["on_track"] is False


def test_index_is_incremental_and_rebuild_keeps_names(data):
    d, n = data
    a = int(course_of(d, n["a1"]).split("_")[1])
    assert lapindex.rename_layout(str(d), a, "テスト") and not lapindex.rename_layout(str(d), 999, "x")
    assert lapindex.update_index(str(d)) == (0, 0)
    os.remove(d / n["b2"])
    # 圧縮し直して拡張子が変わっても、同じ記録として扱う
    (d / (n["a2"] + ".gz")).write_bytes(gzip.compress((d / n["a2"]).read_bytes()))
    os.remove(d / n["a2"])
    assert lapindex.update_index(str(d)) == (0, 1)
    lapindex.update_index(str(d), rebuild=True)
    row = lapindex.lap_rows(str(d))[lapstore.lap_stem(n["a1"])]
    assert row["course"]["id"] == "layout_%d" % a and row["course"]["name"] == "テスト"


def test_broken_recording_does_not_stop_indexing(data):
    d, _ = data
    (d / "2026-12-01_11_00_00_CAR-63_Lap-2.json.gz").write_bytes(b"\x1f\x8bbroken")
    ok = write(d, 30, lap(ring(400, 300)))
    assert lapindex.update_index(str(d))[0] == 2
    assert course_of(d, ok)
    assert lapindex.update_index(str(d)) == (0, 0)


def test_live_matcher_waits_until_one_candidate_remains(data):
    d, n = data
    with lapindex.connect(str(d)) as con:
        layouts = lapindex.load_layouts(con, confirmed_only=True)
    lm = lapindex.LiveMatcher(layouts)
    results = [lm.add(x, z) for x, z in ring(400, 300)]
    assert results[0] is None and "layout_%d" % results[-1].id == course_of(d, n["a1"])
    lm.reset()
    assert all(lm.add(x, z) is None for x, z in ring(2000, 1500))   # 知らないコースには名前を出さない


def test_best_laps_are_protected_from_rotation(data):
    d, n = data
    best = rotate.protected_names(str(d), {"keep_best_laps": 1})
    assert n["a2"] in best and n["a1"] not in best         # 車種×コースごとに最速の 1 本
    assert n["replay"] not in best and n["part"] not in best
    assert rotate.protected_names(str(d), {"keep_best_laps": 0}) == set()


def test_rotation_refuses_when_best_laps_are_unknown(data, tmp_path, monkeypatch):
    d, _ = data
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"data_retention": {"enabled": True, "max_total_gb": 0, "max_age_days": 9999}}))

    def broken(*a, **k):
        raise OSError("index")
    monkeypatch.setattr(rotate.lapindex, "update_index", broken)
    monkeypatch.setattr(sys, "argv", ["x", "--apply", "--data-dir", str(d), "--config", str(cfg),
                                      "--log-dir", str(tmp_path / "l")])
    before = sorted(os.listdir(d))
    assert rotate.main() == 2 and sorted(os.listdir(d)) == before


def test_api_uses_index_and_raw_size(data, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    d, n = data
    monkeypatch.setattr(main, "LOG_DIR", str(d))
    monkeypatch.setattr(main, "_live_layouts", [])

    async def go():
        async with TestClient(TestServer(main.build_app(with_telemetry=False))) as c:
            laps = {x["file"]: x for x in (await (await c.get("/api/laps")).json())["laps"]}
            raw = len(json.dumps(lap(ring(400, 300))))
            assert laps[n["a1"]]["size_bytes"] == raw > laps[n["a1"]]["disk_bytes"]
            assert laps[n["a1"]]["complete"] is True and laps[n["a1"]]["course_id"] == course_of(d, n["a1"])
            meta = (await (await c.get("/api/laps/" + n["a1"])).json())["meta"]
            assert meta["course"]["id"] == course_of(d, n["a1"]) and meta["multi_course"] is False
            r = await c.get("/api/laps/" + n["a1"] + "?format=csv")
            assert n["a1"].replace(".json.gz", ".csv") in r.headers["Content-Disposition"]
            lays = (await (await c.get("/api/layouts")).json())["layouts"]
            assert len(lays) == 3
            url = "/api/layouts/%d" % lays[0]["id"]
            assert (await c.post(url, json={"name": "新しい名前"})).status == 200
            assert (await (await c.get("/api/layouts")).json())["layouts"][0]["display_name"] == "新しい名前"
            assert main._live_layouts[0].name == "新しい名前"
            for body in ({"name": 1}, {}, [], {"name": "x" * 61}):
                assert (await c.post(url, json=body)).status == 400
            assert (await c.post("/api/layouts/999", json={"name": "x"})).status == 404
            assert (await c.post(url, json={"name": "x"}, headers={"Origin": "https://evil.example"})).status == 403
    asyncio.run(go())


def test_api_works_without_index(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "LOG_DIR", str(tmp_path))
    assert main._index_rows() == {} and lapindex.lap_rows(str(tmp_path)) == {}
    assert main._read_live_layouts() == [] and not os.listdir(tmp_path)


def test_recordable(monkeypatch):
    on = {"flags": {"car_on_track": True}}
    assert main._recordable(on, 0) and main._recordable({}, 0)
    assert not main._recordable(on, main.RECORD_IDLE_S)
    for f in ({"car_on_track": False}, {"car_on_track": True, "paused": True}, {"car_on_track": True, "loading": True}):
        assert not main._recordable({"flags": f}, 0)
    monkeypatch.setitem(main.CONFIG, "recording_off_track", True)
    assert main._recordable({"flags": {"car_on_track": False}}, 0)


def test_telemetry_loop_records_only_driving(tmp_path, monkeypatch):
    """受信ループ全体: リプレイ・放置を除き、ラップ境界と上限で保存し、コースは既知の軌跡で決まる。"""
    monkeypatch.setattr(main, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(main, "CHECKPOINT_FILE", str(tmp_path / ".cp"))
    monkeypatch.setattr(main, "CHECKPOINT_FILE_LEGACY", str(tmp_path / ".cp0"))
    monkeypatch.setattr(main, "request_index_update", lambda: None)
    monkeypatch.setattr(main, "broadcast_queue", asyncio.Queue(maxsize=16))
    monkeypatch.setattr(main, "RECORD_MAX_SAMPLES", 1000)
    pts = lapindex.PathBuilder()
    for p in ring(400, 300):
        pts.add(*p)
    monkeypatch.setattr(main, "_live_layouts", [lapindex.Layout(7, "A", pts.distance, pts.points, 3)])
    saved = []
    monkeypatch.setattr(main, "save_lap_to_file",
                        lambda parts, no, car=0: saved.append((no, [json.loads(p) for p in parts])))
    frames = []

    def add(positions, lap_no, on=True, speed=150.0, dt=1 / 60):
        for x, z in positions:
            t = (frames[-1][0] if frames else 1e9) + dt
            frames.append((t, {"package_id": len(frames) + 1, "speed_kmh": speed, "speed_ms": speed / 3.6,
                               "position_x": x, "position_z": z, "lap_count": lap_no, "car_id": 63,
                               "current_fuel": 50, "fuel_capacity": 100, "flags": {"car_on_track": on}}))
    add(ring(400, 300), 1)
    add(ring(400, 300), 2)
    add([(400.0, 0.0)] * 6000, 3, speed=0.0)               # 100 秒の停車: 60 秒で記録を止める
    add(ring(400, 300), -1, on=False)                      # リプレイ
    frames_iter = iter(frames)

    class Client:
        last_recv_ts = None
        heartbeat_interval = 10

        def __init__(self, *a, **k):
            pass

        async def connect(self):
            pass

        async def send_heartbeat(self):
            pass

        def close(self):
            pass

        async def receive(self):
            try:
                self.last_recv_ts, f = next(frames_iter)
            except StopIteration:
                raise asyncio.CancelledError
            return f

    class Decoder:
        def decrypt(self, d):
            return d

        def parse(self, d):
            return dict(d)
    monkeypatch.setattr(main, "GT7TelemetryClient", Client)
    monkeypatch.setattr(main, "GT7Decoder", Decoder)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main.telemetry_background_task())
    by_lap = {}
    for no, parts in saved:
        by_lap.setdefault(no, []).append(parts)
    assert set(by_lap) == {1, 2, 3}                        # -1(リプレイ)は残らない
    assert max(len(p) for ps in by_lap.values() for p in ps) <= 1000
    assert 3590 <= sum(len(p) for p in by_lap[3]) <= 3601  # 60 秒分だけ
    ids = [s["course"]["id"] for s in by_lap[1][0]]
    assert ids[0] == "unknown" and ids[-1] == "layout_7" and "goodwood" not in ids
    assert by_lap[2][0][0]["course"]["id"] == "layout_7"   # 次の周は最初から引き継ぐ


def test_pace_model_adds_time_already_lost():
    def row(p, lap_s):
        return [p, 4000.0 / lap_s * 3.6, 200, 50, 10, 70]
    X = [row(p, 100.0) for p in (0.25, 0.5, 0.75) for _ in range(6)]
    m = lapstore.PaceModel().fit(X, [100_000] * len(X))
    assert m.predict([row(0.4, 100.0)])[0] == pytest.approx(100_000)
    assert m.predict([row(0.5, 110.0)])[0] == pytest.approx(105_000)   # 半分で 5 秒遅れ → 残りはいつもどおり
    assert m.predict([row(1.0, 110.0)])[0] == pytest.approx(110_000)


# ---------------------------------------------------------------- 走行中の判定の取り消し(#2374)

def dense(*corners, step=1.0):
    """折れ線を step [m] 間隔の位置にする。"""
    pts = [corners[0]]
    for (x0, z0), (x1, z1) in zip(corners, corners[1:]):
        n = max(1, int(math.hypot(x1 - x0, z1 - z0) / step))
        pts += [(x0 + (x1 - x0) * k / n, z0 + (z1 - z0) * k / n) for k in range(1, n + 1)]
    return pts


# 序盤(z=0 の直線の 700m)を共有する、長いコースと短いコース
LONG = dense((0, 0), (1200, 0), (1200, 800), (0, 800), (0, 0))
SHORT = dense((0, 0), (700, 0), (700, 800), (0, 800), (0, 0))


def layout_of(pts, layout_id=1):
    pb = lapindex.PathBuilder()
    for p in pts:
        pb.add(*p)
    return lapindex.Layout(layout_id, "L%d" % layout_id, pb.distance, pb.points, 5)


def drive(lm, pts):
    return [r.id if r else None for r in (lm.add(x, z) for x, z in pts)]


def test_live_matcher_withdraws_when_the_path_leaves_the_layout():
    lm = lapindex.LiveMatcher([layout_of(LONG)])
    ids = drive(lm, SHORT)
    assert ids[600] == 1                                        # 共有区間では長い方に確定する
    lost_at = next(i for i in range(600, len(ids)) if ids[i] is None)
    assert 850 <= lost_at <= 1100                               # 分かれて(700m)から約 200m で取り消す
    assert set(ids[lost_at:]) == {None}                         # 同じ周のうちに、同じ名前へ戻らない
    lm.reset()
    assert drive(lm, LONG)[-1] == 1                             # 次の周は判定し直す


@pytest.mark.parametrize("name,path", [
    ("150m のコースアウト", dense((0, 0), (600, 0), (640, -60), (740, -60), (780, 0), (1200, 0), (1200, 800),
                                  (0, 800), (0, 0))),
    ("位置の乱れ", [(x, z + 60) if 700 <= i < 750 or i % 400 == 390 else (x, z) for i, (x, z) in enumerate(LONG)]),
    ("短い後退", LONG[:900] + LONG[840:900][::-1] + LONG[840:]),
])
def test_live_matcher_keeps_the_layout_through_brief_disturbance(name, path):
    ids = drive(lapindex.LiveMatcher([layout_of(LONG)]), path)
    first = ids.index(1)
    assert set(ids[first:]) == {1}, name


def run_telemetry(tmp_path, monkeypatch, layouts, laps):
    """受信ループに laps(周ごとの位置)を流し、配信したサンプルを (周, course.id) で返す。"""
    monkeypatch.setattr(main, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(main, "CHECKPOINT_FILE", str(tmp_path / ".cp"))
    monkeypatch.setattr(main, "CHECKPOINT_FILE_LEGACY", str(tmp_path / ".cp0"))
    monkeypatch.setattr(main, "request_index_update", lambda: None)
    monkeypatch.setattr(main, "broadcast_queue", asyncio.Queue())
    monkeypatch.setattr(main, "_live_layouts", layouts)

    async def no_broadcast():
        await asyncio.Event().wait()
    monkeypatch.setattr(main, "broadcast_consumer_task", no_broadcast)
    monkeypatch.setattr(main, "save_lap_to_file", lambda *a, **k: None)
    frames = [(x, z, no) for no, pts in enumerate(laps, 1) for x, z in pts]
    it = iter(enumerate(frames, 1))

    class Client:
        last_recv_ts = None
        heartbeat_interval = 10

        def __init__(self, *a, **k):
            pass

        async def connect(self):
            pass

        async def send_heartbeat(self):
            pass

        def close(self):
            pass

        async def receive(self):
            try:
                i, (x, z, no) = next(it)
            except StopIteration:
                raise asyncio.CancelledError
            self.last_recv_ts = 1e9 + i / 60
            return {"package_id": i, "speed_kmh": 200.0, "speed_ms": 200 / 3.6, "position_x": x, "position_z": z,
                    "lap_count": no, "car_id": 63, "current_fuel": 50, "fuel_capacity": 100,
                    "flags": {"car_on_track": True}}

    class Decoder:
        def decrypt(self, d):
            return d

        def parse(self, d):
            return dict(d)
    monkeypatch.setattr(main, "GT7TelemetryClient", Client)
    monkeypatch.setattr(main, "GT7Decoder", Decoder)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main.telemetry_background_task())
    out = []
    while not main.broadcast_queue.empty():
        s = json.loads(main.broadcast_queue.get_nowait())
        out.append((s["lap_count"], s["course"]["id"]))
    return out


def test_telemetry_loop_drops_a_carried_course_that_no_longer_matches(tmp_path, monkeypatch):
    other = dense((0, 0), (0, -900), (-900, -900), (-900, 0), (0, 0))
    sent = run_telemetry(tmp_path, monkeypatch, [layout_of(LONG, 7)], [LONG, other, LONG])
    lap2 = [c for no, c in sent if no == 2]
    assert lap2[0] == "layout_7"                                # 周が変わった直後は引き継ぐ
    assert lap2[-1] == "unknown"                                # 違う道と分かれば取り消す
    assert "layout_7" not in lap2[lap2.index("unknown"):]
    lap3 = [c for no, c in sent if no == 3]
    assert lap3[0] == "unknown" and lap3[-1] == "layout_7"      # 取り消した名前は引き継がない


# ---------------------------------------------------------------- 取り消した判定の復帰(レビュー B)
# 4km の周回。奥の直線(z=800、x は 1200 → 0)の脇を通る

def top_detour(offset):
    """奥の直線で offset [m](正は内側、負は外側)へ出て、400m 走って戻る。"""
    z = 800 - offset
    return dense((0, 0), (1200, 0), (1200, 800), (900, 800), (800, z), (400, z), (300, 800), (0, 800), (0, 0))


@pytest.mark.parametrize("offset", [20, 30, 40, -60])
def test_live_matcher_comes_back_after_a_pit_lane_or_off_track(offset):
    path = top_detour(offset) if offset > 0 else dense(
        (0, 0), (1200, 0), (1200, 800), (800, 800), (780, 860), (480, 860), (460, 800), (0, 800), (0, 0))
    lm = lapindex.LiveMatcher([layout_of(LONG)])
    ids = drive(lm, LONG)
    lm.reset(carry=True)
    ids = drive(lm, path)
    assert ids[-1] == 1                                          # 同じ周のうちに戻る
    if abs(offset) <= 25:
        assert set(ids) == {1}
    else:
        assert None in ids                                       # 外れている間は名前を出さない
        assert ids[-500] == 1


@pytest.mark.parametrize("offset", [30, 40])
def test_live_matcher_does_not_switch_to_the_pit_layout(offset):
    lm = lapindex.LiveMatcher([layout_of(LONG, 1), layout_of(top_detour(offset), 2)])
    ids = drive(lm, LONG)
    assert ids[-1] == 1
    for path in (top_detour(offset), LONG):                      # ピットを通る周と、次の周
        lm.reset(carry=True)
        ids = drive(lm, path)
        assert 2 not in ids and ids[-1] == 1


@pytest.mark.parametrize("offset", [30, 40])
def test_live_matcher_comes_back_when_the_pit_lane_crosses_the_line(offset):
    """周の区切りがピットの中にあり、前の周の終わりと次の周の始めの 200m ずつがピット。"""
    z = offset
    full = dense((600, 0), (1200, 0), (1200, 800), (0, 800), (0, 0), (600, 0))
    into = dense((600, 0), (1200, 0), (1200, 800), (0, 800), (0, 0), (300, 0), (400, z), (600, z))
    out = dense((600, z), (800, z), (900, 0), (1200, 0), (1200, 800), (0, 800), (0, 0), (600, 0))
    pit = dense((600, z), (800, z), (900, 0), (1200, 0), (1200, 800), (0, 800), (0, 0), (300, 0), (400, z), (600, z))
    lm = lapindex.LiveMatcher([layout_of(full, 1), layout_of(pit, 2)])
    assert drive(lm, full)[-1] == 1
    for path in (into, out, full):
        lm.reset(carry=True)
        ids = drive(lm, path)
        assert 2 not in ids
    assert set(ids) == {1}


def test_live_matcher_leaves_a_pit_layout_for_the_main_course():
    """先にピット版が確定しても(ピットから出た周など)、周回の多い本線へは移れる。"""
    main_line, pit = layout_of(LONG, 1), layout_of(top_detour(40), 2)
    main_line.laps, pit.laps = 20, 2
    lm = lapindex.LiveMatcher([main_line, pit])
    assert drive(lm, top_detour(40))[-1] == 2
    for _ in range(2):
        lm.reset(carry=True)
        ids = drive(lm, LONG)
    assert set(ids) == {1}
