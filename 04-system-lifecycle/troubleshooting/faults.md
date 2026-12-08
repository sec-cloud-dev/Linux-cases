# Блок 4 — разбор поломок

## 1. ACL каталога и лога сканера

Проверил оба объекта, потому что чтение файла зависит от каждого каталога на пути.

```bash
getfacl -p /srv/scanner/reports /srv/scanner/reports/scanner.log
namei -l /srv/scanner/reports/scanner.log
runuser -u auditor -- test -r /srv/scanner/reports/scanner.log
```

Для auditor на `reports` эталонная запись даёт `r-x`, а на `scanner.log` эффективное право — `r--`. В записи ACL поправлен, но `verify.py` всё равно нашёл отличие. Проверка возможности чтения и точное совпадение ACL отвечают на разные вопросы: в том числе маска может влиять на эффективные права группы.

## 2–3. Лимит дескрипторов и вход в PostgreSQL

Работающий процесс печатал `[Errno 24] Too many open files`. Сравнил параметры текущего PID с тем, что задано в юните.

```bash
P=$(systemctl show scanner-worker -p MainPID --value)
ls -l "/proc/$P/fd"
grep 'Max open files' "/proc/$P/limits"
systemctl cat scanner-worker
```

Штатный юнит задаёт `LimitNOFILE=256:512`. При перезапуске сработала отдельная проверка в `ExecStartPre`. Запрос от имени воркера вернул ошибку входа роли `lifecycle_reader`.

```bash
runuser -u scanner-svc -- psql -X -h /var/run/postgresql -U lifecycle_reader -d scanner \
  -c 'SELECT count(*) FROM public.scan_results;'
runuser -u postgres -- psql -X -d scanner -c 'ALTER ROLE lifecycle_reader LOGIN;'
```

После запуска проверил новый PID и свежий `OK rows=220`. Финальная приёмка отдельно подтвердила параметры нового процесса.

## 4–5. Отправитель и приёмник rsyslog

На источнике свежие события были, на приёмнике их не было. Сверил вход `imfile` с местом записи воркера.

```bash
journalctl -u rsyslog -n 25 --no-pager
cat /etc/rsyslog.d/40-lifecycle.conf
tail /srv/scanner/logs/worker.log
```

После исправления значения `File` на `/srv/scanner/logs/worker.log` перезапустил отправитель. На принимающей стороне нашёл путь к конфигу через параметры юнита.

```bash
systemctl show lifecycle-log-receiver -p ExecStart --no-pager -l
cat /etc/lifecycle-lab/receiver.conf
ip netns exec office1 ss -ltnp 'sport = :5514'
```

Убрал проверку `$msg contains "BLOCK4_MISSING_MARKER"`, оставил условие `$fromhost-ip == "10.0.0.5"` и перезапустил приёмник. Итоговый `verify.py` нашёл одно и то же свежее событие в локальном `worker.log` и в `/var/lib/lifecycle-lab/receiver/worker-remote.log`.

## 6. Бэкап запускался как nobody

Журнал `db-backup.service` показал `sudo: a password is required`. Временный drop-in в `/run/systemd/system/db-backup.service.d/95-blind-drill.conf` задавал `User=nobody`. После удаления этого drop-in и `systemctl daemon-reload` ручной запуск службы создал новую копию. Приёмка проверила её маркер `.complete` в `/backup/db`.

## 7–8. Метрики и контрольный таймер

У `scanner-metrics.service` через `ExecStart` нашёл проверку файла `/etc/lifecycle-lab/metrics.fail`. После удаления маркера перезапустил службу и проверил её состояние.

У `scanner-check.timer` поле `Trigger` показывало запуск только на следующее утро. `systemctl cat scanner-check.timer` показал временный drop-in из `/run/systemd/system/scanner-check.timer.d/`. После его удаления, перечитывания юнитов и перезапуска таймера приёмка подтвердила `OnBootSec=1min` и `OnUnitInactiveSec=2min`.

## 2-я часть. Восстановление initramfs

На штатном пути отсутствовал `/boot/initrd.img-6.8.0-151-generic`. При пробной загрузке ядро дошло до `VFS: Unable to mount root fs`. Запись начинается с оболочки LiveISO.

```bash
mount /dev/sda2 /mnt
cat /mnt/etc/hostname
ls -lh /mnt/boot/*6.8.0-151-generic

for d in dev proc sys run; do
    mount --rbind "/$d" "/mnt/$d" &&
        mount --make-rslave "/mnt/$d"
done
chroot /mnt /bin/bash --noprofile --norc
update-initramfs -c -k 6.8.0-151-generic
ls -lh /boot/initrd.img-6.8.0-151-generic
exit
umount -R /mnt
reboot
```

На этом стенде `/boot` находится на том же разделе, что и `/`. Ключ `-c` создаёт отсутствующий образ. Версия указана явно, поскольку `uname -r` внутри `chroot` показывает загруженное ядро LiveISO. Опции `--noprofile --norc` позволяют воспроизвести шаг без загрузки настроек Bash. В кадре обычный `bash` успел сообщить об отсутствующем `ble.sh` и продолжил работу.

После загрузки с диска проверил по SSH:

```bash
uname -r
journalctl -b -u scanner-worker -n 5 --no-pager
systemctl status scanner-worker --no-pager
```

Результат — ядро `6.8.0-151-generic`, активный воркер и свежие `OK rows=220`.
