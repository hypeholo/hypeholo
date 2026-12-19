# hypeholo

A self-hosted copy-trading bot for Hyperliquid. It mirrors one wallet's positions in proportion to your account, with safety rails and full control from Telegram.

You keep custody the whole time. The bot trades through a Hyperliquid **API (agent) wallet**, which can place orders but can never withdraw.

> Not affiliated with Hyperliquid. Not financial advice. Copy trading can lose money, including all of the funds you put in. Use at your own risk (see [LICENSE](LICENSE)).

---

## How it works

- **It copies positions, not individual fills.** Your size in each coin is `target position ÷ target equity × your equity`. If the target holds a long worth 20% of their account, you hold a long worth 20% of yours.
- **It reacts within about 0.5–1.5 s.** A websocket on the target's fills wakes the bot at most once a second, and a 5-second poll runs underneath as the fallback.
- **It only copies positions opened after it starts.** Positions the target already holds are ignored (⏸ in `/status`), because entering late usually means a worse price. You can still follow one with `/unignore COIN`.
- **It follows the target's leverage and margin mode** (cross or isolated) on each coin, with a fallback leverage if it can't read theirs.
- **It covers the main perps and builder-deployed markets** (`xyz` stocks and `cash` by default, set in `DEXES`).
- **It counts the target's whole account.** With `INCLUDE_HYPE` on, the target's staked and spot HYPE count toward their equity, so sizing is 1:1 with their real account and not just their trading balance.

## Safety rails

| Rail | What it does |
|---|---|
| API wallet only | The key in `secret.json` can trade but can't withdraw. |
| Dry run by default | It logs the orders it *would* place until you send `/live confirm`. |
| Limit orders only | IOC limit orders capped at `MAX_SLIPPAGE` from mid. It never sends market orders. |
| No chasing | `MAX_ENTRY_GAP`: it won't open or add more than this past the target's own price. It waits and enters if the price comes back. |
| Dislocation filter | `MAX_OPEN_EDGE`: if the target opened far better than the market (a wick or a fill you could never get), that position is ignored until they close it. |
| Position caps | `MAX_POS_FRAC` per coin, plus an optional `MAX_GROSS` total. |
| Kill switch | `KILL_DRAWDOWN` from your start equity closes everything and halts. An optional `DAILY_LOSS` limit pauses for the rest of the day. |
| Sanity checks | It skips a cycle if the target's equity jumps by more than 50% between checks or reads zero. |
| Hands off your trades | It never touches positions it didn't open itself. |
| Restart-safe | It reads your real positions every loop. State is kept on disk, and the `HALT` file survives restarts. |
| Telegram lock | It only answers your own chat. The wallet key never passes through Telegram. |

## Requirements

- A Hyperliquid account funded with USDC. Ideally use a dedicated sub-account that holds only the copy funds.
- A Linux server running Python 3.10 or later. Running it in Tokyo, for example AWS `ap-northeast-1`, is highly recommended.
- A Telegram bot from @BotFather. It's optional, but it's how you control and monitor the bot.

## Setup

1. **Create an API wallet.** In the Hyperliquid app, go to More → API, create an API wallet and copy its private key. It's only shown once.

2. **Install the bot.**
   ```bash
   git clone https://github.com/hypeholo/hypeholo.git ~/hypeholo
   cd ~/hypeholo
   python3 -m venv venv && venv/bin/pip install -r requirements.txt
   ```

3. **Add your keys.** Copy `secret.example.json` to `secret.json` and fill it in:
   - `secret_key`: the API wallet's private key
   - `account_address`: your main account address (not the API wallet's)
   - `vault_address`: a sub-account or vault address, or leave it empty

   ```bash
   chmod 600 secret.json
   ```

4. **Choose who to copy.** Copy `settings.example.json` to `settings.json` and set `TARGET` to the wallet address. The bot won't start without one.

5. **Link Telegram.**
   ```bash
   venv/bin/python livecopy.py tgsetup   # paste the BotFather token, then message your bot once
   chmod 600 tg.json
   ```

6. **Check that it can read both accounts.**
   ```bash
   venv/bin/python livecopy.py status
   ```
   It should show your equity and the target's equity and positions.

7. **Run it as a service.** Edit `User` and the paths in `livecopy.service` if needed, then:
   ```bash
   sudo cp livecopy.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now livecopy
   ```
   On Ubuntu, stop automatic upgrades from restarting it:
   ```bash
   echo '$nrconf{override_rc}{qr(^livecopy\.service$)} = 0;' | sudo tee /etc/needrestart/conf.d/livecopy.conf
   ```

8. **Go live.** The bot starts in dry run. Watch a few simulated trades, then send `/live confirm` in Telegram.

## Telegram commands

| Command | What it does |
|---|---|
| `/status` | Equity, PnL, you vs the target, and both position lists |
| `/trades [n]` | The last n orders (default 5) |
| `/settings` | All current settings |
| `/pause` · `/resume` | Stop or restart copying new trades (open positions stay) |
| `/unignore COIN` · `/unignore all` | Copy ignored ⏸ positions now (a late entry, still limited by `MAX_ENTRY_GAP`) |
| `/closeall confirm` | Close every bot position and pause |
| `/live confirm` · `/dry` | Real trading on, or simulation only |
| `/unhalt confirm` | Clear the kill switch, reset start equity and resume |
| `/resetstart` | Set start equity to the current balance |
| `/target 0xADDR confirm` | Copy another wallet (only when the bot holds no positions) |
| `/set NAME VALUE` | Change a setting, e.g. `/set MAX_ENTRY_GAP 0.5%`. `none` turns optional ones off |
| `/close_slippage 2%` | Maximum slippage on every close |

To get a command menu next to the chat box, send `/setcommands` to @BotFather.

## Main settings

Change these with `/set` (they're saved to `settings.json`) or edit the defaults at the top of `livecopy.py`.

| Setting | Default | Meaning |
|---|---|---|
| `MAX_POS_FRAC` | 40% | Per-coin cap as a share of your equity. Set it near the target's real usage (some traders run 1–3× their cash) or the copy won't stay 1:1. |
| `MAX_GROSS` | off | Cap on total exposure, e.g. 2.0 = 2× equity |
| `KILL_DRAWDOWN` | 10% | Close everything and halt at this loss from start equity |
| `DAILY_LOSS` | off | Close everything and pause for the day after this loss |
| `MAX_ENTRY_GAP` | 1.5% | Never open or add worse than this versus the target's price |
| `MAX_SLIPPAGE` | 0.5% | Opens and adds never fill worse than this versus mid |
| `CLOSE_SLIPPAGE` | 2% | Maximum slippage on closes. `/closeall` and the kill switch widen it on retries, up to 5% |
| `MAX_OPEN_EDGE` | 3% | Ignore positions the target opened this much better than the market |
| `REBAL_FRAC` | 5% | Only follow adds and trims that change your size by more than this |
| `SKIP_RULES` | none | Never copy certain positions, e.g. `HYPE:short` (long, short or both) |
| `FOLLOW_LEVERAGE` | on | Use the target's leverage and margin mode |
| `INCLUDE_HYPE` | on | Count the target's staked and spot HYPE in their equity |
| `MIN_DAY_VOLUME` · `MAX_SPREAD` | off | Skip illiquid coins |

## Operating it

```bash
journalctl -u livecopy -n 50 --no-pager   # recent log
sudo systemctl restart livecopy           # restart (state and positions survive)
venv/bin/python livecopy.py status        # status from the shell
```

- **After a deposit or withdrawal,** send `/resetstart`. Otherwise PnL and the kill switch are measured from the old balance.
- **To update the bot,** back up `livecopy.py`, replace it, then restart the service.
- **"live feed error … Expecting value"** every few hours is harmless. Hyperliquid closes websocket connections now and then; the bot reconnects, and polling covers the gap.
- **Unified accounts:** equity is your stablecoin balances, which already include unrealized PnL.

## Known limitations

- **Positions the target held before the bot started** are never copied automatically, so a target holding many old positions may take a while to produce the first copy.
- **Dust:** a copied position under the $11 minimum order can't be closed by the bot. Close it in the app.
- **Dislocation and wick fills** can't be reproduced, so they're skipped by design.
- **Rounding at small sizes:** with a few hundred dollars, adds and trims move in steps of $11 or more, so you can be slightly off the target's ratio while they build a position.
- **Speed:** a 0.5–1.5 s delay is fine for positions held hours to days, but not for scalpers.
- **One target per bot.** To copy several wallets, run one instance per sub-account.

## Choosing who to copy

The bot copies faithfully, so the wallet you pick decides the result. Before trusting a track record:

- **Rebuild the drawdown from fills.** Hyperliquid's account snapshots are sparse and can understate the real worst drawdown several times over.
- **Check for wash trading.** Fills far from the fair price, the same counterparty again and again, or a counterparty that loses on purpose all fake a profit.
- **Check stop-loss use and averaging down.** A trader who adds to losers can look great until the one trade that doesn't come back.
- **Check that the trades can be copied.** Hold times of seconds, or profits made on wicks, won't carry over to a copy.

## Recovery

- **The bot is down:** your positions stay open on Hyperliquid. Restart the service; it reads your real positions and carries on.
- **The kill switch fired:** review what happened, then send `/unhalt confirm`. The target's open positions are ignored and it copies new ones from there.

## License

MIT. See [LICENSE](LICENSE).
