"""云端存档：大文件存不上不能连累模拟盘；旧新闻归档后不丢、不重复；停机很久后模拟盘能补齐 K 线。"""
import base64
import gzip
import hashlib
import io
import json
import os
import sys
import tempfile
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.update(GITHUB_REPO="x/y", GITHUB_TOKEN="t", SAVE_STATE="1")
import cloudstate as C
from monitor import Store


class FakeGitHub:
    """只在内存里的 GitHub：blob / tree / commit / ref，超过 limit 的 blob 返回 422。"""

    def __init__(self, limit=40_000_000):
        self.limit, self.blobs, self.trees, self.commits, self.refs = limit, {}, {}, {}, {}

    def err(self, code):
        raise urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(b""))

    def __call__(self, method, path, body=None):
        p = path.split("/git/")[1].split("?")[0]
        if method == "POST" and p == "blobs":
            raw = base64.b64decode(body["content"])
            if len(raw) > self.limit:
                self.err(422)
            sha = hashlib.sha1(raw).hexdigest(); self.blobs[sha] = raw
            return {"sha": sha}
        if method == "POST" and p == "trees":
            t = dict(self.trees[body["base_tree"]]) if "base_tree" in body else {}
            t.update({x["path"]: x["sha"] for x in body["tree"]})
            sha = f"t{len(self.trees)}"; self.trees[sha] = t
            return {"sha": sha}
        if method == "POST" and p == "commits":
            sha = f"c{len(self.commits)}"; self.commits[sha] = body
            return {"sha": sha}
        if method == "POST" and p == "refs":
            self.refs[body["ref"][11:]] = body["sha"]; return {}
        if method == "PATCH":
            b = p[len("refs/heads/"):]
            if b not in self.refs:
                self.err(422)
            self.refs[b] = body["sha"]; return {}
        kind, _, x = p.partition("/")
        if kind == "ref":
            b = x[len("heads/"):]
            return {"object": {"sha": self.refs[b]}} if b in self.refs else self.err(404)
        if kind == "commits":
            return {"tree": {"sha": self.commits[x]["tree"]}}
        if kind == "blobs":
            return {"content": base64.b64encode(self.blobs[x]).decode()}
        if kind == "trees":
            c = self.refs.get(x, x)
            if c not in self.commits:
                self.err(404)
            return {"tree": [{"path": k, "sha": v, "type": "blob"} for k, v in self.trees[self.commits[c]["tree"]].items()]}
        raise AssertionError((method, path))

    def files(self, branch):
        return {k: self.blobs[v] for k, v in self.trees[self.commits[self.refs[branch]]["tree"]].items()}


def pub(cls, out, gh, *a):
    logs = []
    p = cls(out, *a, log=lambda *x: logs.append(" ".join(map(str, x))))
    p._call = gh
    return p, logs


def put(out, name, raw):
    with open(os.path.join(out, name), "wb") as f:
        f.write(raw)


def test_big_file_does_not_block_paper():
    gh, out = FakeGitHub(limit=300_000), tempfile.mkdtemp()
    p, logs = pub(C.StatePublisher, out, gh)
    put(out, "events.db", b"old"); put(out, "paper_state.json", b"1"); p.push()
    put(out, "events.db", os.urandom(500_000)); put(out, "paper_state.json", b"2"); p.push()
    assert gh.files("monitor-state") == {"events.db": b"old", "paper_state.json": b"2"}
    assert any("沿用上一版" in x for x in logs)
    # 模拟盘自己存不上：整次失败，分支保持原样
    gh.limit = 0
    try:
        p.push(); assert False
    except urllib.error.HTTPError:
        pass
    assert gh.files("monitor-state")["paper_state.json"] == b"2"


def test_gz_round_trip():
    gh, out, back = FakeGitHub(), tempfile.mkdtemp(), tempfile.mkdtemp()
    raw = {"market_log.csv": b"a,b\n" * 100_000, "paper_state.json": b"{}"}
    for n, b in raw.items():
        put(out, n, b)
    pub(C.StatePublisher, out, gh)[0].push()
    saved = gh.files("monitor-state")
    assert set(saved) == {"market_log.csv.gz", "paper_state.json"}
    for n, b in saved.items():
        put(back, n, b)
    C.unpack_state(back)
    assert {n: open(os.path.join(back, n), "rb").read() for n in os.listdir(back)} == raw


def row(key, day, ret=1.0):
    return (key, f"{day}T01:00:00+00:00", "标题" + key, "gray", 100.0, ret, ret)


def add(db, rows):
    with db:
        db.executemany("INSERT INTO items(key,first_seen,title,level,price_at,ret_1h,ret_4h) VALUES(?,?,?,?,?,?,?)", rows)


def test_archive_keeps_everything():
    gh, out = FakeGitHub(), tempfile.mkdtemp()
    s = Store(os.path.join(out, "events.db"))
    add(s.db, [row("a", "2026-01-01"), row("b", "2026-01-01", None), row("c", "2026-01-02"), row("new", "2999-01-01")])
    a, _ = pub(C.EventArchive, out, gh, s.db)
    assert a.run() == 2
    assert [r[0] for r in s.db.execute("SELECT key FROM items ORDER BY 1")] == ["b", "new"]    # 没回填完的和近期的留下
    assert s.seen("a") and s.seen("b") and not s.seen("zzz")
    with s.db:
        s.db.execute("UPDATE items SET ret_1h=1, ret_4h=1 WHERE key='b'")
    assert a.run() == 1                                                                      # 同一天补归档：合并，不覆盖
    f = gh.files("events-history")
    assert set(f) == {"events/2026-01-01.jsonl.gz", "events/2026-01-02.jsonl.gz"}
    assert [json.loads(x)["key"] for x in gzip.decompress(f["events/2026-01-01.jsonl.gz"]).splitlines()] == ["a", "b"]


def test_archive_failure_deletes_nothing():
    gh, out = FakeGitHub(limit=0), tempfile.mkdtemp()
    s = Store(os.path.join(out, "events.db"))
    add(s.db, [row("a", "2026-01-01")])
    a, logs = pub(C.EventArchive, out, gh, s.db)
    a.step()
    assert s.db.execute("SELECT count(*) FROM items").fetchone()[0] == 1 and "归档失败" in logs[-1]


def test_long_gap_is_filled():
    import market_data as MD
    import paper
    t0, n, step = 1_700_000_100_000, 6000, 300_000
    bars = [[t0 + i * step, 1, 1, 1, 1, 1, 0, 0, 0, 1] for i in range(n)]

    def fake(interval, limit=1500, start_ms=None):
        return bars[-limit:] if start_ms is None else [b for b in bars if b[0] >= start_ms][:limit]
    old, MD.klines = MD.klines, fake
    try:
        last = paper.pd.Timestamp(bars[2000][0], unit="ms", tz="UTC").isoformat()
        d = paper.fetch_5m(last)
        assert len(d) == n - 1 - 500 and (d.index.to_series().diff().dropna() == paper.pd.Timedelta("5min")).all()
        near = paper.pd.Timestamp(bars[-10][0], unit="ms", tz="UTC").isoformat()
        assert len(paper.fetch_5m(near)) == len(paper.fetch_5m()) == 1499
    finally:
        MD.klines = old


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f(); print("通过", k)
