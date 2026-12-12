# Include only inside the reviewed HTTPS server app.wish-bot.ru.
location = /account {
    include /etc/nginx/botmax-web-closed/headers.inc;
    default_type text/html;
    alias /srv/botmax-web-closed/current/closed-account/index.html;
}
location ^~ /account/assets/ {
    include /etc/nginx/botmax-web-closed/headers.inc;
    alias /srv/botmax-web-closed/current/assets/;
    autoindex off;
}
location ~ ^/api/v1/(?:me$|auth/(?:csrf|email/(?:request|verify)|logout(?:-all)?)$|account/(?:identities$|image-balance$|max-link/|privacy/)|admin/(?:articles(?:/publish)?|site-stats)$) {
    include /etc/nginx/botmax-web-closed/headers.inc;
    client_max_body_size 64k;
    proxy_pass http://127.0.0.1:4190;
    proxy_set_header Host app.wish-bot.ru;
    proxy_set_header X-Forwarded-For "";
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header Authorization "";
    proxy_redirect off;
    access_log off;
}
