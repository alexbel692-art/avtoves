#!/usr/bin/env bash
# Сервер Ubuntu перед АвтоВес: домен, HTTPS и выход в интернет для приложения водителя и кабинета логиста.
#   sudo bash deploy/proxy.sh ves.example.ru 192.168.1.50:8790
# Первый параметр — домен (должен указывать на внешний адрес этого сервера, порты 80 и 443 открыты).
# Второй — адрес компьютера с АвтоВес в локальной сети и его ВНЕШНИЙ порт (server.public_port, по умолчанию 8790).
# Основной порт АвтоВес (рабочее место оператора, светофоры, настройки) сюда указывать нельзя.
set -euo pipefail

DOMAIN="${1:-}"
UPSTREAM="${2:-}"
if [ "$(id -u)" -ne 0 ]; then echo "Запустите через sudo." >&2; exit 1; fi
if [ -z "$DOMAIN" ] || ! [[ "$UPSTREAM" =~ ^[0-9A-Za-z.-]+:[0-9]+$ ]]; then
  echo "Использование: sudo bash deploy/proxy.sh ДОМЕН АДРЕС_АВТОВЕС:ВНЕШНИЙ_ПОРТ" >&2; exit 1
fi

case "$DOMAIN" in
  ваш-домен*|ves.example.ru|*example*)
    echo "«$DOMAIN» — это пример из инструкции. Укажите свой настоящий домен." >&2; exit 1;;
esac
# Домен на кириллице (например, в зоне .рф) переводим в запись, понятную сертификату (Punycode)
if printf '%s' "$DOMAIN" | LC_ALL=C grep -q '[^ -~]'; then
  DOMAIN="$(python3 -c 'import sys; print(sys.argv[1].encode("idna").decode())' "$DOMAIN")"
  echo "Домен в записи Punycode: $DOMAIN"
fi

apt-get update -y
apt-get install -y nginx certbot python3-certbot-nginx curl

if ! curl -fsS -m 5 "http://$UPSTREAM/api/ping" >/dev/null; then
  echo "АвтоВес не отвечает по адресу http://$UPSTREAM. Проверьте адрес, внешний порт и брандмауэр Windows." >&2; exit 1
fi
if curl -fsS -m 5 -o /dev/null "http://$UPSTREAM/api/op/status" 2>/dev/null; then
  echo "Это основной порт АвтоВес. Укажите внешний порт (public_port), иначе управление весовой окажется в интернете." >&2; exit 1
fi

cat > /etc/nginx/conf.d/avtoves-limits.conf <<EOF
limit_req_zone \$binary_remote_addr zone=avtoves_login:10m rate=20r/m;
limit_req_zone \$binary_remote_addr zone=avtoves_all:10m rate=20r/s;
EOF
# Не показывать версию nginx (в Ubuntu эта строка уже есть в nginx.conf, часто закомментирована)
if ! grep -Eq '^[[:space:]]*server_tokens[[:space:]]+off;' /etc/nginx/nginx.conf; then
  if grep -Eq '^[[:space:]]*#[[:space:]]*server_tokens' /etc/nginx/nginx.conf; then
    sed -i -E 's/^([[:space:]]*)#[[:space:]]*server_tokens.*/\1server_tokens off;/' /etc/nginx/nginx.conf
  elif ! grep -Eq '^[[:space:]]*server_tokens' /etc/nginx/nginx.conf; then
    sed -i -E 's/^([[:space:]]*)http[[:space:]]*\{/\1http {\n\tserver_tokens off;/' /etc/nginx/nginx.conf
  fi
fi
# Запросы не на наш домен (сканеры по голому IP) — сбрасываем без ответа
cat > /etc/nginx/sites-available/avtoves-default <<EOF
server {
    listen 80 default_server;
    server_name _;
    return 444;
}
EOF
ln -sf /etc/nginx/sites-available/avtoves-default /etc/nginx/sites-enabled/avtoves-default
cat > /etc/nginx/sites-available/avtoves <<EOF
server {
    listen 80;
    server_name $DOMAIN;
    client_max_body_size 8m;   # фото пломбы с телефона водителя
    limit_req zone=avtoves_all burst=60 nodelay;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;
    add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;

    location ~ ^/api/(app|logist)/login\$ {
        limit_req zone=avtoves_login burst=10 nodelay;
        proxy_pass http://$UPSTREAM;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
    location / {
        proxy_pass http://$UPSTREAM;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 60s;
    }
}
EOF
ln -sf /etc/nginx/sites-available/avtoves /etc/nginx/sites-enabled/avtoves
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl reload nginx
# Сертификат Let's Encrypt (продлевается сам), переход на HTTPS и HSTS: браузер больше не откроет сайт по HTTP
certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos --register-unsafely-without-email --redirect --hsts
systemctl enable --now certbot.timer 2>/dev/null || true
certbot renew --dry-run >/dev/null 2>&1 && echo "Автопродление сертификата проверено" \
  || echo "Внимание: проверка автопродления не прошла — смотрите: sudo certbot renew --dry-run" >&2

echo
echo "Готово. Кабинет логиста: https://$DOMAIN/logist"
echo "Адрес сервера для приложения водителя: $DOMAIN"
