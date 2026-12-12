auth_basic "Bot-Max owner cabinet";
auth_basic_user_file /etc/nginx/botmax-web-owner/owners.htpasswd;
satisfy all;
access_log off;
add_header Cache-Control "private, no-store" always;
add_header X-Robots-Tag "noindex, nofollow" always;
add_header X-Content-Type-Options nosniff always;
add_header Referrer-Policy no-referrer always;
add_header Content-Security-Policy "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'" always;
