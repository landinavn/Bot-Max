# Inside the app.wish-bot.ru HTTPS virtual host with no active Web cabinet.
# Preserve the exact existing ACME and payment locations from the reviewed vhost.
location ~ ^/(?:account|login|orders|admin|api)(?:/|$) {
    add_header X-Robots-Tag "noindex, nofollow" always;
    add_header Cache-Control "private, no-store" always;
    return 404;
}

location ^~ /media/private/ {
    add_header X-Robots-Tag "noindex, nofollow" always;
    add_header Cache-Control "private, no-store" always;
    return 404;
}
