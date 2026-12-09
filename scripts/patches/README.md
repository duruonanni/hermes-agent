# 飞书插件层本地补丁

自 Hermes 1.0.0 起，飞书是插件而不是核心平台：适配器在 `~/.hermes/plugins/feishu/adapter.py`，
**不在 git 仓库里**，因此 `local-critical/` 那套 `git am` 机制对它无效。

## 这份补丁是什么

`feishu-thread-mention.diff`：给插件 2.0.0 增加话题级 @ 门禁

- `FeishuAdapterSettings.thread_require_mention`（平台级默认）
- `FeishuGroupRule.thread_require_mention`（群级：该群所有话题免 @，主聊天区仍要 @）
- `_require_mention_for()` 解析顺序：话题自身规则 → 群级话题策略 → 群级 require_mention → 平台级话题策略

配置入口（顶层 `platforms.feishu.extra.group_rules.<chat_or_topic_id>.thread_require_mention: false`）。

## 什么时候需要重放

`hermes plugins update feishu`、Market 里点了插件的 Update、或插件被重装之后。
症状：群里话题不 @ 就不回（主聊天区正常），体检报 `feishu-thread-mention-gate` FAIL。

## 重放

```bash
bash ~/.hermes/scripts/reapply_feishu_plugin_patch.sh            # 默认目标 ~/.hermes/plugins/feishu
~/.hermes/venv/bin/python ~/.hermes/scripts/check_local_patches.py   # 行为级体检
```

脚本幂等：改动已在位就直接返回 0。

## 如果 patch 对不上（插件升到 2.1+ 改了这段）

1. 别硬解冲突。读新版的 `FeishuAdapterSettings` / `FeishuGroupRule` / `_require_mention_for`。
2. 先查上游是否已实现：`https://github.com/` 搜 feishu 插件的 `thread_require_mention`。
   已实现 → 删掉这份补丁与体检项，走原生配置。
3. 仍未实现 → 按新结构重写这份 diff，`reapply` 与 `check` 都跑一遍再收工。
4. 更长远：向上游插件仓库提 PR（本地已验证过的行为 + 测试），别再靠文件改动维持。

## 备份

`~/.hermes/patches/local-critical/plugin-file-backup/feishu-adapter-2.0.0-thread-mention-*.py`
是改动后的完整文件快照；`reapply` 每次重放前也会自动留 `.bak-<时间戳>`。
