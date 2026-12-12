#!/usr/bin/env bash
# Synthetic checks in an isolated container. No host configuration or listeners.
set -euo pipefail

[[ $# -eq 1 && $1 =~ ^nginx@sha256:[a-f0-9]{64}$ ]] || {
    echo 'Usage: rehearse-nginx.sh nginx@sha256:<official-image-digest>' >&2
    exit 2
}
root=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
dist="$root/web/dist-account-closed"
[[ -f "$dist/closed-account/index.html" && -d "$dist/assets" ]] || exit 2
image=$1
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
chmod 0755 "$tmp"
mkdir "$tmp/site"
cp -r -- "$dist" "$tmp/site/new"
cp -r -- "$dist" "$tmp/site/old"
sed -i 's/Личный кабинет Нейрофото/Предыдущий синтетический релиз/' "$tmp/site/old/closed-account/index.html"
ln -s new "$tmp/site/current"
find "$tmp/site" -type d -exec chmod 0755 {} +
find "$tmp/site" -type f -exec chmod 0644 {} +
printf 'owner:%s\n' "$(openssl passwd -apr1 -salt closed31 synthetic-only)" > "$tmp/owners.htpasswd"
chmod 0644 "$tmp/owners.htpasswd"
sed 's@/etc/nginx/botmax-web-closed/@/rehearsal/@g' "$root/ops/web-commercial/nginx-headers.inc" > "$tmp/headers.inc"
sed -e 's@/etc/nginx/botmax-web-closed/@/rehearsal/@g' -e 's@/srv/botmax-web-closed/current/@/closed-account-build/current/@g' \
    "$root/ops/web-commercial/nginx-account.inc" > "$tmp/account.inc"
sed 's@/etc/nginx/botmax-web-closed/@/rehearsal/@g'     "$root/ops/web-commercial/nginx-commerce.inc" > "$tmp/commerce.inc"
cat > "$tmp/nginx.conf" <<'NGINX'
pid /tmp/closed-nginx.pid;
error_log stderr error;
events {}
http {
    include /etc/nginx/mime.types;
    access_log off;
    server {
        listen 127.0.0.1:8080;
        server_name app.wish-bot.ru;
        include /rehearsal/account.inc;
        location = /prodamus/webhook { return 200 webhook-fixture; }
        location / { return 404; }
    }
    server {
        listen 127.0.0.1:8081;
        server_name app.wish-bot.ru;
        include /rehearsal/account.inc;
        include /rehearsal/commerce.inc;
        location = /prodamus/webhook { return 200 webhook-fixture; }
        location / { return 404; }
    }
    server {
        listen 127.0.0.1:4190;
        location / { return 200 "$http_host|$http_authorization"; }
    }
}
NGINX
cat > "$tmp/check.sh" <<'CONTAINER'
#!/bin/sh
set -eu
nginx -t -c /rehearsal/nginx.conf
nginx -c /rehearsal/nginx.conf
sleep 1
endpoint=http://127.0.0.1:8080
authorization="Authorization: Basic $(printf 'owner:synthetic-only' | base64)"
status() {
    curl --noproxy '*' -sS -o /dev/null --max-time 3 -w '%{http_code}' "$@"
}
check() {
    label=$1 expected=$2 actual=$3
    if [ "$expected" != "$actual" ]; then
        printf 'FAIL %s (expected %s, got %s)\n' "$label" "$expected" "$actual" >&2
        exit 1
    fi
}
check account_private 401 "$(status "$endpoint/account")"
check api_private 401 "$(status "$endpoint/api/v1/me")"
check balance_private 401 "$(status "$endpoint/api/v1/account/image-balance")"
check statistics_private 401 "$(status "$endpoint/api/v1/admin/site-stats")"
check balance_proxy 200 "$(status --header "$authorization" "$endpoint/api/v1/account/image-balance")"
check statistics_proxy 200 "$(status --header "$authorization" "$endpoint/api/v1/admin/site-stats")"
check owner_access 200 "$(status --header "$authorization" "$endpoint/account")"
check proxy_boundary 'app.wish-bot.ru|' "$(curl --noproxy '*' -fsS --header "$authorization" "$endpoint/api/v1/me")"
check sales_closed 404 "$(status --header "$authorization" "$endpoint/api/v1/commerce/offers")"
working=http://127.0.0.1:8081
check working_customer_private 401 "$(status "$working/account/orders")"
check working_customer_route 200 "$(status --header "$authorization" "$working/account/orders")"
check working_api_private 401 "$(status "$working/api/v1/commerce/packages")"
check working_api_proxy 'app.wish-bot.ru|' "$(curl --noproxy '*' -fsS --header "$authorization" "$working/api/v1/commerce/packages")"
check working_admin_private 401 "$(status "$working/api/v1/admin/commerce.csv")"
check working_admin_proxy 'app.wish-bot.ru|' "$(curl --noproxy '*' -fsS --header "$authorization" "$working/api/v1/admin/commerce.csv")"
check working_webhook 'webhook-fixture' "$(curl --noproxy '*' -fsS "$working/prodamus/webhook")"
check module_fixtures_hidden 404 "$(status --header "$authorization" "$endpoint/__account-test/inbox")"
check unchanged_webhook 'webhook-fixture' "$(curl --noproxy '*' -fsS "$endpoint/prodamus/webhook")"
asset=$(find /closed-account-build/current/assets -name '*.js' | head -1)
[ -f "$asset" ]
check asset_private 401 "$(status "$endpoint/account/assets/${asset##*/}")"
check asset_available 200 "$(status --header "$authorization" "$endpoint/account/assets/${asset##*/}")"
headers=$(curl --noproxy '*' -fsS -D - -o /dev/null --header "$authorization" "$endpoint/account")
printf '%s\n' "$headers" | grep -iq 'X-Robots-Tag: noindex, nofollow'
printf '%s\n' "$headers" | grep -iq "frame-ancestors 'none'"
curl --noproxy '*' -fsS --header "$authorization" "$endpoint/account" | grep -q 'Личный кабинет Нейрофото'
ln -s old /closed-account-build/current.next
mv -Tf /closed-account-build/current.next /closed-account-build/current
curl --noproxy '*' -fsS --header "$authorization" "$endpoint/account" | grep -q 'Предыдущий синтетический релиз'
check rollback_private 401 "$(status "$endpoint/account")"
check rollback_webhook 'webhook-fixture' "$(curl --noproxy '*' -fsS "$endpoint/prodamus/webhook")"
echo 'PASS isolated_nginx_basic_auth_api_cache_headers_and_webhook'
echo 'PASS atomic_site_rollback'
CONTAINER
docker run --rm --pull=never --network none --pids-limit 32 --memory 96m \
    --mount "type=bind,src=$tmp,dst=/rehearsal,readonly" \
    --mount "type=bind,src=$tmp/site,dst=/closed-account-build" \
    --entrypoint /bin/sh "$image" /rehearsal/check.sh
