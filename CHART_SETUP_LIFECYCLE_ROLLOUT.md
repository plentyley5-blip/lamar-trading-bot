# LM Analyzer chart setup lifecycle rollout

This change prevents repeated 4H/15M chart uploads from silently replacing an active
LM Analyzer recommendation. It also connects the Android Analyzer's existing
"Current Trade Setup" card to a backend-owned, per-user/per-instrument setup record.

## What the record means

The row is a record of the plan and the user's explicit MT5 reconciliation
confirmations. It is **not** a broker order or proof of a broker fill. The chart
workflow has no broker order-book connection, so entry/stop/target observations
must remain labelled unverified until checked in MT5.

## Required deployment order

1. Review and back up the current Supabase database.
2. In Supabase SQL Editor, run the complete file
   `sql/lm_chart_trade_setups.sql` from this branch.
3. Confirm the migration creates:
   - `public.lm_chart_trade_setups`
   - `public.lm_reconcile_chart_trade_setup(...)`
   - `public.lm_chart_trade_setup_action(...)`
4. Deploy the backend branch `fix/chart-analysis-setup-lifecycle` to a staging
   environment first. Do not merge to production until the staging checks below
   are complete.
5. Install the matching LM Analyzer Android source containing the
   `INITIALISE TRADE TRACKING` / `Current Trade Setup` card. The screen calls
   `/api/router?route=analysis_setup_action`, which this branch now registers.

## First-use reconciliation

For each instrument, the Android screen initially shows
`INITIALISE TRADE TRACKING`. The user must check MT5 for older LM Analyzer pending
orders and open positions and confirm that none remain. That confirmation only
initialises LM Analyzer's record; it does not cancel or close broker orders.

Analysis submission is blocked before quota is counted until this check is
completed. The record is unique per user and instrument, regardless of whether
the user selects SCALP, DAY TRADE or SWING.

## Ongoing behavior

- A pending LIMIT/STOP recommendation is stored once. Re-uploading the same
  instrument preserves its original direction and exact levels.
- If a re-upload proposes the opposite direction while a pending setup remains,
  the opposite recommendation is withheld.
- A market recommendation remains in `RECOMMENDED` until the user confirms
  `I PLACED IT IN MT5` or `I DID NOT TAKE IT`.
- If chart price reaches a pending entry, the state becomes
  `TRIGGERED` / broker fill unverified. The user must check MT5.
- If price trades through the stored stop, the state becomes
  `STOP_CONFIRM_REQUIRED`. A user confirmation that no position or pending
  order remains is required; a focus-specific cooldown then applies.
- If a pending setup expires, the state becomes `CANCEL_REQUIRED`. The user
  must check MT5, cancel any old pending order and confirm no position remains
  before another plan may be created.
- A replacement entry too close to the last stop zone is rejected, including
  after the user clears the prior setup and the cooldown passes.

## Staging acceptance checks

Use a demo account and do not place live trades during validation:

1. Select an instrument with no setup record. Confirm analysis is blocked before
   quota usage and the initial MT5 reconciliation card appears.
2. Confirm MT5 is clear. Verify the card changes to `CLEAR`.
3. Analyse once and save a LIMIT/STOP setup. Re-upload the same charts several
   times. Confirm the original direction, entry, SL and TPs remain unchanged.
4. Re-upload a chart with price beyond the entry. Confirm the card says
   `TRIGGERED` and does not claim that an MT5 fill occurred.
5. Re-upload a chart with price through the stop. Confirm no opposite setup is
   emitted and the tracker requires MT5 reconciliation.
6. Confirm MT5 is clear. Verify the cooldown blocks analysis before quota usage.
7. After cooldown, test a new setup near the previous stop; it must be rejected.
   Test a materially separate setup; it may be considered.
8. Test market recommendations with both user actions: `I PLACED IT IN MT5`
   and `I DID NOT TAKE IT`.
9. Test an expired pending setup; it must block new analysis until the user
   confirms the MT5 order/position is cleared.

## Known limitation

Screenshots and Twelve Data/provider reference prices cannot prove the user's
broker-side order status, spread, slippage, fill price, or whether a position has
closed. Accurate automatic fill/stop/target management requires connecting the
user's MT5 account and reconciling actual broker orders/deals. Until then,
all lifecycle labels remain explicit chart-price observations plus user
confirmations.
