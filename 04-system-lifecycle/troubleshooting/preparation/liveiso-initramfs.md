# Отложенный сценарий Восстановление initramfs через LiveISO

Материал перенесён из сборки блока 4. Использовать при подготовке отдельного этапа траблшутинга после сборки, повторения пробелов и второго собеса. Это известный учебный сценарий; зачётное задание вслепую пока не составлено.

Предусловие: исправная `lifecycle-recovery` подготовлена по разделу [«Подготовка отдельной VM»](scenarios.md#подготовка-отдельной-vm-для-загрузочных-сценариев): отдельный `/boot`, сохранённые UUID, версия ядра, исправный initramfs и снимок выключенной VM.

## 1. Известный сбой initramfs

В recovery-VM, root:

```bash
source /root/lifecycle-recovery.env
STATE=/var/lib/lifecycle-recovery
WORK=$(mktemp -d "$STATE/broken-root.XXXXXX")
printf '#!/bin/lifecycle-deliberately-missing-interpreter\n' > "$WORK/init"
chmod 755 "$WORK/init"
(cd "$WORK" && find . -print0 | cpio --null --create --format=newc --owner=0:0 | gzip -n) > "$STATE/initrd-broken.cpio.gz"
```
Собрать корректный архив с исполняемым `/init`, интерпретатора которого нет. Исправный образ остаётся в `$STATE`.

```bash
lsinitramfs "$STATE/initrd-broken.cpio.gz"
install -m 644 "$STATE/initrd-broken.cpio.gz" "/boot/initrd.img-$KERNEL_VER"
echo "Выбрать в GRUB ядро $KERNEL_VER"
sync
reboot
```
В GRUB выбрать показанную версию ядра. Зафиксировать отказ раннего запуска на видео.

На хосте, после зафиксированного отказа:

```bash
VBoxManage controlvm lifecycle-recovery poweroff
VBoxManage storageattach lifecycle-recovery --storagectl SATA --port 1 --device 0 --type dvddrive --medium /home/marcius/ubuntu-24.04-live-server-amd64.iso
VBoxManage modifyvm lifecycle-recovery --boot1 dvd --boot2 disk
VBoxManage startvm lifecycle-recovery --type gui
```
Загрузить LiveISO. В меню установщика открыть Help → Enter shell или перейти в shell через F2.

## 2. LiveISO, отдельный /boot и chroot

В shell LiveISO:

```bash
sudo bash
lsblk -o NAME,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINTS
mount /dev/disk/by-label/lifecycle-root /mnt
cat /mnt/etc/hostname
mount /dev/disk/by-label/lifecycle-boot /mnt/boot
findmnt -R /mnt
```
Убедиться, что подключён корень `lifecycle-recovery`, а отдельный `/boot` находится именно в `/mnt/boot`.

```bash
for tree in dev proc sys run; do
    mount --rbind "/$tree" "/mnt/$tree"
    mount --make-rslave "/mnt/$tree"
done
uname -r
chroot /mnt /bin/bash
```
Дать установленной системе доступ к нужным интерфейсам. Запомнить ядро LiveISO; `chroot` его не заменяет.

Внутри chroot:

```bash
source /root/lifecycle-recovery.env
uname -r
echo "Восстанавливаем установленное ядро: $KERNEL_VER"
findmnt -M /boot -o SOURCE,UUID,FSTYPE
ls "/lib/modules/$KERNEL_VER"
```
Работающее ядро принадлежит LiveISO, а цель пересборки берётся из сохранённой конфигурации установленной системы.

```bash
if test -f "/boot/initrd.img-$KERNEL_VER"; then
    update-initramfs -u -k "$KERNEL_VER"
else
    update-initramfs -c -k "$KERNEL_VER"
fi
lsinitramfs "/boot/initrd.img-$KERNEL_VER" > /var/lib/lifecycle-recovery/initrd-rebuilt.list
grep -m 5 -E '^init$|lib/modules/' /var/lib/lifecycle-recovery/initrd-rebuilt.list
```
Существующий образ обновить через `-u`, отсутствующий создать через `-c`. В новом архиве снова есть init и модули.

```bash
exit
cd /
sync
umount -R /mnt
poweroff
```
Выйти из chroot, освободить дерево монтирования и выключить Live-систему.

На хосте:

```bash
VBoxManage showvminfo lifecycle-recovery --machinereadable | rg '^VMState="poweroff"$'
VBoxManage modifyvm lifecycle-recovery --boot1 disk --boot2 dvd
VBoxManage storageattach lifecycle-recovery --storagectl SATA --port 1 --device 0 --type dvddrive --medium emptydrive
VBoxManage startvm lifecycle-recovery --type gui
```
Отключить ISO и загрузить восстановленный системный диск.

В recovery-VM:

```bash
sudo bash
source /root/lifecycle-recovery.env
uname -r
findmnt -M /
findmnt -M /boot
systemctl is-active lifecycle-recovery-check
```
Загружено сохранённое ядро, корень и `/boot` на своих разделах, контрольная служба работает. Конец отдельного сценария восстановления.
