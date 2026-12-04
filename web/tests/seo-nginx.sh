#!/usr/bin/env bash
# Read local build files in an isolated container. No host configuration or ports.
set -euo pipefail

[[ $# -eq 1 && $1 =~ ^nginx@sha256:[a-f0-9]{64}$ ]] || {
    echo 'Usage: seo-nginx.sh nginx@sha256:<official-image-digest>' >&2
    exit 2
}
root=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
grep -q '<loc>https://app.wish-bot.ru/postcards/</loc>' "$root/web/dist/sitemap.xml"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
chmod 0755 "$tmp"
cp -r "$root/web/dist" "$tmp/site"
cp -r "$root/web/dist-account-closed" "$tmp/closed"
find "$tmp" -type d -exec chmod 0755 {} +
find "$tmp" -type f -exec chmod 0644 {} +
printf 'owner:%s\n' "$(openssl passwd -apr1 -salt seo313 synthetic-only)" > "$tmp/owners.htpasswd"
chmod 0644 "$tmp/owners.htpasswd"
sed 's@/var/www/wish-app/current@/qa/site@' "$root/web/deploy/nginx/wish-app-indexed.inc" > "$tmp/site.inc"
cp "$root/web/deploy/nginx/wish-app-storefront-only.inc" "$tmp/storefront-only.inc"
sed -e 's@/etc/nginx/botmax-web-closed/@/qa/@g' -e 's@/srv/botmax-web-closed/current/@/qa/closed/@g' \
    "$root/ops/web-commercial/nginx-account.inc" > "$tmp/account.inc"
sed 's@/etc/nginx/botmax-web-closed/@/qa/@g' "$root/ops/web-commercial/nginx-headers.inc" > "$tmp/headers.inc"
cat > "$tmp/nginx.conf" <<'NGINX'
pid /tmp/seo-nginx.pid;
error_log stderr error;
events {}
http {
    include /etc/nginx/mime.types;
    access_log off;
    server {
        listen 127.0.0.1:8080;
        server_name app.wish-bot.ru;
        include /qa/site.inc;
        include /qa/account.inc;
        location = /prodamus/webhook { return 200 webhook-fixture; }
    }
    server {
        listen 127.0.0.1:8081;
        server_name app.wish-bot.ru;
        include /qa/site.inc;
        include /qa/storefront-only.inc;
        location ^~ /.well-known/acme-challenge/ { return 200 challenge-fixture; }
        location = /api/existing-callback { return 200 webhook-fixture; }
    }
}
NGINX
cat > "$tmp/assertions.sh" <<'SH'
set -eu
nginx -t -c /qa/nginx.conf
nginx -c /qa/nginx.conf
base=http://127.0.0.1:8080
request() { curl --noproxy '*' -sS --max-time 2 "$@"; }
status() { request -o /dev/null -w '%{http_code}' "$@"; }
[ "$(status "$base/postcards")" = 301 ]
[ "$(status "$base/postcards/index.html")" = 308 ]
[ "$(request -L -o /dev/null -w '%{url_effective}' "$base/postcards")" = "$base/postcards/" ]
[ "$(status "$base/postcards/")" = 200 ]
[ "$(status "$base/blog/karta-zhelaniy-2027/")" = 200 ]
[ "$(status "$base/account")" = 401 ]
[ "$(status "$base/api/v1/admin/articles")" = 401 ]
[ "$(status "$base/__account-test/inbox")" = 404 ]
[ "$(status "$base/unknown")" = 404 ]
[ "$(request "$base/prodamus/webhook")" = webhook-fixture ]
public_headers=$(request -D - -o /dev/null "$base/postcards/")
! printf '%s\n' "$public_headers" | grep -qi 'x-robots-tag:.*noindex'
[ "$(status "$base/sitemap.xml")" = 200 ]
[ "$(status "$base/robots.txt")" = 200 ]
asset=$(find /qa/site/assets -type f -name '*.js' | head -1)
request -D - -o /dev/null "$base/assets/${asset##*/}" | grep -iq 'Cache-Control:.*immutable'
[ "$(status -H 'Range: bytes=0-63' "$base/media/works/santa-family.mp4")" = 206 ]
base=http://127.0.0.1:8081
for route in /account /login/ /orders/ /admin/ /api/v1/me /media/private/synthetic-probe; do
    [ "$(status "$base$route")" = 404 ]
    request -D - -o /dev/null "$base$route" | grep -iq 'x-robots-tag:.*noindex'
done
[ "$(status "$base/ded-moroz/")" = 200 ]
[ "$(request "$base/.well-known/acme-challenge/test")" = challenge-fixture ]
[ "$(request "$base/api/existing-callback")" = webhook-fixture ]
echo 'PASS indexed storefront redirects and cache, protected editor and original webhook path'
SH
docker run --rm --pull=never --network none --pids-limit 32 --memory 96m \
    --mount "type=bind,src=$tmp,dst=/qa,readonly" \
    --entrypoint /bin/sh "$1" /qa/assertions.sh
