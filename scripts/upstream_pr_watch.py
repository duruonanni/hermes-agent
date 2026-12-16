#!/usr/bin/env python3
"""上游 PR / issue 巡检：把「等我回话」的线程整理成中文简报。

数据源：gh CLI（duruonanni 账号）。判定「需要动作」：
  - 我开的 open PR，且最后一条人类评论/评审不是我
  - 我开的 open issue（任何仓库，author: 不是 user:），且最后一条人类评论不是我
输出：每条线程给「背景 / 最新进展 / 建议下一步 / 英文草稿」，明细落到
      ~/.hermes/reports/upstream-watch/<日期>/。
草稿只作参考：对外发文必须人工过一遍（去 AI 味）再手动发布，本脚本不发任何东西。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import uuid
from datetime import date, timedelta
from pathlib import Path

LOGIN = "duruonanni"
GH = shutil.which("gh") or "/home/duruo/.local/bin/gh"
REPORTS = Path.home() / ".hermes/reports/upstream-watch"
STATE = REPORTS / "state.json"
# 「已收尾」的线程单独记账：合入/关闭后 PR 就离开 is:open 的扫描面，没有这份记录就永远收不到
# 「你的 PR 被合了」——只能等下次同步发现代码变了。值是该线程的 closed_at，报过一次就不再提。
FINISHED = REPORTS / "finished.json"
FINISHED_WINDOW_DAYS = 30
ENV_FILE = Path.home() / ".hermes/.env"
# 主模型优先（opencode-go 上的 DeepSeek），挂了再退官方 DeepSeek。
# 不走 Codex：额度会被这类批量摘要吃光，一停就是整月。
PROVIDERS = (
    {"name": "opencode-go", "url": "https://opencode.ai/zen/go/v1/chat/completions",
     "model": "deepseek-v4.1-flash", "key_env": "OPENCODE_GO_API_KEY", "session_header": "x-opencode-session"},
    {"name": "deepseek", "url": "https://api.deepseek.com/chat/completions",
     "model": "deepseek-chat", "key_env": "DEEPSEEK_API_KEY", "session_header": None},
)
# opencode.ai 前置 Cloudflare：默认的 Python-urllib UA 直接被 1010 拦掉（不是 key 问题）。
# 另外 /zen/go 要求 x-opencode-session 才能路由，缺了是 400 MissingSessionID。
USER_AGENT = "hermes-agent/upstream-watch"
OPENCODE_SESSION = str(uuid.uuid4())
MAX_THREADS = 8
BODY_EXCERPT = 1500
COMMENT_EXCERPT = 1800
# 只跟踪自己开的 PR/issue（author:duruonanni）。别人开的线程不纳入，也不要靠 GitHub
# 通知兜底：Duruo 2026-12-02 明确只关心自己提的 PR / Issue。
# 需要临时跟进别人的某条线程时，在这一行临时加 (repo, number) 再删掉。
WATCH_THREADS: tuple = (("NousResearch/hermes-agent", 154339),)


def _env_keys(name: str) -> list[str]:
    """凭证候选，~/.hermes/.env 优先。

    网关进程里的 os.environ 可能是旧值（实测 OPENCODE_GO_API_KEY 与 .env 不一致，
    旧值直接 401），所以 .env 在前，进程环境作兜底，两个都试。
    """
    keys: list[str] = []
    try:
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith(f"{name}="):
                value = line.split("=", 1)[1].strip().strip("'\"")
                if value:
                    keys.append(value)
                break
    except OSError:
        pass
    if (value := os.environ.get(name, "").strip()) and value not in keys:
        keys.append(value)
    return keys


def env() -> dict:
    e = dict(os.environ)
    # gh 是 Go 程序，只认 HTTPS_PROXY（不认 ALL_PROXY）
    e["HTTPS_PROXY"] = "http://127.0.0.1:7890"
    e["HTTP_PROXY"] = e["HTTPS_PROXY"]
    e["NO_PROXY"] = "localhost,127.0.0.1,100.64.0.0/10,192.168.0.0/16"
    e["PATH"] = e.get("PATH", "") + ":/home/duruo/.local/bin"
    return e


def gh_api(path: str, *args: str) -> object:
    # 全部是 GET：带 -f 参数时 gh 默认转 POST，必须显式 -X GET
    cmd = [GH, "api", path, "-X", "GET", *args]
    out = subprocess.run(cmd, capture_output=True, text=True, env=env(), timeout=90)
    if out.returncode != 0:
        raise RuntimeError(f"gh api {path} failed: {out.stderr.strip()[:200]}")
    return json.loads(out.stdout or "null")


def search(query: str) -> list[dict]:
    data = gh_api("search/issues", "-X", "GET", "-f", f"q={query}", "-f", "per_page=50")
    return (data or {}).get("items", []) if isinstance(data, dict) else []


def repo_of(item: dict) -> str:
    return "/".join(item.get("repository_url", "").split("/")[-2:])


def voices_of(repo: str, number: int, is_pr: bool) -> list[dict]:
    voices: list[dict] = []
    try:
        comments = gh_api(f"repos/{repo}/issues/{number}/comments", "-f", "per_page=100")
        for c in comments or []:
            voices.append(
                {"who": c["user"]["login"], "at": c["created_at"], "body": c.get("body") or "", "kind": "comment"}
            )
    except Exception:
        pass
    if is_pr:
        try:
            reviews = gh_api(f"repos/{repo}/pulls/{number}/reviews", "-f", "per_page=100")
            for r in reviews or []:
                body = r.get("body") or ""
                verdict = (r.get("state") or "").upper()
                # 空正文的 Approve / Request-changes 照样是信号：「批准了但没留言」最常见，
                # 而它恰恰是「可以合了」。纯 COMMENTED 的空 review 是噪音，丢掉。
                if not body and verdict not in {"APPROVED", "CHANGES_REQUESTED"}:
                    continue
                voices.append(
                    {
                        "who": r["user"]["login"],
                        "at": r["submitted_at"],
                        # 空正文要留一句可读的话，否则下游取片段时是 None
                        "body": body or f"（{verdict or 'REVIEW'} 无书面意见）",
                        "kind": "review",
                    }
                )
        except Exception:
            pass
    voices.sort(key=lambda v: v["at"])
    # 机器人评论（review bot / learning-lab）不算「等我回话」
    bots = {"github-actions", "dependabot", "imgbot", "renovate", "codecov"}
    return [v for v in voices
            if not (v["who"] or "").endswith("[bot]")
            and (v["who"] or "").lower() not in bots]


def needs_action(item: dict, voices: list[dict]) -> bool:
    if (item.get("user") or {}).get("login") != LOGIN:
        return False
    if not voices:
        return False  # 还没人理，不属于「等你回话」
    return voices[-1]["who"] != LOGIN



def gh_graphql(query: str, **variables) -> dict:
    cmd = [GH, "api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        cmd += ["-f", f"{k}={v}"]
    out = subprocess.run(cmd, capture_output=True, text=True, env=env(), timeout=90)
    if out.returncode != 0:
        raise RuntimeError(f"graphql failed: {out.stderr.strip()[:200]}")
    return json.loads(out.stdout or "{}")


DISC_SEARCH = """
query($q:String!){
  search(query:$q, type:DISCUSSION, first:20){
    nodes{ ... on Discussion {
      number title url closed updatedAt
      author{login}
      category{name}
      comments(last:8){ nodes{ author{login} createdAt body } }
    } }
  }
}
"""


def discussions_involving() -> list[dict]:
    """我发起或参与过的 Discussion，且最后一条人类发言不是我。"""
    try:
        data = gh_graphql(DISC_SEARCH, q=f"repo:immich-app/immich involves:{LOGIN}")
    except Exception:
        data = gh_graphql(DISC_SEARCH, q=f"involves:{LOGIN}")
    out: list[dict] = []
    for n in ((data.get("data") or {}).get("search") or {}).get("nodes") or []:
        if not n or not n.get("url"):
            continue
        voices = [
            {"who": (c.get("author") or {}).get("login", "?"), "at": c.get("createdAt"),
             "body": c.get("body") or "", "kind": "comment"}
            for c in ((n.get("comments") or {}).get("nodes") or [])
            if not ((c.get("author") or {}).get("login") or "").endswith("[bot]")
        ]
        voices.sort(key=lambda v: v["at"] or "")
        if not voices or voices[-1]["who"] == LOGIN:
            continue
        out.append({
            "kind": "discussion",
            "repo": "immich-app/immich",
            "number": n["number"],
            "title": n.get("title", ""),
            "url": n["url"],
            "state": "closed" if n.get("closed") else "open",
            "created": n.get("updatedAt", ""),
            "body": "",
            "last_comment_at": voices[-1]["at"],
            "voices": [{"who": v["who"], "kind": v["kind"], "at": v["at"],
                        "body": (v["body"] or "")[:COMMENT_EXCERPT]} for v in voices[-3:]],
        })
    return out


def notification_threads() -> list[dict]:
    """未读通知（@我、请求评审、参与线程的新回复），跨仓库。"""
    try:
        items = gh_api("notifications", "-f", "all=false", "-f", "per_page=50") or []
    except Exception:
        return []
    out: list[dict] = []
    for it in items:
        subj = it.get("subject") or {}
        api_url = subj.get("url") or ""
        html = api_url.replace("https://api.github.com/repos/", "https://github.com/")
        repo = (it.get("repository") or {}).get("full_name", "")
        kind = {"PullRequest": "pr", "Issue": "issue", "Discussion": "discussion"}.get(subj.get("type"), "other")
        out.append({
            "kind": f"notify:{kind}",
            "repo": repo,
            "number": "",
            "title": subj.get("title", ""),
            "url": html,
            "state": "unread",
            "created": it.get("updated_at", ""),
            "body": f"原因：{it.get('reason','')}",
            "last_comment_at": it.get("updated_at", ""),
            "voices": [{"who": "GitHub", "kind": "notify", "at": it.get("updated_at", ""),
                        "body": f"{it.get('reason','')} · {(it.get('repository') or {}).get('full_name','')}"}],
        })
    return out


def collect() -> list[dict]:
    prs = search(f"author:{LOGIN} is:pr is:open")
    # author: 而不是 user: —— user: 只搜自己仓库的 issue，会漏掉在别人仓库开的 issue
    issues = search(f"author:{LOGIN} is:issue is:open archived:false")
    candidates: list[dict] = []
    for item, is_pr in [(p, True) for p in prs] + [(i, False) for i in issues]:
        try:
            voices = voices_of(repo_of(item), item["number"], is_pr)
        except Exception:
            continue
        if not needs_action(item, voices):
            continue
        candidates.append(
            {
                "kind": "PR" if is_pr else "issue",
                "repo": repo_of(item),
                "number": item["number"],
                "title": item.get("title", ""),
                "url": item.get("html_url", ""),
                "created": item.get("created_at", ""),
                "body": (item.get("body") or "")[:BODY_EXCERPT],
                "last_comment_at": voices[-1]["at"],
                "voices": [
                    {"who": v["who"], "kind": v["kind"], "at": v["at"], "body": v["body"][:COMMENT_EXCERPT]}
                    for v in voices[-3:]
                ],
            }
        )
    candidates.extend(discussions_involving())
    candidates.extend(notification_threads())
    candidates.extend(watched_threads())
    return candidates


def watched_threads() -> list[dict]:
    """显式跟踪的 PR/issue（WATCH_THREADS）：只看最新评论时间，不看 GitHub 通知的已读状态。"""
    out: list[dict] = []
    for repo, number in WATCH_THREADS:
        try:
            item = gh_api(f"repos/{repo}/pulls/{number}")
        except Exception:
            try:
                item = gh_api(f"repos/{repo}/issues/{number}")
            except Exception:
                continue
        try:
            voices = voices_of(repo, number, True)
        except Exception:
            continue
        # 合并/关闭本身不产生评论：合成一条 state 事件，否则 last_comment_at 不变，收尾永远不会报。
        if item.get("merged_at") or item.get("merged"):
            voices.append({"who": "GitHub", "at": item.get("merged_at") or item.get("closed_at") or "",
                           "body": "PR merged", "kind": "state"})
            item["state"] = "merged"
        elif item.get("state") == "closed":
            voices.append({"who": "GitHub", "at": item.get("closed_at") or "",
                           "body": "PR closed without merge", "kind": "state"})
        if not voices:
            continue
        out.append({
            "kind": "watch:PR",
            "repo": repo,
            "number": number,
            "title": item.get("title", ""),
            "url": item.get("html_url", ""),
            "created": item.get("created_at", ""),
            "state": item.get("state", ""),
            "body": (item.get("body") or "")[:BODY_EXCERPT],
            "last_comment_at": voices[-1]["at"],
            "voices": [{"who": v["who"], "kind": v["kind"], "at": v["at"], "body": v["body"][:COMMENT_EXCERPT]}
                       for v in voices[-3:]],
        })
    return out


def _chat(prompt: str) -> str:
    """向主模型要一次结构化摘要；provider 依次尝试，全失败返回空串（调用方退化成原文列表）。"""
    body = json.dumps({
        "model": None,  # 每个 provider 覆盖
        "messages": [
            {"role": "system", "content": "你是一位简洁的技术写作助手，只按用户给定的格式输出，不加开场白和总结。"},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.3,
        "max_tokens": 3000,
    }, ensure_ascii=False)
    payload = json.loads(body)
    for provider in PROVIDERS:
        payload["model"] = provider["model"]
        for key in _env_keys(provider["key_env"]):
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
                "User-Agent": USER_AGENT,
            }
            if provider["session_header"]:
                headers[provider["session_header"]] = OPENCODE_SESSION
            req = urllib.request.Request(
                provider["url"],
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                if text:
                    return text
            except Exception as exc:  # 网络、额度、格式都可能；换下一个 key / provider
                print(f"[warn] {provider['name']} 调用失败：{str(exc)[:120]}", file=sys.stderr)
                continue
    return ""


def brief(threads: list[dict]) -> str:
    payload = json.dumps(threads, ensure_ascii=False, indent=1)[:40000]
    prompt = (
        "你在给一位中文用户（GitHub 账号 duruonanni）做上游线程简报。她每周看一到两次，可能已经忘了背景，"
        "所以每条都要能独立读懂。对每个线程按下面四行输出，除英文草稿外全部用简体中文：\n"
        "背景：2-3 句，这个 PR/issue 到底在解决什么、为什么提。\n"
        "最新进展：2-3 句，最后一条人类评论说了什么、提了什么要求或结论；要点到具体事实（测试结果、复现条件、提出的方案）。\n"
        "建议下一步：1-2 条她自己能做的动作，明确是「回一句就行」「需要改代码」「建议先等维护者」。"
        "她只是贡献者，没有合并权限，所以不要建议「合并」或「关闭」别人的线程。\n"
        "草稿：一句不超过 90 词的英文回复；确实不需要回复就写 SKIP。\n"
        "严格按这个格式，每条线程一个块，不要输出别的内容：\n"
        "<<< <url>\n背景：...\n最新进展：...\n建议下一步：...\n草稿：...\n>>>\n"
        f"线程数据：\n{payload}"
    )
    return _chat(prompt)


def parse_blocks(raw: str) -> dict[str, dict[str, str]]:
    blocks: dict[str, dict[str, str]] = {}
    cur: str | None = None
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("<<<"):
            cur = s[3:].strip()
            blocks[cur] = {}
        elif s.startswith(">>>"):
            cur = None
        elif cur is not None:
            m = re.match(r"^(背景|最新进展|建议下一步|草稿)\s*[:：]\s*(.*)$", s)
            if m:
                blocks[cur][m.group(1)] = m.group(2).strip()
            elif blocks[cur].get("草稿") is not None and s:
                blocks[cur]["草稿"] = (blocks[cur]["草稿"] + " " + s).strip()
    return blocks


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_finished() -> dict:
    try:
        return json.loads(FINISHED.read_text(encoding="utf-8"))
    except Exception:
        return {}


def finished_threads() -> list[dict]:
    """我开的 PR/issue 里最近 ``FINISHED_WINDOW_DAYS`` 天被合入或关闭的线程。

    ``collect()`` 只搜 ``is:open``，线程一收尾就离开扫描面：不查这一步，「你的 PR 被合了」
    永远不会出现在简报里，只能等下次上游同步发现代码变了。每条只报一次（closed_at 记账）。
    """
    since = (date.today() - timedelta(days=FINISHED_WINDOW_DAYS)).isoformat()
    queries = (
        (f"author:{LOGIN} is:pr is:merged updated:>={since}", "PR", "merged"),
        (f"author:{LOGIN} is:pr is:closed is:unmerged updated:>={since}", "PR", "closed"),
        (f"author:{LOGIN} is:issue is:closed updated:>={since}", "issue", "closed"),
    )
    out: list[dict] = []
    seen: set[str] = set()
    for query, kind, verdict in queries:
        try:
            items = search(query)
        except Exception:
            continue
        for item in items:
            url = item.get("html_url", "")
            if not url or url in seen:
                continue
            seen.add(url)
            out.append(
                {
                    "kind": kind,
                    "repo": repo_of(item),
                    "number": item.get("number"),
                    "title": item.get("title", ""),
                    "url": url,
                    "verdict": verdict,
                    "last_comment_at": item.get("closed_at") or item.get("updated_at") or "",
                    "voices": [],
                }
            )
    return out



NOTIFY_ACTIONABLE = {"mention", "team_mention", "review_requested", "assign", "approval_requested"}


def mentions_me(body: str) -> bool:
    low = (body or "").lower()
    return f"@{LOGIN.lower()}" in low


def actionable(c: dict) -> bool:
    """只有真冲着我的动静才算待办。"""
    kind = c.get("kind", "")
    if kind.startswith("notify:"):
        reason = (c.get("body") or "").replace("原因：", "").strip().lower()
        return reason in NOTIFY_ACTIONABLE
    voices = c.get("voices") or []
    if not voices:
        return False
    last = voices[-1]
    if kind == "watch:PR" and last.get("kind") == "state":
        return True
    if mentions_me(last.get("body", "")):
        return True
    if last.get("kind") == "review":           # 我的 PR 被 review
        return True
    return False


def main() -> int:
    if not Path(GH).exists():
        print("上游巡检：找不到 gh CLI")
        return 1

    try:
        candidates = collect()
        finished_seen = load_finished()
        finished_list = [c for c in finished_threads()
                         if finished_seen.get(c["url"]) != c["last_comment_at"]]
        finished_list.sort(key=lambda x: x["last_comment_at"], reverse=True)
        finished_list = finished_list[:10]   # 首次启用会翻出 30 天的积压，只报最近的十条
    except Exception as exc:
        print(f"上游巡检失败：{exc}")
        return 1

    if not candidates and not finished_list:
        return 0   # no_agent 模式：空 stdout 即静默，不打扰（fyi_list 此时还没算，别在这里引用它）

    state = load_state()
    action_list = [c for c in candidates if actionable(c)]
    fyi_list = [c for c in candidates if not actionable(c)]
    fyi_list = [c for c in fyi_list if state.get(c["url"]) != c["last_comment_at"]]
    action_list.sort(key=lambda c: c["last_comment_at"], reverse=True)
    action_list = action_list[:MAX_THREADS]
    fyi_list.sort(key=lambda c: c["last_comment_at"], reverse=True)
    fyi_list = fyi_list[:8]
    candidates = action_list
    if not candidates and not fyi_list and not finished_list:
        # 本轮没有任何新动静（待办已空、仅供区也都被记账过）→ 保持静默，不打扰
        return 0
    fresh = {c["url"] for c in action_list if state.get(c["url"]) != c["last_comment_at"]}

    today = REPORTS / date.today().isoformat()
    today.mkdir(parents=True, exist_ok=True)
    (today / "threads.json").write_text(json.dumps(candidates, ensure_ascii=False, indent=2), encoding="utf-8")

    raw = brief(candidates) if candidates else ""
    (today / "drafts.txt").write_text(raw, encoding="utf-8")
    blocks = parse_blocks(raw)

    lines = [f"📮 GitHub 巡检 {date.today().isoformat()}："
             f"{len(candidates)} 条需要回复（{len(fresh)} 条是新动静）"
             + (f"；{len(finished_list)} 条已收尾" if finished_list else "")]
    for c in candidates:
        b = blocks.get(c["url"], {})
        tag = "🆕" if c["url"] in fresh else "…"
        lines.append("")
        lines.append(f"{tag} [{c['kind']}] {c['repo']}#{c['number']} — {c['title'][:70]}")
        lines.append(f"背景：{b.get('背景') or '（模型未给出，见明细）'}")
        lines.append(f"最新进展：{b.get('最新进展') or '（模型未给出，见明细）'}")
        lines.append(f"建议：{b.get('建议下一步') or '（模型未给出，见明细）'}")
        draft = (b.get("草稿") or "").strip()
        if draft and draft.upper() != "SKIP":
            lines.append(f"英文草稿（看过再发）：{draft}")
        last = (c["voices"] or [{}])[-1]
        if last:
            snippet = " ".join((last.get("body") or "").split())[:150]
            lines.append(f"最新一条：{last.get('who')} @ {str(last.get('at'))[:10]} — {snippet}…")
        lines.append(f"链接：{c['url']}")

    if fyi_list:
        lines.append("")
        lines.append(f"—— 仅供参考（{len(fyi_list)} 条，别人在聊、没点我）——")
        for c in fyi_list:
            mark = "✅" if c.get("state") == "merged" else ("🔒" if c.get("state") == "closed" else "…")
            lines.append(f"{mark} [{c['kind']}] {c['repo']}#{c['number']} {c['title'][:60]} — {c['url']}")

    if finished_list:
        lines.append("")
        lines.append(f"—— 已收尾（{len(finished_list)} 条）——")
        for c in sorted(finished_list, key=lambda x: x["last_comment_at"], reverse=True):
            icon = "✅" if c.get("verdict") == "merged" else "🔒"
            verb = "已合并" if c.get("verdict") == "merged" else (
                "已关闭" if c.get("kind") == "issue" else "已关闭（未合入）")
            lines.append(f"{icon} [{c['kind']}] {c['repo']}#{c['number']} {c['title'][:60]} — {verb} — {c['url']}")

    if candidates or fyi_list:
        lines.append("")
        lines.append("规程：按 skill upstream-fix-protocol 走 —— 查 issue/PR 现状 → Codex+Cursor 各自评估 → "
                     "修复 → 单点测试 → 本机实例验证 → 都过了才提 PR；修不了就整理证据提 issue。")

    lines.append("")
    lines.append(f"明细：{today}")
    print("\n".join(lines))

    # fyi 也要记账，否则同一条「仅供参考」每次巡检都会重播（原实现只记 action_list）。
    state.update({c["url"]: c["last_comment_at"] for c in [*candidates, *fyi_list]})
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

    if finished_list:
        finished_seen.update({c["url"]: c["last_comment_at"] for c in finished_list})
        FINISHED.parent.mkdir(parents=True, exist_ok=True)
        FINISHED.write_text(json.dumps(finished_seen, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
