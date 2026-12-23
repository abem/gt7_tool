#!/usr/bin/env python3
"""周回の索引と、走行軌跡によるコース(レイアウト)の判定。標準ライブラリだけで動く。

索引 gt7data/.lapindex.sqlite:
  laps    … 記録 1 本ごとの要約(ラップタイム・距離・軌跡・判定したレイアウト)。記録から作り直せる。
  layouts … 走行軌跡から見つけたレイアウトと、利用者が付けた名前。**名前は記録から作り直せない**ので、
            索引を作り直すときも layouts は消さない(--rebuild は laps だけを消す)。

記録の解析は 1 本 0.3 秒ほど GIL を占有し、受信ループを止める。サーバーは必ず別プロセスで動かす:
    python3 lapindex.py --data-dir gt7data            # 索引に無い記録だけを足す
    python3 lapindex.py --data-dir gt7data --rebuild  # laps を作り直す

判定の考え方: 旧来の CourseEstimator は開始位置がどの長方形に入るかだけを見ていて、原点の近くから始まる
コースはどれも「goodwood」になっていた。ここでは、周回の軌跡が既知のレイアウトの軌跡に重なるか
(一致率・被覆率・走行方向・距離)で決める。どれとも一致しない完全な 1 周は、新しいレイアウトとして登録する。
"""
import argparse
import collections
import contextlib
import fcntl
import json
import math
import os
import sqlite3
import struct
import sys
import time

import lapstore

INDEX_NAME = ".lapindex.sqlite"
LOCK_NAME = ".lapindex.lock"

PATH_STEP_M = 20.0          # 軌跡の間隔
MATCH_RADIUS_M = 25.0       # 既知の軌跡からこの距離以内なら「重なる」(コース幅 + ラインの違い)
MATCH_MIN_INSIDE = 0.95     # 周回の点のうち、重なる割合
MATCH_MIN_COVER = 0.95      # 既知の軌跡のうち、周回が通った割合(完全な 1 周のとき)
MATCH_MIN_FORWARD = 0.8     # 同じ向きに進んだ割合(逆走コースを別のものにする)
MATCH_DIST_TOL = 0.05       # 距離の差(完全な 1 周のとき。オーバルは走る車線だけで 3% 変わる。取り違えは一致率と被覆率で防ぐ)
CLOSED_M = 60.0             # 始点と終点がこれ以内なら完全な 1 周
MIN_LAP_M = 1000.0
JUMP_M = 120.0              # 1 サンプルでこれを超える移動は瞬間移動(他のモジュールと同じ)
# ライブの判定の取り消し: 直近 STRAY_WINDOW 点(約 500m)のうち STRAY_MIN 点(約 200m)が、軌跡の外か逆向き
STRAY_WINDOW = 25
STRAY_MIN = 10
# 取り消しからの復帰: STRAY_WINDOW 点がすべて軌跡の上で、外れる前から進んだ距離が、走った距離と
# RETURN_TOL_M 以内で合う(ピット・コースアウトは合う。別の道を通って合流しただけなら合わない)
RETURN_TOL_M = 200.0
VARIANT_OVERLAP = 0.75      # 互いの点のこの割合以上が同じ向きに重なれば、同じコースの別版(ピット版など)とみなす
LIVE_MIN_POINTS = 25        # ライブで判定を始める点の数(約 500m)
MIN_LAYOUT_LAPS = 2         # この周回数が揃うまで、レイアウトを確定として扱わない(コースカット等の 1 回きりを出さない)
# これより大きい記録(展開後)は読まない。解析には大きさの約 3 倍のメモリが要る(実測 300MB で 880MB)。
# 今の形式の最大(30 分 = 108,000 サンプル × 約 2.9KB ≒ 320MB)は通し、コンテナの上限(4GB)には収める
MAX_RECORD_BYTES = 512 * 1024 * 1024
MAX_PARSE_ATTEMPTS = 3      # 中身が壊れている記録を読み直す回数(ファイルが書き換われば、数え直す)


# ---------------------------------------------------------------- 軌跡

class PathBuilder:
    """位置を順に受け取り、PATH_STEP_M ごとの点と走行距離を作る。"""

    def __init__(self):
        self.points = []
        self.distance = 0.0
        self.jumps = 0
        self._prev = None
        self._since = 0.0

    def add(self, x, z):
        """新しい点を足したら True。"""
        if x is None or z is None:
            return False
        if self._prev is None:
            self._prev = (x, z)
            self.points.append((x, z))
            return True
        step = math.hypot(x - self._prev[0], z - self._prev[1])
        self._prev = (x, z)
        if step > JUMP_M:
            self.jumps += 1
            self._since = 0.0
            self.points.append((x, z))
            return True
        self.distance += step
        self._since += step
        if self._since >= PATH_STEP_M:
            self._since = 0.0
            self.points.append((x, z))
            return True
        return False


class Layout:
    """既知のレイアウト。軌跡の点を格子で引けるようにして持つ。"""

    def __init__(self, layout_id, name, distance, points, laps=0):
        self.id = layout_id
        self.name = name
        self.distance = distance
        self.points = [tuple(p) for p in points]
        self.laps = laps
        self._grid = {}
        for i, (x, z) in enumerate(self.points):
            self._grid.setdefault(self._cell(x, z), []).append(i)

    @staticmethod
    def _cell(x, z):
        return (math.floor(x / MATCH_RADIUS_M), math.floor(z / MATCH_RADIUS_M))

    def near(self, x, z):
        """半径内の点の番号(近い順)。"""
        cx, cz = self._cell(x, z)
        found = []
        for gx in (cx - 1, cx, cx + 1):
            for gz in (cz - 1, cz, cz + 1):
                for i in self._grid.get((gx, gz), ()):
                    px, pz = self.points[i]
                    d = math.hypot(px - x, pz - z)
                    if d <= MATCH_RADIUS_M:
                        found.append((d, i))
        found.sort()
        return [i for _d, i in found]

    def display_name(self):
        return self.name or "コース %d (%.2fkm)" % (self.id, self.distance / 1000.0)

    def as_course(self, confidence=1.0):
        """記録・WebSocket の course と同じ形。id は記録された旧来の id と衝突しない。"""
        name = self.display_name()
        return {"id": "layout_%d" % self.id, "name": name, "name_en": name, "name_ja": name,
                "confidence": confidence, "verified": bool(self.name), "source": "layout"}


class Matcher:
    """1 つのレイアウトに対する一致を、点を足しながら数える。"""

    def __init__(self, layout):
        self.layout = layout
        self.total = 0
        self.inside = 0
        self.forward = 0
        self.moves = 0
        self.covered = set()
        self.recent = collections.deque(maxlen=STRAY_WINDOW)     # 直近の点が外れていたか(外・逆向き)
        self.anchor = None          # 外れる前の (軌跡の点の番号, 走行距離)
        self._odometer = 0.0
        self._last = None

    def add(self, x, z, odometer=0.0):
        self._odometer = odometer
        self.total += 1
        near = self.layout.near(x, z)
        if not near:
            self.recent.append(True)
            self._last = None
            return
        self.inside += 1
        self.covered.update(near)
        n = len(self.layout.points)
        here = near[0]
        backward = False
        if self._last is not None:
            # 立体交差・並走区間では別の区間の点も近くにある。前の点から見て自然に続く点を優先する
            here = min(near, key=lambda i: min((i - self._last) % n, (self._last - i) % n))
            delta = (here - self._last) % n
            if delta:
                self.moves += 1
                if delta < n / 2:
                    self.forward += 1
                else:
                    backward = True
        self.recent.append(backward)
        self._last = here

    def fits(self):
        """ここまでの点が、このレイアウトを同じ向きに走っていると言えるか。"""
        return (self.total > 0 and self.inside >= MATCH_MIN_INSIDE * self.total and
                self.moves > 0 and self.forward >= MATCH_MIN_FORWARD * self.moves)

    def strayed(self):
        """直近の走行が、このレイアウトから外れているか。fits() は通算の割合なので、判定の直後は数十 m の
        コースアウトで偽になり、長く走った後は別の道へ入っても偽にならない。取り消しには直近だけを見る。"""
        return sum(self.recent) >= STRAY_MIN

    def mark(self):
        """今の位置を、外れる前の位置として覚える。"""
        if self._last is not None:
            self.anchor = (self._last, self._odometer)

    def returned(self):
        """取り消した後、軌跡の上に戻り続けているか。fits()(通算の割合)は使わない。"""
        if len(self.recent) < STRAY_WINDOW or any(self.recent) or self.anchor is None:
            return False
        index, odometer = self.anchor
        n, length = len(self.layout.points), self.layout.distance
        if length <= 0:
            return False
        diff = (self._odometer - odometer - (self._last - index) % n / n * length) % length
        return min(diff, length - diff) <= RETURN_TOL_M

    def cover(self):
        return len(self.covered) / max(1, len(self.layout.points))


def match_path(points, distance, closed, layouts):
    """軌跡に合うレイアウトを返す(無い・1 つに絞れなければ None)。"""
    hits = []
    for lay in layouts:
        if closed and abs(lay.distance - distance) > MATCH_DIST_TOL * max(lay.distance, distance):
            continue
        m = Matcher(lay)
        for x, z in points:
            m.add(x, z)
        if not m.fits():
            continue
        if closed:
            if m.cover() >= MATCH_MIN_COVER:
                hits.append((m.inside / m.total + m.cover(), lay))
        elif m.total >= LIVE_MIN_POINTS:
            hits.append((0.0, lay))
    if not hits:
        return None
    if closed:
        return max(hits, key=lambda h: h[0])[1]
    return hits[0][1] if len(hits) == 1 else None     # 途中までの走行は、候補が 1 つのときだけ決める


class LiveMatcher:
    """走行中の判定。候補が 1 つに絞れるまで None を返す(誤った名前を出さない)。"""

    def __init__(self, layouts):
        self._variants = {}
        self.track = None           # 追っている判定の Matcher(周をまたいで持つ)
        self.lost_at = None         # 取り消したときの走行距離。取り消していなければ None
        self.result = None
        self.odometer = 0.0
        self.set_layouts(layouts)

    def set_layouts(self, layouts):
        self.layouts = list(layouts)
        self._variants.clear()
        revoked = getattr(self, "_revoked", set())
        self.reset(carry=True)
        self._revoked = revoked          # 同じ周の中で取り消した判定は、一覧が替わっても確定し直さない
        if self.track:
            self.track.layout = next((l for l in self.layouts if l.id == self.track.layout.id), self.track.layout)

    def reset(self, carry=False):
        """新しい周の照合を始める。carry なら、追っている判定(取り消し中も含む)を引き継ぐ。
        carry しないのは、位置が連続しないとき(瞬間移動・区切り)。"""
        if not carry:
            self.track = self.lost_at = None
        self.path = PathBuilder()
        self.matchers = [Matcher(lay) for lay in self.layouts]
        self.result = None
        self._revoked = set()

    @property
    def current(self):
        return self.track.layout if self.track and self.lost_at is None else None

    def add(self, x, z):
        """位置を足し、確定した(または引き継いだ)レイアウトか None を返す。
        確定の後も照合を続け、軌跡が外れたら取り消し、戻り続けたら復帰させる。"""
        before = self.path.distance
        stepped = self.path.add(x, z)
        self.odometer += self.path.distance - before       # 点を足さないサンプルの移動も数える
        if stepped:
            point = self.path.points[-1]
            for m in self.matchers:
                m.add(*point, self.odometer)
            if self.track:
                if self.track not in self.matchers:
                    self.track.add(*point, self.odometer)
                self._follow()
            if self.result is None and len(self.path.points) >= LIVE_MIN_POINTS:
                hits = [m for m in self.matchers
                        if m.layout.id not in self._revoked and m.fits() and not m.strayed()
                        and not self._blocked(m.layout)]
                if len(hits) == 1:
                    self.track, self.lost_at, self.result = hits[0], None, hits[0].layout
                    self.track.mark()
        return self.current

    def _follow(self):
        """追っている判定の、取り消しと復帰。"""
        if self.lost_at is None:
            if self.track.strayed():
                self.lost_at = self.odometer
                self._revoked.add(self.track.layout.id)
                self.result = None
            elif not any(self.track.recent):
                self.track.mark()
        elif self.track.returned():
            self.lost_at = None
            self.result = self.track.layout

    def _blocked(self, layout):
        """追っている判定の別版(ピット版など)へは切り替えない。取り消してから 1 周分を走るまでは同じ。
        登録周回の多い方(本線)へは、いつでも切り替えられる。"""
        if not self.track or layout.id == self.track.layout.id or layout.laps > self.track.layout.laps:
            return False
        if self.lost_at is not None and self.odometer - self.lost_at >= self.track.layout.distance:
            return False                 # 1 周走っても戻らない: 本当に別の道を走っている
        key = (self.track.layout.id, layout.id)
        if key not in self._variants:
            self._variants[key] = (_overlaps(self.track.layout, layout) and _overlaps(layout, self.track.layout))
        return self._variants[key]


def _overlaps(base, other):
    """other の軌跡の大部分が、base の上を同じ向きに通るか。"""
    m = Matcher(base)
    for x, z in other.points:
        m.add(x, z)
    return m.inside >= VARIANT_OVERLAP * m.total and m.forward >= MATCH_MIN_FORWARD * m.moves


# ---------------------------------------------------------------- 索引

SCHEMA = """
CREATE TABLE IF NOT EXISTS layouts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL DEFAULT '', distance REAL NOT NULL, points TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS laps (
  stem TEXT PRIMARY KEY, car_id INTEGER, lap_number INTEGER, samples INTEGER, laptime_ms INTEGER,
  distance REAL, closed INTEGER, on_track INTEGER, layout_id INTEGER, points TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS laps_layout ON laps(layout_id);
CREATE TABLE IF NOT EXISTS failures (stem TEXT PRIMARY KEY, attempts INTEGER, size INTEGER, mtime_ns INTEGER);
"""


@contextlib.contextmanager
def connect(data_dir):
    """索引を開く(無ければ作る)。with を抜けるとコミットして閉じる。"""
    con = sqlite3.connect(os.path.join(data_dir, INDEX_NAME), timeout=15)
    con.row_factory = sqlite3.Row
    try:
        con.executescript(SCHEMA)
        with con:
            yield con
    finally:
        con.close()


def load_layouts(con, confirmed_only=False):
    rows = con.execute(
        "SELECT y.*, (SELECT COUNT(*) FROM laps l WHERE l.layout_id = y.id AND l.closed = 1 AND l.on_track = 1) AS n "
        "FROM layouts y ORDER BY y.id").fetchall()
    return [Layout(r["id"], r["name"], r["distance"], json.loads(r["points"]), r["n"]) for r in rows
            if not confirmed_only or r["n"] >= MIN_LAYOUT_LAPS or r["name"]]


def summarize(data):
    """記録の全サンプルから、索引の 1 行分を作る。"""
    path = PathBuilder()
    on = 0
    for s in data:
        if not isinstance(s, dict):
            continue
        path.add(s.get("position_x"), s.get("position_z"))
        flags = s.get("flags")
        on += not isinstance(flags, dict) or bool(flags.get("car_on_track", True))
    pts = path.points
    closed = (path.distance >= MIN_LAP_M and path.jumps == 0 and
              math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= CLOSED_M)
    return {"samples": len(data), "laptime_ms": lapstore.lap_duration_ms(data), "distance": path.distance,
            "closed": closed, "on_track": on >= 0.5 * len(data), "points": pts}


def add_lap(con, stem, summary):
    """1 本を索引へ足し、レイアウトを決める。どれにも合わない完全な 1 周は、新しいレイアウトにする。"""
    m = lapstore.LAP_FILE_RE.match(stem + ".json")
    pts = summary["points"]
    lay = match_path(pts, summary["distance"], summary["closed"], load_layouts(con))
    layout_id = lay.id if lay else None
    if lay is None and summary["closed"] and summary["on_track"] and int(m.group(8)) >= 1:
        cur = con.execute("INSERT INTO layouts(distance, points) VALUES (?, ?)",
                          (summary["distance"], _dump_points(pts)))
        layout_id = cur.lastrowid
    con.execute("INSERT OR REPLACE INTO laps VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                (stem, int(m.group(7)), int(m.group(8)), summary["samples"], summary["laptime_ms"],
                 summary["distance"], int(summary["closed"]), int(summary["on_track"]), layout_id, _dump_points(pts)))
    return layout_id


def _dump_points(pts):
    return json.dumps([[round(x, 1), round(z, 1)] for x, z in pts], separators=(",", ":"))


def rematch_open(con):
    """レイアウトが決まっていない記録(グリッドからの 1 周目・途中でやめた周回)を、今のレイアウトで判定し直す。
    軌跡は索引にあるので、記録は読まない。"""
    layouts = load_layouts(con, confirmed_only=True)
    n = 0
    for r in con.execute("SELECT stem, distance, closed, points FROM laps WHERE layout_id IS NULL AND error IS NULL").fetchall():
        lay = match_path(json.loads(r["points"]), r["distance"], bool(r["closed"]), layouts)
        if lay:
            con.execute("UPDATE laps SET layout_id = ? WHERE stem = ?", (lay.id, r["stem"]))
            n += 1
    return n


def record_size(path):
    """記録の展開後の大きさを、読み込まずに調べる(gzip は末尾 4 バイト)。"""
    size = os.path.getsize(path)
    if not path.endswith(".gz") or size < 18:
        return size
    with open(path, "rb") as f:
        f.seek(-4, os.SEEK_END)
        return max(size, struct.unpack("<I", f.read(4))[0])


def _add_failure(con, stem, reason, attempts, st):
    """読めなかった記録を残す。error の行がある記録は、ローテーションの対象にしない(unreadable)。"""
    con.execute("INSERT OR REPLACE INTO laps(stem, error) VALUES (?, ?)", (stem, reason[:200]))
    con.execute("INSERT OR REPLACE INTO failures VALUES (?,?,?,?)",
                (stem, attempts, st and st.st_size, st and st.st_mtime_ns))


def _lock(f, timeout_s):
    """索引の更新の排他。timeout_s があれば、それだけ待っても取れないときは TimeoutError。"""
    if timeout_s is None:
        fcntl.flock(f, fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError("索引のロックが %d 秒待っても空きません(別の更新が実行中)" % timeout_s)
            time.sleep(0.2)


def update_index(data_dir, rebuild=False, log=lambda msg: None, lock_timeout=None):
    """索引に無い記録を足し、読めなかった記録を読み直し、無くなった記録を外す。
    I/O エラーとメモリ不足は毎回、中身の壊れは MAX_PARSE_ATTEMPTS 回まで読み直す。
    @return (足した数, 外した数)"""
    with open(os.path.join(data_dir, LOCK_NAME), "w") as lock:
        _lock(lock, lock_timeout)               # 同時に走る 2 つが、同じコースを別々に登録しないように
        files = {}
        for name in sorted(os.listdir(data_dir)):
            if lapstore.LAP_FILE_RE.match(name):
                files.setdefault(lapstore.lap_stem(name), name)
        with connect(data_dir) as con:
            if rebuild:
                con.execute("DELETE FROM laps")
                con.execute("DELETE FROM failures")
            known = {r["stem"] for r in con.execute("SELECT stem FROM laps")}
            gone = known - files.keys()
            con.executemany("DELETE FROM laps WHERE stem = ?", [(s,) for s in gone])
            con.executemany("DELETE FROM failures WHERE stem = ?", [(s,) for s in gone])
            failed = {r["stem"]: r for r in con.execute(
                "SELECT l.stem, f.attempts, f.size, f.mtime_ns FROM laps l LEFT JOIN failures f ON f.stem = l.stem "
                "WHERE l.error IS NOT NULL")}
        new = [s for s in sorted(files) if s not in known]
        todo = new + sorted(failed.keys() & files.keys())
        added = len(new)
        indexed = False
        for i, stem in enumerate(todo, 1):
            path = os.path.join(data_dir, files[stem])
            prev = failed.get(stem)
            st, attempts = None, 0
            try:
                st = os.stat(path)
                if prev and (prev["size"], prev["mtime_ns"]) == (st.st_size, st.st_mtime_ns):
                    attempts = prev["attempts"]
                if attempts >= MAX_PARSE_ATTEMPTS:
                    continue
                size = record_size(path)
                if size > MAX_RECORD_BYTES:       # 大きさを調べるだけなので、毎回見直してよい
                    reason = "大きさが上限を超える: %dMB > %dMB" % (size >> 20, MAX_RECORD_BYTES >> 20)
                    summary = None
                    attempts = 0
                else:
                    summary = summarize(lapstore.read_lap(path))
            except FileNotFoundError:
                continue                          # 走査の後でローテーションに移された
            except (OSError, MemoryError) as e:   # 環境の失敗は、次の更新で読み直す
                summary, reason, attempts = None, "%s: %s" % (type(e).__name__, e), 0
            except Exception as e:                # noqa: BLE001  壊れた記録 1 本で全体を止めない
                summary, reason, attempts = None, "%s: %s" % (type(e).__name__, e), attempts + 1
            with connect(data_dir) as con:
                if summary is None:
                    _add_failure(con, stem, reason, attempts, st)
                    log("skip %s: %s" % (stem, reason))
                    continue
                add_lap(con, stem, summary)
                con.execute("DELETE FROM failures WHERE stem = ?", (stem,))
            indexed = True
            added += prev is not None
            if i % 100 == 0:
                log("indexed %d/%d" % (i, len(todo)))
        if indexed:
            with connect(data_dir) as con:
                rematch_open(con)
        return added, len(gone)


def unreadable(data_dir):
    """読めていない記録(ベストかどうか分からない): stem -> 理由。索引が無ければ空。"""
    if not os.path.exists(os.path.join(data_dir, INDEX_NAME)):
        return {}
    with connect(data_dir) as con:
        return {r["stem"]: r["error"] for r in con.execute("SELECT stem, error FROM laps WHERE error IS NOT NULL")}


def lap_rows(data_dir):
    """一覧・詳細の API が使う、stem -> 要約。索引が無ければ空。"""
    if not os.path.exists(os.path.join(data_dir, INDEX_NAME)):
        return {}
    with connect(data_dir) as con:
        names = {lay.id: lay for lay in load_layouts(con, confirmed_only=True)}
        out = {}
        for r in con.execute("SELECT stem, laptime_ms, distance, closed, on_track, layout_id FROM laps WHERE error IS NULL"):
            lay = names.get(r["layout_id"])
            out[r["stem"]] = {"laptime_ms": r["laptime_ms"], "distance_m": round(r["distance"] or 0, 1),
                              "complete": bool(r["closed"]), "on_track": bool(r["on_track"]),
                              "course": lay.as_course() if lay else None}
        return out


def rename_layout(data_dir, layout_id, name):
    """@return 見つかって変更したら True"""
    with connect(data_dir) as con:
        return con.execute("UPDATE layouts SET name = ? WHERE id = ?", (name, layout_id)).rowcount == 1


def best_stems(data_dir, per_group):
    """車種 × レイアウトごとに、速い順で per_group 本の完全な周回(ローテーションから守る対象)。"""
    if per_group <= 0 or not os.path.exists(os.path.join(data_dir, INDEX_NAME)):
        return set()
    seen, keep = {}, set()
    with connect(data_dir) as con:
        for r in con.execute("SELECT stem, car_id, layout_id FROM laps WHERE closed = 1 AND on_track = 1 "
                             "AND layout_id IS NOT NULL AND laptime_ms > 0 ORDER BY laptime_ms, stem"):
            k = (r["car_id"], r["layout_id"])
            if seen.get(k, 0) < per_group:
                seen[k] = seen.get(k, 0) + 1
                keep.add(r["stem"])
    return keep


def main():
    ap = argparse.ArgumentParser(description="周回の索引を更新する")
    ap.add_argument("--data-dir", default="gt7data")
    ap.add_argument("--rebuild", action="store_true", help="laps を作り直す(レイアウトの名前は残す)")
    args = ap.parse_args()
    os.nice(10)               # 走行中の受信・配信を優先する
    added, gone = update_index(args.data_dir, args.rebuild, log=lambda m: print(m, flush=True))
    print("added=%d removed=%d" % (added, gone))
    return 0


if __name__ == "__main__":
    sys.exit(main())
