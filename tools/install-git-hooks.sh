#!/bin/sh
# 把 harness/hermit 的 commit-msg 三段式校验装进某个 git 仓库。
# 用法：
#   sh tools/install-git-hooks.sh                # 装到本脚本所在仓库
#   sh tools/install-git-hooks.sh /path/to/repo  # 装到指定仓库
# 说明：直接复制到 <repo>/.git/hooks/commit-msg，不修改 core.hooksPath，
#       避免覆盖仓库已有的 hooks 配置；重复执行会覆盖旧版本（幂等）。
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
repo_root=$(CDPATH= cd -- "$script_dir/.." && pwd)
target=${1:-$repo_root}

hook_src="$repo_root/config/rules/commit-msg"
if [ ! -f "$hook_src" ]; then
  echo "找不到 hook 源文件：$hook_src" >&2
  exit 1
fi

git -C "$target" rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
  echo "不是 git 仓库：$target" >&2
  exit 1
}

hooks_dir=$(git -C "$target" rev-parse --git-path hooks)
case "$hooks_dir" in
  /*) ;;
  *) hooks_dir="$target/$hooks_dir" ;;
esac

mkdir -p "$hooks_dir"
cp "$hook_src" "$hooks_dir/commit-msg"
chmod +x "$hooks_dir/commit-msg"

echo "已安装 commit-msg -> $hooks_dir/commit-msg"
echo "自测：git commit --allow-empty -m 'x' 应被拒绝（缺三段式）"
