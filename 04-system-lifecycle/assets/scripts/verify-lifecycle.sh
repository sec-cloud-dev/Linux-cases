#!/bin/bash
set -uo pipefail
export LC_ALL=C
umask 077
test "$(id -u)" -eq 0 || exit 2
test -r /etc/lifecycle-lab/lab.env || exit 2
test "$(stat -c %u /etc/lifecycle-lab/lab.env)" = 0 || exit 2
set -a
source /etc/lifecycle-lab/lab.env
set +a
BASE=/var/lib/lifecycle-lab
ET=$BASE/etalon
MODE=${1:---check}
case "$MODE" in --check|--etalon|--prepare-reboot) ;; *) exit 2;; esac
install -d -m 0700 "$BASE/evidence/09"
if [[ $MODE == --prepare-reboot ]]; then
    BOOT_ID=$(cat /proc/sys/kernel/random/boot_id)
    TOKEN="lifecycle-preboot-$(date +%s)-$$"
    printf 'BOOT_ID=%q\nTOKEN=%q\n' "$BOOT_ID" "$TOKEN" > "$BASE/evidence/09/preboot.env"
    logger -t lifecycle-acceptance -- "$TOKEN"
    journalctl --sync
    sync
    cat "$BASE/evidence/09/preboot.env"
    exit 0
fi
RUN=$(mktemp -d "$BASE/evidence/09/run-$(date +%Y%m%d-%H%M%S).XXXXXX")
PASS=0
FAIL=0
PROBE_FILES=()
PROBE_MOUNTS=()
cleanup() {
    local m f
    for m in "${PROBE_MOUNTS[@]}"; do
        if mountpoint -q "$m"; then umount "$m" || printf 'Cleanup: still mounted: %s\n' "$m" >&2; fi
        rmdir "$m" 2>/dev/null || true
    done
    for f in "${PROBE_FILES[@]}"; do rm -f -- "$f"; done
}
trap cleanup EXIT
check() {
    local label=$1 log
    shift
    log="$RUN/check-$((PASS+FAIL+1)).log"
    if "$@" > "$log" 2>&1; then
        PASS=$((PASS+1)); printf 'PASS %s\n' "$label"
    else
        FAIL=$((FAIL+1)); printf 'FAIL %s (%s)\n' "$label" "$log"
        tail -n 20 "$log"
    fi
}
reader() {
    runuser -u scanner-svc -- env PGDATABASE="$PGDATABASE" PGUSER="$PGUSER" \
        PGHOST="$PGHOST" PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-3}" \
        PGOPTIONS="${PGOPTIONS:--c statement_timeout=4000}" psql -X -v ON_ERROR_STOP=1 "$@"
}
same() { [[ $(systemctl show "$1" -p "$2" --value) == "$3" ]]; }
active() { local u; for u; do systemctl is-active -q "$u" || return 1; done; }
enabled() { local u; for u; do systemctl is-enabled -q "$u" || return 1; done; }
after_reboot() {
    test -r "$BASE/evidence/09/preboot.env" || return 1
    local BOOT_ID TOKEN
    source "$BASE/evidence/09/preboot.env"
    [[ $(cat /proc/sys/kernel/random/boot_id) != "$BOOT_ID" ]] || return 1
    journalctl "_BOOT_ID=${BOOT_ID//-/}" -t lifecycle-acceptance --no-pager | grep -F "$TOKEN"
}
ordinary_state() {
    [[ $(systemctl is-system-running) == running ]] || return 1
    ! systemctl is-active -q scanner-load.service || return 1
    test ! -e /etc/lifecycle-lab/metrics.fail || return 1
    test ! -e /etc/sysctl.d/zzz-lifecycle-test.conf || return 1
    test ! -e /etc/modprobe.d/99-lifecycle-dummy-options.conf || return 1
    test ! -e /etc/modprobe.d/99-lifecycle-dummy-blacklist.conf || return 1
    test ! -e /etc/modules-load.d/99-lifecycle-dummy.conf || return 1
    test ! -e /sys/module/dummy || return 1
    ! find /run/systemd/system /etc/systemd/system -type f -path '*scanner*.service.d/90-*.conf' -print | grep -q .
}
code_ownership() {
    [[ -z $(find /opt/lifecycle-lab /etc/lifecycle-lab -type f \( ! -user root -o -perm /022 \) -print -quit) ]]
}
worker_function() {
    reader -At -c 'SELECT count(*) FROM public.scan_results;' || return 1
    [[ $(reader -At -c "SELECT rolsuper FROM pg_roles WHERE rolname=current_user;") == f ]] || return 1
    [[ $(reader -At -c "SELECT has_table_privilege(current_user,'public.scan_results','SELECT') AND NOT has_table_privilege(current_user,'public.scan_results','INSERT') AND NOT has_table_privilege(current_user,'public.scan_results','UPDATE') AND NOT has_table_privilege(current_user,'public.scan_results','DELETE');") == t ]] || return 1
    runuser -u scanner-svc -- env PGDATABASE="$PGDATABASE" PGUSER="$PGUSER" PGHOST="$PGHOST" \
        PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-3}" PGOPTIONS="${PGOPTIONS:--c statement_timeout=4000}" \
        /usr/bin/python3 /opt/lifecycle-lab/worker.py --check --config /etc/lifecycle-lab/worker.yaml
}
worker_profile() {
    local pid cg quota period soft hard
    pid=$(systemctl show scanner-worker.service -p MainPID --value)
    [[ $pid =~ ^[0-9]+$ && $pid -gt 1 ]] || return 1
    read -r soft hard < <(awk '$1=="Max" && $2=="open" && $3=="files" {print $4,$5}' "/proc/$pid/limits")
    [[ $soft == 256 && $hard == 512 ]] || return 1
    cg=$(systemctl show scanner-worker.service -p ControlGroup --value)
    [[ $cg == /* ]] || return 1
    read -r quota period < "/sys/fs/cgroup$cg/cpu.max"
    [[ $quota =~ ^[0-9]+$ && $period =~ ^[0-9]+$ ]] || return 1
    (( quota * 2 == period )) || return 1
    [[ $(cat "/sys/fs/cgroup$cg/memory.max") == 268435456 ]] || return 1
    [[ $(cat "/sys/fs/cgroup$cg/pids.max") == 32 ]] || return 1
    same scanner-worker.service User scanner-svc && same scanner-worker.service Group scanner \
        && same scanner-worker.service Restart on-failure && same scanner-worker.service RestartUSec 3s \
        && same scanner-worker.service KillMode control-group && same scanner-worker.service TimeoutStopUSec 10s
}
other_profiles() {
    same scanner-check.service CPUQuotaPerSecUSec 200ms && same scanner-check.service MemoryMax 134217728 \
        && same scanner-check.service TasksMax 16 && same scanner-check.service LimitNOFILESoft 128 \
        && same scanner-check.service LimitNOFILE 256 || return 1
    same scanner-load.service CPUQuotaPerSecUSec 500ms && same scanner-load.service MemoryMax 268435456 \
        && same scanner-load.service TasksMax 16 && same scanner-load.service LimitNOFILESoft 64 \
        && same scanner-load.service LimitNOFILE 128
}
timers() {
    enabled scanner-check.timer db-backup.timer && active scanner-check.timer db-backup.timer || return 1
    same db-backup.timer Persistent yes && same scanner-check.service RemainAfterExit no || return 1
    same scanner-check.service Type oneshot || return 1
    systemctl show db-backup.timer -p TimersCalendar --value | grep -q '03:17:00' || return 1
    systemctl show scanner-check.timer -p TimersMonotonic --value | grep -q 'OnUnitInactive' || return 1
    ! grep -rE '^[[:space:]]*[^#].*db-backup\.sh' /etc/crontab /etc/cron.d /var/spool/cron/crontabs 2>/dev/null || return 1
    local end=$((SECONDS+90)) started
    while (( SECONDS < end )); do
        started=$(systemctl show scanner-check.service -p ExecMainStartTimestampMonotonic --value)
        if [[ $started =~ ^[0-9]+$ && $started -gt 0 ]]; then
            if same scanner-check.service ActiveState inactive && same scanner-check.service Result success \
                && same scanner-check.service ExecMainStatus 0; then return 0; fi
        fi
        sleep 1
    done
    return 1
}
backup_ready() {
    mountpoint -q /backup && mountpoint -q /var/lib/postgresql || return 1
    [[ ! -e /dev/mapper/db_snap ]] || return 1
    ! mountpoint -q /mnt/db-snap || return 1
    ! lvs vg_data/lv_db_snap >/dev/null 2>&1 || return 1
    python3 - <<'PY'
from pathlib import Path
p=Path('/backup/db')
good=sorted(x for x in p.glob('20*') if x.is_dir())
assert 1 <= len(good) <= 7, f'ready backups: {len(good)}'
assert all((x/'.complete').is_file() for x in good), 'unmarked ready backup'
assert any((x/'16/main/PG_VERSION').is_file() or (x/'PG_VERSION').is_file() for x in good), 'PG_VERSION missing'
assert not any(x.name.startswith(('.partial', '.incomplete')) for x in p.iterdir()), 'unfinished backup directory'
PY
}
logs_delivery() {
    local token="lifecycle-acceptance-$(date +%s)-$$" i
    active systemd-journald.service rsyslog.service lifecycle-log-receiver.service || return 1
    runuser -u scanner-svc -- /usr/bin/python3 - "$token" <<'PY' || return 1
import sys
with open('/srv/scanner/logs/worker.log','a') as f:
    f.write(sys.argv[1]+'\n')
PY
    for i in {1..15}; do
        if grep -Fq "$token" /var/lib/lifecycle-lab/receiver/worker-remote.log; then return 0; fi
        sleep 1
    done
    return 1
}
logging_config() {
    test -d /var/log/journal || return 1
    [[ $(stat -c %U /srv/scanner/logs/worker.log) == scanner-svc ]] || return 1
    runuser -u auditor -- test -r /srv/scanner/logs/worker.log || return 1
    runuser -u auditor -- test ! -w /srv/scanner/logs/worker.log || return 1
    logrotate -d /etc/logrotate.d/lifecycle-worker || return 1
    python3 - <<'PY'
import configparser,json,os,subprocess
from pathlib import Path
data=subprocess.check_output(['systemd-analyze','cat-config','systemd/journald.conf'],text=True)
cfg=configparser.ConfigParser(strict=False,interpolation=None)
cfg.read_string(data)
assert cfg['Journal']['Storage'].strip()=='persistent'
assert cfg['Journal']['SystemMaxUse'].strip()=='128M'
config=json.loads(Path('/etc/lifecycle-lab/worker.yaml').read_text())
assert config['interval']==10
assert config['log_file']=='/srv/scanner/logs/worker.log'
pid=subprocess.check_output(['systemctl','show','scanner-worker.service','-p','MainPID','--value'],text=True).strip()
target=os.stat(config['log_file'])
matched=False
for p in Path(f'/proc/{pid}/fd').iterdir():
    try:s=p.stat()
    except FileNotFoundError:continue
    if (s.st_dev,s.st_ino)==(target.st_dev,target.st_ino):matched=True
assert matched, 'worker FD does not point to current log inode'
PY
}
report_acl() {
    local f=/srv/scanner/reports/.lifecycle-acceptance-$$
    PROBE_FILES+=("$f")
    runuser -u scanner-svc -- sh -c 'umask 077; printf "acceptance\n" > "$1"' sh "$f" || return 1
    [[ $(stat -c %G "$f") == scanner ]] || return 1
    runuser -u auditor -- cat "$f" || return 1
    runuser -u auditor -- test ! -w "$f" || return 1
    runuser -u auditor -- test ! -w /srv/scanner/reports || return 1
    ! id -nG auditor | tr ' ' '\n' | grep -qx scanner
}
network() {
    local ns
    for ns in dev-router client1 office1; do test -e "/run/netns/$ns" || return 1; done
    ip -4 rule show | grep -q 'from 10.0.0.0/24 lookup t_office' || return 1
    ip -4 rule show | grep -q 'from 10.200.0.0/30 lookup t_dev' || return 1
    ip -4 route get 192.168.10.100 from 10.0.0.10 iif br-office | grep -q 'dev veth-host' || return 1
    ip -4 route get 10.0.0.10 from 10.200.0.1 | grep -q 'dev br-office' || return 1
    timeout 8 ip netns exec client1 curl -fsS --connect-timeout 2 --max-time 5 http://192.168.10.100:8080/ || return 1
    timeout 8 ip netns exec office1 curl -fsS --connect-timeout 2 --max-time 5 http://10.0.0.5:8080/ || return 1
    timeout 5 ip netns exec office1 bash -c 'exec 3<>/dev/tcp/10.0.0.5/22' || return 1
    if timeout 3 ip netns exec client1 bash -c 'exec 3<>/dev/tcp/10.200.0.1/22'; then return 1; fi
    if timeout 3 ip netns exec client1 bash -c 'exec 3<>/dev/tcp/10.0.0.5/2049'; then return 1; fi
    ip netns exec office1 ss -ltn | grep -q '10.0.0.10:5514' || return 1
    timeout 6 ip netns exec client1 dig +time=2 +tries=1 +short @192.168.10.1 example.com A | grep -E '^[0-9]+\.'
}
nfs_function() {
    local pub=/backup/.lifecycle-public-$$ priv=/backup/.lifecycle-private-$$ target=/run/lifecycle-nfs-$$
    PROBE_FILES+=("$pub" "$priv")
    PROBE_MOUNTS+=("$target")
    printf 'lifecycle-nfs-public\n' > "$pub"
    printf 'lifecycle-nfs-private\n' > "$priv"
    chmod 0644 "$pub"
    chmod 0600 "$priv"
    mkdir -m 0755 "$target" || return 1
    timeout 12 nsenter --net=/run/netns/office1 mount -t nfs4 -o ro,soft,timeo=20,retrans=1 10.0.0.5:/backup "$target" || return 1
    grep -qx lifecycle-nfs-public "$target/${pub##*/}" || return 1
    if head -c 1 "$target/${priv##*/}"; then return 1; fi
    findmnt -n -o OPTIONS "$target" | tr ',' '\n' | grep -qx ro || return 1
    umount "$target" || return 1
    rmdir "$target"
}
legacy_storage() {
    local dest=$1
    if [[ $MODE == --etalon ]]; then
        env -u PGUSER -u PGDATABASE -u PGHOST -u PGOPTIONS -u PGCONNECT_TIMEOUT \
            LIFECYCLE_STORAGE_ETALON="$dest" /opt/lifecycle-lab/verify-storage-adapted.sh --etalon || return 1
    fi
    env -u PGUSER -u PGDATABASE -u PGHOST -u PGOPTIONS -u PGCONNECT_TIMEOUT \
        LIFECYCLE_STORAGE_ETALON="$dest" /opt/lifecycle-lab/verify-storage-adapted.sh
}
collect() {
    local dest=$1 u p
    mkdir -p "$dest" || return 1
    for u in scanner-worker.service scanner-metrics.service scanner-check.service scanner-check.timer \
        db-backup.service db-backup.timer scanner-load.service lifecycle-log-receiver.service; do
        systemctl cat "$u" || return 1
        systemctl show "$u" -p User -p Group -p Type -p RemainAfterExit -p Restart -p RestartUSec \
            -p TimeoutStopUSec -p KillMode -p CPUQuotaPerSecUSec -p CPUQuotaPeriodUSec -p MemoryMax \
            -p TasksMax -p LimitNOFILESoft -p LimitNOFILE -p Nice -p IOSchedulingClass -p IOSchedulingPriority || return 1
    done > "$dest/units.txt"
    python3 - "$dest" <<'PY' || return 1
import hashlib,json,os,stat,subprocess,sys
from pathlib import Path
d=Path(sys.argv[1]); rows=[]
roots=[Path('/opt/lifecycle-lab'),Path('/etc/lifecycle-lab'),Path('/etc/sysctl.d'),Path('/etc/modprobe.d'),Path('/etc/modules-load.d'),Path('/etc/systemd/journald.conf.d')]
paths=[Path('/etc/fstab'),Path('/etc/crypttab'),Path('/etc/exports'),Path('/etc/nftables.conf'),Path('/etc/logrotate.d/lifecycle-worker'),Path('/etc/rsyslog.d/40-lifecycle.conf'),Path('/usr/local/bin/db-backup.sh')]
for root in roots:
    paths.extend(p for p in root.rglob('*') if p.is_file() and p.suffix not in {'.pyc'})
for p in sorted(set(paths)):
    if not p.is_file():continue
    s=p.stat();rows.append([str(p),s.st_uid,s.st_gid,oct(stat.S_IMODE(s.st_mode)),hashlib.sha256(p.read_bytes()).hexdigest()])
(d/'files.json').write_text(json.dumps(rows,indent=2)+'\n')
def clean(x):
    if isinstance(x,dict):return {k:clean(v) for k,v in x.items() if k not in {'handle','position','index','packets','bytes'}}
    if isinstance(x,list):return [clean(v) for v in x]
    return x
nft=json.loads(subprocess.check_output(['nft','-j','-s','list','ruleset']))
objects=[];rules={}
for item in nft['nftables']:
    if 'metainfo' in item:continue
    item=clean(item)
    if 'rule' in item:
        r=item['rule'];key='/'.join(r.get(k,'') for k in ('family','table','chain'))
        rules.setdefault(key,[]).append(r)
    else:objects.append(item)
(d/'nft.json').write_text(json.dumps({'objects':sorted(objects,key=lambda x:json.dumps(x,sort_keys=True)),'rules':rules},sort_keys=True,indent=2)+'\n')
PY
    for p in / /var/lib/postgresql /srv/scanner /backup /tmp; do
        findmnt -n -o TARGET,UUID,FSTYPE,OPTIONS "$p" || return 1
    done > "$dest/mounts.txt"
    getfacl -p /srv/scanner/reports /srv/scanner/logs /srv/scanner/logs/worker.log > "$dest/acl.txt" || return 1
    {
        sysctl -n vm.swappiness || return 1
        ip -4 rule show || return 1
        ip -4 route show table t_dev | sed -E 's/default via [0-9.]+/default via @WAN_GW@/' || return 1
        ip -4 route show table t_office | sed -E 's/default via [0-9.]+/default via @WAN_GW@/' || return 1
        ip netns exec dev-router ip -4 route show || return 1
        ip netns exec client1 ip -4 route show || return 1
        ip netns exec office1 ip -4 route show || return 1
        pvs --noheadings -o pv_uuid,vg_name,pv_size --units b || return 1
        lvs --noheadings -o vg_name,lv_name,lv_uuid,lv_size --units b || return 1
    } > "$dest/resources-network.txt"
}

check 'перезагрузка подтверждена; journal предыдущей загрузки сохранён' after_reboot
check 'обычный режим, генератор нагрузки остановлен' ordinary_state
check 'службы прежнего и нового стенда работают' active scanner-worker.service scanner-metrics.service postgresql@16-main.service stand-net.service nfs-server.service ssh.service
check 'воркер и таймеры включены для загрузки' enabled scanner-worker.service scanner-check.timer db-backup.timer
check 'код и конфиги принадлежат root и не доступны на запись группе/остальным' code_ownership
check 'SQL только чтение и реальная проверка отчёта воркером' worker_function
check 'реальные rlimits и cgroup работающего воркера' worker_profile
check 'профили конечной проверки и генератора нагрузки' other_profiles
check 'таймеры, отсутствие cron-дубля и автоматическая проверка после загрузки' timers
check 'готовые бэкапы и отсутствие незавершённого снапшота' backup_ready
check 'постоянный journal и конфигурация ротации/ACL' logging_config
check 'новая файловая запись дошла до отдельного получателя' logs_delivery
check 'наследуемые права новых отчётов и запрет записи auditor' report_acl
check 'маршруты/PBR, HTTP, DNS, разрешённый SSH и запрещённые направления' network
check 'реальный NFS из office1: чтение, ro и root_squash' nfs_function
check 'vm.swappiness=30 в работающем ядре' test "$(sysctl -n vm.swappiness)" = 30
if [[ $MODE == --etalon ]]; then
    check 'регрессия блока 3 с timer вместо cron и отдельным новым эталоном' legacy_storage "$RUN/storage"
else
    check 'регрессия блока 3 с timer вместо cron и отдельным новым эталоном' legacy_storage "$ET/storage"
fi
check 'снимок устойчивой конфигурации' collect "$RUN/current"
if [[ $MODE == --check ]]; then
    check 'устойчивая конфигурация совпадает с новым эталоном' diff -ru "$ET/current" "$RUN/current"
fi
printf 'PASS=%s FAIL=%s evidence=%s\n' "$PASS" "$FAIL" "$RUN" | tee "$RUN/result.txt"
(( FAIL == 0 )) || exit 1
if [[ $MODE == --etalon ]]; then
    test ! -e "$ET" || { printf 'Эталон уже существует: %s\n' "$ET" >&2; exit 2; }
    install -d -m 0700 "$ET"
    cp -a "$RUN/current" "$ET/current"
    cp -a "$RUN/storage" "$ET/storage"
fi
