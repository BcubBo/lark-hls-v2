#!/bin/bash
# 将 stable 强推到 GitHub main（仅稳定版发布）。
# 日常提交：git push gitea main
# 发稳定版：
#   git branch -f stable main && git push gitea stable && bash scripts/publish-stable.sh
# 凭据：~/workspace/secrets-archive/github-pat-lark-hls（单行 ghp_ PAT，600）
# 2026-12-09 起弃用内嵌凭据（GitHub 拒密码式认证，旧内嵌值已死）——令牌一律走档案柜文件，
# 推送后立即摘除 github 远端，令牌不落 .git/config。
set -euo pipefail
REPO="${REPO_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
cd "$REPO"
TOKEN_FILE="${GITHUB_PAT_FILE:-$HOME/workspace/secrets-archive/github-pat-lark-hls}"
[ -r "$TOKEN_FILE" ] || { echo "token file missing: $TOKEN_FILE"; exit 1; }
IFS= read -r TOKEN < "$TOKEN_FILE" || true
[ -n "$TOKEN" ] || { echo "token file empty"; exit 1; }
git remote remove github 2>/dev/null || true
git remote add github "https://bcubbo:${TOKEN}@ghfast.top/https://github.com/BcubBo/lark-hls-v2.git"
# 泄漏闸门：发布树里出现令牌字面/内网地址即拒发（公开仓安全规约；本文件自身含规则字面，排除自扫）
if git grep -qE 'ghp_[A-Za-z0-9]{20,}|github_pat_|100\.89\.101|49\.233\.206' stable -- ':(exclude)scripts/publish-stable.sh' 2>/dev/null; then
  echo "leak gate: 敏感字面命中，拒绝发布"; exit 1
fi
# 发布=快照制（2026-12-09）：github「仅稳定版」字面执行——从 stable 树造单提交 orphan 快照
# 强推 main，公开面永远只有一个干净提交、零历史面（史内敏感残留整体绝迹）；全量史只留 gitea 真源。
TREE=$(git rev-parse 'stable^{tree}')
SNAP=$(git -c user.name=mem0x-local -c user.email=mem0x-local@localhost commit-tree "$TREE" -m "lark-hls-v2 $(git rev-parse --short stable) — stable snapshot")
git -c http.sslVerify=false push --force github "$SNAP:main"
git remote remove github 2>/dev/null || true
echo "published: https://github.com/BcubBo/lark-hls-v2 (snapshot $SNAP)"
