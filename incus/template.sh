#!/bin/bash
# template.sh <name>: build the container that engineers, and build boxes, are copies of.
#
# `org up` runs this for the engineers' template (incus/up.sh) and `org box` for its own
# (org/box.py), so both are made the same way: Debian 13 with nesting, a network card the other
# containers cannot reach and that cannot change its address, and incus/bootstrap.sh run inside.
# ORG_TEMPLATE_ENV holds the installation's own tools as the shell lines incus/template_env.py
# prints; empty builds from bootstrap.sh alone. The container is left stopped.
#
# It ends with an error, and leaves the container for a look, when the bootstrap did not finish,
# a tool is missing or a login is in it.
set -eu

here=$(cd "$(dirname "$0")" && pwd -P)
name="${1:?template.sh: the name of the container to build}"
template_env="${ORG_TEMPLATE_ENV:-}"

say() { printf 'org: %s\n' "$*"; }
die() { printf 'org: %s\n' "$*" >&2; exit 1; }
inc() { incus "$@" </dev/null; }   # incus reads stdin when it is not a terminal; never ours

say "template: building $name (a few minutes)"
inc init -q images:debian/13 "$name" -c security.nesting=true
# Its network card: a port the other engineers' containers cannot reach, and an address it cannot change.
inc config device override "$name" eth0 security.port_isolation=true security.ipv4_filtering=true >/dev/null
inc start -q "$name"
incus exec "$name" -T -- sh -c 'for i in $(seq 1 60); do ip -4 -o addr show scope global 2>/dev/null | grep -q inet && exit 0; sleep 0.5; done; exit 1' </dev/null \
  || die "template: $name got no network address"
facts=$( { [ -z "$template_env" ] || printf '%s\n' "$template_env"; cat "$here/bootstrap.sh"; } | incus exec "$name" -T -- sh -s) \
  || die "template: the bootstrap did not finish in $name"
inc stop -q "$name"
missing=$(printf '%s\n' "$facts" | sed -n 's/^missing=//p')
[ -z "$missing" ] || die "template: $name is missing $missing"
# A package or command the installation named that did not finish: a template without it is not used.
failed=$(printf '%s\n' "$facts" | sed -n 's/^failed=/  /p')
[ -z "$failed" ] || die "template: $name is not used: these from machines.incus.template did not finish:
$failed"
[ "$(printf '%s\n' "$facts" | sed -n 's/^login=//p')" = no ] || die "template: $name has a login in it; a template must be blank"
say "template: $name ready ($(printf '%s\n' "$facts" | sed -n 's/^claude=//p'); docker $(printf '%s\n' "$facts" | sed -n 's/^docker=//p'))"
