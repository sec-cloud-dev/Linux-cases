# Блок 4. Жизненный цикл Linux-системы

Продолжение [кейса по хранилищу](../03-storage/README.md) на той же VM `server`. Python-воркер читает отчёт контейнера и выборку из PostgreSQL 16. Systemd управляет зависимостями, перезапуском, расписанием и лимитами. Бэкап по-прежнему делается со снапшота LVM, а журнал воркера доставляется по TCP в офисный сетевой namespace. Финальная приёмка после перезагрузки — **`PASS=19 FAIL=0`**.

**Сборка:** [block-4.mp4](block-4.mp4) (1:21:13, 720p) · [исходник 1080p60 в релизе](https://github.com/sec-cloud-dev/Linux-cases/releases/tag/block4-system-lifecycle)<br>
**Условия кейса:** [TZ.md](TZ.md)<br>
**Трабалшутинг:** [слепой прогон и восстановление загрузки](troubleshooting/README.md)

GIF под каждым шагом показывают ход работы от команды или настройки до её результата. Набор команд и ожидание ускорены, на ключевых выводах есть паузы. Исходное время разделов приведено по полному видео.

| Время | Раздел |
|---|---|
| 00:00:00 | [1 — Службы и зависимости](#1--службы-и-зависимости) |
| 00:28:07 | [2 — Процессы и сигналы](#2--процессы-и-сигналы) |
| 00:41:31 | [3 — Бэкап и расписания](#3--бэкап-и-расписания) |
| 00:53:53 | [4 — Ресурсные профили](#4--ресурсные-профили) |
| 01:00:33 | [5 — Журналы и ротация](#5--журналы-и-ротация) |
| 01:14:41 | [6 — Параметр ядра](#6--параметр-ядра) |
| 01:15:58 | [7 — Приёмка после перезагрузки](#7--приёмка-после-перезагрузки) |

## Стенд

```text
bucket-scanner ──► /srv/scanner/reports/scanner.log ──┐
                                                       ├─► scanner-worker.service
PostgreSQL 16 на db_crypt ── scanner / peer / SELECT ─┘       │
                                                              ├─► journal systemd (persistent)
                                                              └─► worker.log ── rsyslog ──► office1:5514
db-backup.timer     ──► db-backup.service     ──► /backup/db/<дата>/.complete
scanner-check.timer ──► scanner-check.service ──► проверка PostgreSQL и отчёта
```

Под `/var/lib/postgresql` остаётся XFS на LUKS2, под `/srv/scanner` — ext4 на `vg_data/lv_logs`. `/backup` смонтирован с отдельного диска и доступен из `office1` по NFSv4 с `ro,root_squash`. Лимиты сервисов работают на cgroup v2.

## Что лежит в папке

| Файл | Назначение | Где на сервере |
|---|---|---|
| [Воркер](assets/src/worker.py), [проверка сканера](assets/src/check_runner.py), [генератор нагрузки](assets/src/resource_probe.py) | Чтение данных, проверка по расписанию и отдельный источник нагрузки | `/opt/lifecycle-lab/` |
| [Юниты и drop-in](assets/systemd/) | Службы, два таймера, настройки рестарта и ресурсов | `/etc/systemd/system/` |
| [Конфиги](assets/configs/etc/) | Воркер, journald, logrotate, rsyslog, AppArmor и sysctl | Соответствующие пути в `/etc/` |
| [db-backup.sh](assets/scripts/db-backup.sh) | Снапшот PostgreSQL, публикация копии и хранение истории | `/usr/local/bin/db-backup.sh` |
| [accept-after-reboot.sh](assets/scripts/accept-after-reboot.sh), [verify-lifecycle.sh](assets/scripts/verify-lifecycle.sh), [verify-storage-adapted.sh](assets/scripts/verify-storage-adapted.sh) | Приёмка, сравнение с эталоном и регрессия хранилища | `/opt/lifecycle-lab/` |

---

## 1 — Службы и зависимости

**Исходное состояние.** Проверка хранилища перед изменениями дала `PASS=63 FAIL=0`. `findmnt` подтвердил монтирование базы, отчётов и бэкапа. Дополнительно сверены состояние RAID и LVM, открытый `db_crypt`, кластер `16 main`, UID/GID контейнера и прежние сетевые правила.

<div align="center">

![Проверка хранилища, монтирований и исходных служб](gifs/01a-baseline.gif)

*Исходный прогон даёт `PASS=63 FAIL=0`. PostgreSQL и отчёты лежат на своих томах.* · [Открыть GIF](gifs/01a-baseline.gif)

</div>

**Доступ к PostgreSQL.** Роли `lifecycle_reader` выданы `CONNECT`, `USAGE` и `SELECT` на `public.scan_results`. Для неё заданы `default_transaction_read_only=on` и `statement_timeout=4s`. Первая настройка задаёт режим транзакции по умолчанию, а право на чтение ограничено выдачей привилегий. В `pg_ident.conf` и `pg_hba.conf` настроено соответствие системного и SQL-пользователей.

```text
# pg_ident.conf
lifecycle_map scanner-svc lifecycle_reader

# pg_hba.conf, до общего правила local
local scanner lifecycle_reader peer map=lifecycle_map
```

После `pg_reload_conf()` запрос от `scanner-svc` через Unix-сокет вернул 220 строк без пароля.

```bash
runuser -u scanner-svc -- psql -X -h /var/run/postgresql -U lifecycle_reader -d scanner \
  -c 'SELECT count(*) FROM public.scan_results;'
```

<div align="center">

![Настройка роли, peer и проверка чтения](gifs/01b-postgresql-peer.gif)

*Создание роли, настройка peer и `SELECT count(*)` от сервисного пользователя.* · [Открыть GIF](gifs/01b-postgresql-peer.gif)

</div>

**Первый запуск.** Воркер работает от `scanner-svc:scanner`. `Requires` и `After` связывают запуск с PostgreSQL. `RequiresMountsFor` добавляет зависимости от монтирований, а `ExecStartPre` проверяет точки монтирования и выполняет SQL с внешним таймаутом 5 секунд. Метрики подключены через `Wants`. В drop-in заданы `Restart=on-failure`, задержка 3 секунды и предел из трёх стартов в окне 60 секунд. [Юнит воркера](assets/systemd/scanner-worker.service) · [Политика рестарта](assets/systemd/scanner-worker.service.d/10-restart.conf)

<div align="center">

![Установка воркера, юнитов и политики перезапуска](gifs/01c-worker-unit.gif)

*От установки файлов до первого успешного `OK rows=220` в журнале.* · [Открыть GIF](gifs/01c-worker-unit.gif)

</div>

**Перечитывание конфига.** `systemctl reload scanner-worker` посылает `SIGHUP` основному процессу. В журнале появился `RELOAD interval=15` с прежним PID. После проверки интервал вернули на 10 секунд.

<div align="center">

![Изменение интервала без смены PID](gifs/01d-worker-reload.gif)

*`SIGHUP` применяет новый интервал, затем возвращается рабочее значение.* · [Открыть GIF](gifs/01d-worker-reload.gif)

</div>

**Зависимости и предзапуск.** Запуск воркера сам поднимает остановленную БД. При временной маске PostgreSQL запуск блокируется. Проверки `ExecStartPre` отдельно останавливают запуск при ошибке SQL и при провале проверки монтирования. Для второй пробы использован обычный каталог `/opt/lifecycle-lab` в дополнительной проверке, рабочие тома оставались смонтированными.

<div align="center">

![Автозапуск БД и блокировка при маске](gifs/01e-required-dependency.gif)

*Два `active` без маски, отказ запуска с маской, снятие маски.* · [Открыть GIF](gifs/01e-required-dependency.gif)

</div>
<div align="center">

![Сбой SQL и проверка монтирования перед запуском](gifs/01f-start-guards.gif)

*Временные drop-in проверяют оба пути отказа и затем удаляются.* · [Открыть GIF](gifs/01f-start-guards.gif)

</div>

При отказе `scanner-metrics` воркер продолжает читать базу и отчёт. В конце метрики снова включены.

<div align="center">

![Проверка необязательных метрик](gifs/01g-optional-metrics.gif)

*При сбое метрик воркер остаётся рабочим и пишет в журнал.* · [Открыть GIF](gifs/01g-optional-metrics.gif)

</div>

---

## 2 — Процессы и сигналы

`ps` показывает PID и PPID воркера и его дочернего `sleep`. `systemd-cgls` подтверждает, что они в одной cgroup. С `KillMode=control-group` и `TimeoutStopSec=10` штатный `stop` завершает оба процесса. Через четыре секунды юнит остаётся `inactive` с `MainPID=0`.

<div align="center">

![Дерево процессов, cgroup и штатный stop](gifs/02a-process-tree-stop.gif)

*Оба PID исчезают после остановки, автоматического старта нет.* · [Открыть GIF](gifs/02a-process-tree-stop.gif)

</div>

После `SIGKILL` основного процесса systemd запускает воркер заново. Проверяем новый PID и `NRestarts=1`. Временный drop-in с аварийным `ExecStart` показывает, как срабатывает ограничение числа стартов. После пробы drop-in удалён и служба восстановлена.

<div align="center">

![Рестарт после SIGKILL и ограничение стартов](gifs/02b-restart-limit.gif)

*Новый PID после сбоя, затем `Start request repeated too quickly` при серии отказов.* · [Открыть GIF](gifs/02b-restart-limit.gif)

</div>

В отдельном скрипте виден завершившийся дочерний процесс в состоянии `Z`, его сбор через `waitpid()` и живой сирота с `PPID=1`. [process-demo.py](assets/src/process-demo.py)

<div align="center">

![Зомби, waitpid и переподчинение сироты](gifs/02c-zombie-orphan.gif)

*`waitpid()` забирает статус завершения. Живой процесс остаётся под PID 1.* · [Открыть GIF](gifs/02c-zombie-orphan.gif)

</div>

Два вычисления одновременно запущены на CPU 0. При запуске на 12 секунд процесс с `nice=0` набрал 11,78 с CPU, а `nice=19` — 0,77 с. В одиночку второй получил 5,99 с CPU за 6 с. `nice` меняет вес при конкуренции за процессор. Жёсткий бюджет CPU задаётся отдельно в разделе 4. [cpu-demo.py](assets/src/cpu-demo.py)

<div align="center">

![Конкуренция nice 0 и 19 на одном ядре](gifs/02d-nice.gif)

*Сравнение двух параллельных задач и отдельный прогон `nice=19`.* · [Открыть GIF](gifs/02d-nice.gif)

</div>

Стандартный вывод и поток ошибок дочерней команды направлены в два файла и сверены через `cat`.

<div align="center">

![Раздельное перенаправление stdout и stderr](gifs/02e-streams.gif)

*`CHILD-STDOUT` и `CHILD-STDERR` в разных файлах.* · [Открыть GIF](gifs/02e-streams.gif)

</div>

---

## 3 — Бэкап и расписания

Перед миграцией проверены монтирования базы и `/backup`. Старый скрипт сохранён, семь каталогов прежних копий без `.complete` перенесены в `/backup/db-legacy`. Задание cron выключено до включения таймера. У пользователя `backup` сохранено sudo-право только на `db-backup.sh` без аргументов.

<div align="center">

![Миграция старого бэкапа с cron](gifs/03a-backup-migration.gif)

*Монтирования, архив старых копий, отключение cron и просмотр sudo-правила.* · [Открыть GIF](gifs/03a-backup-migration.gif)

</div>

[Сервис](assets/systemd/db-backup.service) запускается от `backup` с `Nice=10` и I/O `best-effort/7`. [Скрипт](assets/scripts/db-backup.sh) берёт `flock`, замораживает XFS на время создания LVM-снапшота, затем копирует с него через `rsync --link-dest`. До публикации копия лежит в `.incomplete-*`. Снапшот убирается, создаётся маркер `.complete`, каталог переименовывается. Хранится до семи готовых копий. В записи подтверждены публикация и `PG_VERSION=16`.

```bash
systemctl show db-backup.service -p Result -p ExecMainStatus
journalctl -u db-backup.service -n 10 --no-pager
```

<div align="center">

![Ручной бэкап и проверка результата](gifs/03b-snapshot-backup.gif)

*Установка, запуск сервиса, журнал снапшота и готовая копия с `.complete`.* · [Открыть GIF](gifs/03b-snapshot-backup.gif)

</div>

| Таймер | Расписание на стенде |
|---|---|
| [db-backup.timer](assets/systemd/db-backup.timer) | Ежедневно в **03:17 UTC**, пропущенный запуск догоняется при включении через `Persistent=yes` |
| [scanner-check.timer](assets/systemd/scanner-check.timer) | Первый запуск через минуту после загрузки, следующие через две минуты после завершения `oneshot` |

<div align="center">

![Включение таймера бэкапа и проверки сканера](gifs/03c-timers.gif)

*Установка `oneshot` и его таймера, оба расписания в `systemctl list-timers`.* · [Открыть GIF](gifs/03c-timers.gif)

</div>

---

## 4 — Ресурсные профили

Отдельные drop-in позволяют менять лимиты независимо от команд запуска. Квоты CPU указаны в долях одного логического ядра. `TasksMax` ограничивает задачи в cgroup, а `LimitNOFILE` задаёт мягкий и жёсткий предел дескрипторов процесса.

| Служба | CPU | Память | Задачи | FD soft:hard |
|---|---:|---:|---:|---:|
| [scanner-worker](assets/systemd/scanner-worker.service.d/40-resources.conf) | 50% | 256 МиБ | 32 | 256:512 |
| [scanner-check](assets/systemd/scanner-check.service.d/40-resources.conf) | 20% | 128 МиБ | 16 | 128:256 |
| [scanner-load](assets/systemd/scanner-load.service.d/40-resources.conf) | 50% | 256 МиБ | 16 | 64:128 |

<div align="center">

![Установка трёх ресурсных профилей](gifs/04a-resource-profiles.gif)

*Drop-in воркера, проверки и отдельного генератора нагрузки.* · [Открыть GIF](gifs/04a-resource-profiles.gif)

</div>

После `daemon-reload` и перезапуска воркера `systemctl show` показывает `CPUQuotaPerSecUSec=500ms`, `MemoryMax=268435456`, `TasksMax=32` и `LimitNOFILE=512`. Приёмка дополнительно сверяет `cpu.max`, `memory.max`, `pids.max` и оба FD-лимита по `/proc/<PID>/limits`.

```bash
systemctl show scanner-worker.service -p CPUQuotaPerSecUSec -p MemoryMax -p TasksMax \
  -p LimitNOFILESoft -p LimitNOFILE
```

<div align="center">

![Применение и просмотр лимитов работающей службы](gifs/04b-effective-limits.gif)

*Перезапуск воркера и сверка действующих параметров.* · [Открыть GIF](gifs/04b-effective-limits.gif)

</div>

---

## 5 — Журналы и ротация

**Journal.** `Storage=persistent` сохраняет записи под `/var/log/journal`, `SystemMaxUse=128M` ограничивает объём. После применения настроек выполнен `journalctl --flush`. [Профиль journald](assets/configs/etc/systemd/journald.conf.d/40-lifecycle.conf)

<div align="center">

![Настройка постоянного journal](gifs/05a-persistent-journal.gif)

*Установка drop-in, каталог журнала, перезапуск и flush.* · [Открыть GIF](gifs/05a-persistent-journal.gif)

</div>

**Файловый лог.** `worker.log` лежит на томе отчётов. Владелец `scanner-svc:scanner` пишет в файл, `auditor` и `syslog` читают его через ACL. Default ACL каталога переносит нужные записи на новые файлы. В `worker.yaml` поле `log_file` из стартового `null` меняется на `/srv/scanner/logs/worker.log`, затем применяется reload.

<div align="center">

![Подготовка файлового журнала с ACL](gifs/05b-file-log-acl.gif)

*Каталог и файл на `/srv/scanner`, права читателей, путь в конфиге и reload.* · [Открыть GIF](gifs/05b-file-log-acl.gif)

</div>

**Ротация.** Правило `logrotate` хранит три архива, откладывает сжатие на один цикл и создаёт новый файл с правами `0660`. После переименования `postrotate` восстанавливает ACL аудитора и посылает HUP, чтобы воркер переоткрыл файл. В сборке проверена конфигурация через `logrotate -d`. [Правило ротации](assets/configs/etc/logrotate.d/lifecycle-worker)

<div align="center">

![Установка logrotate и сухой прогон](gifs/05c-logrotate.gif)

*Пробный прогон показывает правило для `worker.log` и три архива.* · [Открыть GIF](gifs/05c-logrotate.gif)

</div>

**Доставка в `office1`.** Отправитель читает файл через `imfile` и пересылает записи по TCP. Приёмник слушает `10.0.0.10:5514`, принимает записи от `10.0.0.5` и сохраняет их в `/var/lib/lifecycle-lab/receiver/worker-remote.log`. В AppArmor выданы точечные права на нужные пути. Сетевой юнит и получатель запускаются раньше отправителя, чтобы соединение установилось с адреса офисного моста. [Отправитель](assets/configs/etc/rsyslog.d/40-lifecycle.conf) · [Приёмник](assets/configs/etc/lifecycle-lab/receiver.conf) · [Правила AppArmor](assets/configs/etc/apparmor.d/rsyslog.d/lifecycle) · [Порядок запуска](assets/systemd/rsyslog.service.d/40-lifecycle-order.conf)

<div align="center">

![Подготовка отправителя и получателя логов](gifs/05d-rsyslog-config.gif)

*Каталог назначения, конфиги, юнит и локальный профиль AppArmor.* · [Открыть GIF](gifs/05d-rsyslog-config.gif)

</div>
<div align="center">

![Запуск доставки и результат в office1](gifs/05e-remote-log.gif)

*`LISTEN` на `5514`, работающие службы и строка `OK rows=220` у получателя.* · [Открыть GIF](gifs/05e-remote-log.gif)

</div>

---

## 6 — Параметр ядра

`vm.swappiness=30` хранится в [`/etc/sysctl.d/zz-lifecycle.conf`](assets/configs/etc/sysctl.d/zz-lifecycle.conf). `sysctl -p` применяет значение сразу. После штатной загрузки скрипт читает то же значение из работающего ядра.

<div align="center">

![Установка и проверка vm.swappiness](gifs/06-swappiness.gif)

*Установка sysctl-конфига и вывод `vm.swappiness = 30`.* · [Открыть GIF](gifs/06-swappiness.gif)

</div>

---

## 7 — Приёмка после перезагрузки

До перезагрузки `--prepare-reboot` сохраняет идентификатор загрузки и пишет маркер в журнал. После загрузки проверяются новый boot ID, доступность старой записи, запуск служб и таймеров. [Скрипт проверки](assets/scripts/verify-lifecycle.sh)

<div align="center">

![Подготовка к перезагрузке и повторный вход](gifs/07a-prepare-reboot.gif)

*Передача скрипта, маркер предыдущей загрузки, штатный reboot и подключение.* · [Открыть GIF](gifs/07a-prepare-reboot.gif)

</div>

Приёмка проверяет чтение PostgreSQL и отчёта, реальные лимиты, готовый бэкап, доставку новой записи, ACL, NFS из `office1`, маршруты и PBR. В проверке хранилища блока 3 учтён переход с cron на таймер. Первый успешный прогон создаёт эталон в `/var/lib/lifecycle-lab/etalon`, следующий сравнивает с ним устойчивые параметры. По каждому запуску остаются журналы проверок в `/var/lib/lifecycle-lab/evidence/09`.

<div align="center">

![Сервисы, оба таймера и финальная приёмка](gifs/07b-postboot-acceptance.gif)

*В конце полного прогона видно `PASS=19 FAIL=0`.* · [Открыть GIF](gifs/07b-postboot-acceptance.gif)

</div>

## Решения и почему

| Решение | Зачем оно в стенде |
|---|---|
| Локальный peer и отдельная SQL-роль | Системная учётка получает ровно нужный доступ к данным, пароль для воркера не хранится |
| `RequiresMountsFor` и явная проверка через `mountpoint` | Ожидаем рабочие тома и останавливаем запуск, если вместо них доступны обычные каталоги |
| `OnUnitInactiveSec=2min` для проверки | Интервал отсчитывается от завершения предыдущего запуска, при долгой проверке следующая не стартует параллельно |
| Блокировка и явный маркер готовности бэкапа | Параллельные запуски защищены `flock`, а каталог становится виден в истории только после успешного копирования |
| Ротация с переименованием и HUP | Приложение переоткрывает текущий путь и продолжает писать в новый inode |
| `After=stand-net.service lifecycle-log-receiver.service` для отправителя | Локальная готовность rsyslog ещё не означает доставку. Офисный адрес и принимающий сокет должны быть готовы к моменту TCP-подключения |

## Как повторить приёмку

Когда конфиги и службы установлены по ТЗ, выполнить от root на VM. После `reboot` команды ниже выполняются через новое подключение.

```bash
/opt/lifecycle-lab/verify-lifecycle.sh --prepare-reboot
reboot

# После загрузки
systemctl is-active scanner-worker postgresql@16-main lifecycle-log-receiver
systemctl list-timers --all db-backup.timer scanner-check.timer --no-pager
/opt/lifecycle-lab/accept-after-reboot.sh
```

Критерий готовности — `FAIL=0` и код возврата 0. Снимок конфигурации содержит значения конкретного стенда, включая UUID томов, поэтому первый эталон создаётся на своей VM.
