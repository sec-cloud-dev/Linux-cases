#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export LVM_SUPPRESS_FD_WARNINGS=1
umask 027
test "$(id -u)" -eq 0
VG=vg_data
LV=lv_db
SNAP=lv_db_snap
MAP=db_snap
MNT=/mnt/db-snap
SOURCE=/var/lib/postgresql
DEST=/backup/db
KEY=/etc/luks-keys/db.key
stage=
child=
frozen=0
snap_owned=0
map_owned=0
mount_owned=0
log() { logger -t db-backup -- "$*"; printf '[db-backup] %s\n' "$*"; }
exec 9>/run/db-backup.lock
if ! flock -n 9; then
    log 'CONFLICT: another backup holds the lock'
    exit 75
fi
cleanup() {
    rc=$?
    trap - EXIT INT TERM
    if test -n "$child"; then
        kill -TERM "$child" 2>/dev/null || true
        wait "$child" 2>/dev/null || true
    fi
    if test "$frozen" -eq 1; then
        fsfreeze -u "$SOURCE" || rc=1
    fi
    if test "$mount_owned" -eq 1 && mountpoint -q "$MNT"; then umount "$MNT" || rc=1; fi
    if test "$map_owned" -eq 1 && test -e "/dev/mapper/$MAP"; then cryptsetup close "$MAP" || rc=1; fi
    if test "$snap_owned" -eq 1 && lvs "$VG/$SNAP" >/dev/null 2>&1; then lvremove -y "$VG/$SNAP" || rc=1; fi
    if test -n "$stage"; then
        case "$stage" in "$DEST"/.incomplete-*) rm -rf --one-file-system -- "$stage";; *) rc=1;; esac
    fi
    rm -f /run/lifecycle-lab/backup-phase
    if test "$rc" -eq 0; then log "OK: $final"; else log "FAILED rc=$rc"; fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mountpoint -q "$SOURCE"
mountpoint -q /backup
test "$(findmnt -rn -M "$SOURCE" -o FSTYPE)" = xfs
test "$(readlink -f "$(findmnt -rn -M "$SOURCE" -o SOURCE)")" = "$(readlink -f /dev/mapper/db_crypt)"
test ! -e "/dev/mapper/$MAP"
! mountpoint -q "$MNT"
! lvs "$VG/$SNAP" >/dev/null 2>&1
mkdir -p "$MNT" "$DEST" /run/lifecycle-lab
mode=normal
if test -f /run/lifecycle-lab/backup-test-mode; then
    test "$(stat -c '%u:%a' /run/lifecycle-lab/backup-test-mode)" = 0:600
    mode=$(cat /run/lifecycle-lab/backup-test-mode)
fi
stamp=$(date +%F_%H%M%S_%N)
final="$DEST/$stamp"
stage=$(mktemp -d "$DEST/.incomplete-$stamp.XXXXXX")
log 'freeze + LVM snapshot'
frozen=1
fsfreeze -f "$SOURCE"
lvcreate -s -L 500M -n "$SNAP" "$VG/$LV"
snap_owned=1
fsfreeze -u "$SOURCE"
frozen=0
cryptsetup open --key-file "$KEY" "/dev/$VG/$SNAP" "$MAP"
map_owned=1
mount -o ro,nouuid "/dev/mapper/$MAP" "$MNT"
mount_owned=1
printf '%s\n' mounted > /run/lifecycle-lab/backup-phase
test "$mode" != fail-after-mount
previous=
while IFS= read -r candidate; do
    test -f "$candidate/.complete" && previous=$candidate
done < <(find "$DEST" -mindepth 1 -maxdepth 1 -type d -name '20*' -print | LC_ALL=C sort)
args=(-aHAX --delete --exclude=/.complete)
test -z "$previous" || args+=(--link-dest="$previous")
test "$mode" != slow-copy || args+=(--bwlimit=128)
printf '%s\n' copying > /run/lifecycle-lab/backup-phase
log "copying: $stage"
rsync "${args[@]}" "$MNT/" "$stage/" &
child=$!
wait "$child"
child=
umount "$MNT"
mount_owned=0
cryptsetup close "$MAP"
map_owned=0
lvremove -y "$VG/$SNAP"
snap_owned=0
printf 'completed=%s\n' "$(date --iso-8601=seconds)" > "$stage/.complete"
chmod 0644 "$stage/.complete"
sync -f "$stage"
mv -- "$stage" "$final"
stage=
mapfile -t completed < <(find "$DEST" -mindepth 1 -maxdepth 1 -type d -name '20*' -print | LC_ALL=C sort)
for candidate in "${completed[@]}"; do test -f "$candidate/.complete"; done
remove_count=$((${#completed[@]} - 7))
if test "$remove_count" -gt 0; then
    for ((i=0; i<remove_count; i++)); do rm -rf --one-file-system -- "${completed[i]}"; done
fi
