# Automatic GitHub deployment (TRIGKEY)

This is the complete repository source, including the latest bond seeding, filtered standings, asynchronous log queue and polished Discord logs.

The workflow tests every push to **main** on a GitHub-hosted runner. A successful test job invokes a repository-specific, self-hosted Linux runner installed on the TRIGKEY. The deploy script stages the new code, verifies tests on the host, waits out daily market maintenance, stops the existing user systemd service, verifies TSE has no active orders on the bot's configured instruments, updates code, and starts the previous service if it was running. The process PID must remain active and stable before reporting success. An unsuccessful rollout attempts to stop and restore the previous source/environment, verifying idle exchange state before restarting. A failed cleanup leaves the bot stopped for manual review rather than risking overlapping orders.

**Important:** use a PRIVATE repository, trust anyone with write access, never run untrusted PR code on this runner, and install it as the same non-root Ubuntu account that owns the live bot. Anyone who can modify and run the workflow can run code with that account's permissions, including access to its local trading credentials. No GitHub Actions repository secrets or inbound SSH port are required. Only main pushes and manually dispatched main deploy jobs run the self-hosted job. GitHub's official checkout/setup-python actions are pinned to v6 commit SHAs.

## A. Create the private repo and push source

1. Create a new PRIVATE GitHub repository named `tse-liquidity-bot`. Do not initialize it with a README (this bundle already has one).
2. Download and unzip the GitHub-ready archive **on your Mac**. It extracts to a separate folder named `tse-liquidity-bot-repo`. Do NOT copy or commit your deployed .env, SQLite database, production config, or virtual environment.
3. Open Terminal in that extracted folder:

```bash
cd ~/Downloads/tse-liquidity-bot-repo
git init -b main
git add .
git status
git commit -m "Initial bot with CI/CD"
git remote add origin https://github.com/YOUR_GITHUB_USERNAME/tse-liquidity-bot.git
git push -u origin main
```

Use GitHub's normal authentication flow (GitHub Desktop or gh auth login also work). If Git asks for an identity, configure your git name/email. Never paste a GitHub token into chat. The test job starts immediately; deploy waits for an eligible runner. Verify .env and data are absent from the staged list (only .env.example belongs in source control).

## B. Register the runner on your TRIGKEY

1. In the private repo, open **Settings → Actions → Runners → New self-hosted runner**.
2. Choose Linux and x64 for your Intel N100.
3. SSH into the TRIGKEY as the same user running the existing systemd bot service, not root.
4. Follow GitHub's displayed Download and Configure commands in a new folder such as ~/actions-runner. When configure asks for additional labels, enter **tse-bot**. Keep default work folder. Use the one-time registration token only in your terminal.
5. After configuration, rather than running run.sh in the foreground, install its service:

```bash
cd ~/actions-runner
sudo ./svc.sh install "$USER"
sudo ./svc.sh start
sudo ./svc.sh status
sudo loginctl enable-linger "$USER"
```

GitHub's settings should show the runner idle or busy (online), with the tse-bot label. It automatically receives production jobs. The existing tse-liquidity.service stays enabled and is not overwritten.

The workflow assumes your installed live bot is at ~/tse-liquidity-bot and uses the existing `tse-liquidity.service` user unit. If installed somewhere else, set TSE_DEPLOY_DIR in the deploy step environment and adjust the installed unit accordingly.

## C. Verify the first deployment

GitHub → Actions → Test and deploy TSE bot: the Test job should pass, then Deploy to TRIGKEY. Watch the deployment step log. If the run started before the runner was registered, it may already be queued; rerun or dispatch manually if necessary.

On the TRIGKEY:

```bash
systemctl --user status tse-liquidity.service
journalctl --user -u tse-liquidity.service -f
cat ~/.local/state/tse-bot-deploy/deployed-revision
```

Check /status in Discord and the newly formatted activity. If the service was stopped before deployment, the workflow will deploy without starting it, respecting that operator choice. If your service uses --live --autostart and was running, the update will restart it in live mode. A Discord /stop pause is not a persistent systemd disable; use systemctl --user stop before deployment if you intentionally do not want automatic rearming.

## D. Normal updates

Edit source in your Mac clone (not the installed production folder), commit, push to main:

```bash
git add .
git commit -m "Explain change"
git push
```

The workflow tests and deploys automatically. You can also select Run workflow in the Actions tab on main. Expect brief downtime while managed orders are cancelled and the service restarts. Config.json, .env, data/, the existing systemd unit, and custom local settings stay on the TRIGKEY. Changed Python requirements are staged in a new stable virtual environment before stopping the bot and swapped only during rollout. The bot defers deployment during the existing maintenance window plus a two-minute pre-close buffer.

If the deploy fails, read the job log and actual exchange orders. The script saves previous source in ~/.local/state/tse-bot-deploy/backup.* and records the most recent successful backup in last-backup. Source/process checks are not proof of bounty eligibility or live fills. Live behavior and actual runner installation still need to be verified on your TRIGKEY.

## Discord formatting

The bot forwards meaningful order, inventory, error, lifecycle, confirmed-fill, and payout logs as compact lines, e.g.

- 🟦 **TXX.3 BID** · placed 1 @ R$72.31
- 🟧 **TXX.3 ASK** · placed 1 @ R$72.32
- 🔁 **FRB27_06 BID** · repriced 1 @ R$93.84
- ✖️ **FRB27_06 ASK** · cancelled @ R$93.85
- 🛒 **FRB27_06** · acquire 1 · max R$93.87
- ⏳ **TSEGS_S1** · no seller; working passive bid
- 🟢 **FRB27_06** bought 1 at ~93.86; position 0 → 1
- 🏆 **TXX.3 bid** bounty for 2026-12-17: **R$170.82** (19.4h at top of book)
- ⏳ **Exchange** · awaiting order confirmation (attempt 1)

Internal Discord voice warnings, gateway/session IDs, static-token login messages and duplicate lifecycle lines remain terminal-only. Unknown bot messages receive a consistent info/warning/error prefix. Prices display to two decimals; order/connection identifiers are shortened or hidden. Full diagnostics remain available in journalctl. Discord sends and notification reads remain independent of the trading API client.

## Official runner documentation

- https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners
- https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/configure-the-application
