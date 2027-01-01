# commit-check 承诺登记检查

登记承诺、闭环、查超时：答应了什么先 `commit` 登记，办完 `done`，
`check` 发现超时未闭环就失败（exit 1）并列出；每次关键动作留审计记录，
可查、可自查。

```bash
commit-check commit "虚构示例: 明天回复示例客户邮件"
# -> id=20270101-190800-a1b2c3d4 status=open content='虚构示例: 明天回复示例客户邮件'
commit-check list                    # 列未闭环 (--all 含已闭环)
commit-check check                   # 无超时: PASS exit 0
                                     # 有超时: OVERDUE ... FAIL exit 1
commit-check check --max-age-hours 5 # 阈值可配 (缺省 2 小时,
                                     # 或 COMMIT_CHECK_MAX_AGE_HOURS)
commit-check done 20270101-190800-a1b2c3d4   # 闭环
commit-check audit --limit 20        # 列审计记录
```

规则：

- 内容归一化（NFKC + 去零宽/控制字符 + 空白折叠）后至少 4 个
  字母数字/汉字、至多 500 字符，空/凑数/超长拒绝登记（exit 3）。
- 去重：相同内容（归一化 + 大小写不敏感）仍未闭环时不新建，
  返回已有 id 并标 `duplicate=true`（幂等取舍：调用方总能拿到
  可闭环的 id，不因重复登记报错卡住；审计留 `commit/duplicate` 痕迹）。
  已闭环的相同内容可重新登记为新承诺。
- `done` 幂等：重复闭环返回 `already_done=true` exit 0；
  未知 id 友好报错 exit 3。
- 数据默认存 `~/workspace/commit-check-log/`（`state.json` +
  `audit.jsonl`），`COMMIT_CHECK_DIR` 可改（测试隔离用）。
  每次 commit/done/list/check 往 `audit.jsonl` 追加一行
  （time/action/id/result，check 另含 overdue id 列表与阈值）；
  `audit` 命令本身不写审计，避免自指噪声。
- 并发安全：全程 flock（load→modify→save→audit 持锁），
  state 原子写（临时文件 + fsync + replace），多进程同时登记不丢记录。
- 坏数据（坏 JSON、缺字段、坏时间）友好报错 exit 3，不打印 traceback。
- 打印内容用 repr 转义，换行不能伪造输出行。
- 退出码：0 正常/PASS；1 check FAIL（有超时未闭环）；
  2 用法错误（命令/参数个数不对）；3 输入/环境/坏数据错误（含未知参数、阈值非有限数）。

## 诚实边界

本工具**不能强迫任何人登记承诺**，也无法发现从未登记的承诺。
`check` PASS 只证明「已登记的承诺都已闭环或尚未超时」，
**不证明没有漏登记**。它的价值在两点：已登记的不会被遗忘到超时
而不自知（check 失败）；用没用、登记了什么、闭环了什么，
全在审计日志里可查。漏登记靠流程兜底——例如日报自查时
对照当天对话与 `audit` 记录，核对该登记的是否都登记了。

测试（无 pytest 也可直接跑）：`python3 tests/test_commit_check.py`

MIT License.

## 安装

`ln -s "$PWD/commit_check.py" <bin>/commit-check`，或直接 `python3 commit_check.py ...`。

- 对账：审计登记过但 state 里消失的承诺 check 报 `MISSING` exit 1；
  用 `done <id>` 可解除（审计记 `missing_resolved`）。手改 state 把
  status 改 done 但无 done 审计记录，报 `UNAUDITED_DONE`。
  诚实边界：state.json 与 audit.jsonl 同时被删，check 仍 PASS——
  两份都删无法检出，靠备份/日报审计。
