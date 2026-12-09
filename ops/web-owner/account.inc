# Insert before the existing private-route block in the app.wish-bot.ru HTTPS vhost only.
location ~ ^/account(?:/|/(?:orders|works|balance|linking|admin)/?)?$ {
    include /etc/nginx/botmax-web-owner/headers.inc;
    default_type text/html;
    alias /srv/botmax-web-owner/closed-account/index.html;
}
location ^~ /account/assets/ {
    include /etc/nginx/botmax-web-owner/headers.inc;
    alias /srv/botmax-web-owner/assets/;
    autoindex off;
    disable_symlinks on;
}
location ~ "^/api/v1/(?:me|auth/(?:csrf|privacy-notice|email/(?:request|verify)|logout(?:-all)?)|account/(?:owner-mode|identities|overview|entitlements|image-balance|max-link/(?:status|start|confirm|cancel)|(?:orders|works)(?:/[a-f0-9-]{36})?|privacy/(?:status|documents(?:/[a-f0-9-]{36})?|challenge|decision|withdraw|history|deletion-info))|admin/owner-cabinet)$" {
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
