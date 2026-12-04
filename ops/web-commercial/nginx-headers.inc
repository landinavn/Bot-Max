auth_basic "Закрытый кабинет Нейрофото";
auth_basic_user_file /etc/nginx/botmax-web-closed/owners.htpasswd;
satisfy all;
add_header Cache-Control "private, no-store" always;
add_header X-Robots-Tag "noindex, nofollow" always;
add_header X-Content-Type-Options nosniff always;
add_header Referrer-Policy no-referrer always;
add_header Content-Security-Policy "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'" always;
