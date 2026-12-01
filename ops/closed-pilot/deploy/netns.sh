#!/bin/sh
set -eu
name=botmax-pilot
case "${1:-}" in
    start)
        test ! -e "/run/netns/$name"
        /usr/sbin/ip netns add "$name"
        if ! /usr/sbin/ip -n "$name" link set lo up; then
            /usr/sbin/ip netns del "$name"
            exit 1
        fi
        ;;
    stop)
        if test -e "/run/netns/$name"; then /usr/sbin/ip netns del "$name"; fi
        ;;
    *) exit 2 ;;
esac
