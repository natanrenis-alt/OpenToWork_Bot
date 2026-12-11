# Деплой на VPS (Docker Compose)

OpenToWork на собственном сервере: PostgreSQL + бот + воркер под Docker,
всё из одного файла [docker-compose.prod.yml](docker-compose.prod.yml).
Инструкция — с чистого Ubuntu 22.04/24.04 до работающего бота, примерно
15–20 минут. Проверка того, что всё живо, — как на Railway: `/health`
обоих сервисов (только на localhost сервера).

## Что получится

```
                VPS (Ubuntu 22.04/24.04)
                ┌─────────────────────────────────────────────┐
   только SSH ─►│  ufw: входящие закрыты, кроме 22            │
   (порт 22)    │                                             │
                │  docker compose -f docker-compose.prod.yml  │
                │  ┌───────────┐   ┌───────────────────────┐  │
                │  │ postgres  │◄──┤ bot   :8080 → 127.0.0.1│  │──► Telegram
                │  │ 16-alpine │◄──┤ worker:8081 → 127.0.0.1│  │    (long polling,
                │  │ volume    │   │ restart: always        │  │     исходящие)
                │  └───────────┘   └───────────────────────┘  │
                └─────────────────────────────────────────────┘
```

- **Домен и HTTPS не нужны**: бот работает через long polling — сам
  ходит в Telegram, входящих соединений кроме SSH нет.
- **Данные переживают всё**: PostgreSQL живёт в named volume
  `pgdata_prod` — пересборка образов, `up -d --build` и ребут сервера
  его не трогают.
- **Автозапуск**: `restart: always` у всех контейнеров + включённый
  сервис Docker — после ребута VPS стек поднимается сам.
- **Здоровье видно**: `docker compose ps` (колонка STATUS `(healthy)`)
  и `curl localhost:8080/health` — та же семантика, что у healthcheck
  Railway: 503, если петля сервиса не билась дольше 5 минут.

## Требования к серверу

| Параметр | Минимум | Комфортно |
| --- | --- | --- |
| CPU | 1 vCPU | 2 vCPU |
| RAM | 1 ГБ (+ swap из шага 1.4) | 2 ГБ |
| Диск | 10 ГБ | 20 ГБ |
| ОС | Ubuntu 22.04 / 24.04 (на Debian шаги те же) | |

Стек реально занимает ~400–600 МБ RAM (питон-сервисы лёгкие, алпайновый
postgres ~100 МБ). 1 ГБ хватает только со swap — не пропускайте шаг 1.4.

## 0. Если проект уже живёт на Railway

Один токен бота — один polling. Пока старый стек работает, инстансы
будут драться за `getUpdates` (409 Conflict в логах, потеря апдейтов)
и за лидер-локи. Перед запуском на VPS погасите старый: в проекте
Railway → сервисы bot/worker → Settings → **Suspend** (или удалите
проект целиком, когда убедитесь, что на VPS всё работает).

## 1. Подготовка сервера

Зайдите по SSH под root и обновите систему:

```bash
apt update && apt upgrade -y
```

**1.1. Часовой пояс** (для читаемых логов и cron; дайджесты в 10:00 МСК
шлёт само приложение, от зоны сервера не зависят):

```bash
timedatectl set-timezone Europe/Moscow
```

**1.2. Пользователь для деплоя** (не работаем под root):

```bash
adduser deploy
usermod -aG sudo deploy        # дальше в инструкции всё через sudo
su - deploy                    # или перезайдите по SSH: ssh deploy@SERVER_IP
```

**1.3. Файрвол** — наружу только SSH:

```bash
sudo ufw allow OpenSSH
sudo ufw enable
sudo ufw status                # должно быть: 22/tcp ALLOW, больше ничего
```

Примечание для знающих: Docker обходит ufw для публикуемых портов,
поэтому в `docker-compose.prod.yml` порты БД не публикуются вовсе, а
`/health` привязан к `127.0.0.1` — снаружи не достучаться независимо
от файрвола.

**1.4. Swap** (обязательно при 1 ГБ RAM):

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
free -h                        # в строке Swap: 2.0Gi
```

## 2. Установка Docker

Официальный репозиторий (Ubuntu; для Debian замените `ubuntu` на
`debian` в двух URL):

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
  https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

sudo usermod -aG docker $USER   # docker без sudo
newgrp docker                   # или разлогиньтесь и зайдите снова
sudo systemctl enable --now docker   # автозапуск демона после ребута

docker compose version          # Docker Compose version v2.x — всё ок
```

## 3. Код на сервере

```bash
sudo mkdir -p /opt/opentowork
sudo chown $USER: /opt/opentowork
git clone https://github.com/natanrenis-alt/OpenToWork_Bot.git /opt/opentowork
cd /opt/opentowork
```

## 4. Файл .env

```bash
cp .env.example .env
nano .env        # или vim
```

Что заполнить (подробные комментарии — в самом `.env.example`):

**Обязательно** — без них бот не стартует (это проверяется на конфиге):

- `BOT_TOKEN` — токен @Opentowork12_bot;
- `ADMIN_BOT_TOKEN` — токен @hrvakslol_bot (предложка);
- `ADMIN_IDS` — ваш Telegram ID через запятую;
- `GATE_CHANNEL` / `GATE_CHAT` — канал и чат гейта подписки.

**Только для VPS** — добавьте в конец:

- `POSTGRES_PASSWORD=<пароль>` — сгенерируйте: `openssl rand -hex 16`.
  Его читает `docker-compose.prod.yml` (пользователь/база — `otw` /
  `opentowork`, можно переопределить `POSTGRES_USER`/`POSTGRES_DB`).

**Не заполняйте**:

- `DATABASE_URL` — прод-compose собирает его сам из `POSTGRES_PASSWORD`
  и **перекрывает** значение из `.env`. Строку можно оставить
  закомментированной;
- `PORT` — оставьте пустым: compose ставит бот `8080`, воркер `8081`.

**Опционально — hirify.me**: без `HIRIFY_EMAIL`/`HIRIFY_PASSWORD` воркер
просто пропускает hirify-стадию (ТГ-каналы парсятся как обычно). На VPS
достаточно заполнить `HIRIFY_EMAIL` + `HIRIFY_PASSWORD` — воркер сам
логинится, когда сессия протухнет; `HIRIFY_COOKIE` можно не заполнять.

Остальные переменные можно оставить дефолтными — это боевая конфигурация.

## 5. Запуск и проверка

```bash
docker compose -f docker-compose.prod.yml up -d --build
```

Первый билд — 1–3 минуты (pip ставит зависимости). Дальше:

```bash
docker compose -f docker-compose.prod.yml ps
```

Все три сервиса должны быть `Up`, а через ~1–2 минуты (после
`start_period`) — `Up ... (healthy)`. Проверка здоровья руками:

```bash
curl -s localhost:8080/health   # бот:    {"status":"ok","loops":{"pump":...,"tick":...,"instant":...}}
curl -s localhost:8081/health   # воркер: {"status":"ok","loops":{"pass":...}}
```

Стартовые метки в логах (как на Railway):

```bash
docker compose -f docker-compose.prod.yml logs bot | grep -E "Seed|Health-сервер"
# Seed: добавлено 20 стартовых каналов парсинга   — на пустой базе
docker compose -f docker-compose.prod.yml logs worker | grep -E "Воркер запущен|Health-сервер"
```

Финальная проверка — напишите боту `/start`, пройдите гейт подписки,
загляните в предложку @hrvakslol_bot.

## 6. Обновление версии

```bash
cd /opt/opentowork
git pull
docker compose -f docker-compose.prod.yml up -d --build
docker image prune -f          # прибрать старые слои
```

Данные в volume не трогаются. Пока образ пересобирается, старые
контейнеры продолжают работать — простой только на секунды подмены.

## 7. Бэкапы и восстановление

Бэкап — дамп PostgreSQL со сжатием, хранение последних 14 копий:

```bash
./scripts/backup_pg.sh          # сразу проверьте, что дамп создаётся
ls -lh backups/
```

По расписанию — каждый день в 04:00:

```bash
crontab -e
# добавьте строку:
0 4 * * * cd /opt/opentowork && ./scripts/backup_pg.sh >> backups/backup.log 2>&1
```

Восстановление — в **чистую** базу (перед этим сделайте свежий бэкап,
если база ещё доступна):

```bash
cd /opt/opentowork
docker compose -f docker-compose.prod.yml down
docker volume rm opentowork_pgdata_prod        # ВНИМАНИЕ: стирает текущую базу
docker compose -f docker-compose.prod.yml up -d postgres
until docker compose -f docker-compose.prod.yml exec -T postgres pg_isready -U otw >/dev/null; do sleep 2; done
gunzip -c backups/opentowork_2026-12-12_04-00.sql.gz \
  | docker compose -f docker-compose.prod.yml exec -T postgres psql -U otw -d opentowork
docker compose -f docker-compose.prod.yml up -d
```

## 8. Если что-то пошло не так

| Симптом | Причина | Лечение |
| --- | --- | --- |
| `bot` restarting, в логах про `ADMIN_IDS` | не заполнили обязательные переменные | заполните `BOT_TOKEN`, `ADMIN_BOT_TOKEN`, `ADMIN_IDS` в `.env`, затем `docker compose -f docker-compose.prod.yml up -d` |
| В логах бота `409 Conflict` | где-то живёт второй поллинг того же токена | погасите старый стек (Railway? локальный `docker compose up` на ноутбуке?) — см. шаг 0 |
| `psql: FATAL: password authentication failed` у сервисов | `POSTGRES_PASSWORD` меняли ПОСЛЕ первого запуска — volume хранит базу со старым паролем | верните старый пароль в `.env`, либо (данные будут стёрты): `down` → `docker volume rm opentowork_pgdata_prod` → `up -d --build` |
| Сервис `unhealthy` дольше 5 минут | петля зависла (сеть, блокировка) | `docker compose -f docker-compose.prod.yml logs --tail=100 bot` (или `worker`); если тишина — `... restart bot` |
| `worker` в логах сыпет 429 | Telegram rate limit — «тихий час» встроен, воркер сам снижает темп | ничего не делать, это штатная ситуация |
| Контейнеры убиваются, `dmesg` про OOM | мало памяти | проверьте swap (шаг 1.4), `free -h`; поднимите тариф или добавьте swap |
| `Hirify: сессия протухла — перелогин не удался` | неверные `HIRIFY_EMAIL`/`HIRIFY_PASSWORD` | поправьте в `.env` и `up -d`; либо оставьте пустыми — стадия пропустится |

## 9. Шпаргалка

```bash
# короткий алиас — добавьте в ~/.bashrc:
alias dc="docker compose -f /opt/opentowork/docker-compose.prod.yml"

dc ps                    # статус + healthy
dc logs -f bot           # логи бота в реальном времени
dc logs --tail=100 worker
dc restart bot           # перезапустить один сервис
dc up -d --build         # применить обновление (git pull перед этим)
dc down                  # остановить стек (volume и данные остаются)
curl -s localhost:8080/health; echo; curl -s localhost:8081/health; echo
```
