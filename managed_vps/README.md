# LM AUTO TRADER — Managed Windows MT5 VPS Connector

This service is the runtime behind the existing LM Analyzer mini-app. It implements the existing API contract:

- `dashboard`
- `broker_servers`
- `connect`
- `configure`
- `session_start`
- `session_stop`
- `disconnect`

The broker connection flow remains broker picker → exact MT5 server → login/password → Connect to MT5. The connector configuration API supports the basket controls documented below; the Android settings screen itself is not stored in this repository, so its visible controls must be updated in the Android source separately.

## Runtime behaviour

Each LM Analyzer user receives an isolated worker process. The worker attaches to the broker MT5 terminal already opened and authenticated in the dedicated Windows desktop session. Keep that terminal open while the connector runs. The connector does not create a fresh portable terminal copy, avoiding first-login Python IPC initialization failures.

The worker scans Gold (XAUUSD and broker suffixes such as XAUUSDm/XAUUSDc) using live M1/M5 impulse scores as the primary entry context (leading score at least 60 with a 5-point directional edge). The configured EMA 9 / RSI / live-candle momentum signal is the fallback context. A 0.75-second tick impulse is only an execution trigger and must agree with that directional context; neutral or countertrend spikes cannot open a trade. New entries also require a valid M1 ATR and a spread no greater than 35% of that ATR. The worker checks live market data every 0.25 seconds while running. Pressing Start requests a fresh scan; it does not force a blind entry.

When a valid signal appears and there is no open LM basket, the worker submits only the number of same-direction orders permitted by the hard account tier: one ticket from $5 through $10, and at most two tickets above $10. The app's saved basket-order count cannot override this cap. Every ticket uses the same per-ticket lot, the same magic number (`26112701`), and a shared basket comment containing the opening balance. No averaging, grid or add-on entries are made while any LM basket ticket remains open.

Every opening ticket carries a broker-side emergency stop-loss at 1.25 x M1 ATR. The worker also manages the complete basket dynamically: it protects a small net profit when follow-through weakens or reverses and protects accumulated profit after a 30% giveback from the basket's peak. Profit closes must cover estimated close-side costs and a small minimum net-profit floor. A losing basket can be closed earlier by the software-managed adverse-swing logic; the broker-side SL remains the fallback if the VPS worker disconnects. New entries are blocked when spread exceeds 35% of current M1 ATR or when the broker's minimum stop distance would require widening the 1.25 ATR risk boundary. The next basket is not sent until MT5 confirms the old basket is flat and the re-entry pause has elapsed.

The worker always uses the lower of live account balance and equity (converted to USD) as the sizing authority; saved app manual/auto lot settings cannot increase it. The schedule is: $5–$10 = 0.01 lot and one ticket; above $10–$30 = 0.01 lot and at most two tickets; $30.01–$50 = 0.02 lot; $50.01–$100 = 0.03 lot; $100.01–$300 = 0.04 lot; $300.01–$399.99 = 0.05 lot; $400 and above = 0.06 lot. Above $10, the basket remains capped at two tickets as lot size scales. The configured `max_lot` may reduce, but never increase, the tier lot. Volume is rounded down to the broker's volume step and never rounded up to the broker minimum.

A multi-ticket basket requires an MT5 hedging account. MT5 netting/exchange accounts merge same-symbol orders into one position; the connector blocks basket entry on those account modes instead of claiming that multiple tickets are present. The worker does not pre-veto an entry using an application-side margin calculation or reserve; it submits the tier-approved orders and the broker remains authoritative for margin acceptance and rejection. If the broker partially fills one ticket, the worker stops sending the rest rather than intentionally creating a basket with different ticket sizes. Existing positions opened before the basket-tag rollout are also managed by the dynamic exit policy until they are flat.

New entries use a live M1/M5 impulse score (minimum leading score 60 and minimum directional advantage 5) or the configured EMA/RSI fallback as directional context. The 0.75-second tick burst must agree with that context. Live spread must be no more than 35% of current M1 ATR. The configured `risk_per_trade` is treated as a percentage of the lower of balance/equity; MT5 `order_calc_profit` estimates the loss at the 1.25 ATR stop, and lot size is capped so the whole basket stays within that risk budget. If the broker minimum lot cannot meet the budget, the entry is rejected. A news-calendar blackout is not currently integrated into this worker. Each opening order carries a broker-side emergency SL; the software exit manager remains active for earlier dynamic exits.

## Requirements

- Windows Server 2019/2022/2025, 64-bit.
- MT5 terminal installed and opened once under the dedicated Windows service user.
- Python 3.11 64-bit.
- Public HTTPS hostname pointing to this VPS.
- Caddy (or an equivalent TLS reverse proxy) in front of the local connector.
- A strong Vercel-to-VPS shared secret and a separate Fernet encryption key.

## Install

1. Install the broker-compatible MetaTrader 5 terminal on the Windows VPS. Sign in once under the Windows account that will run the connector and confirm that the terminal can reach the broker.
2. Copy this `managed_vps` folder to `C:\LM_AUTO_TRADER\managed_vps`.
3. Open PowerShell as the dedicated Windows service user and run:

```powershell
py -3.11 -m venv C:\LM_AUTO_TRADER\venv
C:\LM_AUTO_TRADER\venv\Scripts\python.exe -m pip install --upgrade pip
C:\LM_AUTO_TRADER\venv\Scripts\python.exe -m pip install -r C:\LM_AUTO_TRADER\managed_vps\requirements-windows.txt
```

4. Set the service environment variables. Generate the encryption key with:

```powershell
C:\LM_AUTO_TRADER\venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Generate the shared secret with:

```powershell
C:\LM_AUTO_TRADER\venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
```

Set these machine/user environment variables (do not put them in Android):
- `LM_MT5_VPS_SECRET` — copy the same value into the Vercel production environment variable with this name.
- `LM_MT5_VPS_ENCRYPTION_KEY` — local-only Fernet key used to encrypt broker passwords at rest.
- `MT5_TERMINAL_PATH` — full path to the installed `terminal64.exe`.
- `LM_MT5_VPS_DATA_DIR` — for example `C:\LM_AUTO_TRADER\data`.
- `LM_MT5_VPS_BIND=127.0.0.1`
- `LM_MT5_VPS_PORT=8765`
- `LM_MT5_LIVE_TRADING_ENABLED=true` — only after the real-account terminal has been checked and the VPS has been secured.

Example PowerShell commands (replace the example values locally):

```powershell
[Environment]::SetEnvironmentVariable("LM_MT5_VPS_SECRET", "<generated shared secret>", "User")
[Environment]::SetEnvironmentVariable("LM_MT5_VPS_ENCRYPTION_KEY", "<generated Fernet key>", "User")
[Environment]::SetEnvironmentVariable("MT5_TERMINAL_PATH", "C:\Program Files\MetaTrader 5\terminal64.exe", "User")
[Environment]::SetEnvironmentVariable("LM_MT5_VPS_DATA_DIR", "C:\LM_AUTO_TRADER\data", "User")
[Environment]::SetEnvironmentVariable("LM_MT5_VPS_BIND", "127.0.0.1", "User")
[Environment]::SetEnvironmentVariable("LM_MT5_VPS_PORT", "8765", "User")
```

5. Configure Caddy with a DNS hostname whose A record points to the VPS public IP. Example:

```caddy
mt5-vps.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

Caddy automatically provisions and renews the HTTPS certificate. Do not expose port 8765 publicly; allow inbound HTTPS only.
6. Run the connector in the same Windows user session that owns the MT5 terminals:

```powershell
cd C:\LM_AUTO_TRADER
C:\LM_AUTO_TRADER\venv\Scripts\python.exe -m managed_vps.server
```

Use Task Scheduler or a Windows service wrapper configured to run as that dedicated user. The MT5 terminal must remain connected. Do not run the worker as LocalSystem in Session 0 unless the MT5 terminal is confirmed to operate correctly in that session.
7. In Vercel, set production environment variables:
   - `LM_MT5_VPS_URL=https://mt5-vps.example.com`
   - `LM_MT5_VPS_SECRET` = the same shared secret set on the VPS.
   - `LM_MT5_LIVE_TRADING_ENABLED=true` after the connector health check passes.

Redeploy the Vercel project after setting environment variables.

## Health checks

- Local: `http://127.0.0.1:8765/health`
- Public TLS: `https://mt5-vps.example.com/health`

The Vercel backend sends authenticated POST requests to `/api/lm-mt5` with the shared secret header. The connector rejects requests without a valid shared secret and a valid Supabase user UUID.

## Credential handling

The MT5 trading password is sent from the authenticated app to the LM Analyzer backend and forwarded to this connector over HTTPS. This connector encrypts it with Fernet before writing it to the VPS data directory; it is decrypted only in the worker process needed to initialize that user's terminal. Never print passwords, put them in logs, commit local environment files, or send them in chat. Restrict Windows folder permissions to the dedicated service account and server administrators.

## Important limitations

- This is a Windows-hosted connector. It cannot run inside Vercel serverless functions.
- A Windows VPS, terminal installation, DNS hostname and HTTPS endpoint must exist before the app can connect.
- A native MetaEditor compile / MT5 terminal test and broker-side demo run are still required before enabling the production live gate. The service's live switch must be true in both the LM Analyzer production backend and this connector.
- The strategy is a rules-based market-scoring engine, not a trained predictive model. It does not guarantee profitable exits or prevent slippage, gaps, broker outages or losses.


## Gold scalp entry and exit behaviour

The 0.75-second M1 tick burst is an execution trigger only and must agree with
the M1/M5 score direction or the configured EMA/RSI fallback. Countertrend and
neutral-context spikes are rejected. A new entry is also rejected when spread
exceeds 35% of current M1 ATR, when ATR is unavailable, or when the broker's
minimum stop distance cannot honour the 1.25 ATR emergency boundary. Every
opening order carries a broker-side stop-loss at 1.25 ATR; the software exit
manager continues to look for earlier adverse swings and profit-protection
exits. Profitable baskets use a 0.20 account-currency profit arm and a 30%
giveback trail; closes still require the net basket result to cover estimated
close costs and the minimum profit floor.

The account-tier schedule is a hard maximum, not a mandatory lot size. Risk-based sizing can reduce the requested lot below that tier, and the entry is rejected when the broker minimum lot would exceed the per-ticket budget derived from `risk_per_trade` and the 1.25 ATR emergency stop. There is no application-side margin calculation or free-margin reserve; MT5/the broker remains responsible for margin acceptance. Three consecutive losing completed baskets lock new entries until broker-local midnight; pressing Start cannot bypass this same-day lock. Any basket already open continues to be managed.

## Daily percentage drawdown behaviour

The legacy `max_daily_loss_percent` setting is still accepted for compatibility
with existing LM Analyzer clients, but the managed Gold scalper does not use it
as a percentage drawdown lock. The separate consecutive-loss guard is counted
across the entire broker-local day: three completed losing baskets lock new
entries until broker-local midnight, and tapping Start cannot reset that lock.
Any already-open basket remains under exit management.



## Temporary Cloudflare Quick Tunnel validation

For connectivity validation when no custom DNS hostname is available, run
Cloudflare Tunnel on the same Windows VPS as the connector and proxy it only to
the loopback connector:

```powershell
cloudflared tunnel --url http://127.0.0.1:8765 --no-autoupdate
```

Copy the generated HTTPS `trycloudflare.com` hostname into the Vercel
production `LM_MT5_VPS_URL` environment variable (scheme and hostname only;
the application appends `/api/lm-mt5`). Redeploy the Vercel project after
changing the variable. Keep the `cloudflared` process running continuously:
Quick Tunnel hostnames are temporary and are not a permanent production
endpoint. Do not expose port 8765 directly to the public internet.

For permanent operation, create a named Cloudflare Tunnel and route a
dedicated DNS hostname to `http://127.0.0.1:8765`; install `cloudflared`
as a Windows service or scheduled task under the same dedicated Windows user
that owns the MT5 terminal. Only inbound HTTPS should be exposed at the edge.
