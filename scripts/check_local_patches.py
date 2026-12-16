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
import subprocess
import sys
from types import SimpleNamespace


def _load_config_yaml(text: str) -> dict:
    """读 config.yaml：PyYAML → ruamel.yaml → 正则兜底。

    cron 的 no_agent 脚本跑在 Hermes 托管 venv（py3.14）里，那里没有 PyYAML，
    只有 ruamel.yaml；写死 `import yaml` 会让体检脚本自己抛 ModuleNotFoundError，
    被 main() 当成「补丁缺失」，误报补丁丢失。
    """
    try:
        import yaml  # 本机 venv (3.11) 有
    except ImportError:
        yaml = None
    if yaml is not None:
        return yaml.safe_load(text) or {}
    try:
        from ruamel.yaml import YAML as _RuamelYAML
    except ImportError:
        return _read_config_fallback(text)
    return _RuamelYAML(typ="safe").load(text) or {}


def _read_config_fallback(text: str) -> dict:
    """连 ruamel 都没有时：只捞 platforms.feishu.extra 里够用的一层（缩进块）。"""
    out: dict = {"platforms": {"feishu": {"extra": {}}}}
    lines = text.splitlines()
    extra_indent = None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("extra:"):
            extra_indent = len(line) - len(line.lstrip())
            continue
        if extra_indent is not None:
            indent = len(line) - len(line.lstrip())
            if indent <= extra_indent:
                extra_indent = None
                continue
            m = __import__("re").match(r"thread_require_mention:\s*(true|false|True|False)", stripped)
            if m:
                out["platforms"]["feishu"]["extra"]["thread_require_mention"] = (
                    m.group(1).lower() == "true")
    return out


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

    cfg = _load_config_yaml(pathlib.Path.home().joinpath(".hermes/config.yaml").read_text())
    _, FeishuAdapter, FeishuGroupRule = _load_adapter(repo)
    fn = FeishuAdapter._require_mention_for
    if "thread_id" not in inspect.signature(fn).parameters:
        return False, "_require_mention_for 不接受 thread_id 参数（旧签名，话题级开关无效）"

    # 行为核对：拿真实配置里的第一个「群级 thread_require_mention: false」。
    # 不实例化 adapter（1.0.0 起 Platform('feishu') 由插件注册，体检进程里没有注册上下文），
    # 只喂 _require_mention_for 用到的三个属性。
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


def check_cron_topic_live_send_dict_guard(repo: str) -> tuple[bool, str]:
    """cron 话题投递成功后读 thread_fallback 前必须先确认 raw_response 是 dict（#153500 双发）。"""
    src = pathlib.Path(repo) / "cron/scheduler_delivery.py"
    if not src.exists():
        return False, f"找不到 {src}"
    text = src.read_text(encoding="utf-8", errors="ignore")
    if "isinstance(send_raw_response, dict)" not in text:
        return False, "scheduler_delivery.py 缺 raw_response 的 dict 守卫（补丁 0003 未重放）"
    test_file = pathlib.Path(repo) / "tests/cron/test_cron_live_send_non_dict_raw_response.py"
    if not test_file.exists():
        # 上游合并同题修复后 0003 会被 git am 跳过（源码有守卫、测试文件不在），仍算在位。
        return True, "dict 守卫在（回归测试文件不在；若上游已合并可清理 0003）"
    py = pathlib.Path(repo) / ".venv/bin/python"
    if not py.exists():
        py = pathlib.Path(sys.executable)
    proc = subprocess.run(
        [str(py), "-m", "pytest", str(test_file), "-q", "-p", "no:cacheprovider"],
        cwd=repo, capture_output=True, text=True, timeout=120,
    )
    lines = (proc.stdout or "").strip().splitlines()
    tail = lines[-1] if lines else (proc.stderr or "").strip().splitlines()[-1:]
    if proc.returncode == 0:
        return True, f"dict 守卫在，回归测试通过（{str(tail).split(' in ')[0]}）"
    return False, f"回归测试失败 rc={proc.returncode}: {str(tail)[:200]}"


CHECKS = [
    ("feishu-thread-mention-gate", check_feishu_thread_mention),
    ("feishu-topic-send-anchor", check_feishu_topic_send_anchor),
    ("cron-topic-live-send-dict-guard", check_cron_topic_live_send_dict_guard),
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
