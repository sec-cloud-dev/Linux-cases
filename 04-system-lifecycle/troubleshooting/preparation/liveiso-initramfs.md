# Восстановление initramfs через LiveISO

Сценарий главы 1 на `server` со снимком `block4-troubleshooting-clean`. Подготовку и итоговую проверку делаем по SSH. Для диагностики раннего сбоя и запуска LiveISO используем консоль VirtualBox.

## 1. Подготовка по SSH

Под root выписать версию установленного ядра и UUID корневой ФС. `/boot` находится на этой же ФС. Сохранить исходный образ.

```bash
hostname
uname -r
findmnt -M / -o SOURCE,FSTYPE,UUID
findmnt -T /boot -o TARGET,SOURCE,FSTYPE,UUID
install -d -m 700 /root/block4-boot-recovery
KERNEL_VER=$(uname -r)
STATE=/root/block4-boot-recovery
printf '%s\n' "$KERNEL_VER" > "$STATE/kernel-version"
cp -a "/boot/initrd.img-$KERNEL_VER" "$STATE/initrd.img-$KERNEL_VER.good"
```

## 2. Известный сбой initramfs

Собрать корректный архив с исполняемым `/init`, для которого отсутствует интерпретатор. Сохранённая копия остаётся на корневой ФС.

```bash
WORK=$(mktemp -d "$STATE/broken-root.XXXXXX")
printf '#!/bin/lifecycle-deliberately-missing-interpreter\n' > "$WORK/init"
chmod 755 "$WORK/init"
(cd "$WORK" && find . -print0 | cpio --null --create --format=newc --owner=0:0 | gzip -n) > "$STATE/initrd-broken.cpio.gz"
lsinitramfs "$STATE/initrd-broken.cpio.gz"
install -m 644 "$STATE/initrd-broken.cpio.gz" "/boot/initrd.img-$KERNEL_VER"
sync
reboot
```

В VirtualBox открыть консоль `server`, выбрать нужное ядро в GRUB и зафиксировать сообщение об ошибке `/init`.

## 3. Загрузка LiveISO и chroot

Когда зависание на ранней загрузке подтверждено, выключить VM в VirtualBox. На хосте под `marcius` подключить ISO к приводу `IDE 0:0` и поставить его первым в очереди загрузки.

```bash
VBoxManage storageattach server --storagectl IDE --port 0 --device 0 --type dvddrive --medium ~/ubuntu-24.04-live-server-amd64.iso
VBoxManage modifyvm server --boot1 dvd --boot2 disk
VBoxManage startvm server --type gui
```

В установщике открыть **Help → Enter shell** или перейти в shell через `Ctrl+Alt+F2`. Сверить UUID с записанным до аварии. В эталоне корневая ФС `server` имеет UUID `d3228ddf-6b7b-464c-8099-e561f4bbe2f9`.

```bash
sudo -i
lsblk -f
mount /dev/disk/by-uuid/d3228ddf-6b7b-464c-8099-e561f4bbe2f9 /mnt
cat /mnt/etc/hostname
findmnt -T /mnt/boot
```

Убедиться, что hostname — `server`, а путь `/mnt/boot` находится на смонтированном корне. Для этого ремонта достаточно корневой ФС.

```bash
for tree in dev proc sys run; do
    mount --rbind "/$tree" "/mnt/$tree"
    mount --make-rslave "/mnt/$tree"
done
chroot /mnt /bin/bash
KERNEL_VER=$(cat /root/block4-boot-recovery/kernel-version)
ls "/lib/modules/$KERNEL_VER"
update-initramfs -u -k "$KERNEL_VER"
lsinitramfs "/boot/initrd.img-$KERNEL_VER" > /root/block4-boot-recovery/initrd-rebuilt.list
grep -m 5 -E '^init$|lib/modules/' /root/block4-boot-recovery/initrd-rebuilt.list
```

Сборка идёт для версии из сохранённого файла. `uname -r` внутри chroot показывает ядро LiveISO.

```bash
exit
cd /
sync
umount -R /mnt
poweroff
```

Когда VM выключилась, на хосте вернуть загрузку с диска.

```bash
VBoxManage storageattach server --storagectl IDE --port 0 --device 0 --type dvddrive --medium emptydrive
VBoxManage modifyvm server --boot1 disk --boot2 dvd
VBoxManage startvm server --type gui
```

## 4. Проверка по SSH

```bash
hostname
uname -r
findmnt -T /boot
findmnt -M /var/lib/postgresql
findmnt -M /srv/scanner
findmnt -M /backup
systemctl is-active postgresql@16-main scanner-worker
journalctl -b -u scanner-worker -n 10 --no-pager
```

Ожидаем загрузку нужного ядра, рабочие монтирования и свежую успешную строку воркера. При необходимости полного отката восстанавливаем выключенную VM `server` из `block4-troubleshooting-clean`.
