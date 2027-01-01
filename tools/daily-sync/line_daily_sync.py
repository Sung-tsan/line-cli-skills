#!/usr/bin/env python3
"""每天自動同步已存檔的 LINE 聊天室，並列出新出現的聊天室（唯讀，不送訊息、不標已讀）。

  line_daily_sync.py run [--force]   今天已成功或在避開時段就直接結束；--force 照跑
  line_daily_sync.py status          上次執行結果（不含聊天室名稱）
  line_daily_sync.py new             列出還沒存檔的新聊天室（名稱與 ID）

要同步哪些：存檔資料夾裡已有的聊天室。要多存一個：先用 sync.py 同步它一次，之後就自動跟著更新。
新聊天室只記名稱與 ID，不讀內容、不存內容。這支程式不登入、不登出。
只支援 macOS，安裝見同資料夾的 README。
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = Path.home()
BASE = Path(os.environ.get("LINE_DAILY_BASE", HOME / "Library/Application Support/line-skill"))
ARCHIVE = BASE / "archive"
STATE = BASE / "daily-sync"
SCRIPTS = Path(
    os.environ.get(
        "LINE_DAILY_SCRIPTS",
        Path(__file__).resolve().parents[2] / "plugins/line-cli/skills/line-cli/scripts",
    )
)
CONFIG, KNOWN, NEW, LAST, GAPS, LOG = (
    STATE / n
    for n in (
        "config.json",
        "known-chats.json",
        "new-chats.json",
        "last-run.json",
        "open-gaps.json",
        "daily-sync.log",
    )
)

# 平日不跑的時段，例如別的程式也在用同一個 LINE 登入的時候。寫在 daily-sync/config.json：
#   {"avoid": [["08:45", "10:15"], ["12:45", "14:15"]]}
AVOID: list[tuple[str, str]] = []
CHAT_TIMEOUT = 900  # 單一聊天室；新附件沒有數量上限，給寬一點
LIST_TIMEOUT = 180
RUN_LIMIT = 30 * 60  # 整次執行
MARGIN = 3 * 60  # 離避開時段不到這麼久就不再開始新的聊天室
STOP_WAIT = 10  # 停掉子行程時，先請它自己結束，等這麼久才強制
BACKFILL_PAGES = "50"  # 補缺口時最多往回讀幾頁（一頁 100 則）
MAX_NEW = 50  # 一次冒出更多「新」聊天室多半是登入通道或 ID 格式變了，不採用
HOUR = 3600  # 下面的門檻都比整天少幾小時，免得 launchd 差幾秒就多等一輪
UNNAMED_WAIT = 44 * HOUR  # 還沒有名稱的新聊天室，最多等這麼久才通知
OLD_AGE, OLD_RUNS = 20 * HOUR, 3  # 同一個問題持續這麼久、而且至少遇到這麼多次，才算老問題
REMIND = (7 * 24 - 4) * HOUR  # 同一個問題多久再提醒一次
NEEDS_USER = {
    "not_logged_in": "LINE 登出了，要重新登入",
    "authentication_failed": "LINE 不接受目前的登入，要重新登入",
    "session_replaced": "LINE 登入被別的裝置取代",
    "storage_invalid": "讀不到存在鑰匙圈的 LINE 登入",
    "storage_config": "讀不到存在鑰匙圈的 LINE 登入",
}
# missing_files 裡的都是之後的同步還會試的附件；只有這幾種重跑也不會變
FILE_STUCK = {"undecryptable", "type_excluded", "too_large"}


class Problem(Exception):
    """訊息是自己寫的、不含名稱與路徑，可以進 log。"""

    def __init__(self, text: str, kind: str = "") -> None:
        super().__init__(text)
        self.kind = kind


def describe(e: BaseException) -> str:
    """其他例外只記類型：原文可能帶出含聊天室名稱的路徑。"""
    return (
        str(e)
        if isinstance(e, Problem)
        else f"{type(e).__name__} {getattr(e, 'errno', None) or ''}".strip()
    )


def now() -> dt.datetime:
    fake = os.environ.get("LINE_DAILY_NOW")
    return dt.datetime.fromisoformat(fake) if fake else dt.datetime.now()


def log(text: str) -> None:
    line = f"{now():%Y-%m-%d %H:%M:%S} {text}"
    print(line, flush=True)
    try:
        if LOG.exists() and LOG.stat().st_size > 1_000_000:
            os.replace(LOG, LOG.with_suffix(".log.1"))
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load(path: Path, default):
    """檔案不存在才用預設值；讀不懂就讓它失敗，不能當成空的蓋掉。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    try:
        value = json.loads(text)
    except ValueError:
        raise Problem(f"{path.name} 讀不懂") from None
    if type(value) is not type(default):
        raise Problem(f"{path.name} 格式不對")
    return value


def save(path: Path, value) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def clean(name: str, limit: int = 24) -> str:
    name = " ".join("".join(c if c.isprintable() else " " for c in name).split())
    return name if len(name) <= limit else name[: limit - 1] + "…"


def notify(title: str, body: str) -> bool:
    cmd = os.environ.get("LINE_DAILY_NOTIFY")
    argv = (
        [cmd, title, body]
        if cmd
        else [
            "/usr/bin/osascript",
            "-e", "on run argv",
            "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e", "end run",
            title, body,
        ]
    )  # fmt: skip
    try:
        ok = subprocess.run(argv, check=False, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        log("通知送不出去")
    return ok


def stop(p: subprocess.Popen) -> None:
    """停掉整個行程群組：sync.py 先結束不代表它開的 line 也結束了。"""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + STOP_WAIT
        try:
            os.killpg(p.pid, sig)
            while time.monotonic() < deadline:
                p.poll()
                os.killpg(p.pid, 0)
                time.sleep(0.1)
        except (ProcessLookupError, PermissionError):
            break  # 群組裡已經沒有還活著的
    p.poll()
    if p.stdout:
        p.stdout.close()


def call(script: str, *args: str, timeout: float) -> tuple[int, dict]:
    """跑技能的腳本，回傳（結束碼, JSON）。逾時連同它開的 line 一起停掉。"""
    env = {
        **os.environ,
        "LINE_CLI_READ_ONLY": "1",
        "PYTHONUTF8": "1",
        "LINE_SKILL_ARCHIVE": str(ARCHIVE),
    }
    p = subprocess.Popen(
        [sys.executable, str(SCRIPTS / script), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        return -1, {"error": {"kind": "timeout"}}
    finally:  # 逾時、登出、Ctrl-C 都會走到這裡，不留下還在寫存檔的子行程
        if p.poll() is None:
            stop(p)
    try:
        doc = json.loads(out)
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        return p.returncode or -1, {"error": {"kind": "bad_output"}}
    return p.returncode, doc


def kind_of(doc: dict) -> str:
    error = doc.get("error")
    return str(error.get("kind") or "unknown") if isinstance(error, dict) else "unknown"


def archived() -> list[str]:
    """存檔裡的聊天室 ID。"""
    found: set[str] = set()
    for d in ARCHIVE.iterdir():
        if not d.is_dir() or d.name in ("_line_emoji", "_id_migration"):
            continue
        chat_id = None
        try:
            chat_id = json.loads((d / "state.json").read_text(encoding="utf-8")).get("chat_id")
        except (OSError, ValueError, AttributeError):
            pass
        if not isinstance(chat_id, str) or not chat_id:
            m = re.search(r"(?:^|__)([curCUR][0-9A-Za-z_-]{32,})$", d.name)
            chat_id = m.group(1) if m else None
        if chat_id:
            found.add(chat_id)
        else:
            log("有一個存檔資料夾認不出聊天室 ID，略過")
    return sorted(found)


def load_avoid() -> list[tuple[str, str]]:
    """格式不對就停下來，不能默默當成沒有要避開的時段。"""
    out = []
    try:
        for start, end in load(CONFIG, {}).get("avoid", []):
            a, b = (f"{dt.time.fromisoformat(x):%H:%M}" for x in (start, end))
            if a >= b:
                raise ValueError
            out.append((a, b))
    except (TypeError, ValueError):
        raise Problem("config.json 的 avoid 格式不對") from None
    return out


def avoided(t: dt.datetime) -> bool:
    return t.weekday() < 5 and any(a <= f"{t:%H:%M}" < b for a, b in AVOID)


class Ledger:
    """問題清單。只有這次確認恢復的才刪掉；這次沒檢查到的原樣留著，也不拿來通知。"""

    def __init__(self, old) -> None:
        self.items: dict[str, dict] = {}
        for key, p in old.items() if isinstance(old, dict) else ():
            if (
                isinstance(p, dict)
                and isinstance(p.get("since"), (int, float))
                and isinstance(p.get("text"), str)
            ):
                self.items[key] = {"runs": 1, "told": None, **p}
        self.active: set[str] = set()
        self.stamp = now().timestamp()

    def hit(self, key: str, text: str) -> None:
        p = self.items.setdefault(key, {"since": self.stamp, "runs": 0, "told": None})
        p["text"] = text
        if key not in self.active:
            p["runs"] += 1
            self.active.add(key)

    def clear(self, *keys: str) -> None:
        for key in keys:
            self.items.pop(key, None)
            self.active.discard(key)

    def forget_missing(self, ids: set[str]) -> None:
        """存檔資料夾已經移走的聊天室，不再追它的問題。"""
        for key in list(self.items):
            kind, _, rest = key.partition(":")
            if kind in ("chat", "gap", "files", "gone") and rest not in ids:
                self.clear(key)

    def failure(self, key: str, text: str, kind: str) -> bool:
        """記一次失敗。登入類改記成 login，回傳 True 表示不必再試下去。"""
        if kind in NEEDS_USER:
            self.hit("login", NEEDS_USER[kind])
            return True
        self.hit(key, text)
        return False

    def old(self, key: str) -> bool:
        p = self.items[key]
        return self.stamp - p["since"] >= OLD_AGE and p["runs"] >= OLD_RUNS

    def tell(self) -> bool:
        """通知該講的問題。回傳 False 表示有該講的沒送出去。"""
        due = []
        unsent = {k for k in self.items if k.startswith("lost:")}  # 只發生一次，上次沒送出去要補
        for key in self.active | unsent:
            p = self.items[key]
            if p["told"] is None:
                if key in ("login", "ids") or key.startswith("lost:") or self.old(key):
                    due.append(p)
            elif not key.startswith("gone:") and self.stamp - p["told"] >= REMIND:
                due.append(p)
        if not due:
            return True
        if not notify(
            "LINE 每日同步有問題", "；".join(sorted({p["text"] for p in due})) + "。請跟 Claude 說"
        ):
            return False
        for p in due:
            p["told"] = self.stamp
        return True

    def settled(self) -> bool:
        """今天不必再跑：這次遇到的都是老問題，或重跑也不會變的。"""
        return all(k.startswith(("gone:", "lost:")) or self.old(k) for k in self.active)


def number(value) -> int:
    return value if isinstance(value, int) else 0


def filled(doc: dict) -> bool:
    """補缺口那次有沒有真的讀到底。中途斷掉時 gap_possible 也可能是 false，要看警告。"""
    text = " ".join(str(w) for w in doc.get("warnings") or [])
    if number(doc.get("pages")) >= int(BACKFILL_PAGES):  # 讀滿頁數就停，不會有警告
        return False
    return not doc.get("gap_possible") and "stopped reading older history" not in text


def room(force: bool) -> float:
    """離下一個避開時段還有幾秒（扣掉緩衝）；0 表示現在不該再開始。"""
    t = now()
    if force or t.weekday() >= 5:
        return RUN_LIMIT
    if avoided(t):
        return 0
    starts = [dt.datetime.combine(t.date(), dt.time.fromisoformat(a)) for a, _ in AVOID]
    left = min(((s - t).total_seconds() for s in starts if s > t), default=RUN_LIMIT + MARGIN)
    return max(0, min(RUN_LIMIT, left)) if left >= MARGIN else 0


class Gaps:
    """中間可能有訊息沒抓到的聊天室。一般同步只讀到最新的存檔為止，不會回頭補，所以要記住。

    每次同步前先記上去，確定沒有缺口才拿掉：同步到一半被關機或逾時，下次就會往回讀到底。
    """

    def __init__(self, ids: list[str]) -> None:
        try:
            self.ids = {str(c) for c in load(GAPS, [])}
        except Problem as e:
            log(f"{e}，全部往回讀一次")
            self.ids = set(ids)

    def add(self, chat_id: str) -> None:
        if chat_id not in self.ids:
            self.ids.add(chat_id)
            save(GAPS, sorted(self.ids))

    def drop(self, chat_id: str) -> None:
        if chat_id in self.ids:
            self.ids.discard(chat_id)
            save(GAPS, sorted(self.ids))


def sync_one(chat_id: str, memo: dict, gaps: Gaps, ledger: Ledger, force: bool, r: dict) -> bool:
    """同步一個聊天室。回傳 True 表示整批不必再試（登入失效）。"""
    fail, gap, files = f"chat:{chat_id}", f"gap:{chat_id}", f"files:{chat_id}"
    wide = ("--backfill", "--max-pages", BACKFILL_PAGES)
    pending = chat_id in gaps.ids
    gaps.add(chat_id)
    code, doc = call(
        "sync.py", chat_id, *(wide if pending else ()), timeout=min(CHAT_TIMEOUT, room(force))
    )
    docs = [doc]
    if not pending and (
        code == 0 and not doc.get("gap_possible") or code > 0 and kind_of(doc) != "bad_output"
    ):
        gaps.drop(chat_id)  # 沒有缺口，或一開始就失敗、什麼都沒寫
    elif code == 0 and not pending:
        pending = True
        if room(force):
            code, doc = call("sync.py", chat_id, *wide, timeout=min(CHAT_TIMEOUT, room(force)))
            docs.append(doc)
    if code == 0:
        r["ok"] += 1
        ledger.clear(fail, "all")
    for d in docs:
        r["new_messages"] += number(d.get("new_messages"))
        r["new_files"] += len(d.get("new_files") or [])
    if code != 0:
        kind = kind_of(doc)
        r["failed"].append(kind)
        return ledger.failure(fail, "有聊天室一直同步失敗", kind)
    if pending:
        if filled(doc):
            gaps.drop(chat_id)
            ledger.clear(gap)
        else:
            r["gaps"] += 1
            ledger.hit(gap, "有聊天室中間的訊息沒抓齊")
    missing = doc.get("missing_files") if isinstance(doc.get("missing_files"), dict) else {}
    reasons = missing.get("reasons") if isinstance(missing.get("reasons"), dict) else {}
    waiting = sum(number(n) for k, n in reasons.items() if k not in FILE_STUCK)
    r["files_waiting"] += waiting
    if waiting:
        ledger.hit(files, "有附件一直抓不下來")
    else:
        ledger.clear(files)
    # 解不開的附件滑出最近一頁就會改算進 lost，兩個合起來比、只記最大值，才不會誤報或重複報
    lost, before = (
        number(missing.get("lost")) + number(reasons.get("undecryptable")),
        memo.get("lost"),
    )
    if isinstance(before, int) and lost > before:
        r["files_lost"] += lost - before
        ledger.hit(f"lost:{chat_id}:{lost}", "有附件過期了，沒存到")
    memo["lost"] = max(lost, number(before))
    for f in doc.get("failed_files") or []:
        if isinstance(f, dict) and f.get("kind") in NEEDS_USER:
            return ledger.failure(files, "", f["kind"])
    return False


def sync_all(
    ids: list[str], memos: dict, gaps: Gaps, ledger: Ledger, force: bool, started: float
) -> dict:
    r = {"total": len(ids), "ok": 0, "new_messages": 0, "new_files": 0, "gaps": 0}
    r |= {"files_waiting": 0, "files_lost": 0, "failed": [], "stopped": None}
    # 最久沒輪到的先跑：就算每次都跑不完，也不會永遠是同一批沒跑
    for chat_id in sorted(ids, key=lambda c: number(memos.get(c, {}).get("tried"))):
        if time.monotonic() - started > RUN_LIMIT:
            r["stopped"] = "超過時間上限"
        elif not room(force):
            r["stopped"] = "進入避開時段"
        if r["stopped"]:
            ledger.hit("incomplete", "同步一直跑不完")
            return r
        memo = memos.setdefault(chat_id, {})
        memo["tried"] = int(now().timestamp())
        if sync_one(chat_id, memo, gaps, ledger, force, r):
            r["stopped"] = "登入失效"
            return r
    ledger.clear("incomplete")
    if r["failed"] and not r["ok"]:
        ledger.active = {k for k in ledger.active if not k.startswith("chat:")}  # 併成一句講
        ledger.hit("all", "所有聊天室都同步失敗")
    return r


def find_new(ids: list[str], ledger: Ledger, state: dict) -> tuple[str, bool]:
    """比對聊天室清單，把沒看過的記下來並通知。回傳（log 用的說明, 該通知的都送出了嗎）。"""
    code, doc = call(
        "lineq.py",
        "run",
        "--timeout",
        "150",
        "--",
        "chats",
        "--details",
        "--json",
        timeout=LIST_TIMEOUT,
    )
    data = doc.get("data")
    rows = data.get("chats") if isinstance(data, dict) else None
    if code != 0 or not isinstance(rows, list):
        raise Problem(f"讀不到聊天室清單（{kind_of(doc)}）", kind_of(doc))
    rows = {c["id"]: c for c in rows if isinstance(c, dict) and isinstance(c.get("id"), str)}
    gone = [c for c in ids if c not in rows]
    if len(rows) < 0.8 * number(state.get("list_count")):
        raise Problem(f"聊天室清單只有 {len(rows)} 個，比上次少太多，先不採用")
    if not rows:
        raise Problem("聊天室清單是空的")
    if ids and len(gone) == len(ids):
        ledger.hit("ids", "存檔的聊天室在 LINE 清單裡全找不到，ID 可能換了")
        raise Problem("存檔的聊天室全都不在清單裡")
    ledger.clear("ids", *(f"gone:{c}" for c in ids if c in rows))
    for c in gone:
        ledger.hit(f"gone:{c}", "有存檔的聊天室從 LINE 清單消失了，可能已退出")

    stamp = now().timestamp()
    new = load(NEW, {})
    seen = load(KNOWN, {})
    if not seen:
        if new or state.get("list_count"):
            raise Problem("known-chats.json 不見了")
        if len(gone) > 0.2 * len(ids):
            raise Problem("第一次的清單少了很多已存檔的聊天室，先不當基準")
        save(KNOWN, {c: stamp for c in rows})
        state["list_count"] = len(rows)
        return f"第一次執行，記下現有的 {len(rows)} 個聊天室", True
    fresh = [c for c in rows if c not in seen]
    if len(fresh) > MAX_NEW:
        raise Problem(f"一次多出 {len(fresh)} 個聊天室，可能是登入或 ID 格式變了，先不採用")
    state["list_count"] = len(rows)
    for c in fresh:
        new.setdefault(c, {"name": None, "first_seen": stamp, "notified": False})
    for c, item in new.items():
        name = rows.get(c, {}).get("name")
        if isinstance(name, str) and clean(name, 200):
            item["name"] = clean(name, 200)
    save(NEW, new)  # 先記新聊天室再記「看過」，中途斷掉只會重記，不會漏
    if fresh:
        save(KNOWN, {**seen, **dict.fromkeys(fresh, stamp)})
    due = [
        c
        for c, i in new.items()
        if not i["notified"]
        and c not in ids
        and (i["name"] or stamp - i["first_seen"] >= UNNAMED_WAIT)
    ]
    due.sort(key=lambda c: c[:1].lower() == "u")  # 群組在前
    sent = True
    if due:
        names = [
            ("" if c[:1].lower() == "u" else "群組")
            + (f"「{clean(new[c]['name'])}」" if new[c]["name"] else "（沒有名稱）")
            for c in due
        ]
        body = "、".join(names[:4]) + (f" 等 {len(due)} 個" if len(due) > 4 else "")
        sent = notify(f"LINE 有 {len(due)} 個新聊天室", body + "。要存檔就跟 Claude 說")
        if sent:
            for c in due:
                new[c]["notified"] = True
            save(NEW, new)
    return f"新聊天室 {len(fresh)} 個，通知 {len(due)} 個" + (
        "" if sent else "（沒送出去，下次再試）"
    ), sent


def run(force: bool) -> int:
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / ".lock", "w")  # noqa: SIM115 - 要握到程式結束
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("另一次同步還在跑，這次略過")
        return 0
    AVOID[:] = load_avoid()
    t, started = now(), time.monotonic()
    try:
        last = load(LAST, {})
    except Problem as e:
        log(f"{e}，當成沒有紀錄")
        last = {}
    if not force:
        if last.get("done_on") == f"{t:%Y-%m-%d}":
            return 0
        if avoided(t):
            log("在避開時段，等下一個時間點")
            return 0

    ledger = Ledger(last.get("problems"))
    chats = last.get("chats")
    memos = (
        {k: v for k, v in chats.items() if isinstance(v, dict)} if isinstance(chats, dict) else {}
    )
    state = {"list_count": last.get("list_count")}
    ids: list[str] = []
    r: dict = {}
    listing, sent = None, True
    try:
        ids = archived()
        if not ids:
            raise Problem("存檔裡沒有聊天室")
        ledger.forget_missing(set(ids))
        r = sync_all(ids, memos, Gaps(ids), ledger, force, started)
        ledger.clear("archive")
        log(
            f"同步 {r['ok']}/{r['total']} 成功，新訊息 {r['new_messages']}、"
            f"新附件 {r['new_files']}、缺口 {r['gaps']}、待補附件 {r['files_waiting']}、"
            f"過期附件 {r['files_lost']}，失敗 {sorted(r['failed'])}"
            + (f"，提早停止：{r['stopped']}" if r["stopped"] else "")
            + f"，{time.monotonic() - started:.0f} 秒"
        )
    except Exception as e:  # noqa: BLE001 - 任何錯都要留紀錄並通知
        ledger.hit("archive", "同步程式出錯")
        log(f"同步出錯：{describe(e)}")
    if "login" not in ledger.active:
        if not room(force):
            ledger.hit("list_skipped", "一直沒時間檢查新聊天室")
        else:
            try:
                listing, sent = find_new(ids, ledger, state)
                ledger.clear("list", "list_skipped")
                log(listing)
            except Exception as e:  # noqa: BLE001
                ledger.failure("list", "找新聊天室失敗", getattr(e, "kind", ""))
                log(f"找新聊天室出錯：{describe(e)}")

    if r.get("ok") and "login" not in ledger.active:
        ledger.clear("login")
    sent = ledger.tell() and sent
    done = bool(r) and not r["stopped"] and listing is not None and sent and ledger.settled()
    for key in [k for k in ledger.items if k.startswith("lost:") and ledger.items[k]["told"]]:
        ledger.clear(key)  # 過期附件講一次就好
    present = set(ids)
    save(
        LAST,
        {
            "at": f"{t:%Y-%m-%d %H:%M:%S}",
            "done_on": f"{t:%Y-%m-%d}" if done else last.get("done_on"),
            "last_all_ok": f"{t:%Y-%m-%d %H:%M:%S}"
            if done and not ledger.items
            else last.get("last_all_ok"),
            "result": r,
            "listing": listing,
            "problems": ledger.items,
            "list_count": state["list_count"],
            "chats": {k: v for k, v in memos.items() if k in present} if present else memos,
        },
    )
    return 0 if done else 1


def guarded_run(force: bool) -> int:
    """狀態檔寫不進去這類連紀錄都留不下的錯，直接通知；一天最多一次。"""
    try:
        return run(force)
    except Exception as e:  # noqa: BLE001
        log(f"執行失敗：{describe(e)}")
        marker = Path(tempfile.gettempdir()) / f"line-daily-sync-failed-{os.getuid()}"
        today = f"{now():%Y-%m-%d}"
        try:
            told = marker.read_text() == today
        except OSError:
            told = False
        why = (
            "同步程式無法記錄狀態，可能是磁碟滿了"
            if isinstance(e, OSError)
            else "同步程式出錯，今天沒跑完"
        )
        if not told and notify("LINE 每日同步有問題", why + "。請跟 Claude 說"):
            try:
                marker.write_text(today)
            except OSError:
                pass
        return 1


def on_signal(signum, _frame) -> None:
    raise SystemExit(128 + signum)


def show_status() -> int:
    last = load(LAST, {})
    if not last:
        print("還沒有執行過")
        return 0
    waiting = [c for c in load(NEW, {}) if c not in set(archived())]
    print(
        json.dumps(
            {
                **{k: last.get(k) for k in ("at", "done_on", "last_all_ok", "result", "listing")},
                "problems": sorted({p["text"] for p in last["problems"].values()}),
                "new_chats_not_archived": len(waiting),
            },
            ensure_ascii=False,
            indent=1,
        )
    )
    return 0


def show_new() -> int:
    ids = set(archived())
    items = [(i["first_seen"], c, i["name"]) for c, i in load(NEW, {}).items() if c not in ids]
    for seen, c, name in sorted(items, reverse=True):
        kind = "一對一" if c[:1].lower() == "u" else "群組"
        print(f"{dt.datetime.fromtimestamp(seen):%Y-%m-%d}  {kind}  {name or '（沒有名稱）'}  {c}")
    if not items:
        print("沒有還沒存檔的新聊天室")
    return 0


def main(argv: list[str]) -> int:
    os.umask(0o077)
    if argv in (["run"], ["run", "--force"]):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, on_signal)
        return guarded_run("--force" in argv)
    if argv == ["status"]:
        return show_status()
    if argv == ["new"]:
        return show_new()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
