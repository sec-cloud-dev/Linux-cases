# Разбор поломок

Поломки идут в том порядке, в каком я их находил. Таймкоды указаны по смонтированной записи [block-4-troubleshooting.mp4](block-4-troubleshooting.mp4). В скобках у каждой поломки стоит группа и вариант из [`break/break.py`](break/break.py).

- **Часть 1**, 8 поломок вслепую. Две пары стоят друг на друге: поломка 3 видна только после перезапуска воркера из-за поломки 2, а поломка 5 — только после того, как исправлена 4.
- **Часть 2**, сервер не грузится: для установленного ядра нет initramfs.

Ещё в части 1 я сделал одну лишнюю правку. Она разобрана [отдельно](#лишняя-правка) вместе с командой отката.

---

## Часть 1 — вслепую

`break.py apply` вывел только число поломок, хеш набора и тикет:
```
Внесено 8 неисправностей. Часть причин связана.
SHA-256 набора: 5a8bf6506c046e67e85f007acc6e5a72ec9b6a231dfd433d101970b3ebe132c4
Тикет: на office1 перестали поступать свежие события scanner-worker.
Проверь также состояние служб, контрольных заданий и бэкапа.
```

### 1. У auditor нет прохода через каталог отчётов (access: directory-entry) — 0:54

**Симптом.** Отчёт сканера лежит в `/srv/scanner/reports/scanner.log`, читать его должен `auditor`. В группу `scanner` он не входит (`id auditor`), так что доступ у него только через ACL.

**Локализация.** `getfacl -p /srv/scanner/reports /srv/scanner/reports/scanner.log`. У каталога:
```
user:auditor:r--
group::rwx
mask::rwx
default:user:auditor:r-x
```

**Причина.** На каталоге у `auditor` есть `r`, но нет `x`. Без `x` он видит имена файлов в каталоге, но открыть ни один из них не может: чтобы пройти к файлу, нужен `x` на каждом каталоге пути. Default ACL каталога при этом целый, поэтому новые файлы получают правильные записи, а сам каталог сломан.

**Фикс.**
```bash
setfacl -m u:auditor:rx /srv/scanner/reports
```
Одной этой команды было достаточно. Перед ней я ещё поменял ACL самого `scanner.log` — это лишняя правка, из-за неё приёмка в конце дала FAIL ([разбор ниже](#acl-файла-scannerlog--100)).

### 2. Работающему воркеру занизили лимит дескрипторов (resources: fd-pipe) — 1:38

**Симптом.** `scanner-worker` в состоянии `active (running)`, но каждые 10 секунд пишет в журнал:
```
ERROR [Errno 24] Too many open files
```

**Локализация.** Лимиты смотрю у работающего процесса, а не в юните:
```
# ls -la /proc/250636/fd
0 -> /dev/null   1 -> socket   2 -> socket   3 -> /srv/scanner/logs/worker.log
# cat /proc/250636/limits | grep open
Max open files            5                    512                  files
```
В юните при этом всё штатно: `systemctl cat scanner-worker` показывает в `40-resources.conf` строку `LimitNOFILE=256:512`.

**Причина.** Мягкий лимит снизили до 5 прямо у работающего PID (`prlimit --nofile=5:512`), юнит не трогали. Четыре дескриптора заняты постоянно: 0–2 и `worker.log`. Отчёт открывается в пятый и сразу закрывается. Затем воркер запускает `psql` с перехватом вывода, а каждому каналу нужно по два дескриптора — свободен один. Юнит задаёт лимит только при старте процесса, поэтому новый процесс получит `256:512` сам.

**Фикс.** Перезапуск. Но воркер не поднялся — это поломка 3.

### 3. Роль lifecycle_reader потеряла LOGIN (postgres: login) — 2:14

**Симптом.** `systemctl restart scanner-worker` завершился ошибкой, после `stop` и `start` — тоже. В статусе:
```
Process: 255169 ExecStartPre=/usr/bin/timeout 5 /usr/bin/psql -X -v ON_ERROR_STOP=1 -At -c SELECT count(*) FROM public.scan_results; (code=exited, status=2)
scanner-worker.service: Start request repeated too quickly.
```

**Локализация.** Повторяю запрос из `ExecStartPre` руками, от того же пользователя Linux и той же роли:
```bash
runuser -u scanner-svc -- psql -X -h /var/run/postgresql -U lifecycle_reader -d scanner \
  -c 'SELECT count(*) FROM public.scan_results;'
```
```
FATAL:  role "lifecycle_reader" is not permitted to log in
```
`pg_hba.conf` и `pg_ident.conf` в порядке: `local scanner lifecycle_reader peer map=lifecycle_map` и `lifecycle_map scanner-svc lifecycle_reader`. Право `SELECT` на таблицу тоже на месте (`\dp public.scan_results`).

**Причина.** У роли сняли атрибут `LOGIN`. Аутентификация через peer проходит, но войти роль не может. В журнале работающего воркера этой ошибки не было: на каждую проверку он открывает отчёт и запускает `psql`, а с лимитом 5 падал на `Errno 24` раньше, чем доходил до входа в базу. Поломка 2 закрывала поломку 3, и вскрыл её только перезапуск.

**Фикс.**
```bash
runuser -u postgres -- psql -X -d scanner -c 'ALTER ROLE lifecycle_reader LOGIN;'
systemctl start scanner-worker
```
Запрос от имени воркера вернул `220`. Воркер стартовал с новым PID 255283, `ExecStartPre` напечатал `220`, в журнале пошли `OK rows=220`. `start` сработал без `reset-failed`, потому что к этому моменту прошло больше `StartLimitIntervalSec=60` с последней попытки.

### 4. rsyslog читает не тот файл (sender: wrong-input) — 3:28

**Симптом.** Локальный `worker.log` пополняется, а в `office1` файл `worker-remote.log` обрывается на 19:37:54 — на записях старого PID.

**Локализация.** Журнал отправителя:
```
rsyslogd: imfile: on startup file '/srv/scanner/logs/worker.log.wrong-source' does not exist but is configured in static file monitor
```
В `/etc/rsyslog.d/40-lifecycle.conf`:
```
input(type="imfile" File="/srv/scanner/logs/worker.log.wrong-source" Tag="lifecycle-worker:" ...)
```

**Причина.** `imfile` следит за несуществующим файлом. Это не ошибка конфига: rsyslog молча ждёт, что файл появится, и ничего не отправляет.

**Фикс.** Вернул `File="/srv/scanner/logs/worker.log"` и перезапустил `rsyslog`. Свежие строки в `office1` всё равно не появились — это поломка 5.

### 5. Приёмник требует маркер, которого нет в сообщениях (receiver: message) — 5:06

**Симптом.** Отправитель исправлен, а в `office1` свежих записей по-прежнему нет.

**Локализация.** Приёмник — отдельный экземпляр rsyslog. Его конфиг нашёл через параметры юнита:
```
# systemctl show lifecycle-log-receiver.service -p ExecStart
ExecStart={ path=/usr/sbin/rsyslogd ; argv[]=/usr/sbin/rsyslogd -n -i /run/lifecycle-log-receiver.pid -f /etc/lifecycle-lab/receiver.conf ; ... }
```
В `/etc/lifecycle-lab/receiver.conf`:
```
if $fromhost-ip == "10.0.0.5" and $msg contains "BLOCK4_MISSING_MARKER" then {
    action(type="omfile" file="/var/lib/lifecycle-lab/receiver/worker-remote.log" template="LifecycleRemote")
}
stop
```

**Причина.** В условие ruleset дописали проверку маркера. В сообщениях воркера его нет, поэтому строки принимаются по TCP, не попадают в `omfile` и отбрасываются `stop`.

**Фикс.** Убрал `and $msg contains "BLOCK4_MISSING_MARKER"`, проверку адреса `10.0.0.5` оставил, перезапустил `lifecycle-log-receiver`. Затем проверил:
```bash
ip netns exec office1 ss -ltnp 'sport = :5514'      # LISTEN 10.0.0.10:5514, rsyslogd
ip netns exec office1 tail -f /var/lib/lifecycle-lab/receiver/worker-remote.log
```
В `office1` пошли свежие `check` нового PID 255283.

### 6. Бэкап запускается от nobody (backup: user) — 6:28

**Симптом.** Таймер `db-backup.timer` в порядке и ждёт запуска в 03:17, а последний запуск `db-backup.service` упал:
```
sudo: a password is required
db-backup.service: Main process exited, code=exited, status=1/FAILURE
```

**Локализация.** В том же статусе systemd предупреждает:
```
/run/systemd/system/db-backup.service.d/95-blind-drill.conf:2: Special user nobody configured, this is not safe!
```
В drop-in:
```
[Service]
User=nobody
```

**Причина.** Служба запускает `sudo -n /usr/local/bin/db-backup.sh`. В эталоне служба работает от `User=backup`, и правило sudoers выдано ему. Для `nobody` правила нет, и `sudo -n` сразу падает вместо запроса пароля. Drop-in лежит в `/run/systemd/system` — это tmpfs. После перезагрузки он исчез бы сам: ребут «починил» бы бэкап, но причина осталась бы неизвестной.

**Фикс.**
```bash
rm /run/systemd/system/db-backup.service.d/95-blind-drill.conf
systemctl daemon-reload
systemctl start db-backup.service
ls -la /backup/db/
```
Служба прошла целиком: заморозка ФС, снапшот `lv_db`, копия. В `/backup/db` появились `2026-12-06_195021_019961057` и после повторного запуска `2026-12-06_195056_493565495`.

### 7. Метрики падают на файле-маркере (metrics: marker) — 7:47

**Симптом.** `scanner-metrics.service` в состоянии `failed`, `status=1/FAILURE`.

**Локализация.**
```
# systemctl show scanner-metrics.service -p ExecStart
ExecStart={ path=/usr/bin/test ; argv[]=/usr/bin/test ! -e /etc/lifecycle-lab/metrics.fail ; ... }
```
Файл `/etc/lifecycle-lab/metrics.fail` существует.

**Причина.** Метрики в эталоне — необязательная зависимость воркера, а `metrics.fail` — выключатель, которым в сборке проверялся их отказ. Скрипт создал маркер, и `test ! -e` возвращает 1.

**Фикс.** `rm /etc/lifecycle-lab/metrics.fail`, `systemctl restart scanner-metrics`. Статус: `active (exited)`, `status=0/SUCCESS`.

### 8. Drop-in подменил расписание контрольного таймера (timer: wrong-calendar) — 8:39

**Симптом.** `scanner-check.timer` активен, но следующий запуск только утром:
```
Trigger: Mon 2026-12-07 07:43:00 UTC; 11h left
```
В эталоне проверка идёт через минуту после загрузки и каждые 2 минуты после завершения.

**Локализация.** `systemctl cat scanner-check.timer` показал второй файл:
```
# /run/systemd/system/scanner-check.timer.d/95-blind-drill.conf
[Timer]
OnUnitInactiveSec=
OnCalendar=*-*-* 07:43:00
```

**Причина.** Пустое `OnUnitInactiveSec=` сбрасывает интервал из основного юнита, а `OnCalendar` ставит один запуск в сутки. Как и в поломке 6, drop-in лежит в `/run` и пропал бы после перезагрузки.

**Фикс.**
```bash
rm /run/systemd/system/scanner-check.timer.d/95-blind-drill.conf
systemctl daemon-reload
systemctl restart scanner-check.timer
```
`Trigger` — через 1 мин 44 с.

---

## Лишняя правка

### ACL файла scanner.log — 1:00

Чиня поломку 1, я сначала выполнил `setfacl -m u:auditor:r` на сам `scanner.log`. Файл сломан не был. До правки у него было ровно то, что дают default ACL каталога при создании файла с правами 660:
```
user:auditor:r-x        #effective:r--
group::rwx              #effective:rw-
mask::rw-
```
`setfacl -m` без явной маски пересчитывает её как объединение прав всех записей группового класса. `group::rwx` дал маску `rwx`:
```
user:auditor:r--
group::rwx
mask::rwx
```
Читать `auditor` может по-прежнему, но у группы `scanner` появился эффективный `x` на лог. `verify.py` сверяет ACL с эталоном побайтно, поэтому в конце дал `FAIL Права доступа — ACL каталога или файла отличается от эталона`.

Откат:
```bash
setfacl -m u:auditor:r-x,m::rw- /srv/scanner/reports/scanner.log
```
Если маска указана в той же команде, `setfacl` её не пересчитывает. Можно и наоборот: менять запись с ключом `-n`, тогда маска не тронется.

---

## Часть 2 — сервер не грузится

### Нет initramfs для установленного ядра — 10:01

**Симптом.** При загрузке ядро останавливается на `VFS: Unable to mount root fs`. Запись начинается уже в оболочке Ubuntu LiveISO.

**Локализация.**
```
# mount /dev/sda2 /mnt
# cat /mnt/etc/hostname
server
# ls -lh /mnt/boot/*6.8.0-151-generic
-rw------- 1 root root 8.8M Nov 11 00:40 /mnt/boot/System.map-6.8.0-151-generic
-rw-r--r-- 1 root root 281K Nov 11 00:40 /mnt/boot/config-6.8.0-151-generic
-rw------- 1 root root  15M Nov 11 00:43 /mnt/boot/vmlinuz-6.8.0-151-generic
```
Ядро на месте, а `initrd.img-6.8.0-151-generic` нет.

**Причина.** GRUB передаёт ядру `root=UUID=…`. По UUID корень находит не ядро, а скрипты initramfs. Без образа ядру не на чем смонтировать корень, и загрузка останавливается.

**Фикс.** На стенде `/boot` лежит на том же разделе, что и `/`, поэтому достаточно смонтировать один корень.
```bash
for d in dev proc sys run; do
    mount --rbind "/$d" "/mnt/$d" && mount --make-rslave "/mnt/$d"
done
chroot /mnt /bin/bash
update-initramfs -c -k 6.8.0-151-generic
ls -lh /boot/initrd.img-6.8.0-151-generic       # 74M
exit
umount -R /mnt
reboot
```
- Без `/dev`, `/proc`, `/sys` и `/run` в chroot нет устройств и интерфейсов ядра, а `update-initramfs` и его хуки на них опираются.
- `--make-rslave` не даёт `umount -R /mnt` размонтировать что-то у самой LiveISO.
- Ключ `-c` создаёт отсутствующий образ. Версия указана явно: `uname -r` внутри chroot показал бы ядро LiveISO.
- `bash` в chroot прочитал `.bashrc` сервера, но `HOME` достался от оболочки LiveISO и указывал не на `/root`. Путь к `ble.sh` получился `/.local/share/…/ble.sh`, и bash сообщил, что файла нет. На ремонт это не влияет. Без чтения профиля: `chroot /mnt /bin/bash --noprofile --norc`.

**Проверка.** Сервер загрузился с диска сам: initramfs собрал RAID, systemd поднял службы. По SSH:
```bash
uname -r                                                  # 6.8.0-151-generic
journalctl -b -u scanner-worker.service -n 5 --no-pager   # свежие OK rows=220
systemctl status scanner-worker.service --no-pager -l     # active (running)
```
