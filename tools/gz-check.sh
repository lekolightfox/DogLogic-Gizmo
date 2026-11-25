#!/bin/sh
# Read-only boot-virus check of a Gizmo eMMC, run from the netboot rescue system:
#   wget -qO- http://<server>/gz-check.sh | sh -s <server>   (serve/ also needs vscan.py)
# Prints the MBR code (clean = 33 c0 fa 8e d8 …), partitions, scan hits, and for each hit
# whether the sector is free or which file owns it. Writes nothing to the eMMC.
S=${1:?usage: gz-check.sh <server-ip>}
grep -q dl-cdn.alpinelinux.org /etc/hosts || echo "$S dl-cdn.alpinelinux.org" >> /etc/hosts
apk add -q python3 e2fsprogs e2fsprogs-extra >/dev/null 2>&1
wget -q -O /tmp/vscan.py http://$S/vscan.py
D=/dev/mmcblk0
echo "MBR code: $(dd if=$D bs=512 count=1 2>/dev/null | od -An -tx1 -N8 | tr -s ' ')"
fdisk -l $D 2>/dev/null | grep "^$D"
python3 /tmp/vscan.py $D ${D}boot0 ${D}boot1 > /tmp/scan.txt
cat /tmp/scan.txt
# For each hit sector: which partition, block, and owner (if any)
grep " at sector " /tmp/scan.txt | awk '{print $4}' | sort -un | while read s; do
	[ "$s" = 0 ] && { echo "sector 0: boot sector"; continue; }
	for p in $(ls ${D}p* 2>/dev/null); do
		n=${p##*p}; start=$(cat /sys/block/mmcblk0/mmcblk0p$n/start); size=$(cat /sys/block/mmcblk0/mmcblk0p$n/size)
		if [ "$s" -ge "$start" ] && [ "$s" -lt $((start + size)) ]; then
			bs=$(dumpe2fs -h $p 2>/dev/null | awk -F: '/^Block size/{gsub(/ /,"",$2); print $2}')
			b=$(( (s - start) * 512 / bs ))
			used=$(debugfs -R "testb $b" $p 2>/dev/null | grep -c "marked in use")
			owner=$(debugfs -R "icheck $b" $p 2>/dev/null | awk 'NR==2{print $2}')
			path=$( [ -n "$owner" ] && [ "$owner" != "<block" ] && debugfs -R "ncheck $owner" $p 2>/dev/null | awk 'NR==2{print $2}')
			echo "sector $s: $p block $b, $( [ "$used" = 1 ] && echo "IN USE by inode $owner $path" || echo free)"
			continue 2
		fi
	done
	echo "sector $s: outside all partitions"
done
