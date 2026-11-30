#!/usr/bin/env python3
from __future__ import annotations
import json, os, urllib.request
from pathlib import Path

MARKER = "<!-- qwen-pr-reviewer -->"

def gh_api(url: str, token: str, method: str = "GET", payload: dict | None = None, accept: str = "application/vnd.github+json"):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ai-hub-pr-reviewer",
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return raw if "diff" in accept else json.loads(raw)

def call_qwen(api_key: str, agents_md: str, pr_title: str, pr_body: str, diff_text: str) -> str:
    sys_prompt = (
        "你是个人 OS 中枢仓库（ai-hub）的独立代码审核助手。请严格对照以下 AGENTS.md 规范，"
        "对本次 Pull Request 的代码差异进行高信噪比中文审查：\n\n"
        f"{agents_md[:6000]}\n\n"
        "请按以下固定格式输出（总字数控制在 350 字以内，直击要点）：\n"
        "### 1. 审核结论：[通过 / 建议微调 / 存在红线风险]\n"
        "### 2. 红线合规检查\n"
        "- 密钥与隐私隔离（是否混入真实密钥、.env 或静态业务数据）：...\n"
        "- 架构边界（是否违规引入重型框架或破坏单文件/回环隔离）：...\n"
        "### 3. 代码逻辑与潜在 Bug 提示\n"
        "- （列出 1-3 条具体改进建议；若无明显问题则写「未发现明显逻辑缺陷」）"
    )
    user_prompt = f"PR 标题：{pr_title}\nPR 描述：{pr_body or '无'}\n\n代码差异（Diff）：\n```diff\n{diff_text[:16000]}\n```"
    body = {
        "model": os.environ.get("QWEN_REVIEW_MODEL", "qwen-plus"),
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        return res["choices"][0]["message"]["content"].strip()

def main() -> int:
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    qwen_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")

    if not qwen_key:
        print("未配置 DASHSCOPE_API_KEY，跳过千问自动代码审核。")
        return 0
    if not (gh_token and event_path and repo and Path(event_path).exists()):
        print("缺少 GitHub PR 上下文环境变量，跳过。")
        return 0

    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    pr = event.get("pull_request")
    if not pr:
        return 0

    pr_num = pr["number"]
    diff_text = gh_api(f"https://api.github.com/repos/{repo}/pulls/{pr_num}", gh_token, accept="application/vnd.github.v3.diff")
    agents_md = Path("AGENTS.md").read_text(encoding="utf-8") if Path("AGENTS.md").exists() else ""

    review_md = call_qwen(qwen_key, agents_md, pr.get("title", ""), pr.get("body", ""), diff_text)
    comment_body = f"{MARKER}\n## 🤖 千问独立代码审核报告\n\n{review_md}\n\n---\n*由 GitHub Actions 自动触发 · 跨模型交叉审查（Codex 编写 / 千问审核）*"

    comments_url = f"https://api.github.com/repos/{repo}/issues/{pr_num}/comments"
    existing = gh_api(comments_url, gh_token)
    target_id = next((c["id"] for c in existing if MARKER in c.get("body", "")), None)

    if target_id:
        gh_api(f"https://api.github.com/repos/{repo}/issues/comments/{target_id}", gh_token, method="PATCH", payload={"body": comment_body})
    else:
        gh_api(comments_url, gh_token, method="POST", payload={"body": comment_body})

    print(f"已完成 PR #{pr_num} 的千问自动审核评论。")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
