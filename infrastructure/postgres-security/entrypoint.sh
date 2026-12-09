#!/usr/bin/env bash
set -euo pipefail

input=/run/c324-input
data=/var/lib/postgresql/data
marker=$data/.c324-instance

if [[ ! $(<"$input/instance-id") =~ ^[0-9a-f]{32}$ ]]; then
    printf '%s\n' 'Invalid PostgreSQL security project identifier.' >&2
    exit 1
fi

if [[ -f $marker ]] && cmp -s "$input/instance-id" "$marker"; then
    :
elif [[ -z $(find "$data" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
    install -m 0400 "$input/instance-id" "$marker"
else
    printf '%s\n' 'PostgreSQL security volume belongs to a different project or has no marker.' >&2
    exit 1
fi

# Copy the Windows bind-mounted secrets onto Linux tmpfs with PostgreSQL ownership.
for file in server.key admin.password runtime.password; do
    install -o postgres -g postgres -m 0600 "$input/$file" "/run/c324/$file"
done
install -o postgres -g postgres -m 0644 "$input/server.crt" /run/c324/server.crt

exec /usr/local/bin/docker-entrypoint.sh "$@"
