#!/bin/sh
# Transitional write backend: converts microwatts (stdin) to whole watts and
# calls the sudoers-granted r9700-tunerd CLI. Used as INFERUNTD_CAP_WRITER on
# this box until infertuned owns sysfs directly.
exec awk '{print int($1/1000000+0.5)}' | xargs -I{} sudo -n /usr/local/sbin/r9700-tunerd set-power-cap {}
