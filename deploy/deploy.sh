#!/bin/bash
# Howdy Boot (static) deploy. Usage:
#   git archive --format=tar.gz HEAD | ssh root@box "/opt/howdyboot/deploy.sh deploy <sha12>"
#   /opt/howdyboot/deploy.sh switch <sha12>   # rollback to an existing release
#   /opt/howdyboot/deploy.sh status
set -euo pipefail
cd /opt/howdyboot
action=${1:-status}; sha=${2:-}
health() { for i in $(seq 1 10); do c=$(docker compose exec -T web wget -qO- -S http://127.0.0.1:8080/ 2>&1 | awk '/HTTP\//{print $2}' | tail -1); [[ $c == 200 ]] && { echo "health: / -> 200"; return 0; }; sleep 2; done; echo "health FAILED ($c)"; return 1; }
switch() {
  [[ -f releases/$1/index.html ]] || { echo "release $1 missing"; exit 3; }
  prev=$(cat current.sha 2>/dev/null || echo none)
  ln -sfn "releases/$1" current.tmp && mv -Tf current.tmp current
  echo "$1" > current.sha
  docker compose up -d web >/dev/null
  health || { echo "ROLLBACK: $0 switch $prev"; exit 4; }
  echo "switched $prev -> $1 (rollback: $0 switch $prev)"
}
case $action in
  deploy) [[ $sha =~ ^[0-9a-f]{7,40}$ ]] || { echo bad sha; exit 2; }
          d=releases/$sha; rm -rf "$d"; mkdir -p "$d"; tar -xzf - -C "$d"; switch "$sha" ;;
  switch) switch "$sha" ;;
  status) echo "current: $(cat current.sha 2>/dev/null)"; ls -1t releases; docker compose ps --format '{{.Name}} {{.Status}}' ;;
  *) echo unknown; exit 2 ;;
esac
ls -1t releases | tail -n +6 | while read r; do [[ $r != "$(cat current.sha)" ]] && rm -rf "releases/$r"; done || true
