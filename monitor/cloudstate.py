"""让后台程序可以分段运行（GitHub Actions 每次最多跑一小时左右）：保存 / 恢复内存里的状态，
把提醒写进私有仓库给 Muse 读取。

- monitor_state.json：新闻抓取时间表和去重簇、盘面冷却和持仓量历史、最近警报。和 events.db、
  paper_state.json 一起由 StatePublisher 定期推到本仓库的 monitor-state 分支（公开内容，不含人工喊单），
  下一段运行开始前取回。大文件压缩成 .gz 再推；某个文件推不上去时沿用分支里的上一版，不影响其他文件。
- 旧新闻归档：GitHub 接口一次收不下 40 MB 以上的文件，所以 events.db 只留最近 14 天，更早的按天追加到 events-history 分支
  （events/年-月-日.jsonl.gz），推送成功后才从库里移走，并留下 key 用来去重。
- 提醒（红 / 黄 / 持仓相关）写进私有仓库 btc-records 的 alerts.json（最近 300 条），Muse 定时读取新的条目推送给用户。
  需要 RECORDS_REPO 和 RECORDS_TOKEN（没有就退回 GITHUB_TOKEN）。

只用标准库。
"""
import base64
import gzip
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.environ.get("DISPLAY_TZ", "Asia/Tokyo"))      # 提醒时间按东京时间写，Muse 推送时直接可读

from publish import Publisher

STATE_FILES = ("events.db", "paper_state.json", "monitor_state.json", "market_log.csv", "alerts.jsonl", "zhang_alert_state.json",
               "vol_model.json", "factor_queue.jsonl")


GZ_MIN = 200_000            # 超过这个大小的状态文件压缩后再推


def unpack_state(out):
    """把取回的 .gz 状态文件解开。要在打开 events.db 之前调用；解不开就直接报错，免得从空白开始再覆盖掉好的存档。"""
    for n in STATE_FILES:
        p = os.path.join(out, n)
        if os.path.exists(p + ".gz"):
            with gzip.open(p + ".gz", "rb") as f:
                raw = f.read()
            with open(p + ".tmp", "wb") as f:
                f.write(raw)
            os.replace(p + ".tmp", p)
            os.remove(p + ".gz")


def _dt(s):
    return datetime.fromisoformat(s)


def save_state(out, news, market, notifier):
    st = dict(saved=time.time(),
              news=dict(next_at=news.next_at, fail=news.fail,
                        clusters=[[c[0].isoformat(), sorted(c[1]), c[2], sorted(c[3]), c[4]] for c in news.clusters]),
              market=dict(cool=market.cool, oi_hist=market.oi_hist, pos_at=getattr(market, "pos_at", 0),
                          slope_state=getattr(market, "slope_state", None), slope_bar=getattr(market, "slope_bar", None),
                          minute_seen=getattr(market, "minute_seen", {})),
              notifier=dict(recent=notifier.recent, queue=notifier.queue, last_flush=notifier.last_flush))
    tmp = os.path.join(out, "monitor_state.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(out, "monitor_state.json"))


def load_state(out, news, market, notifier, log):
    p = os.path.join(out, "monitor_state.json")
    if not os.path.exists(p):
        return False
    try:
        st = json.load(open(p, encoding="utf-8"))
        news.next_at.update({k: v for k, v in st["news"]["next_at"].items() if k in news.next_at})
        news.fail.update({k: v for k, v in st["news"]["fail"].items() if k in news.fail})
        news.clusters = [[_dt(c[0]), set(c[1]), c[2], set(c[3]), c[4]] for c in st["news"]["clusters"]]
        news.first_pass = {k: False for k in news.first_pass}     # 之前跑过：新抓到的就是新消息，照常推送
        market.cool = st["market"]["cool"]
        market.oi_hist = [tuple(x) for x in st["market"]["oi_hist"]]
        market.pos_at = st["market"].get("pos_at", 0)
        market.slope_state = st["market"].get("slope_state")
        market.slope_bar = st["market"].get("slope_bar")
        market.minute_seen = st["market"].get("minute_seen") or {}
        notifier.recent = st["notifier"]["recent"]
        notifier.queue = st["notifier"]["queue"]
        notifier.last_flush = st["notifier"]["last_flush"]
        log(f"接着上次的状态运行（保存于 {round((time.time() - st['saved']) / 60)} 分钟前）")
        return True
    except Exception as ex:
        log("上次的状态读取失败，从头开始:", ex)
        return False


class StatePublisher(Publisher):
    """把状态文件推到本仓库的 monitor-state 分支（单个提交、强制覆盖），默认每 10 分钟一次，退出前再推一次。"""

    def __init__(self, out_dir, log=print):
        super().__init__(out_dir, lambda *a: None)
        self.log = log
        self.branch = os.environ.get("STATE_BRANCH", "monitor-state")
        self.every = int(os.environ.get("STATE_EVERY", "600"))
        self.enabled = self.enabled and os.environ.get("SAVE_STATE") == "1"
        self.next_at = time.time() + self.every
        if self.enabled:
            log(f"状态保存：每 {self.every // 60} 分钟推到 {self.repo} 的 {self.branch} 分支")

    def files(self):
        out = {}
        for n in STATE_FILES:
            p = os.path.join(self.out, n)
            if os.path.exists(p):
                with open(p, "rb") as f:
                    raw = f.read()
                if len(raw) > GZ_MIN:
                    out[n + ".gz"] = gzip.compress(raw, 6, mtime=0)
                else:
                    out[n] = raw
        return out

    def _saved(self):
        """分支里现有的文件：{文件名: blob sha}。"""
        try:
            t = self._call("GET", f"/repos/{self.repo}/git/trees/{self.branch}")
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                return {}
            raise
        return {x["path"]: x["sha"] for x in t["tree"] if x["type"] == "blob"}

    def make_tree(self):
        tree, saved = [], None
        for name, content in self.files().items():
            try:
                sha = self._blob(content)
            except Exception as ex:
                base = name[:-3] if name.endswith(".gz") else name
                if base == "paper_state.json":          # 模拟盘存不上就算整次失败，下一轮再试
                    raise
                if saved is None:
                    saved = self._saved()
                name = next((n for n in (base + ".gz", base) if n in saved), None)
                self.log(f"状态文件 {base} 没存上（{len(content) / 1e6:.1f} MB，{ex}），{'沿用上一版' if name else '这次跳过'}，其他文件照常保存")
                if not name:
                    continue
                sha = saved[name]
            tree.append({"path": name, "mode": "100644", "type": "blob", "sha": sha})
        return tree


class EventArchive(Publisher):
    """把 events.db 里 KEEP_DAYS 天以前的新闻按天归档到 events-history 分支（普通提交，只追加），再从库里移走。每段运行开始时做一次。"""

    KEEP_DAYS = 14
    MAX_DAYS = 20              # 一次最多归档多少天，积压多了分几段做完

    def __init__(self, out_dir, db, log=print):
        super().__init__(out_dir, lambda *a: None)
        self.log, self.db = log, db
        self.branch = os.environ.get("EVENTS_BRANCH", "events-history")
        self.enabled = self.enabled and os.environ.get("SAVE_STATE") == "1"

    # 还等着回填 1h / 4h 涨跌的先不归档
    OLD = ("first_seen < ? AND NOT (level IN ('red','yellow','gray') AND price_at IS NOT NULL AND (ret_1h IS NULL OR ret_4h IS NULL))")

    def _head(self):
        try:
            return self._call("GET", f"/repos/{self.repo}/git/ref/heads/{self.branch}")["object"]["sha"]
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                return None
            raise

    def _read_day(self, path, head):
        """这一天已经归档过的行：{key: 行}。"""
        listing = self._call("GET", f"/repos/{self.repo}/git/trees/{head}?recursive=1")
        if listing.get("truncated"):
            raise RuntimeError("归档分支的文件列表不完整")
        sha = next((x["sha"] for x in listing["tree"] if x["path"] == path), None)
        if not sha:
            return {}
        raw = base64.b64decode(self._call("GET", f"/repos/{self.repo}/git/blobs/{sha}")["content"])
        rows = [json.loads(x) for x in gzip.decompress(raw).decode("utf-8").splitlines() if x]
        return {r["key"]: r for r in rows}

    def run(self):
        if not self.enabled:
            return 0
        cut = datetime.fromtimestamp(time.time() - self.KEEP_DAYS * 86400, ZoneInfo("UTC")).strftime("%Y-%m-%d")
        days = [r[0] for r in self.db.execute(f"SELECT DISTINCT substr(first_seen,1,10) FROM items WHERE {self.OLD} ORDER BY 1 LIMIT ?", (cut, self.MAX_DAYS))]
        if not days:
            return 0
        head, tree, keys = self._head(), [], []
        for day in days:
            cur = self.db.execute(f"SELECT * FROM items WHERE {self.OLD} AND substr(first_seen,1,10)=?", (cut, day))
            cols = [c[0] for c in cur.description]
            new = {r["key"]: r for r in (dict(zip(cols, x)) for x in cur.fetchall())}
            path = f"events/{day}.jsonl.gz"
            rows = {**(self._read_day(path, head) if head else {}), **new}
            text = "".join(json.dumps(rows[k], ensure_ascii=False) + "\n" for k in sorted(rows))
            tree.append({"path": path, "mode": "100644", "type": "blob", "sha": self._blob(gzip.compress(text.encode("utf-8"), 9, mtime=0))})
            keys += list(new)
        body = {"tree": tree}
        if head:
            body["base_tree"] = self._call("GET", f"/repos/{self.repo}/git/commits/{head}")["tree"]["sha"]
        t = self._call("POST", f"/repos/{self.repo}/git/trees", body)
        c = self._call("POST", f"/repos/{self.repo}/git/commits", {"message": f"归档新闻 {days[0]} 至 {days[-1]}", "tree": t["sha"], "parents": [head] if head else []})
        if head:
            self._call("PATCH", f"/repos/{self.repo}/git/refs/heads/{self.branch}", {"sha": c["sha"], "force": False})
        else:
            self._call("POST", f"/repos/{self.repo}/git/refs", {"ref": f"refs/heads/{self.branch}", "sha": c["sha"]})
        with self.db:                                   # 已经推上去了才移走；key 留下，旧新闻再出现时不会当成新的
            self.db.executemany("INSERT OR IGNORE INTO seen_keys VALUES(?)", [(k,) for k in keys])
            self.db.executemany("DELETE FROM items WHERE key=?", [(k,) for k in keys])
        self.db.execute("VACUUM")
        self.log(f"旧新闻已归档到 {self.branch} 分支：{days[0]} 至 {days[-1]}，{len(keys)} 条")
        return len(keys)

    def step(self):
        try:
            self.run()
        except Exception as ex:
            self.log("旧新闻归档失败，留在库里，下一段再试:", ex)


class Outbox:
    """提醒发件箱：私有仓库 btc-records 的 alerts.json，Muse 读它推送。没有配置私有仓库时只记在本地。"""

    def __init__(self, out_dir, log=print):
        self.log = log
        self.repo = os.environ.get("RECORDS_REPO", "")
        # 本机可以退回 gh 登录的令牌；在 GitHub Actions 里自带的 GITHUB_TOKEN 读不了私有仓库，必须单独配 RECORDS_TOKEN
        self.token = os.environ.get("RECORDS_TOKEN") or ("" if os.environ.get("GITHUB_ACTIONS") == "true" else os.environ.get("GITHUB_TOKEN", ""))
        self.enabled = bool(self.repo and self.token)
        self.items, self.sha, self.dirty, self.loaded = [], None, False, False
        self.path = os.path.join(out_dir, "outbox.json")

    def _req(self, method, body=None):
        req = urllib.request.Request(f"https://api.github.com/repos/{self.repo}/contents/alerts.json", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                                              "User-Agent": "btc-monitor/1.0", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)

    def _load(self):
        if self.loaded or not self.enabled:
            return
        try:
            j = self._req("GET")
            self.sha = j["sha"]
            remote = json.loads(base64.b64decode(j["content"]).decode("utf-8")).get("alerts", [])
            ids = {a["id"] for a in remote}
            self.items = remote + [a for a in self.items if a["id"] not in ids]
        except urllib.error.HTTPError as ex:
            if ex.code != 404:
                raise
        self.loaded = True

    def add(self, level, kind, title, body, email=False, subject=None):
        t = time.time()
        a = dict(id=f"{int(t * 1000)}-{hashlib.md5((title + body).encode()).hexdigest()[:6]}", time=datetime.fromtimestamp(t, TZ).isoformat(timespec="seconds"),
                 level=level, kind=kind, title=title, body=body, email=bool(email), subject=subject or title)
        self.items.append(a)
        self.items = self.items[-300:]
        self.dirty = True

    def flush(self):
        if not self.dirty:
            return
        if not self.enabled:
            json.dump({"alerts": self.items}, open(self.path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            self.dirty = False
            return
        for _ in range(3):
            try:
                self._load()
                body = {"message": "新提醒", "content": base64.b64encode(json.dumps({"updated": datetime.now(TZ).isoformat(timespec="seconds"), "alerts": self.items},
                                                                                  ensure_ascii=False, indent=1).encode()).decode()}
                if self.sha:
                    body["sha"] = self.sha
                self.sha = self._req("PUT", body)["content"]["sha"]
                self.dirty = False
                return
            except urllib.error.HTTPError as ex:
                if ex.code in (409, 422):        # 别处刚改过：重新读再写
                    self.loaded = False
                    continue
                self.log(f"提醒写入私有仓库失败（{ex.code}），下一轮再试")
                return
            except Exception as ex:
                self.log("提醒写入私有仓库失败，下一轮再试:", ex)
                return
