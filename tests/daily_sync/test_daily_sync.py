"""Tests for tools/daily-sync (fake scripts only: never a real `line`, archive or notification)."""

import json
import os
import pathlib
import subprocess
import sys

import pytest

PROG = str(pathlib.Path(__file__).resolve().parents[2] / "tools/daily-sync/line_daily_sync.py")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="macOS tool (launchd, fcntl)")
FAKE = """import json,os,sys,time
B=os.environ["FAKE"]; c=json.load(open(B+"/cfg.json"))
assert os.environ["LINE_CLI_READ_ONLY"]=="1"
open(B+"/calls","a").write(" ".join([os.path.basename(sys.argv[0])]+sys.argv[1:])+"\\n")
if sys.argv[0].endswith("sync.py"):
    k=c.get("fail",{}).get(sys.argv[1])
    if k=="hang": time.sleep(60)
    if k=="stubborn":
        import subprocess; code="import signal,time;signal.signal(15,signal.SIG_IGN);time.sleep(40)"
        subprocess.Popen([sys.executable,"-c",code,B+"/scripts/line"],stdout=subprocess.DEVNULL)
        time.sleep(60)
    if k=="garbage": print("oops"); sys.exit(1)
    if k: print(json.dumps({"error":{"kind":k}})); sys.exit(1)
    if c.get("slow"): time.sleep(c["slow"])
    d={"new_messages":2,"new_files":[{}],"gap_possible":False,"warnings":[],"failed_files":[],"missing_files":{"count":1,"reasons":{"undecryptable":1},"lost":5}}
    o=c.get("doc",{}).get(sys.argv[1],{}); d.update(o)
    if "--backfill" in sys.argv: d["gap_possible"]=False; d.update(c.get("back",{}))
    print(json.dumps(d))
else:
    if c.get("list_fail"):
        print(json.dumps({"ok":False,"data":None,"error":{"kind":c["list_fail"]}})); sys.exit(1)
    print(json.dumps({"ok":True,"data":{"schema_version":1,"chats":c["chats"]}}))
"""


def cid(p, n):
    return p + f"{n:032x}"


A, B_ = cid("c", 1), cid("u", 2)


class W:
    def __init__(s, t):
        s.t = t
        (t / "scripts").mkdir()
        for f in ("sync.py", "lineq.py"):
            (t / "scripts" / f).write_text(FAKE)
        (t / "notify").write_text(
            '#!/bin/sh\nprintf "%s|%s\\n" "$1" "$2" >> "$FAKE/notes"\nexit ${NOTIFY_RC:-0}\n'
        )
        (t / "notify").chmod(0o755)
        (t / "daily-sync").mkdir()
        (t / "daily-sync/config.json").write_text('{"avoid":[["08:45","10:15"],["12:45","14:15"]]}')
        (t / "archive/_line_emoji").mkdir(parents=True)
        s.arch(A, "甲")
        s.arch(B_, "乙")
        s.cfg(chats=[s.c(A, "甲"), s.c(B_, "乙")])

    def c(s, i, n=None):
        return {"id": i, **({"name": n} if n else {})}

    def arch(s, i, n):
        d = s.t / "archive" / f"{n}__{i}"
        d.mkdir()
        (d / "state.json").write_text(json.dumps({"chat_id": i}))
        (d / "messages.jsonl").write_text("")

    def cfg(s, **k):
        s.k = {**getattr(s, "k", {}), **k}
        (s.t / "cfg.json").write_text(json.dumps(s.k))

    def run(s, when, *a, cmd="run", **e):
        for f in ("calls", "notes"):
            (s.t / f).unlink(missing_ok=True)
        r = subprocess.run(
            [sys.executable, PROG, cmd, *a],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "LINE_DAILY_BASE": str(s.t),
                "LINE_DAILY_SCRIPTS": str(s.t / "scripts"),
                "LINE_DAILY_NOTIFY": str(s.t / "notify"),
                "LINE_DAILY_NOW": when,
                "FAKE": str(s.t),
                "TMPDIR": str(s.t),
                **e,
            },
        )
        assert "Traceback" not in r.stderr, r.stderr
        s.out = r.stdout
        return r.returncode

    def rd(s, f):
        p = s.t / f
        return p.read_text() if p.exists() else ""


@pytest.fixture
def w(tmp_path):
    return W(tmp_path)


D1 = "2027-01-02T12:15"
D2 = "2027-01-03T12:15"
D3 = "2027-01-04T12:15"


def test_first_run_baseline_then_skip(w):
    assert w.run(D1) == 0
    assert w.rd("calls").count("sync.py") == 2
    assert not w.rd("notes")
    assert w.run("2027-01-02T15:45") == 0
    assert not w.rd("calls")
    assert w.run("2027-01-02T15:45", "--force") == 0
    assert w.rd("calls")


def test_new_chat_once_groups_first(w):
    w.run(D1)
    g, u = cid("c", 9), cid("u", 8)
    w.cfg(chats=w.k["chats"] + [w.c(u, "小明"), w.c(g, "新\n群" + chr(0x202E))])
    assert w.run(D2) == 0
    n = w.rd("notes")
    assert "2 個" in n and n.index("新 群") < n.index("小明")
    assert w.run(D3) == 0
    assert not w.rd("notes")
    w.run(D3, cmd="new")
    assert "小明" in w.out and g in w.out
    w.arch(g, "新群")
    w.run(D3, cmd="new")
    assert g not in w.out
    w.run("2027-01-05T12:15")
    assert g in w.rd("calls")


def test_unnamed_waits(w):
    w.run(D1)
    g = cid("c", 9)
    w.cfg(chats=w.k["chats"] + [w.c(g)])
    w.run(D2)
    assert not w.rd("notes")
    w.cfg(chats=w.k["chats"][:2] + [w.c(g, "後來有名")])
    w.run(D3)
    assert "後來有名" in w.rd("notes")


def test_unnamed_eventually(w):
    w.run(D1)
    w.cfg(chats=w.k["chats"] + [w.c(cid("c", 9))])
    w.run(D2)
    w.run(D3)
    assert not w.rd("notes")
    w.run("2027-01-05T12:16")
    assert "沒有名稱" in w.rd("notes")


def test_notify_failure_retries(w):
    w.run(D1)
    w.cfg(chats=w.k["chats"] + [w.c(cid("c", 9), "新")])
    w.run(D2, NOTIFY_RC="1")
    w.run(D3)
    assert "新" in w.rd("notes")


def test_flood_not_adopted(w):
    w.run(D1)
    k = w.rd("daily-sync/known-chats.json")
    w.cfg(chats=w.k["chats"] + [w.c(cid("c", 100 + i), "x") for i in range(60)])
    assert w.run(D2) == 1
    assert w.rd("daily-sync/known-chats.json") == k
    assert not w.rd("notes")
    assert w.run("2027-01-03T15:45") == 1
    assert w.run(D3) == 1
    assert "找新聊天室失敗" in w.rd("notes")


def test_login_lost(w):
    w.run(D1)
    w.cfg(fail={A: "not_logged_in", B_: "not_logged_in"})
    assert w.run(D2) == 1
    assert w.rd("calls").count("\n") == 1
    assert "重新登入" in w.rd("notes")
    w.run("2027-01-03T15:45")
    assert w.rd("calls") and not w.rd("notes")
    w.cfg(fail={})
    assert w.run(D3) == 0
    w.cfg(fail={A: "not_logged_in", B_: "not_logged_in"})
    w.run("2027-01-05T12:15")
    assert "重新登入" in w.rd("notes")


def test_one_chat_fails(w):
    w.cfg(fail={A: "garbage"})
    assert w.run(D1) == 1
    assert not w.rd("notes")
    assert w.run("2027-01-02T15:45") == 1
    assert w.rd("calls")
    assert w.run(D2) == 0
    assert "一直同步失敗" in w.rd("notes")
    assert w.run("2027-01-03T15:45") == 0
    assert not w.rd("calls")
    assert w.run(D3) == 0
    assert not w.rd("notes")


def test_avoid(w):
    assert w.run("2027-01-04T09:00") == 0
    assert not w.rd("calls")
    assert w.run("2027-01-02T09:00") == 0
    assert w.rd("calls")


def test_corrupt_known_not_overwritten(w):
    w.run(D1)
    p = w.t / "daily-sync/known-chats.json"
    p.write_text("{bad")
    assert w.run(D2) == 1
    assert p.read_text() == "{bad"


def test_empty_archive_and_list_fail(w):
    import shutil

    shutil.rmtree(w.t / "archive")
    assert w.run(D1) == 1
    assert w.run("2027-01-02T15:45") == 1
    assert w.run(D2) == 1
    assert "出錯" in w.rd("notes")


def test_list_fail(w):
    w.cfg(list_fail="network")
    assert w.run(D1) == 1
    assert not (w.t / "daily-sync/known-chats.json").exists()


def test_missing_scripts(w):
    import shutil

    shutil.rmtree(w.t / "scripts")
    assert w.run(D1) == 1
    w.run("2027-01-02T15:45")
    w.run(D2)
    assert w.rd("notes")


def test_log_has_no_names_and_perms(w):
    w.run(D1)
    w.cfg(chats=w.k["chats"] + [w.c(cid("c", 9), "秘密群")])
    w.run(D2)
    assert "秘密群" not in w.rd("daily-sync/daily-sync.log")
    for f in ("known-chats.json", "new-chats.json", "daily-sync.log", "last-run.json"):
        assert (w.t / "daily-sync" / f).stat().st_mode & 0o77 == 0


def test_hang(w, tmp_path):
    src = open(PROG).read().replace("CHAT_TIMEOUT = 900", "CHAT_TIMEOUT = 2")
    q = tmp_path / "p.py"
    q.write_text(src)
    w.cfg(fail={A: "hang"})
    m = sys.modules[__name__]
    old = m.PROG
    m.PROG = str(q)
    try:
        assert w.run(D1) == 1
        assert "成功" in w.out and "1/2" in w.out
    finally:
        m.PROG = old


LATE = "2027-01-02T15:45"


def last(w):
    return json.loads(w.rd("daily-sync/last-run.json"))


def test_gap_backfilled_at_once(w):
    w.cfg(doc={A: {"gap_possible": True}})
    assert w.run(D1) == 0
    assert f"sync.py {A} --backfill --max-pages 50" in w.rd("calls") and not last(w)["problems"]


def test_gap_kept_until_filled(w):
    w.cfg(
        doc={A: {"gap_possible": True}},
        back={"warnings": ["stopped reading older history after 1 page(s): x"]},
    )
    assert w.run(D1) == 1
    w.cfg(doc={})
    assert w.run(LATE) == 1
    assert w.rd("calls").count("--backfill") == 1
    assert w.run(D2) == 0
    assert "沒抓齊" in w.rd("notes")
    assert last(w).get("last_all_ok") is None
    w.cfg(back={})
    assert w.run(D3) == 0
    assert not last(w)["problems"]
    w.run("2027-01-05T12:15")
    assert "--backfill" not in w.rd("calls")


def test_files_waiting_retries_same_day(w):
    w.cfg(
        doc={
            A: {
                "missing_files": {
                    "count": 9,
                    "reasons": {"queued": 8, "undecryptable": 1},
                    "lost": 5,
                }
            }
        }
    )
    assert w.run(D1) == 1
    w.cfg(doc={})
    assert w.run(LATE) == 0
    assert not last(w)["problems"] and not w.rd("notes")


def test_lost_told_once_even_if_first_notify_fails(w):
    w.run(D1)
    w.cfg(doc={A: {"missing_files": {"count": 0, "reasons": {}, "lost": 7}}})
    assert w.run(D2, NOTIFY_RC="1") == 1
    assert w.run("2027-01-03T15:45") == 0
    assert "過期" in w.rd("notes")
    assert w.run(D3) == 0
    assert not w.rd("notes")


def test_failed_file_login(w):
    w.cfg(doc={A: {"failed_files": [{"kind": "session_replaced"}]}})
    assert w.run(D1) == 1
    assert "取代" in w.rd("notes") and "lineq" not in w.rd("calls")
    w.run(LATE)
    assert not w.rd("notes")


def test_login_lost_during_listing(w):
    w.run(D1)
    w.cfg(list_fail="not_logged_in")
    assert w.run(D2) == 1
    assert "重新登入" in w.rd("notes")
    w.run("2027-01-03T15:45")
    assert not w.rd("notes")


def test_storage_uncertain_not_login(w):
    w.cfg(fail={A: "storage_uncertain"})
    assert w.run(D1) == 1
    assert not w.rd("notes")
    w.cfg(fail={})
    assert w.run(LATE) == 0


def test_login_history_survives_other_failure(w):
    w.cfg(fail={A: "authentication_failed", B_: "authentication_failed"})
    w.run(D1)
    assert w.rd("notes")
    w.cfg(fail={A: "network", B_: "network"})
    w.run(LATE)
    w.cfg(fail={A: "authentication_failed", B_: "authentication_failed"})
    w.run("2027-01-02T21:45")
    assert not w.rd("notes")


def test_ids_changed(w):
    w.run(D1)
    w.cfg(chats=[w.c(cid("c", 50)), w.c(cid("u", 51))])
    assert w.run(D2) == 1
    assert "ID 可能換了" in w.rd("notes") and "新聊天室" not in w.rd("notes")


def test_one_gone_told_once(w):
    w.run(D1)
    w.cfg(chats=w.k["chats"][:1] + [w.c(cid("u", 7), "x")])
    n = ""
    for d in range(3, 20):
        assert w.run(f"2027-01-{d:02}T12:15") == 0
        n += w.rd("notes")
    assert n.count("消失") == 1


def test_short_list_rejected(w):
    w.cfg(chats=w.k["chats"] + [w.c(cid("u", 100 + i), "x") for i in range(20)])
    w.run(D1)
    full = w.k["chats"]
    w.cfg(chats=full[:5])
    assert w.run(D2) == 1
    w.cfg(chats=full)
    assert w.run("2027-01-03T15:45") == 0
    assert not w.rd("notes")


def test_known_missing_is_error(w):
    w.run(D1)
    (w.t / "daily-sync/known-chats.json").unlink()
    assert w.run(D2) == 1
    assert not (w.t / "daily-sync/known-chats.json").exists()


def test_two_sporadic_failures(w):
    w.cfg(fail={A: "network"})
    w.run("2027-01-01T21:45")
    assert w.run("2027-01-04T12:15") == 1
    assert not w.rd("notes")
    w.cfg(fail={})
    assert w.run("2027-01-04T15:45") == 0


def test_seconds_jitter(w):
    w.cfg(fail={A: "network"})
    w.run("2027-01-02T12:15:03")
    w.run(LATE)
    assert w.run("2027-01-03T12:15:01") == 0
    assert w.rd("notes")


def test_weird_last_run(w):
    (w.t / "daily-sync/last-run.json").write_text('{"problems":["x"],"chats":{"a":1}}')
    assert w.run(D1) == 0


def test_unwritable_state_notifies_once_a_day(w):
    w.run(D1)
    d = w.t / "daily-sync"
    d.chmod(0o500)
    try:
        assert w.run(D2) == 1
        assert "無法記錄" in w.rd("notes")
        w.run("2027-01-03T15:45")
        assert not w.rd("notes")
    finally:
        d.chmod(0o700)


def patched(w, **kv):
    m = sys.modules[__name__]
    src = open(m.PROG).read()
    for k, v in kv.items():
        import re

        src, n = re.subn(rf"^{k} = [^#\n]*", f"{k} = {v}  ", src, flags=re.M)
        assert n == 1
    q = w.t / "p.py"
    q.write_text(src)
    return str(q)


def test_time_limit_rotates_and_tells(w, monkeypatch):
    m = sys.modules[__name__]
    for i in range(3, 6):
        w.arch(cid("c", i), str(i))
        w.k["chats"].append(w.c(cid("c", i), "x"))
    w.cfg(slow=0.3)
    monkeypatch.setattr(m, "PROG", patched(w, RUN_LIMIT="0.4"))
    done = set()
    notes = ""
    # Five chats, five runs: a slow machine gets only one chat done before the limit.
    for x in (D1, LATE, "2027-01-02T21:45", D2, "2027-01-03T15:45"):
        assert w.run(x) == 1
        notes += w.rd("notes")
        done |= {x.split()[1] for x in w.rd("calls").splitlines() if x.startswith("sync")}
        assert "lineq" in w.rd("calls")
    assert len(done) == 5 and "跑不完" in notes


def test_sigterm_kills_child(w):
    import signal
    import time

    w.cfg(fail={A: "hang"})
    (w.t / "calls").unlink(missing_ok=True)
    env = {
        **os.environ,
        "LINE_DAILY_BASE": str(w.t),
        "LINE_DAILY_SCRIPTS": str(w.t / "scripts"),
        "LINE_DAILY_NOTIFY": str(w.t / "notify"),
        "LINE_DAILY_NOW": D1,
        "FAKE": str(w.t),
    }
    p = subprocess.Popen([sys.executable, PROG, "run"], env=env, stdout=subprocess.DEVNULL)
    for _ in range(50):
        if A in w.rd("calls"):
            break
        time.sleep(0.1)
    p.send_signal(signal.SIGTERM)
    assert p.wait(15) == 143
    assert not subprocess.run(["pgrep", "-f", str(w.t / "scripts")], capture_output=True).stdout


def test_status_no_names(w):
    w.run(D1)
    w.cfg(chats=w.k["chats"] + [w.c(cid("c", 9), "秘密群")])
    w.run(D2)
    w.run(D2, cmd="status")
    assert "秘密群" not in w.out and '"new_chats_not_archived": 1' in w.out


def test_gap_survives_kill_and_timeout(w, monkeypatch):
    m = sys.modules[__name__]
    monkeypatch.setattr(m, "PROG", patched(w, CHAT_TIMEOUT="1", STOP_WAIT="1"))
    w.cfg(fail={A: "hang"})
    assert w.run(D1) == 1
    w.cfg(fail={})
    assert w.run(LATE) == 0
    assert (
        w.rd("calls").count("--backfill") == 1
        and json.loads(w.rd("daily-sync/open-gaps.json")) == []
    )


def test_early_failure_does_not_backfill(w):
    w.cfg(fail={A: "network"})
    w.run(D1)
    w.cfg(fail={})
    w.run(LATE)
    assert "--backfill" not in w.rd("calls")


def test_corrupt_gaps_backfills_all(w):
    w.run(D1)
    (w.t / "daily-sync/open-gaps.json").write_text("{")
    assert w.run(D2) == 0
    assert w.rd("calls").count("--backfill") == 2


def test_backfill_page_limit(w):
    w.cfg(doc={A: {"gap_possible": True}}, back={"pages": 50})
    assert w.run(D1) == 1
    assert last(w)["problems"]


def test_error_and_processing_wait(w):
    w.cfg(
        doc={
            A: {"missing_files": {"count": 2, "reasons": {"error": 1, "processing": 1}, "lost": 0}}
        }
    )
    assert w.run(D1) == 1
    assert last(w)["result"]["files_waiting"] == 2


def test_lost_flapping_undecryptable(w):
    n = ""
    for d, (lost, u) in enumerate([(5, 1), (6, 0), (5, 1), (6, 0), (8, 0)], 2):
        w.cfg(
            doc={
                A: {
                    "missing_files": {
                        "count": u,
                        "reasons": {"undecryptable": u} if u else {},
                        "lost": lost,
                    }
                }
            }
        )
        assert w.run(f"2027-01-0{d}T12:15") == 0
        n += w.rd("notes")
    assert n.count("過期") == 1


def test_empty_list_is_not_id_change(w):
    w.run(D1)
    w.cfg(chats=[])
    assert w.run(D2) == 1
    assert not w.rd("notes")


def test_partial_first_list(w):
    w.cfg(chats=w.k["chats"][:1])
    assert w.run(D1) == 1
    assert not (w.t / "daily-sync/known-chats.json").exists()


def test_removed_archive_forgets_problem(w):
    import shutil

    w.cfg(fail={A: "network"})
    w.run(D1)
    shutil.rmtree(w.t / "archive" / f"甲__{A}")
    assert w.run(LATE) == 0
    assert last(w)["last_all_ok"]


def test_window_margin(w):
    assert w.run("2027-01-04T12:43") == 1
    assert not w.rd("calls")
    assert w.run("2027-01-04T12:30") == 0


def test_bad_chats_field(w):
    (w.t / "daily-sync/last-run.json").write_text('{"problems":{},"chats":["x"]}')
    assert w.run(D1) == 0


def test_stubborn_grandchild_killed(w, monkeypatch):
    m = sys.modules[__name__]
    monkeypatch.setattr(m, "PROG", patched(w, CHAT_TIMEOUT="1", STOP_WAIT="1"))
    w.cfg(fail={A: "stubborn"})
    assert w.run(D1) == 1
    assert not subprocess.run(["pgrep", "-f", str(w.t / "scripts")], capture_output=True).stdout


def test_no_config_never_avoids(w):
    (w.t / "daily-sync/config.json").unlink()
    assert w.run("2027-01-04T09:00") == 0
    assert w.rd("calls")


@pytest.mark.parametrize(
    "bad", ["{", '{"avoid":["08:45"]}', '{"avoid":[["10:00","09:00"]]}', '{"avoid":5}']
)
def test_bad_config_stops_and_tells(w, bad):
    (w.t / "daily-sync/config.json").write_text(bad)
    assert w.run(D1) == 1
    assert not w.rd("calls") and w.rd("notes")
