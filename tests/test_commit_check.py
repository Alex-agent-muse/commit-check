#!/usr/bin/env python3
"""无 pytest 也可直接跑: python3 tests/test_commit_check.py
示例数据全为虚构."""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "commit_check.py")
PASS = FAIL = 0


def run(env, *argv):
    r = subprocess.run([sys.executable, SCRIPT, *argv],
                       capture_output=True, text=True, env=env)
    return r.returncode, r.stdout + r.stderr


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"ok {name}")
    else:
        FAIL += 1
        print(f"FAIL {name} {extra}")


def main():
    with tempfile.TemporaryDirectory() as td:
        log = os.path.join(td, "log")
        env = dict(os.environ, COMMIT_CHECK_DIR=log)
        env.pop("COMMIT_CHECK_MAX_AGE_HOURS", None)

        # commit 登记
        code, out = run(env, "commit", "虚构示例: 明天回复示例客户邮件")
        check("commit 登记 exit0 返回 id",
              code == 0 and "id=" in out and "status=open" in out, out)
        cid = out.split("id=")[1].split()[0]

        # list 列未闭环
        code, out = run(env, "list")
        check("list 含未闭环", code == 0 and cid in out and "open=1" in out, out)

        # check 未超时 PASS exit0
        code, out = run(env, "check")
        check("check 未超时 PASS exit0",
              code == 0 and out.startswith("PASS"), out)

        # 去重: 相同内容 (含空白/大小写差异) 返回已有 id, 不新建
        code, out = run(env, "commit", "  虚构示例:   明天回复示例客户邮件 ")
        check("去重返回已有 id",
              code == 0 and f"id={cid}" in out and "duplicate=true" in out, out)
        code, out = run(env, "list")
        check("去重后仍只有 1 条 open", "open=1" in out, out)

        # 空/太短内容拒绝
        for bad in ("", "   ", "好", "!!!", "ab"):
            code, out = run(env, "commit", bad)
            check(f"空/太短内容拒绝 {bad!r}",
                  code == 3 and "Traceback" not in out, out)
        code, out = run(env, "commit", "x" * 501)
        check("超长内容拒绝", code == 3 and "Traceback" not in out, out)

        # check 超时: 把 created_at 改到 3 小时前 (模拟存量数据)
        state_p = os.path.join(log, "state.json")
        with open(state_p, encoding="utf-8") as f:
            state = json.load(f)
        old = datetime.now(timezone.utc) - timedelta(hours=3)
        state["commitments"][0]["created_at"] = old.isoformat(timespec="seconds")
        with open(state_p, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)

        code, out = run(env, "check")  # 缺省阈值 2h
        check("check 超时 FAIL exit1 并列出",
              code == 1 and "OVERDUE" in out and cid in out, out)
        code, out = run(env, "check", "--max-age-hours", "5")
        check("check 放宽阈值 5h PASS", code == 0 and "PASS" in out, out)
        env2 = dict(env, COMMIT_CHECK_MAX_AGE_HOURS="1")
        code, out = run(env2, "check")
        check("check 环境变量阈值 1h FAIL", code == 1, out)

        # done 闭环 + 幂等 + 未知 id
        code, out = run(env, "done", cid)
        check("done 闭环", code == 0 and "status=done" in out, out)
        code, out = run(env, "done", cid)
        check("done 幂等 already_done",
              code == 0 and "already_done=true" in out, out)
        code, out = run(env, "done", "20990101-000000-deadbeef")
        check("done 未知 id 友好报错 exit3",
              code == 3 and "Traceback" not in out, out)

        code, out = run(env, "list")
        check("闭环后 list open=0", code == 0 and "open=0" in out, out)
        code, out = run(env, "list", "--all")
        check("list --all 含已闭环", cid in out and "status=done" in out, out)
        code, out = run(env, "check")
        check("闭环后 check PASS (旧承诺不再超时)",
              code == 0 and "PASS" in out, out)

        # 闭环后相同内容可重新登记 (新 id)
        code, out = run(env, "commit", "虚构示例: 明天回复示例客户邮件")
        cid2 = out.split("id=")[1].split()[0] if "id=" in out else ""
        check("闭环后同内容新登记新 id",
              code == 0 and cid2 and cid2 != cid, out)
        run(env, "done", cid2)

        # audit 写入: commit/duplicate/check PASS+FAIL/done 都有记录
        audit_p = os.path.join(log, "audit.jsonl")
        with open(audit_p, encoding="utf-8") as f:
            recs = [json.loads(x) for x in f if x.strip()]
        actions = [(r["action"], r["result"]) for r in recs]
        check("audit 含 commit open", ("commit", "open") in actions, str(actions))
        check("audit 含 commit duplicate",
              ("commit", "duplicate") in actions, str(actions))
        check("audit 含 check PASS 与 FAIL",
              ("check", "PASS") in actions and ("check", "FAIL") in actions,
              str(actions))
        check("audit 含 done", ("done", "done") in actions, str(actions))
        check("audit 记录含 time/action/id/result",
              all(all(k in r for k in ("time", "action", "id", "result"))
                  for r in recs), str(recs[:2]))
        code, out = run(env, "audit", "--limit", "3")
        check("audit 命令 --limit 3",
              code == 0 and "shown=3" in out, out)

        # 坏数据友好报错不 traceback
        with open(state_p, "w", encoding="utf-8") as f:
            f.write("{不是JSON")
        code, out = run(env, "list")
        check("坏 JSON 友好报错 exit3 无 traceback",
              code == 3 and "坏数据" in out and "Traceback" not in out, out)
        with open(state_p, "w", encoding="utf-8") as f:
            json.dump({"commitments": [{"id": "x"}]}, f)
        code, out = run(env, "check")
        check("缺字段坏数据 exit3 无 traceback",
              code == 3 and "Traceback" not in out, out)

        # 用法错误 exit2
        code, out = run(env)
        check("无参数 exit2", code == 2, out)
        code, out = run(env, "bogus")
        check("未知命令 exit2", code == 2, out)
        code, out = run(env, "commit")
        check("commit 缺内容 exit2", code == 2, out)

    # 并发: 多进程同时 commit 不丢记录
    with tempfile.TemporaryDirectory() as td:
        log = os.path.join(td, "log")
        env = dict(os.environ, COMMIT_CHECK_DIR=log)
        procs = [subprocess.Popen(
            [sys.executable, SCRIPT, "commit", f"虚构并发承诺编号 {i} 号"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            for i in range(10)]
        codes = [p.wait() for p in procs]
        code, out = run(env, "list")
        check("并发 10 commit 不丢记录",
              all(c == 0 for c in codes) and "open=10" in out,
              f"{codes} {out}")


    # Claude4Call 复审回归: nan/inf 阈值、审计 content、删 state 对账、
    # --limit 0、原文存盘、全角去重、未来 created_at
    with tempfile.TemporaryDirectory() as td:
        log = os.path.join(td, "log")
        env = dict(os.environ, COMMIT_CHECK_DIR=log)
        env.pop("COMMIT_CHECK_MAX_AGE_HOURS", None)
        code, out = run(env, "commit", "虚构示例: 违约金40①万元整")
        check("原文存盘 ① 不变 1", code == 0 and "40①万元" in out, out)
        for args in (["check", "--max-age-hours", "nan"],
                     ["check", "--max-age-hours", "inf"],
                     ["check", "--max-age-seconds", "1e999"]):
            code, out = run(env, *args)
            check(f"阈值 {' '.join(args[1:])} exit 3", code == 3, f"{code} {out}")
        code, out = run(dict(env, COMMIT_CHECK_MAX_AGE_HOURS="nan"), "check")
        check("环境变量 nan exit 3", code == 3, f"{code} {out}")
        with open(os.path.join(log, "audit.jsonl"), encoding="utf-8") as f:
            first = f.readline()
        check("审计含 content", "违约金40①万元整" in first, first)
        code, out = run(env, "audit", "--limit", "0")
        check("audit --limit 0 shown=0", code == 0 and "shown=0" in out, out)
        code, out = run(env, "commit", "Fictional Task ABCD")
        code2, out2 = run(env, "commit", "ｆｉｃｔｉｏｎａｌ  task abcd")
        check("全角大小写去重", "duplicate=true" in out2, out2)
        os.remove(os.path.join(log, "state.json"))
        code, out = run(env, "check")
        check("删 state 对账 MISSING exit 1",
              code == 1 and "MISSING" in out, f"{code} {out}")
    with tempfile.TemporaryDirectory() as td:
        log = os.path.join(td, "log")
        env = dict(os.environ, COMMIT_CHECK_DIR=log)
        run(env, "commit", "虚构未来时间承诺测试")
        p = os.path.join(log, "state.json")
        data = json.load(open(p, encoding="utf-8"))
        data["commitments"][0]["created_at"] = "2099-01-01T00:00:00+00:00"
        json.dump(data, open(p, "w", encoding="utf-8"), ensure_ascii=False)
        code, out = run(env, "check")
        check("未来 created_at 非 0 退出", code != 0, f"{code} {out}")

    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
