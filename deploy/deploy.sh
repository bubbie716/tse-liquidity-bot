#!/usr/bin/env bash
# Deploy tested code from a private GitHub repo via the TRIGKEY's same-account runner.
# Never modify .env, config.json, data/, or the installed systemd unit.
set -Eeuo pipefail
umask 077

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
app="${TSE_DEPLOY_DIR:-$HOME/tse-liquidity-bot}"
state="$HOME/.local/state/tse-bot-deploy"
service=tse-liquidity.service
revision="${GITHUB_SHA:-local}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

if [[ $EUID -eq 0 ]]; then
  echo "Run the Actions runner as the same non-root user that owns the bot." >&2
  exit 1
fi
if [[ ! -d "$app/tsebot" || ! -f "$app/.env" || ! -f "$app/config.json" || ! -x "$app/.venv/bin/python" ]]; then
  echo "Existing bot installation not found at $app" >&2
  exit 1
fi
systemctl --user cat "$service" >/dev/null
mkdir -p "$state"
exec 9>"$state/deploy.lock"
flock -n 9 || { echo "Another deployment is running."; exit 1; }

echo "Preparing revision $revision without interrupting the running bot."
stage="$(mktemp -d "$state/stage.XXXXXX")"
backup="$(mktemp -d "$state/backup.XXXXXX")"
# Only source/config-free files are staged. Never copy secrets back to the Actions workspace.
cp -a "$repo/tsebot" "$repo/tests" "$repo/requirements.txt" "$stage/"
old_python="$app/.venv/bin/python"
candidate_python="$old_python"
new_env=""
if ! cmp -s "$repo/requirements.txt" "$app/requirements.txt"; then
  hash="$(sha256sum "$repo/requirements.txt" | cut -d' ' -f1)"
  new_env="$state/venv-$hash"
  if [[ ! -f "$new_env/.ready" ]]; then
    python3 -m venv "$new_env"
    "$new_env/bin/python" -m pip install -r "$repo/requirements.txt"
    touch "$new_env/.ready"
  fi
  candidate_python="$new_env/bin/python"
fi
# CI tested on GitHub; verify the candidate imports and runs against this machine's Python before stopping.
(cd "$repo" && "$candidate_python" -m unittest discover -s tests -q)
echo "Candidate tests passed."

# Do not interrupt exchange shutdown. With a normal one-hour window, this waits <= ~63 minutes.
waited=0
while true; do
  if "$old_python" "$repo/deploy/window.py" "$app/config.json"; then
    break
  else
    rc=$?
  fi
  if [[ "$rc" != 1 ]]; then echo "Invalid maintenance configuration."; exit 1; fi
  if [[ "$waited" -ge 5400 ]]; then echo "Maintenance defer timed out."; exit 1; fi
  echo "Maintenance window or close buffer: deployment deferred 60 seconds."
  sleep 60
  waited=$((waited+60))
done

was_active=0
if systemctl --user is-active --quiet "$service"; then was_active=1; fi
# Copy rollback material before stopping. No account data or credentials copied.
cp -a "$app/tsebot" "$backup/"
[[ ! -d "$app/tests" ]] || cp -a "$app/tests" "$backup/"
cp -a "$app/requirements.txt" "$backup/"
swapped_env=0
changed=0

verify() {
  (cd "$app" && PYTHONPATH="$app" "$app/.venv/bin/python" "$repo/deploy/verify_idle.py" "$app")
}
rollback() {
  echo "Deployment failed, restoring previous source. Bot will restart only after idle verification." >&2
  # If new code ran, stop it before modifying source.
  systemctl --user stop "$service" || return 1
  if [[ "$changed" == 1 ]]; then
    rm -rf "$app/tsebot" "$app/tests"
    cp -a "$backup/tsebot" "$app/"
    [[ ! -d "$backup/tests" ]] || cp -a "$backup/tests" "$app/"
    cp -a "$backup/requirements.txt" "$app/"
  fi
  if [[ "$swapped_env" == 1 ]]; then
    rm -f "$app/.venv"
    mv "$backup/old-venv" "$app/.venv"
  fi
  verify || return 1
  if [[ "$was_active" == 1 ]]; then systemctl --user start "$service" || return 1; fi
  return 0
}

if [[ "$was_active" == 1 ]]; then
  echo "Stopping the live service and letting it cancel its managed orders."
  systemctl --user stop "$service"
fi
# Refuse to deploy/restart if stopped process could not clear server-side orders.
if ! verify; then
  echo "Bot left stopped for manual review; no code was changed." >&2
  exit 1
fi

on_failure() {
  rc=$?
  trap - ERR INT TERM
  set +e
  rollback
  if [[ $? == 0 ]]; then echo "Previous code restored."; else echo "ROLLBACK NEEDS MANUAL REVIEW; inspect the stopped bot." >&2; fi
  if [[ "$rc" == 0 ]]; then rc=1; fi
  exit "$rc"
}
trap on_failure ERR INT TERM

changed=1
rm -rf "$app/tsebot" "$app/tests"
mv "$stage/tsebot" "$stage/tests" "$app/"
cp "$stage/requirements.txt" "$app/requirements.txt"
if [[ -n "$new_env" ]]; then
  mv "$app/.venv" "$backup/old-venv"
  swapped_env=1
  ln -s "$new_env" "$app/.venv"
fi

if [[ "$was_active" == 1 ]]; then
  systemctl --user start "$service"
  sleep 3
  pid="$(systemctl --user show --property=MainPID --value "$service")"
  systemctl --user is-active --quiet "$service"
  [[ "$pid" =~ ^[1-9][0-9]*$ ]]
  sleep 12
  systemctl --user is-active --quiet "$service"
  [[ "$(systemctl --user show --property=MainPID --value "$service")" == "$pid" ]]
  echo "New process is active with stable PID $pid."
else
  echo "Service was previously stopped; deployed without enabling trading."
fi
trap - ERR INT TERM
printf '%s\n' "$revision" > "$state/deployed-revision"
printf '%s\n' "$backup" > "$state/last-backup"
rm -rf "$stage"
echo "Deployment complete. Previous source backup: $backup"
