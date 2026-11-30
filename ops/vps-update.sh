#!/usr/bin/env bash
set -euo pipefail
umask 027

root=/opt/websiteshop
control="$root/control"
repo="$root/source"
releases="$root/releases"
envfile="$root/.env"
state="$root/current"
branch=main

exec 9>"$root/update.lock"
flock -n 9 || exit 0
if [[ "${1:-}" != "--initial" && ! -f "$control/request" ]]; then
    exit 0
fi
rm -f "$control/request"

result() {
    local temporary
    temporary=$(mktemp "$control/.result.XXXXXX")
    printf '%s\n' "$1" >"$temporary"
    chown 10001:10001 "$temporary"
    mv -fT "$temporary" "$control/result"
}
trap 'result "به‌روزرسانی ناموفق بود. گزارش سرویس سرور را بررسی کن."' ERR

compose() {
    local sha=$1
    shift
    SHOP_ENV_FILE="$envfile" SITE_CONTROL_DIR="$control" docker compose \
        --env-file "$envfile" --project-name navara -f "$releases/$sha/compose.yaml" "$@"
}

git -C "$repo" fetch --no-tags origin "refs/heads/$branch"
target=$(git -C "$repo" rev-parse --verify 'FETCH_HEAD^{commit}')
previous=
if [[ -f "$state" ]]; then
    previous=$(cat "$state")
    if [[ "$previous" == "$target" ]]; then
        result "سایت روی آخرین نسخه است."
        exit 0
    fi
    git -C "$repo" merge-base --is-ancestor "$previous" "$target"
fi

if [[ ! -d "$releases/$target" ]]; then
    stage=$(mktemp -d "$releases/.release.XXXXXX")
    git -C "$repo" archive "$target" | tar -x -C "$stage"
    mv "$stage" "$releases/$target"
fi

if compose "$target" build && compose "$target" up -d --wait --wait-timeout 90; then
    printf '%s\n' "$target" >"$state.tmp"
    mv "$state.tmp" "$state"
    result "سایت به نسخه ${target:0:8} به‌روزرسانی شد."
elif [[ -n "$previous" ]] && compose "$previous" build && compose "$previous" up -d --wait --wait-timeout 90; then
    result "نسخه جدید بالا نیامد. نسخه قبلی دوباره فعال شد."
    exit 1
else
    result "نسخه جدید بالا نیامد. وضعیت کانتینرها را روی سرور بررسی کن."
    exit 1
fi
