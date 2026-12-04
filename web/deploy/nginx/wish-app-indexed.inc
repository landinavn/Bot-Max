# Public storefront locations for the app.wish-bot.ru HTTPS server ONLY.
# Keep the existing authenticated account and API locations and their noindex headers.
# Never add this include to a password-protected preview or the closed account server.
root /var/www/wish-app/current;
autoindex off;
index index.html;

location / {
    auth_basic off;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;
    add_header Cache-Control "public, max-age=0, must-revalidate" always;
    error_page 404 /404.html;
    if ($request_uri ~ "^/index\.html(?:\?|$)") { return 308 /$is_args$args; }
    if ($request_uri ~ "^(/[^?]+)/index\.html(?:\?|$)") { return 308 $1/$is_args$args; }
    try_files $uri $uri/ =404;
}

location ^~ /assets/ {
    auth_basic off;
    add_header Cache-Control "public, max-age=31536000, immutable";
    add_header X-Content-Type-Options nosniff always;
    try_files $uri =404;
}

location ^~ /media/ {
    auth_basic off;
    add_header Cache-Control "public, max-age=86400";
    add_header X-Content-Type-Options nosniff always;
    try_files $uri =404;
}

location = /404.html {
    internal;
    add_header X-Robots-Tag "noindex, nofollow" always;
}

location ^~ /__account-test/ { return 404; }
location = /__account-test { return 404; }
