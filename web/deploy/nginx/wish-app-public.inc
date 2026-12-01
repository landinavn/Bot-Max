# Apply only to the existing HTTPS server for app.wish-bot.ru after approval.
# Replace the corresponding preview directives and keep TLS, ACME and security headers.
# Remove preview auth_basic_user_file, X-Robots-Tag and private/no-store declarations.
root /var/www/wish-app/current;
index index.html;
autoindex off;
auth_basic off;
gzip on;
gzip_types text/css application/javascript application/xml;
error_page 404 /404.html;
location / {
    try_files $uri $uri/index.html =404;
}
