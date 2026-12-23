# arena-bot

Market-making bot for Upside Arena (Dev, `arena-s1`). Quotes post-only bid/ask at the top of the BTC-USDC book, refreshes quotes often enough to meet the daily active-order requirement, and keeps inventory, HP and equity inside hard limits. It signs with the page-issued **agent key**, which is stored encrypted in the official launcher profile. It never uses the main wallet and has no transfer or withdrawal actions.

> Run it on **one machine only**. Two copies on the same account fight over orders and nonces.

## Setup (macOS / Linux)

Needs Python 3.9+, `git` and `openssl`. On Ubuntu/Debian install them first if missing:

```bash
sudo apt update && sudo apt install -y git python3 python3-venv openssl
```

```bash
# 1. Official Upside skills (signing + launcher) and dependencies
git clone https://github.com/upsidemax/upside-agent-skills ~/upside-arena
python3 -m venv ~/upside-arena/.venv
~/upside-arena/.venv/bin/pip install -r ~/upside-arena/skills/upside-arena/scripts/requirements.txt

# 2. This bot
git clone -b arena-mm-bot https://github.com/trancuong1199/UpsideMAX.git ~/arena-bot
mkdir -p ~/arena-bot/logs
```

### 3. Agent key files (never commit, never paste in chat)

Run in your own terminal. Paste the **Arena agent key** (not the MetaMask key) when asked; nothing is shown.

macOS (zsh):

```zsh
mkdir -p ~/.private && chmod 700 ~/.private
umask 077
read -rs "k?Arena agent key (0x...): "; echo
printf 'ARENA_AGENT_KEY=%s\n' "$k" > ~/.private/arena.env; unset k
openssl rand -base64 24 > ~/.private/arena.pass
chmod 600 ~/.private/arena.env ~/.private/arena.pass
```

Linux (bash):

```bash
mkdir -p ~/.private && chmod 700 ~/.private
umask 077
read -rsp "Arena agent key (0x...): " k; echo
printf 'ARENA_AGENT_KEY=%s\n' "$k" > ~/.private/arena.env; unset k
openssl rand -base64 24 > ~/.private/arena.pass
chmod 600 ~/.private/arena.env ~/.private/arena.pass
```

The key line must be `ARENA_AGENT_KEY=0x` followed by 64 hex characters; add the `0x` if your key has none.

### 4. Import and verify

```bash
cd ~/upside-arena
A=skills/upside-arena/scripts/arena.py; P=.venv/bin/python
$P $A import-agent --name maxtran --env-file ~/.private/arena.env --passphrase-file ~/.private/arena.pass
$P $A receipt --name maxtran     # registration.state = registered, fundingState = confirmed
$P $A binding --name maxtran     # state = verified
```

After the import works you can delete `~/.private/arena.env`; the profile keeps the key encrypted. Keep `arena.pass`.

## Run

```bash
cd ~/arena-bot
# dry run: reads the market, prints the orders it would send, sends nothing
~/upside-arena/.venv/bin/python arena_mm.py --dry-run --max-cycles 3

# live, in the background
# macOS (caffeinate keeps the Mac awake):
nohup caffeinate -is ~/upside-arena/.venv/bin/python arena_mm.py > logs/nohup.out 2>&1 &
# Linux:
nohup ~/upside-arena/.venv/bin/python arena_mm.py > logs/nohup.out 2>&1 &

tail -f logs/mm.log          # watch
pkill -f arena_mm.py         # stop (cancels its resting orders before exiting)
```

Linux: turn off automatic suspend (GNOME: Settings → Power → Automatic Suspend → Off; headless: `sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target`).

### Optional (Linux): systemd service, restarts on crash and after reboot

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/arena-mm.service <<EOF
[Unit]
Description=Upside Arena market-making bot
After=network-online.target

[Service]
WorkingDirectory=%h/arena-bot
ExecStart=%h/upside-arena/.venv/bin/python %h/arena-bot/arena_mm.py
Restart=on-failure
RestartSec=30
KillSignal=SIGTERM
TimeoutStopSec=30

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now arena-mm
sudo loginctl enable-linger "$USER"   # keep running after logout
journalctl --user -u arena-mm -f      # watch (also logs/mm.log)
systemctl --user stop arena-mm        # stop (cancels resting orders)
```

Use either `nohup` or systemd, not both. Set `UPSIDE_SKILLS_DIR` if the skills repo is not at `~/upside-arena`.

## Parameters (defaults)

| Flag | Default | Meaning |
|---|---|---|
| `--contract` | `BTC-USDC` | Market |
| `--size` | `0.02` | Order size (base units) |
| `--max-position` | `0.3` | Inventory cap; at the cap only the reducing side is quoted |
| `--skew` | `3` | Ticks the adding side backs off per order-size of inventory |
| `--min-equity` | `90000` | Below this equity (USDC): cancel all and stop |
| `--min-hp` | `1500` | Below this HP: stop refreshing quotes |
| `--refresh` | `50` | Seconds between forced re-quotes (2 new orders each) |
| `--requote` | `20` | Minimum seconds between price-driven re-quotes |
| `--interval` | `5` | Seconds between loop steps |
| `--levels` | `1` | Price levels quoted per side |
| `--level-gap` | `2` | Ticks between quoted levels |
| `--stop-at` | — | Local `HH:MM` to stop (cancels resting orders) |
| `--until-done` | off | Stop once today has 3,000 accepted orders (margin over the 2,000 rule) **and** this week has 500,000 USDC volume |
| `--goal-orders` / `--goal-volume` | `0` | Custom goals instead of `--until-done` |
| `--goal-check` | `120` | Seconds between goal checks |
| `--name` | `maxtran` | Launcher profile name |
| `--passphrase-file` | `~/.private/arena.pass` | Profile passphrase |

## Daily run (active day + weekly volume)

Start after 11:00 (UTC+7), when the competition day rolls over. Fast pace, stops by itself:

```bash
python arena_mm.py --until-done --levels 2 --refresh 0 --interval 0.5
```

`python arena_tg.py --once` prints today's orders, fills and week volume.
