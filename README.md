# arena-bot

Market-making bot for Upside Arena (Dev, `arena-s1`). Quotes post-only bid/ask at the top of the BTC-USDC book, refreshes quotes often enough to meet the daily active-order requirement, and keeps inventory, HP and equity inside hard limits. It signs with the page-issued **agent key**, which is stored encrypted in the official launcher profile. It never uses the main wallet and has no transfer or withdrawal actions.

> Run it on **one machine only**. Two copies on the same account fight over orders and nonces.

## Setup (macOS / Linux)

```bash
# 1. Official Upside skills (signing + launcher) and dependencies
git clone https://github.com/upsidemax/upside-agent-skills ~/upside-arena
python3 -m venv ~/upside-arena/.venv
~/upside-arena/.venv/bin/pip install -r ~/upside-arena/skills/upside-arena/scripts/requirements.txt

# 2. This bot
git clone <this-repo-url> ~/arena-bot
```

### 3. Agent key files (never commit, never paste in chat)

Run in your own terminal. Paste the **Arena agent key** (not the MetaMask key) when asked; nothing is shown.

```zsh
mkdir -p ~/.private && chmod 700 ~/.private
umask 077
read -rs "k?Arena agent key (0x...): "; echo
printf 'ARENA_AGENT_KEY=%s\n' "$k" > ~/.private/arena.env; unset k
openssl rand -base64 24 > ~/.private/arena.pass
chmod 600 ~/.private/arena.env ~/.private/arena.pass
```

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

# live, in the background, keeping the Mac awake
nohup caffeinate -is ~/upside-arena/.venv/bin/python arena_mm.py > logs/nohup.out 2>&1 &

tail -f logs/mm.log          # watch
pkill -f arena_mm.py         # stop (cancels its resting orders before exiting)
```

On Linux drop `caffeinate -is`. Set `UPSIDE_SKILLS_DIR` if the skills repo is not at `~/upside-arena`.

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
| `--name` | `maxtran` | Launcher profile name |
| `--passphrase-file` | `~/.private/arena.pass` | Profile passphrase |
