#!/usr/bin/env python3
"""既存の記録(.json)を .json.gz に圧縮する(1 回きりの移行用)。

既定は対象の表示だけ。--apply で圧縮する。元のファイルは、圧縮したものを読み戻して中身が同じだと
確かめてから消す。更新時刻と所有者は引き継ぐ。途中で止めても、残りは次の実行で続けられる。
.json と .json.gz の両方が残っていたら中身を比べ、同じなら .json を消す。違えば両方を残して報告する。

    python3 scripts/compress_laps.py                 # 対象と大きさ
    sudo python3 scripts/compress_laps.py --apply    # 記録は root 所有なので sudo が要る
"""
import argparse
import gzip
import os
import sys
import time
import zlib

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
import lapstore  # noqa: E402

MIN_AGE_S = 600     # 書いたばかりの記録には触れない


def compress_one(path):
    """@return 圧縮後の大きさ"""
    st = os.stat(path)
    with open(path, "rb") as f:
        raw = f.read()
    out, tmp = path + ".gz", path + ".gz.tmp"
    if os.path.exists(out):     # 前の実行が、圧縮した後、元を消す前に止まった
        try:
            with gzip.open(out, "rb") as f:
                same = f.read() == raw
        except (EOFError, zlib.error, gzip.BadGzipFile) as e:
            raise ValueError("%s が壊れています(両方を残します): %s" % (out, e)) from e
        if not same:
            raise ValueError("%s と中身が違います(両方を残します)" % out)
        os.remove(path)
        return os.path.getsize(out)
    with open(tmp, "wb") as f:
        f.write(gzip.compress(raw, 1))
        f.flush()
        os.fsync(f.fileno())
    with gzip.open(tmp, "rb") as f:
        if f.read() != raw:
            os.remove(tmp)
            raise ValueError("verification failed: " + path)
    if os.geteuid() == 0:
        os.chown(tmp, st.st_uid, st.st_gid)
    os.chmod(tmp, st.st_mode & 0o777)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.rename(tmp, out)
    os.remove(path)
    return os.path.getsize(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--data-dir", default=os.path.join(REPO_ROOT, "gt7data"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    now = time.time()
    todo = []
    for name in sorted(os.listdir(args.data_dir)):
        path = os.path.join(args.data_dir, name)
        if name.endswith(".json") and lapstore.LAP_FILE_RE.match(name) and now - os.path.getmtime(path) > MIN_AGE_S:
            todo.append(path)
    before = sum(os.path.getsize(p) for p in todo)
    print("対象 %d 本 (%.2fGB)" % (len(todo), before / 1e9))
    if not args.apply:
        print("表示のみ。--apply で圧縮する")
        return 0
    if not os.access(args.data_dir, os.W_OK):
        print("書き込めません(sudo で実行): " + args.data_dir, file=sys.stderr)
        return 2
    os.nice(10)
    after = failed = 0
    for i, path in enumerate(todo, 1):
        try:
            after += compress_one(path)
        except (OSError, ValueError) as e:
            failed += 1
            print("失敗: %s: %s" % (path, e), file=sys.stderr)
        if i % 100 == 0:
            print("%d/%d" % (i, len(todo)), flush=True)
    print("完了: %.2fGB -> %.2fGB, 失敗 %d" % (before / 1e9, after / 1e9, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
