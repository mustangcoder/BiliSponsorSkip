#!/bin/sh
set -eu
cd /opt/bss-board
. ./private/board.env
dir="acme/live/$BOARD_HOST"
umask 077
test -s "$dir/fullchain.pem"
test -s "$dir/privkey.pem"
install -m 600 "$dir/privkey.pem" private/server.key
install -m 600 "$dir/fullchain.pem" private/chain.crt
if systemctl is-active --quiet bss-board; then systemctl restart bss-board; fi
