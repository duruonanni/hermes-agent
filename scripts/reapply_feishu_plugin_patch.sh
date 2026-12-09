#!/usr/bin/env bash
# reapply_feishu_plugin_patch.sh — 把「飞书话题免@」改动重放回飞书插件文件（幂等）。
#
# 背景：飞书自 1.0.0 起是插件（~/.hermes/plugins/feishu/），适配器不在 git 仓库里。
# 话题级 require_mention（thread_require_mention）是插件 2.0.0 尚未包含的本地能力，
# 以文件改动形式存在。任何 `hermes plugins update feishu` 都会覆盖 adapter.py，
# 导致群话题不 @ 就不回（2026-11-20 同类事故的插件版）。
#
# 用法：
#   reapply_feishu_plugin_patch.sh [插件目录]      # 默认 ~/.hermes/plugins/feishu
# 退出码：0 = 改动在位（原本就有或刚重放成功）；1 = 需要人工处理
set -uo pipefail

TARGET_DIR="${1:-$HOME/.hermes/plugins/feishu}"
ADAPTER="$TARGET_DIR/adapter.py"
PATCH_FILE="$HOME/.hermes/patches/plugin/feishu-thread-mention.diff"
CHECK="$HOME/.hermes/scripts/check_local_patches.py"
PY="$HOME/.hermes/venv/bin/python"

[ -f "$ADAPTER" ] || { echo "reapply-feishu: 找不到 $ADAPTER"; exit 1; }

if grep -q "thread_require_mention" "$ADAPTER"; then
    echo "reapply-feishu: 改动已在位，无需重放。"
    exit 0
fi

[ -f "$PATCH_FILE" ] || { echo "reapply-feishu: 找不到补丁 $PATCH_FILE"; exit 1; }

BACKUP="$ADAPTER.bak-$(date +%Y%m%d-%H%M%S)"
cp -a "$ADAPTER" "$BACKUP"
echo "reapply-feishu: 已备份当前插件文件 → $BACKUP"

if ! patch --forward -p1 -d "$TARGET_DIR" < "$PATCH_FILE"; then
    echo "reapply-feishu: ❌ patch 应用失败（插件版本可能已变，补丁上下文对不上）"
    echo "  补丁：$PATCH_FILE"
    echo "  备份：$BACKUP"
    echo "  处置：按 $HOME/.hermes/patches/plugin/README.md 手工合入后重跑体检"
    exit 1
fi

if ! grep -q "thread_require_mention" "$ADAPTER"; then
    echo "reapply-feishu: ❌ patch 报成功但文件里仍无 thread_require_mention"
    exit 1
fi

# 体检（行为级：话题=False、主聊天区=True）
if "$PY" "$CHECK" --quiet; then
    echo "reapply-feishu: ✓ 重放成功，体检通过（话题免@，主聊天区仍需@）"
    exit 0
fi
echo "reapply-feishu: ❌ 重放后体检未通过，见上方输出"
exit 1
