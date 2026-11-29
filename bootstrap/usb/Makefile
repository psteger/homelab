# Bootstrap USB (PLAN.md §7.4). Run from anywhere: make -C bootstrap/usb <target>
#
#   make data             render + encrypt the router config, scripts, age, bundles
#                         (asks for the master key passphrase: SOPS needs it to render)
#   make image            data + the pinned VyOS ISO → ~/.cache/homelab-usb/usb.img
#   make usb DEV=/dev/sdX write the image to the stick (checks it's a removable USB disk)
#   make test             Stage A + B end to end in a UEFI VM (example config, throwaway key)
#
# Rebuild after any router config change or VyOS bump: the stick carries the render.

ROOT   := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/../..)
CACHE  ?= $(HOME)/.cache/homelab-usb
IMG    := $(CACHE)/usb.img
UV     := cd $(ROOT) && uv run

.PHONY: data image usb usb-refresh test

data:
	cd $(ROOT) && tools/with-master-key.sh uv run homelab usb build

image: data
	$(UV) homelab usb image --out $(IMG)

usb-refresh: image

usb: image
	@test -n "$(DEV)" || { echo "usage: make usb DEV=/dev/sdX"; exit 1; }
	@test -b "$(DEV)" || { echo "$(DEV) is not a block device"; exit 1; }
	@[ "$$(lsblk -dn -o TRAN $(DEV))" = usb ] || { echo "$(DEV) is not a USB disk: refusing"; exit 1; }
	@[ "$$(lsblk -dn -o RM $(DEV) | tr -d ' ')" = 1 ] || { echo "$(DEV) is not removable: refusing"; exit 1; }
	@! lsblk -n -o MOUNTPOINTS $(DEV) | grep -q . || { echo "$(DEV) has mounted partitions: unmount first"; exit 1; }
	@lsblk -d -o PATH,MODEL,SERIAL,SIZE,TRAN $(DEV)
	@printf 'Erase %s and write the bootstrap image? Type YES: ' "$(DEV)"; read ans; [ "$$ans" = YES ]
	sudo dd if=$(IMG) of=$(DEV) bs=4M conv=fsync oflag=direct status=progress
	sync

test:
	$(UV) --group dev python tools/stage-a-vm-test.py
