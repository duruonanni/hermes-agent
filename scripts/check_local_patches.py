#!/usr/bin/env python3
"""体检：本地关键补丁是否还在仓库里（每周上游同步会 reset，靠本脚本发现丢失）。

用法：
    ~/.hermes/venv/bin/python check_local_patches.py [--repo PATH] [--quiet]

退出码：0 = 全部在位；1 = 有缺失（同步脚本据此决定重放补丁 / 告警）。
每项检查都打印 PASS/FAIL 一行，cron 输出直接可读。
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import os
import pathlib
import sys
from types import SimpleNamespace


def _adapter_path(repo: str) -> pathlib.Path:
    """飞书适配器的真实位置。

    1.0.0 起飞书离开核心，适配器改成 ~/.hermes/plugins/feishu/ 下的插件；
    仓库内的 plugins/platforms/feishu/adapter.py 已删除。两处都认，优先插件。
    """
    candidates = [
        pathlib.Path.home() / ".hermes/plugins/feishu/adapter.py",
        pathlib.Path(repo, "plugins/platforms/feishu/adapter.py"),
    ]
    for p in candidates:
        if p.exists():
            return p
    return candidates[-1]  # 都不存在时返回旧路径，用于报错信息


def _load_adapter(repo: str):
    sys.path.insert(0, repo)
    os.environ.setdefault("FEISHU_APP_ID", "probe")
    os.environ.setdefault("FEISHU_APP_SECRET", "probe")
    from gateway.config import PlatformConfig  # noqa: E402

    try:  # 0.23.x 及更早：适配器在核心里
        from plugins.platforms.feishu.adapter import FeishuAdapter, FeishuGroupRule  # noqa: E402
    except ImportError:  # 1.0.0+：适配器是插件
        plugin_root = str(pathlib.Path.home() / ".hermes/plugins")
        if plugin_root not in sys.path:
            sys.path.insert(0, plugin_root)
        from feishu.adapter import FeishuAdapter, FeishuGroupRule  # noqa: E402

    return PlatformConfig, FeishuAdapter, FeishuGroupRule


def check_feishu_thread_mention(repo: str) -> tuple[bool, str]:
    """飞书话题级 require_mention：话题可免 @，群主聊天区仍要 @。"""
    src = _adapter_path(repo)
    if not src.exists():
        return False, f"找不到 {src}"
    text = src.read_text(encoding="utf-8", errors="ignore")
    if "thread_require_mention" not in text:
        return False, "adapter.py 里没有 thread_require_mention（话题免@能力缺失）"

    import yaml  # 本检查用 venv python 跑，有 yaml

    _, FeishuAdapter, FeishuGroupRule = _load_adapter(repo)
    fn = FeishuAdapter._require_mention_for
    if "thread_id" not in inspect.signature(fn).parameters:
        return False, "_require_mention_for 不接受 thread_id 参数（旧签名，话题级开关无效）"

    # 行为核对：拿真实配置里的第一个「群级 thread_require_mention: false」。
    # 不实例化 adapter（1.0.0 起 Platform('feishu') 由插件注册，体检进程里没有注册上下文），
    # 只喂 _require_mention_for 用到的三个属性。
    cfg = yaml.safe_load(pathlib.Path.home().joinpath(".hermes/config.yaml").read_text())
    extra = ((cfg.get("platforms") or {}).get("feishu") or {}).get("extra") or {}
    rules = extra.get("group_rules") or {}
    thread_free = [k for k, v in rules.items() if isinstance(v, dict)
                   and v.get("thread_require_mention") is False]
    if not thread_free:
        return True, "代码在位（配置里暂无免@话题群）"

    group_rules = {}
    for key, val in rules.items():
        if not isinstance(val, dict):
            continue
        group_rules[key] = FeishuGroupRule(
            policy=val.get("policy", "open"),
            allowlist=set(val.get("allowlist") or []),
            blacklist=set(val.get("blacklist") or []),
            require_mention=val.get("require_mention"),
            thread_require_mention=val.get("thread_require_mention"),
        )
    probe = SimpleNamespace(
        _group_rules=group_rules,
        _thread_require_mention=bool(extra.get("thread_require_mention", True)),
        _require_mention=bool(extra.get("require_mention", True)),
    )
    chat = thread_free[0]
    topic = fn(probe, chat, "omt_probe000000000")
    main = fn(probe, chat, "")
    ok = (topic is False) and (main is True)
    detail = f"话题={topic} 主聊天区={main}（期望 False / True，群 {chat}）"
    return ok, detail


def check_feishu_topic_send_anchor(repo: str) -> tuple[bool, str]:
    """飞书话题内发送：用缓存锚点 reply，绝不把 thread_id 当 receive_id_type（99992402）。"""
    src = _adapter_path(repo)
    if not src.exists():
        return False, f"找不到 {src}"
    text = src.read_text(encoding="utf-8", errors="ignore")
    if "_resolve_topic_anchor" not in text:
        # 插件 2.0.0 起话题内发送走原生 reply_in_thread=True，不再需要缓存锚点补丁
        if "reply_in_thread" in text:
            return True, "插件原生 reply_in_thread 发送（缓存锚点补丁已不需要）"
        return False, "adapter.py 里既没有 _resolve_topic_anchor 也没有 reply_in_thread（话题内发送会掉到聊天根）"

    PlatformConfig, FeishuAdapter, _ = _load_adapter(repo)
    adapter = FeishuAdapter(PlatformConfig())
    sent: list[tuple[str, object, bool]] = []

    class _Message:
        def reply(self, request):
            in_thread = bool(getattr(request.request_body, "reply_in_thread", False))
            sent.append(("reply", request.message_id, in_thread))
            return SimpleNamespace(success=lambda: True, code=0, data=SimpleNamespace(message_id="om_probe_reply"))

        def create(self, request):
            sent.append(("create", getattr(request.request_body, "receive_id", None), False))
            return SimpleNamespace(success=lambda: True, code=0, data=SimpleNamespace(message_id="om_probe_created"))

    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=_Message())))

    async def _direct(func, *args):
        return func(*args)

    async def _no_read(_thread_id):
        return None  # 模拟群话题缺 im:message.group_msg：读接口拿不到锚点

    adapter._run_blocking = _direct
    adapter._fetch_last_message_in_thread = _no_read
    adapter._remember_topic_anchor("oc_probe", "omt_probe", "om_seed")

    asyncio.run(adapter._send_raw_message(
        chat_id="oc_probe", msg_type="text", payload='{"text":"probe"}', reply_to=None,
        metadata={"thread_id": "omt_probe"},
    ))

    kinds = [kind for kind, _target, _flag in sent]
    if kinds != ["reply"]:
        return False, f"话题内发送走了 {kinds}（期望只用 reply；create 会把消息丢到聊天根）"
    _kind, anchor, in_thread = sent[0]
    if anchor != "om_seed":
        return False, f"reply 锚点是 {anchor!r}（期望缓存的 om_seed）"
    if not in_thread:
        return False, "reply 没带 reply_in_thread=True（消息会掉出话题）"
    return True, "缓存锚点生效：reply 到 om_seed + reply_in_thread=True，未使用 receive_id_type=thread_id"


CHECKS = [
    ("feishu-thread-mention-gate", check_feishu_thread_mention),
    ("feishu-topic-send-anchor", check_feishu_topic_send_anchor),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=str(pathlib.Path.home() / "src/hermes-agent"))
    ap.add_argument("--quiet", action="store_true", help="只在失败时输出")
    args = ap.parse_args()
    repo = str(pathlib.Path(args.repo).expanduser())

    failed = 0
    for name, fn in CHECKS:
        try:
            ok, detail = fn(repo)
        except Exception as exc:  # noqa: BLE001 - 体检脚本不应因单个检查崩溃
            ok, detail = False, f"检查异常：{type(exc).__name__}: {exc}"
        if not ok:
            failed += 1
        if ok and args.quiet:
            continue
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
