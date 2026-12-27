# Brief：<功能一句话>

## 目标

一两句话：最终要达成什么。

## 怎么算做对

- 一条执行者自己就能跑出 Pass/Fail 的命令，如 `python3 -m unittest tests`；跑通才开 PR。
- 其余验收条目见下方 `acceptance`，每条都可核对。

## 背景

用人能读懂的话说清：真实场景、谁在用、用户体验上要什么；附上能顺藤摸瓜的参考：相关文件路径、数据、issue 或链接。不写操作步骤。

## 边界

- 只动 `src/<…>` 和 `tests/`；不改 `settings.json`。
- 不许碰：凭据、`main` 分支、合并 PR、关闭 issue。

## 机器可读

`autodev.py run` 只读第一个 json 代码块；字段缺失或不合法时拒绝启动。

```json
{
  "name": "my-feature",
  "issue": "your-name/your-repo#1",
  "github": "your-name/your-repo",
  "repo": "~/code/your-repo",
  "base": "main",
  "goal": "一句话目标",
  "acceptance": ["`python3 -m unittest tests` 通过", "其他可核对的验收条目"],
  "budget": {"rounds": 3, "minutes": 120, "usd": 20, "ci_minutes": 10},
  "scope": {"allow": ["src/my-feature/**", "tests/**", "README.md"], "deny": ["settings.json"]},
  "learnings": "learnings.md",
  "permission_mode": "bypassPermissions"
}
```
