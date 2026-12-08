# Optional working owner cabinet. Include beside nginx-account.inc in wish-app.
location ~ ^/account/(?:orders|works|balance|admin)$ {
    rewrite ^ /account last;
}
location ~ ^/api/v1/(?:commerce/|account/(?:overview$|orders(?:/|$)|works(?:/|$)|entitlements$)|admin/(?:fulfillment(?:/|$)|commerce(?:\.csv)?$)) {
    include /etc/nginx/botmax-web-closed/headers.inc;
    client_max_body_size 34m;
    proxy_pass http://127.0.0.1:4190;
    proxy_set_header Host app.wish-bot.ru;
    proxy_set_header X-Forwarded-For "";
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header Authorization "";
    proxy_redirect off;
    access_log off;
}
