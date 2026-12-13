#!/usr/bin/env bash
# /usr/local/sbin/cowrie-retention.sh
# Keeps Cowrie's volume from growing forever. Run daily by cowrie-retention.timer.
#   - rotated logs (cowrie.json.YYYY-MM-DD, cowrie.log.YYYY-MM-DD): gzipped once a day old,
#     deleted after COWRIE_LOG_KEEP_DAYS. The dashboard already holds their content.
#   - ttylogs (session replay) and captured files: deleted once no session newer than
#     COWRIE_TTY_KEEP_DAYS / COWRIE_DOWNLOADS_KEEP_DAYS uses them. Cowrie names them after
#     their content and bots replay the same scripts, so the dashboard's database decides
#     (python -m app.retention), never the file's age alone.
# 0 days = keep forever. --dry-run prints what would change.
set -euo pipefail

DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1

HOST_ENV="${HONEYPOT_HOST_ENV:-/etc/honeypot-dashboard/host.env}"
if [[ -r "$HOST_ENV" ]]; then
  # Sourced as root by a systemd timer: a file others can write would be a root shell.
  read -r env_owner env_mode < <(stat -c '%u %a' "$HOST_ENV")
  if [[ "$env_owner" != 0 && "$env_owner" != "$(id -u)" ]] || (( 8#$env_mode & 8#022 )); then
    echo "$HOST_ENV must be owned by root and not group/world-writable" >&2
    exit 1
  fi
  # shellcheck source=/dev/null
  source "$HOST_ENV"
fi

LOG_DAYS="${COWRIE_LOG_KEEP_DAYS:-90}"
TTY_DAYS="${COWRIE_TTY_KEEP_DAYS:-180}"
DL_DAYS="${COWRIE_DOWNLOADS_KEEP_DAYS:-180}"
CONTAINER="${DASHBOARD_CONTAINER:-honeypot-dashboard}"
DOCKER="${DOCKER:-docker}"

for key in LOG_DAYS TTY_DAYS DL_DAYS; do
  if [[ ! "${!key}" =~ ^[0-9]+$ ]]; then
    echo "cowrie-retention: $key must be a number of days (0 = keep forever)" >&2
    exit 1
  fi
done

if [[ -n "${COWRIE_JSON:-}" ]]; then
  json="$COWRIE_JSON"
else
  volume=""
  if [[ -n "${REPO_DIR:-}" && -f "$REPO_DIR/.env" ]]; then
    volume="$(sed -n 's/^COWRIE_VAR_VOLUME=//p' "$REPO_DIR/.env" | tail -n1)"
  fi
  json="/var/lib/docker/volumes/${volume:-honeypot-cowrie-var}/_data/log/cowrie/cowrie.json"
fi
case "$json" in
  */log/cowrie/cowrie.json) VAR_DIR="${json%/log/cowrie/cowrie.json}" ;;
  *) echo "cowrie-retention: COWRIE_JSON must end in /log/cowrie/cowrie.json" >&2; exit 1 ;;
esac
LOG_DIR="$VAR_DIR/log/cowrie"
TTY_DIR="$VAR_DIR/lib/cowrie/tty"
DL_DIR="$VAR_DIR/lib/cowrie/downloads"
[[ -d "$LOG_DIR" ]] || { echo "cowrie-retention: $LOG_DIR not found" >&2; exit 1; }

act() {
  if [[ "$DRY_RUN" == 1 ]]; then
    echo "would: $*"
  else
    "$@"
  fi
}

gzipped=0 removed_logs=0 removed_tty=0 removed_dl=0

# The live cowrie.json has no date suffix and is never touched.
while IFS= read -r -d '' f; do
  act gzip -9 "$f"
  gzipped=$((gzipped + 1))
done < <(find "$LOG_DIR" -maxdepth 1 -type f -regextype posix-extended \
  -regex '.*/cowrie\.(json|log)\.[0-9]{4}-[0-9]{2}-[0-9]{2}' -mtime +0 -print0)

if [[ "$LOG_DAYS" -gt 0 ]]; then
  while IFS= read -r -d '' f; do
    act rm -f "$f"
    removed_logs=$((removed_logs + 1))
  done < <(find "$LOG_DIR" -maxdepth 1 -type f -regextype posix-extended \
    -regex '.*/cowrie\.(json|log)\.[0-9]{4}-[0-9]{2}-[0-9]{2}\.gz' -mtime +"$LOG_DAYS" -print0)
fi

# Deletes $dir/$name only if it is a plain file at least $days old on disk: a hash the
# database thinks is old but Cowrie just wrote again stays.
remove_expired() {
  local dir="$1" name="$2" days="$3" path
  [[ "$name" =~ ^[0-9a-f]{64}$ ]] || return 1
  path="$dir/$name"
  [[ -f "$path" && ! -L "$path" ]] || return 1
  [[ -n "$(find "$path" -maxdepth 0 -mtime +"$days" -print)" ]] || return 1
  act rm -f "$path"
}

if [[ "$TTY_DAYS" -gt 0 || "$DL_DAYS" -gt 0 ]]; then
  if expired="$("$DOCKER" exec "$CONTAINER" python -m app.retention "$TTY_DAYS" "$DL_DAYS")"; then
    while read -r kind name; do
      case "$kind" in
        tty) remove_expired "$TTY_DIR" "$name" "$TTY_DAYS" && removed_tty=$((removed_tty + 1)) ;;
        download) remove_expired "$DL_DIR" "$name" "$DL_DAYS" && removed_dl=$((removed_dl + 1)) ;;
      esac
    done <<<"$expired"
  else
    echo "cowrie-retention: could not ask $CONTAINER which files are expired; ttylogs and downloads kept" >&2
  fi
fi

echo "cowrie-retention: gzipped $gzipped log(s), removed $removed_logs old log(s), $removed_tty ttylog(s), $removed_dl download(s)"
