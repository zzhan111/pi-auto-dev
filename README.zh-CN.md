<div align="center">

# pi-auto-dev

**在 [pi](https://pi.dev) 里把改动聊清楚，然后交给 Claude Code 无人值守地做，每轮一个可审的 PR。**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[English](README.md) · 中文

</div>

<!-- TODO: GIF：/autodev 写 brief、页脚跟踪每轮、pi 写收尾总结 -->

> [!WARNING]
> **默认情况下，每轮都以跳过权限确认的方式运行 Claude Code**（`--dangerously-skip-permissions`），因为没有人在旁边回答确认。Claude 可以在这一轮的工作树里执行任何命令。只在你能接受这一点的仓库和机器上用，或者在 brief 里设置 `permission_mode`（见下文）。

## 它做什么

1. **pi 里输入 `/autodev`：** pi 的模型把刚才讨论的内容写成一份 brief：目标、怎么算做对、背景、边界，以及带预算的机器可读块。
2. **运行器脱离 pi 后台启动**，关掉 pi 也不会停；pi 页脚实时跟踪每一轮。
3. **每一轮** 有自己的 git 工作树和分支。Claude 改代码、推送、开 PR，最后交一份 JSON 报告。记账由运行器做，不交给模型：检查 PR 和 CI、给这一轮打 tag（`auto-<name>-r<n>`）、在 brief 的 issue 下留言，并全部记进 `result.json`。
4. **跑完后**，pi 拿到结果写收尾总结；如果中途关了 pi，重新打开会话时补写。

第一轮之前，基线会打一个 tag `pre-auto-<name>-r<first>`，方便回滚。最后一轮之后，各轮报告的经验在单独一轮收尾里写进 brief 指定的经验文件，只开一个 PR。

## 依赖

- Linux（`/proc`），Python 3.9+（pidfd）
- 已登录的 [Claude Code](https://claude.com/claude-code) CLI
- `git` 和已登录、对目标仓库有推送权限的 GitHub CLI `gh`
- pi
- 可选：[herdr](https://herdr.dev)，用于可视模式

## 安装

```bash
pi install git:github.com/zzhan111/pi-auto-dev
```

或者从克隆的仓库试用：`pi -e <克隆目录>/pi/autodev.ts`。然后 `/reload`。

## 使用

| 命令 | 作用 |
|---|---|
| `/autodev [备注]` | 为当前讨论写 brief 并启动循环 |
| `/autodev visual [备注]` | 同上，每轮交互式 Claude 显示在右侧的 herdr 窗格里 |
| `/autodev-follow <run-dir>` | 跟踪一个已有的运行 |
| `/autodev-stop` | 结束正在跑的循环；pi 仍会拿到结果 |

运行器也可以单独用：

```bash
python3 scripts/autodev.py validate brief.md
python3 scripts/autodev.py run brief.md [--visual]
python3 scripts/autodev.py status <run-dir>
python3 scripts/autodev.py retry <old-run-dir>
python3 scripts/autodev.py accept <run-dir> --verdict pass|reject|defer --said TEXT --version REF --scope TEXT
```

运行记录放在 `~/.cache/autodev`（用 `AUTODEV_HOME` 修改）。一个运行目录只属于一次运行，不会被覆盖。

## brief

见 [`brief.example.md`](brief.example.md)。运行器只读第一个 JSON 代码块：

| 字段 | 含义 |
|---|---|
| `name`、`goal`、`acceptance` | 做什么，每一条怎么核对 |
| `issue`、`github`、`repo`、`base` | 各轮留言的 issue、GitHub 仓库、本地检出和基线分支 |
| `budget` | `rounds`、`minutes`、`usd`、`ci_minutes`。一个截止时间管住所有外部操作，到点后不再启动任何命令 |
| `scope` | `allow` / `deny` 路径规则，限定各轮能改什么 |
| `learnings` | 收尾一轮写经验的文件 |
| `permission_mode` | `bypassPermissions`（默认）、`auto`、`acceptEdits` 或 `dontAsk`。`manual` 和 `plan` 会等人确认，所以拒绝 |
| `executor` | `claude`（默认）或 `cursor`（只按轮数和分钟计预算，没有美元预算） |
| `loop` | `runner`（默认）或 `native`：用 Claude Code 自己的 `/loop`，只在可视模式下可用 |

Claude 拿不到 AskUserQuestion，需要人决定的事写进每轮报告的 `needs_human`。如果某一轮 Claude 报告的权限模式和要求的不一样，整个运行就停下。

## 它在 GitHub 上会做的事

每一轮推送一个分支并开 PR、推送一个 tag、在 brief 的 issue 下留言。它不合并、不推送基线分支、不关闭 issue，合并始终由你来做。

## 开发

```bash
npm test   # pi 扩展测试 + 运行器测试（约 3 分钟）
```

## 许可证

MIT
