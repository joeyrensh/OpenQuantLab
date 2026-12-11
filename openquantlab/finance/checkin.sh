#!/usr/bin/env bash
set -euo pipefail

SRC_DIR="./openquantlab"
DST_DIR="./git-repo/openquantlab/openquantlab"
RELEASE_VERSION=""

usage() {
    cat <<'EOF'
用法:
  ./sync_release.sh [-r|--release <版本号>]

参数:
  -r, --release <version>   同步推送 master 后，在 GitHub Releases 创建对应版本（如 v0.1.0 或 0.1.0）
                            若同名 Release 或远端/本地 tag 已存在，会先删除再重新发布
  -h, --help                显示帮助信息

默认行为:
  不指定 --release 时，仅复制代码、提交并推送到 origin master。
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -r|--release)
            if [[ -z "${2:-}" ]]; then
                echo "错误：$1 需要指定版本号" >&2
                usage
                exit 1
            fi
            RELEASE_VERSION="$2"
            shift 2
            ;;
        --release=*)
            RELEASE_VERSION="${1#*=}"
            if [[ -z "$RELEASE_VERSION" ]]; then
                echo "错误：--release= 后面不能为空" >&2
                usage
                exit 1
            fi
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "错误：未知参数 $1" >&2
            usage
            exit 1
            ;;
    esac
done

if [[ -n "$RELEASE_VERSION" ]]; then
    if [[ "$RELEASE_VERSION" != v* ]]; then
        RELEASE_TAG="v${RELEASE_VERSION}"
    else
        RELEASE_TAG="$RELEASE_VERSION"
    fi
    if ! [[ "$RELEASE_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$ ]]; then
        echo "错误：版本号格式不合法（收到: '$RELEASE_VERSION'），请使用如 1.0.0 或 v1.0.0" >&2
        exit 1
    fi
    if ! command -v gh >/dev/null 2>&1; then
        echo "错误：未检测到 GitHub CLI (gh)，请先安装并执行 'gh auth login'" >&2
        exit 1
    fi
fi

# 清空目标
rm -rf "${DST_DIR:?}"/*
mkdir -p "$DST_DIR"

# 复制 finance 下除了 cnstockinfo/usstockinfo 的内容
mkdir -p "$DST_DIR/finance"
for item in "$SRC_DIR/finance"/*; do
    name=$(basename "$item")
    if [ "$name" != "cnstockinfo" ] && [ "$name" != "usstockinfo" ]; then
        cp -r "$item" "$DST_DIR/finance/"
    fi
done
if [ -e "$SRC_DIR/finance/.gitignore" ]; then
    cp -r "$SRC_DIR/finance/.gitignore" "$DST_DIR/finance/"
fi

# 处理 cnstockinfo 和 usstockinfo
for special in cnstockinfo usstockinfo; do
    src="$SRC_DIR/finance/$special"
    dst="$DST_DIR/finance/$special"
    if [ -d "$src" ]; then
        mkdir -p "$dst"
        # 只复制非 stock_*.csv 和 gz_*.csv 文件
        find "$src" -maxdepth 1 -type f ! -name 'stock_*.csv' ! -name 'gz_*.csv' -exec cp {} "$dst/" \;
        # 复制子目录（如果有）
        find "$src" -mindepth 1 -type d -exec mkdir -p "$dst"/{} \;
    fi
done

printf "mail_name,mail_password\nmail_name1\n" > "$DST_DIR/finance/conf/mail.conf"

cd "$DST_DIR"
git add .
git status

if git diff --cached --quiet; then
    echo "没有新的代码变更需要提交。"
else
    git commit -m "update"
fi

git push origin master

# 仅在传入 --release 时创建 GitHub Release；若已存在则先删旧 Release 与远端/本地 tag
if [[ -n "${RELEASE_TAG:-}" ]]; then
    if gh release view "$RELEASE_TAG" >/dev/null 2>&1; then
        echo "检测到已存在的 Release ($RELEASE_TAG)，正在删除旧 Release 及远端 tag..."
        gh release delete "$RELEASE_TAG" --yes --cleanup-tag
    elif git ls-remote --exit-code --tags origin "refs/tags/$RELEASE_TAG" >/dev/null 2>&1; then
        echo "检测到已存在的远端 tag ($RELEASE_TAG)，正在删除..."
        git push origin ":refs/tags/$RELEASE_TAG"
    fi

    if git rev-parse -q --verify "refs/tags/$RELEASE_TAG" >/dev/null 2>&1; then
        echo "检测到已存在的本地 tag ($RELEASE_TAG)，正在删除..."
        git tag -d "$RELEASE_TAG"
    fi

    echo "正在创建并发布 GitHub Release: $RELEASE_TAG ..."
    gh release create "$RELEASE_TAG" \
        --target master \
        --title "$RELEASE_TAG" \
        --notes "Release $RELEASE_TAG from master"
    echo "GitHub Release $RELEASE_TAG 发布完成。"
fi