#!/usr/bin/env bash
set -euo pipefail
test "$(id -u)" -eq 0
EV=/var/lib/lifecycle-lab/evidence/03
test "$(cat /proc/sys/kernel/random/boot_id)" != "$(cat "$EV/boot-id-before-poweroff")"
test "$(date +%s)" -gt "$(cat "$EV/missed-trigger.epoch")"
systemctl is-enabled --quiet db-backup.timer
systemctl is-active --quiet db-backup.timer
for ((i=0; i<180; i++)); do
    find /backup/db -mindepth 1 -maxdepth 1 -type d -name '20*' | sort > "$EV/ready-after-boot.txt"
    comm -13 "$EV/ready-before-poweroff.txt" "$EV/ready-after-boot.txt" > "$EV/catchup-new-copies.txt"
    test "$(wc -l < "$EV/catchup-new-copies.txt")" -eq 1 && break
    sleep 1
done
test "$(wc -l < "$EV/catchup-new-copies.txt")" -eq 1
test -f "$(cat "$EV/catchup-new-copies.txt")/.complete"
for ((i=0; i<30; i++)); do
    test "$(systemctl show db-backup.service -p ActiveState --value)" != activating && break
    sleep 1
done
test "$(systemctl show db-backup.service -p Result --value)" = success
journalctl -b -u db-backup.timer -u db-backup.service --no-pager | tee "$EV/catchup-current-boot.txt"
systemctl show db-backup.timer -p LastTriggerUSec -p NextElapseUSecRealtime | tee "$EV/catchup-timer.txt"
test "$(journalctl -b -u db-backup.service -o cat --no-pager | grep -c '^\[db-backup\] OK:')" -eq 1
rm /etc/systemd/system/db-backup.timer.d/90-catchup-test.conf
systemctl daemon-reload
systemctl restart db-backup.timer
systemctl enable --now scanner-check.timer
test ! -e /etc/cron.d/db-backup
systemctl list-timers db-backup.timer scanner-check.timer --all | tee "$EV/final-timers.txt"
systemctl cat db-backup.timer scanner-check.timer | tee "$EV/final-timer-config.txt"
test "$(find /backup/db -mindepth 2 -maxdepth 2 -name .complete | wc -l)" -eq 7
test -z "$(find /backup/db -maxdepth 1 -name '.incomplete-*' -print -quit)"
! lvs vg_data/lv_db_snap >/dev/null 2>&1
test ! -e /dev/mapper/db_snap
! mountpoint -q /mnt/db-snap
timeout 10 runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d scanner -c 'SELECT count(*) FROM scan_results;'
systemctl is-active --quiet scanner-worker.service
printf 'CHAPTER_03_PASS\n'
