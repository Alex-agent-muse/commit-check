#!/usr/bin/env python3
"""commit-check: 承诺登记与超时检查.

登记承诺 (commit) -> 闭环 (done); check 发现超时未闭环则 exit 1.
每次 commit/done/list/check 往 audit.jsonl 追加审计记录.

诚实边界: 本工具不能强迫任何人登记承诺. check PASS 只证明
"已登记的承诺都已闭环或尚未超时", 不证明没有漏登记的承诺.
靠日报/定期自查审计日志发现漏登记.
"""
import fcntl
import json
import math
import os
import re
import secrets
import sys
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone

MIN_MEANINGFUL = 4          # 内容至少 4 个字母数字/汉字 (防空/凑数)
MAX_CONTENT = 500           # 内容上限字符数 (防刷)
DEFAULT_MAX_AGE_HOURS = 2.0
ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class ToolError(Exception):
    """友好报错 (exit 3), 不打印 traceback."""


def data_dir():
    d = os.environ.get("COMMIT_CHECK_DIR") or os.path.expanduser(
        "~/workspace/commit-check-log")
    return d


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s):
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        raise ToolError(f"坏数据: 时间无法解析 {s!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def clean(text):
    """存盘原文: 去零宽/控制字符 + 空白折叠, 不做 NFKC (① 不变 1)."""
    t = "".join(c for c in text
                if unicodedata.category(c) not in ("Cf", "Cc") or c in " \t\n")
    return " ".join(t.split())


_MARK = {"①": "<1>", "②": "<2>", "③": "<3>", "④": "<4>", "⑤": "<5>",
         "⑥": "<6>", "⑦": "<7>", "⑧": "<8>", "⑨": "<9>", "⑩": "<10>",
         "²": "<2>", "³": "<3>", "㎡": "<m2>", "㎏": "<kg>"}


def normalize(text):
    """归一化用于去重/计长: NFKC + 去零宽/控制字符 + 空白折叠 + casefold."""
    for k, v in _MARK.items():
        text = text.replace(k, v)
    t = unicodedata.normalize("NFKC", text)
    t = "".join(c for c in t
                if unicodedata.category(c) not in ("Cf", "Cc") or c in " \t\n")
    t = " ".join(t.split())
    return t


def meaningful_count(text):
    return sum(1 for c in text if c.isalnum())


@contextmanager
def locked(d):
    """全程持 flock: load -> modify -> save -> audit 不丢更新."""
    os.makedirs(d, exist_ok=True)
    lock_path = os.path.join(d, ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def state_path(d):
    return os.path.join(d, "state.json")


def load_state(d):
    p = state_path(d)
    if not os.path.exists(p):
        return {"commitments": []}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise ToolError(f"坏数据: 无法读取 {p}: {e}")
    if not isinstance(data, dict) or not isinstance(
            data.get("commitments"), list):
        raise ToolError(f"坏数据: {p} 结构不对 (应为 {{\"commitments\": [...]}})")
    for i, c in enumerate(data["commitments"]):
        if not isinstance(c, dict) or not all(
                k in c for k in ("id", "content", "created_at", "status")):
            raise ToolError(f"坏数据: {p} 第 {i} 条缺字段")
        if c["status"] not in ("open", "done"):
            raise ToolError(f"坏数据: {p} 第 {i} 条 status={c['status']!r}")
        if not isinstance(c["content"], str) or not isinstance(c["id"], str):
            raise ToolError(f"坏数据: {p} 第 {i} 条 content/id 不是字符串")
        parse_iso(c["created_at"])  # 校验时间可解析
    ids = [c["id"] for c in data["commitments"]]
    if len(ids) != len(set(ids)):
        raise ToolError(f"坏数据: {p} id 重复")
    return data


def save_state(d, data):
    """原子写: 临时文件 + fsync + os.replace."""
    p = state_path(d)
    tmp = f"{p}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except (OSError, UnicodeEncodeError) as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ToolError(f"写盘失败 {p}: {e}")


def audit(d, action, cid, result, **extra):
    rec = {"time": iso(now_utc()), "action": action, "id": cid,
           "result": result}
    rec.update(extra)
    p = os.path.join(d, "audit.jsonl")
    try:
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        raise ToolError(f"审计写入失败 {p}: {e}")


def new_id(existing):
    while True:
        cid = now_utc().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4)
        if cid not in existing:
            return cid


def cmd_commit(d, content):
    content = clean(content)
    if meaningful_count(normalize(content)) < MIN_MEANINGFUL:
        raise ToolError(
            f"内容太短: 至少 {MIN_MEANINGFUL} 个字母数字/汉字, 拒绝登记")
    if len(content) > MAX_CONTENT:
        raise ToolError(f"内容太长: 上限 {MAX_CONTENT} 字符, 拒绝登记")
    with locked(d):
        data = load_state(d)
        key = normalize(content).casefold()
        for c in data["commitments"]:
            if c["status"] == "open" and normalize(c["content"]).casefold() == key:
                # 去重取舍: 返回已有 id (幂等), 不新建, 不报错;
                # 调用方拿到可闭环的 id, 审计留 commit_duplicate 痕迹.
                audit(d, "commit", c["id"], "duplicate", content=c["content"])
                print(f"id={c['id']} status=open duplicate=true "
                      f"content={c['content']!r}")
                return 0
        cid = new_id({c["id"] for c in data["commitments"]})
        rec = {"id": cid, "content": content,
               "created_at": iso(now_utc()), "status": "open",
               "done_at": None}
        data["commitments"].append(rec)
        save_state(d, data)
        audit(d, "commit", cid, "open", content=content)
        print(f"id={cid} status=open content={content!r}")
        return 0


def cmd_done(d, cid):
    if not ID_RE.match(cid) or ".." in cid:
        raise ToolError(f"id 格式不对: {cid!r}")
    with locked(d):
        data = load_state(d)
        for c in data["commitments"]:
            if c["id"] == cid:
                if c["status"] == "done":
                    audit(d, "done", cid, "already_done")
                    print(f"id={cid} status=done already_done=true")
                    return 0
                age = (now_utc() - parse_iso(c["created_at"])).total_seconds()
                c["status"] = "done"
                c["done_at"] = iso(now_utc())
                save_state(d, data)
                audit(d, "done", cid, "done", content=c["content"],
                      age_seconds=int(age),
                      overdue=age > DEFAULT_MAX_AGE_HOURS * 3600)
                print(f"id={cid} status=done content={c['content']!r}")
                return 0
        # MISSING 闭环: 审计登记过但 state 里没了, 允许 done 解除对账
        ap = os.path.join(d, "audit.jsonl")
        if os.path.exists(ap):
            found = None
            with open(ap, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (isinstance(rec, dict)
                            and rec.get("action") == "commit"
                            and rec.get("result") == "open"
                            and rec.get("id") == cid):
                        found = rec
            if found is not None:
                audit(d, "done", cid, "missing_resolved",
                      content=found.get("content"))
                print(f"id={cid} status=done missing_resolved=true "
                      f"content={found.get('content')!r}")
                return 0
        audit(d, "done", cid, "not_found")
        raise ToolError(f"找不到承诺 id={cid}")


def fmt_age(seconds):
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def cmd_list(d, show_all):
    with locked(d):
        data = load_state(d)
        rows = [c for c in data["commitments"]
                if show_all or c["status"] == "open"]
        now = now_utc()
        for c in rows:
            age = (now - parse_iso(c["created_at"])).total_seconds()
            print(f"id={c['id']} status={c['status']} "
                  f"age={fmt_age(age)} created_at={c['created_at']} "
                  f"content={c['content']!r}")
        print(f"total={len(rows)} open="
              f"{sum(1 for c in data['commitments'] if c['status'] == 'open')}")
        audit(d, "list", None, "ok", listed=len(rows))
        return 0


def max_age_seconds(argv):
    """--max-age-hours / --max-age-seconds / 环境变量, 缺省 2 小时."""
    hours = None
    rest = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--max-age-hours", "--max-age-seconds"):
            if i + 1 >= len(argv):
                raise ToolError(f"{a} 缺参数")
            try:
                v = float(argv[i + 1])
            except ValueError:
                raise ToolError(f"{a} 参数不是数字: {argv[i + 1]!r}")
            hours = v if a == "--max-age-hours" else v / 3600.0
            i += 2
        else:
            rest.append(a)
            i += 1
    if rest:
        raise ToolError(f"未知参数: {' '.join(rest)}")
    if hours is None:
        env = os.environ.get("COMMIT_CHECK_MAX_AGE_HOURS")
        if env:
            try:
                hours = float(env)
            except ValueError:
                raise ToolError(
                    f"COMMIT_CHECK_MAX_AGE_HOURS 不是数字: {env!r}")
        else:
            hours = DEFAULT_MAX_AGE_HOURS
    if not math.isfinite(hours) or hours < 0:
        raise ToolError("超时阈值须为有限非负数")
    return hours * 3600.0


def cmd_check(d, argv):
    threshold = max_age_seconds(argv)
    with locked(d):
        data = load_state(d)
        now = now_utc()
        overdue = []
        open_rows = [c for c in data["commitments"] if c["status"] == "open"]
        for c in open_rows:
            age = (now - parse_iso(c["created_at"])).total_seconds()
            if age < 0:
                raise ToolError(
                    f"坏数据: id={c['id']} created_at 在未来 {c['created_at']}")
            if age > threshold:
                overdue.append((c, age))
        # 对账: 审计登记过但 state 里消失的承诺 (删 state/删条目)
        missing = []
        ap = os.path.join(d, "audit.jsonl")
        if os.path.exists(ap):
            state_ids = {c["id"] for c in data["commitments"]}
            seen = set()
            resolved = set()
            with open(ap, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        raise ToolError(
                            f"坏数据: 审计行无法解析 {line.strip()[:80]!r}")
                    if not isinstance(rec, dict):
                        raise ToolError(f"坏数据: 审计行不是对象 {line.strip()[:80]!r}")
                    if (rec.get("action") == "done"
                            and rec.get("result") in ("done", "missing_resolved")):
                        resolved.add(rec.get("id"))
                    if (rec.get("action") == "commit"
                            and rec.get("result") == "open"
                            and rec.get("id") not in state_ids
                            and rec.get("id") not in seen):
                        seen.add(rec["id"])
                        missing.append(rec)
        missing = [r for r in missing if r["id"] not in resolved]
        # 手改 state status=done 但无 done 审计记录
        fake_done = [c for c in data["commitments"]
                     if c["status"] == "done" and c["id"] not in resolved]
        for rec in missing:
            print(f"MISSING id={rec['id']} content={rec.get('content')!r} "
                  f"registered_at={rec.get('time')}")
        for c in fake_done:
            print(f"UNAUDITED_DONE id={c['id']} content={c['content']!r}")
        if missing or fake_done:
            for c, age in overdue:
                print(f"OVERDUE id={c['id']} age={fmt_age(age)} "
                      f"created_at={c['created_at']} "
                      f"content={c['content']!r}")
            print(f"FAIL missing={len(missing)} "
                  f"unaudited_done={len(fake_done)} "
                  f"overdue={len(overdue)} open={len(open_rows)} "
                  f"max_age_hours={threshold / 3600:g} dir={d}")
            audit(d, "check", None, "FAIL",
                  missing=[r["id"] for r in missing],
                  unaudited_done=[c["id"] for c in fake_done],
                  overdue=[c["id"] for c, _ in overdue],
                  open=len(open_rows), max_age_hours=threshold / 3600)
            return 1
        if overdue:
            for c, age in overdue:
                print(f"OVERDUE id={c['id']} age={fmt_age(age)} "
                      f"created_at={c['created_at']} "
                      f"content={c['content']!r}")
            print(f"FAIL overdue={len(overdue)} open={len(open_rows)} "
                  f"max_age_hours={threshold / 3600:g} dir={d}")
            audit(d, "check", None, "FAIL",
                  overdue=[c["id"] for c, _ in overdue],
                  open=len(open_rows), max_age_hours=threshold / 3600)
            return 1
        print(f"PASS open={len(open_rows)} overdue=0 "
              f"max_age_hours={threshold / 3600:g} dir={d}")
        audit(d, "check", None, "PASS", open=len(open_rows),
              max_age_hours=threshold / 3600)
        return 0


def cmd_audit(d, argv):
    limit = None
    if argv:
        if len(argv) == 2 and argv[0] == "--limit":
            try:
                limit = int(argv[1])
            except ValueError:
                raise ToolError(f"--limit 不是整数: {argv[1]!r}")
            if limit < 0:
                raise ToolError("--limit 不能为负")
        else:
            raise ToolError(f"未知参数: {' '.join(argv)}")
    p = os.path.join(d, "audit.jsonl")
    if not os.path.exists(p):
        print("total=0")
        return 0
    lines = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    json.loads(line)
                except json.JSONDecodeError:
                    lines.append(json.dumps(
                        {"action": "BADLINE", "raw": line[:200]},
                        ensure_ascii=False))
                    continue
                lines.append(line)
    except OSError as e:
        raise ToolError(f"无法读取审计 {p}: {e}")
    shown = lines if limit is None else (lines[-limit:] if limit else [])
    for line in shown:
        print(line)
    print(f"total={len(lines)} shown={len(shown)}")
    return 0


USAGE = """用法:
  commit-check commit "<承诺内容>"     登记承诺, 返回 id
  commit-check done <id>               闭环
  commit-check list [--all]            列未闭环 (--all 含已闭环)
  commit-check check [--max-age-hours N | --max-age-seconds N]
                                       超时未闭环 exit 1, 否则 exit 0
                                       (缺省阈值 2 小时, 或
                                        COMMIT_CHECK_MAX_AGE_HOURS)
  commit-check audit [--limit N]       列审计记录
数据目录: COMMIT_CHECK_DIR, 缺省 ~/workspace/commit-check-log/
退出码: 0 正常/PASS; 1 check FAIL (有超时); 2 用法错误; 3 输入/环境/坏数据
"""


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE, end="")
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    d = data_dir()
    try:
        if cmd == "commit":
            if len(rest) != 1:
                print(USAGE, file=sys.stderr, end="")
                return 2
            return cmd_commit(d, rest[0])
        if cmd == "done":
            if len(rest) != 1:
                print(USAGE, file=sys.stderr, end="")
                return 2
            return cmd_done(d, rest[0])
        if cmd == "list":
            if rest not in ([], ["--all"]):
                print(USAGE, file=sys.stderr, end="")
                return 2
            return cmd_list(d, rest == ["--all"])
        if cmd == "check":
            return cmd_check(d, rest)
        if cmd == "audit":
            return cmd_audit(d, rest)
        print(f"未知命令: {cmd}\n{USAGE}", file=sys.stderr, end="")
        return 2
    except ToolError as e:
        print(f"ERROR {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:
        sys.exit(3)
    except Exception as e:  # 最外层兜底: 不 traceback
        print(f"ERROR 未预期错误: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(3)
