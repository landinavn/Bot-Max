# Place after account.inc and before the private-route fallback in the app HTTPS vhost.
location ~ "^/api/v1/commerce/editor/[a-f0-9-]{36}/photo/[a-f0-9-]{36}$" {
    include /etc/nginx/botmax-web-owner/headers.inc;
    client_max_body_size 8m;
    proxy_pass http://unix:/run/botmax-web-owner.sock;
    proxy_set_header Host app.wish-bot.ru;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Real-IP "";
    proxy_set_header Authorization "";
    proxy_hide_header X-Robots-Tag;
    proxy_hide_header Cache-Control;
    proxy_hide_header X-Content-Type-Options;
    proxy_redirect off;
}
location ~ "^/api/v1/(?:commerce/(?:packages|checkout(?:/[a-f0-9-]{36}(?:/reconcile)?)?|postcards/trial|editor(?:/[a-f0-9-]{36}(?:/[^/]+(?:/[^/]+){0,4})?)?)|account/works/[a-f0-9-]{36}/(?:download|content)|admin/commerce(?:[.]csv)?)$" {
    include /etc/nginx/botmax-web-owner/headers.inc;
    client_max_body_size 16k;
    proxy_pass http://unix:/run/botmax-web-owner.sock;
    proxy_set_header Host app.wish-bot.ru;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Real-IP "";
    proxy_set_header Authorization "";
    proxy_hide_header X-Robots-Tag;
    proxy_hide_header Cache-Control;
    proxy_hide_header X-Content-Type-Options;
    proxy_redirect off;
}
