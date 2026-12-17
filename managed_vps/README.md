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

The worker scans Gold (XAUUSD and broker suffixes such as XAUUSDm/XAUUSDc) using live M1/M5 impulse scores as the primary entry trigger (leading score at least 60 with a 5-point directional edge). The configured EMA 9 / RSI / live-candle momentum signal remains the fallback. The worker checks live market data every 0.25 seconds while running. Pressing Start immediately requests a fresh scan; it does not force a blind entry when the signal or broker checks are not satisfied.

When a valid signal appears and there is no open LM basket, the worker submits the configured 5–9 same-direction market orders in one batch. Every ticket uses the same per-ticket lot, the same magic number (`26112701`), and a shared basket comment containing the opening balance. No averaging, grid or add-on entries are made while any LM basket ticket remains open.

There are no fixed per-ticket SL/TP orders and no fixed basket TP/SL thresholds in the active exit engine. The worker manages the complete basket dynamically: it protects a small net profit when M1/M5 follow-through weakens or reverses, and protects accumulated profit after a 15% giveback from the basket's peak. Profit closes must cover estimated close-side costs and a small minimum net-profit floor. A losing basket is not closed by a timer or a single opposite tick; it is cut by the dynamic ATR emergency guard (1.25 x M1 ATR) or after a sustained adverse move (at least 0.8 x M1 ATR after 12 seconds) together with opposing momentum confirmation. These are software-managed exit conditions, not fixed price SL/TP levels. The next basket is not sent until MT5 confirms the old basket is flat and the one-second re-entry pause has elapsed.

The manual lot schedule defaults to the balance thresholds supplied for this strategy. Auto-lot can be enabled to use `balance * auto_lot_risk_percent / 1000`; `max_lot` caps either sizing mode. Both sizing modes are rounded down to the broker's volume step and never rounded up to the broker minimum.

A multi-ticket basket requires an MT5 hedging account. MT5 netting/exchange accounts merge same-symbol orders into one position; the connector blocks basket entry on those account modes instead of claiming that multiple tickets are present. Before sending the batch, the worker estimates margin for all requested tickets and requires free margin to cover the estimate with a 10% reserve. If the broker partially fills one ticket, the worker stops sending the rest rather than intentionally creating a basket with different ticket sizes. Existing positions opened before the basket-tag rollout are also managed by the dynamic exit policy until they are flat.

New entries use a live M1/M5 impulse-score trigger (minimum leading score 60 and minimum directional advantage 5), with the configured EMA/RSI/candle cross retained as a fallback. The live tick delta is included in scoring. The spread filter and start/stop hour filter apply to new basket entries. Hours use the Windows VPS machine's local timezone. A news-calendar blackout is not currently integrated into this worker. Basket TP/SL and reversal exits are software-managed, not broker-side protective orders; the VPS worker and MT5 connection must remain online for them to execute.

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
