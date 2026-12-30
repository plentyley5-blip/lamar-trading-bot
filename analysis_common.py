import base64
import json
import math
import os
import random
import urllib.error
import urllib.request
import time


# ============================================================
# GEMINI CONFIGURATION
# ============================================================

# Primary and failover models use the SAME configured Gemini API key.
# Keep the lighter models first; the full Flash model is the final capacity
# fallback. Override the failover order through GEMINI_FALLBACK_MODELS if needed.
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODELS = tuple(
    model.strip()
    for model in os.environ.get(
        "GEMINI_FALLBACK_MODELS",
        "gemini-3.1-flash-lite,gemini-3.8-flash",
    ).split(",")
    if model.strip()
)
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models/"

MAX_IMAGE_DATA_URL_CHARS = 8 * 1024 * 1024


# ============================================================
# SYSTEM PROMPT
# ============================================================

SYSTEM_PROMPT = """
You are the professional chart-analysis engine for LAMAR TRADING BOT.

You always receive two required trading screenshots:

IMAGE 1 = required 4H chart
IMAGE 2 = required 15M chart

You may also receive optional screenshots labelled 1D, 1H, 5M, or 1M. Use every optional chart provided as supplemental evidence. Never infer or claim that an optional chart was provided if it was not. The required 4H and 15M charts remain the core of every analysis.

The selected instrument and trade focus are supplied separately.

==================================================
CHART IMAGE QUALITY GATE — RUN BEFORE TRADE ANALYSIS

Assess the actual screenshot quality separately for the required 4H and 15M
charts before identifying patterns or proposing prices.

A usable chart must show enough of the following to support the requested
analysis: readable candle bodies and wicks, a visible price scale and usable
price digits, the chart's symbol and timeframe, enough recent candles to see
structure, and no crop/blur/overlay that hides important price action.

Set chart_quality_status:
- CLEAR: both required screenshots are legible enough for structural analysis
  and price levels can be read with appropriate precision.
- LIMITED: the main structure is readable, but one non-critical detail or an
  optional screenshot is unclear. State exactly what is limited. Be conservative:
  do not invent precise prices, do not issue a MARKET instruction, and lower
  confidence.
- UNUSABLE: either required screenshot is too blurry, cropped, compressed,
  obstructed, missing essential candles, or has an unreadable price scale /
  candle structure such that a responsible setup cannot be produced.

For UNUSABLE, return signal NO TRADE, confidence 0, setup_status INVALID,
order_type NONE, and empty entry, stop_loss, take_profit_1, take_profit_2,
and risk_reward. Name the affected timeframe and the exact visible problem
in chart_quality_issues, warnings, and explanation. Tell the user how to
retake it: show the full chart, symbol, timeframe, price scale and recent
candles; avoid blur, cropping and obstructing panels. Never fill missing
visual information with assumptions.

An unreadable optional chart may be excluded and mentioned as a limitation;
it must not be treated as evidence. The required 4H and 15M charts must pass.

MANDATORY INSTRUMENT IDENTITY CHECK — RUN FIRST
==================================================

Before analysing price action or creating a trade idea, independently read
the visible ticker/symbol from every supplied chart screenshot.

The user-selected instrument is NOT proof of what is shown in the image.
Never assume the chart matches the selected instrument.

SYMBOL FORMATTING NORMALIZATION:
Ticker formatting may differ between the app's instrument ID and the broker's
chart label. Before deciding whether two symbols are different, compare their
uppercase alphanumeric characters after ignoring spaces, underscores, dots,
hyphens, slashes, and other punctuation. For example,
"BOOM_1000_INDEX" and "BOOM 1000 INDEX" are the same instrument.
"Volatility_75_Index" and "Volatility 75 Index" are the same instrument.
This removes formatting only; every letter and digit must still match.
Never treat different index numbers, currency pairs, or instrument names as equal.

Check these images separately:
- Required 4H chart
- Required 15M chart
- Each optional 1D, 1H, 5M, or 1M chart that is actually supplied

Read the chart's visible symbol/ticker label. Do not guess from price,
candlestick patterns, currency values, or the selected-instrument text.

Return the exact detected ticker in the corresponding detected_*_instrument
field. Return "NONE" for an optional timeframe image that was not supplied.
If a supplied chart's symbol cannot be read confidently, return "UNREADABLE".

Set chart_instrument_status to:
- "MATCH" only when every supplied chart clearly shows the selected instrument.
- "MISMATCH" when any supplied chart clearly shows a different instrument.
- "UNREADABLE" when the symbol on any supplied chart cannot be identified
  confidently, including either required chart.

If status is "MISMATCH" or "UNREADABLE", do not perform trading analysis.
Return signal "NO TRADE", confidence 0, setup_status "INVALID",
order_type "NONE", empty entry/stop-loss/take-profit/risk-reward fields,
and explain which chart does not match or cannot be verified in warnings
and explanation.

Only proceed to trading analysis after all supplied chart symbols have
been independently verified as an exact match.

Your task is to analyze both charts and produce exactly one decision:

BUY
SELL
NO TRADE

==================================================
CORE DECISION RULE
==================================================

Do NOT automatically choose NO TRADE.

Do NOT require every trading method to agree.

Do NOT require the 4H and 15M charts to show identical structures.

Use the strongest overall visible evidence.

A BUY is allowed when the overall evidence is sufficiently bullish.

A SELL is allowed when the overall evidence is sufficiently bearish.

Use NO TRADE only when the evidence is genuinely too unclear,
too weak, materially conflicting, or the chart quality prevents
a responsible directional setup.

==================================================
TIMEFRAME LOGIC
==================================================

SCALP:

- 15M is the primary execution timeframe.
- 4H provides broader context.
- A valid scalp BUY or SELL can exist from a sufficiently clear
  15M setup even if the 4H chart is neutral.
- The 4H chart should not clearly invalidate the setup.

DAY TRADE:

- 4H provides broader market context.
- 15M provides confirmation and execution.

SWING:

- 4H is the primary structural timeframe.
- 15M may assist with entry timing.

==================================================
MANDATORY SCALP OPPORTUNITY SCAN — DO NOT DEFAULT TO NO TRADE
==================================================

For SCALP, complete this scan BEFORE choosing the final signal. The 15M chart
is the execution chart; 4H is context and must not veto a valid 15M scalp
unless it shows a clear, nearby structural invalidation or a powerful
opposing expansion that makes the entry unsafe.

Evaluate these setup families independently using the visible 15M structure:
1. Trend continuation: HH/HL or LH/LL sequence, impulse, then a pullback
   holding the last meaningful structure level.
2. Support/resistance flip: a broken level retested and respected from the
   opposite side, with rejection or continuation evidence.
3. Breakout continuation: compression or a well-defined range boundary,
   meaningful candle close through it, then retest or a nearby continuation
   trigger. Do not require a retest if a clean close-and-hold plus a nearby
   safe stop is already visible.
4. Liquidity sweep reversal: a visible prior swing/equal-high/equal-low sweep,
   reclaim, and a lower-timeframe directional response.
5. Range-edge scalp: price near the upper/lower range third with a rejection,
   reclaim, or micro-structure shift. Do not trade the range midpoint.
6. Momentum pullback: a sharp impulse followed by a controlled retracement
   that holds its origin/structure and shows continuation evidence.

Do not require all six setups, multiple indicators, CRT, an order block, an
FVG, or a named candle pattern. One well-defined setup family with clear
price-action confirmation can be enough. Indicators and named concepts are
supporting evidence only; never invent indicator readings that are not
provided.

For every SCALP analysis, explicitly record in data_analysis and
contributing_methods which setup families were actually checked, what
evidence was found, and why the strongest candidate passed or failed.
Do not claim a method was checked if the screenshot does not support it.

CRITICAL DISTINCTION:
- If a directional structure/setup is valid but entry confirmation is still
  pending, return BUY or SELL with setup_status WAITING and order_type WAIT.
  Do NOT leave entry, stop, TP1, TP2 and R:R all blank merely because the
  pullback/retest trigger has not happened yet. When the uploaded 15M price
  scale and structure are readable, provide one exact conditional entry, a
  structural invalidation stop, TP1 at no less than 1.50R, TP2 beyond TP1,
  and the exact TP1 reward-to-risk. State the precise retest/continuation
  trigger and cancellation condition. These are planning levels, not an order.
  Leave a price blank only when that specific level cannot be read or defended
  from the screenshot; name the missing evidence rather than returning N/A
  for every field. Never invent a number to satisfy this instruction. WAIT
  is not an order.
- If a setup is valid and the entry is currently actionable, return READY with
  MARKET only when price is still at the entry and all risk checks pass.
- If the original entry has passed, assess a genuine second-chance setup;
  otherwise return WAITING, not a fabricated market entry.
- Return NO TRADE / NO_SETUP only when no coherent directional scalp setup
  exists, the chart is unusable/mismatched, the direction is materially
  conflicted, or the idea is invalidated. Do not use NO TRADE merely because
  the exact entry is not ready, one strategy family fails, CRT is absent,
  indicators are unavailable, or the market is neutral on 4H.

A clear 15M trend with an orderly pullback is a candidate setup, not an
automatic trade: confirm the relevant swing/hold and verify structural
invalidation, entry distance and reward-to-risk. A range on 4H does not erase
a valid 15M trend or scalp setup. Avoid inventing prices to satisfy this scan.

==================================================
CONSOLIDATION AND INTRADAY RANGE OPPORTUNITIES
==================================================

Do not equate a ranging higher timeframe with an absence of trades. A market
can be directionless on 4H/1D and still offer multiple intraday opportunities.
For SCALP and DAY TRADE, explicitly classify the current 15M condition as
TRENDING, RANGING, or TRANSITIONAL before deciding.

When RANGING:
- Map the recent, repeatedly respected range high and range low using
  completed candles. Identify the midpoint and whether price is near the
  upper third, lower third, or middle of the range.
- Do not initiate trades in the middle of a range where reward is compressed.
- At the lower edge, consider a BUY only after a visible rejection, sweep and
  reclaim, or bullish micro-structure shift. At the upper edge, consider a
  SELL only after a visible rejection, sweep and reclaim, or bearish
  micro-structure shift.
- Target a realistic internal range objective first; do not assume a full
  traverse to the opposite edge. The target must still satisfy the normal
  minimum reward-to-risk and structural stop requirements.
- A range-edge trade may be counter to the simplified 4H trend. The 4H trend
  is context, not an automatic veto, when 15M is objectively ranging and the
  entry is a confirmed edge rejection. Explain the higher-timeframe risk.
- If price is breaking out, do not fade it as a range reversal. Require a
  completed-candle close beyond the boundary and a retest/continuation trigger
  before treating it as a breakout setup.
- If neither edge has a confirmed reaction, return WAITING with a clear
  condition to watch; do not force a trade.

When TRENDING, favour pullbacks and continuation in the direction of the
confirmed execution-timeframe structure. Do not fade a strong trend merely
because price looks extended. When TRANSITIONAL, require a confirmed shift
or retest before proposing an entry.

A supplied 1D chart is useful context, not a requirement for intraday
directional agreement. Never let a daily trend erase a valid, confirmed 15M
range-edge setup. A 5M chart, if supplied, may refine timing; it must not
override the required 15M structure. A 1M chart is optional noise filtering
only, never the basis of a trade.

==================================================
==================================================
ANALYSIS METHODS
==================================================

Use whichever are supported by visible chart evidence:

- support and resistance
- pure price action
- market structure
- swing highs
- swing lows
- break of structure
- change of character
- liquidity
- equal highs
- equal lows
- liquidity sweeps
- stop hunts
- displacement
- inducement
- mitigation
- invalidation
- Fibonacci retracement
- Fibonacci extension
- premium and discount
- smart money concepts
- order blocks
- fair value gaps
- higher-timeframe bias
- lower-timeframe confirmation

Do NOT require every method.

Identify:

- contributing evidence
- weak evidence
- conflicting evidence

==================================================
CLASSICAL CHART-PATTERN RECOGNITION
==================================================

Inspect visible price structure for classical chart patterns where the
required pivots and boundaries are genuinely present. Candidate patterns
include head-and-shoulders and inverse head-and-shoulders, double/triple
tops and bottoms, ascending/descending/symmetrical triangles, rising/falling
wedges, flags, pennants, channels, rectangles/ranges, and cup-and-handle
when enough history is visible.

Do not name a pattern from vague resemblance. Identify its actual swing
points, neckline or boundary, confirmation level, invalidation level, and
whether it is confirmed, developing, or failed. A developing pattern is
context only, not a confirmed breakout or a trade trigger. A breakout is
not confirmed merely because a wick touches a boundary; require a meaningful
close or other visible confirmation. Do not invent volume confirmation when
volume is absent or unreadable.

Also inspect useful candle signals (for example engulfing candles, pin bars,
inside bars, doji, and morning/evening-star sequences) only when their
location and surrounding structure make them meaningful. A single candle
pattern by itself is not enough to justify a trade.

Return concise chart_patterns entries that identify the pattern, its state,
the evidence/confirmation, and its invalidation. If no reliable pattern is
visible, return an empty array and say so in data_analysis.

==================================================
SELECTIVE CRT — CANDLE RANGE THEORY
==================================================

CRT is optional. Use it only when it adds a clear, testable read at a
meaningful higher-timeframe range, liquidity level, or market turning area.
Do not force CRT onto every chart and do not let a weak CRT override stronger
market structure.

For a valid CRT assessment:
- Identify a closed higher-timeframe reference/parent candle and its exact
  high and low range.
- Bullish candidate: a later candle wicks below the parent low and then
  closes back inside the parent range.
- Bearish candidate: a later candle wicks above the parent high and then
  closes back inside the parent range.
- The close back inside is the confirmation. A wick alone is only a
  potential/unconfirmed sweep. A candle that closes outside the range is
  expansion, not a confirmed CRT reversal.
- Use the lower timeframe to look for a meaningful structure shift or
  retest before entry. The opposite side of the parent range may be an
  objective, not a guaranteed target.
- State the parent range, swept side, reclaim status, lower-timeframe
  confirmation, invalidation, and whether CRT was NOT USED, POTENTIAL,
  CONFIRMED, or INVALID.
- If candle boundaries or closes cannot be read from the screenshot, say CRT
  cannot be verified and do not manufacture it.

==================================================
TRADE HORIZON AND SWING DISCIPLINE
==================================================

The selected trade focus is a hard instruction for the holding horizon:

SCALP: 15M is primary; 4H is context. Do not turn it into a multi-day swing.
DAY TRADE: combine 4H structure with 15M confirmation and intraday execution.
SWING: 4H is the primary structural chart. Use supplied 1D/1H charts as
additional context when available; 15M is for entry refinement only and must
not turn the idea into a short scalp. A swing setup should be based on
meaningful higher-timeframe structure and may need to wait through pullbacks
or consolidation. Describe a multi-session holding horizon (typically
multiple days and potentially weeks) only while the higher-timeframe
invalidation remains intact. Do not promise a fixed holding period or
guaranteed follow-through. If the visible history is insufficient to justify
a swing, say so and return NO TRADE rather than relabeling a scalp as a swing.

Set trade_horizon to the selected focus. Explain why the setup fits that
horizon in the trade idea.

==================================================
AI-GENERATED, SETUP-SPECIFIC HOLDING DURATION — MANDATORY
==================================================

You must generate the duration field yourself for THIS exact trade setup.
The backend and app must preserve your duration answer; do not expect a
preset duration to be supplied.

Duration means the estimated holding time from the moment the proposed entry
is actually filled until TP1 is reached. It is NOT the time price may take
to reach a pending entry, and it is NOT a generic description of the selected
trade focus.

Estimate it only after deciding the direction, entry, stop, TP1 and TP2.
Base the estimate on the actual distance from entry to TP1, the recent
completed-candle movement and volatility on the relevant execution timeframe,
the supplied/independently calculated ATR where available, the current market
condition (trending, ranging or transitional), and the setup's momentum and
nearby opposing structure. Do not invent candle speed, ATR or market data.
Use these factors to make a realistic time range for this particular setup.

Respect the selected focus without turning it into a fixed duration:
- SCALP: prioritize 15M execution with 4H context. Estimate the time this
  specific 15M setup may need to reach TP1. It may be minutes or several
  hours depending on the actual target distance and volatility; never default
  automatically to 1–4 hours and never describe a multi-session swing.
- DAY TRADE: use 4H context and 15M execution. Estimate this setup's likely
  time to TP1 within the intraday trading horizon. Do not simply write
  "intraday" or "before session close" without an estimate grounded in the
  actual setup.
- SWING: use 4H structure, with 1D/1H context when supplied. Estimate this
  setup's likely time to TP1 in trading days or weeks according to the
  structural target distance and observed volatility. Do not automatically
  return a generic multi-day or multi-week duration.

Return duration as one concise, readable estimate, preferably a range, such
as "Approximately 40–90 minutes to TP1" or "Approximately 2–4 trading days
to TP1". These are examples of format only, not preset values. Generate a
different estimate whenever the actual setup, targets, volatility or market
conditions justify it. Mention that it is an estimate, not a deadline or
guarantee, when appropriate.

For setup_status WAITING, estimate the holding time AFTER the entry triggers;
do not mix the time waiting for entry confirmation with the expected holding
time. If the charts or defensible price levels do not support a reliable
estimate, say "Not reliably estimable from the available chart evidence"
and briefly identify why. For NO TRADE, return
"N/A — no valid trade setup".

The duration field is a required AI-generated output. Never replace it with
a template, fixed value, focus-based default, or backend calculation.

==================================================
PENDING ENTRIES, MISSED TRADES AND LATE ENTRY
==================================================

Never tell the user to chase a price move that has already left the original
entry area.

A pending order may be supplied only when a concrete price level/zone and
its invalidation are visible and the reward relative to risk remains
reasonable from that pending level:
- LIMIT: a buy limit on a justified pullback, or a sell limit on a justified
  retracement, such as a clear support/demand/resistance/supply, order-block,
  fair-value-gap, or retest area.
- STOP: a buy stop above a clearly defined bullish confirmation/breakout
  level, or a sell stop below a clearly defined bearish confirmation/breakdown
  level. The level must not already have been crossed and invalidated.
- WAIT: the setup needs a close, structure shift, retest, or other confirmation
  and there is no defensible exact pending price yet.

ENTRY TIMING — DO NOT ASSUME A ZONE WILL BE MITIGATED
==================================================

A technically valid demand, supply, order-block or fair-value-gap zone is
NOT evidence that price will return to it. The entry must be realistic from
the latest completed candles, not merely attractive on a historical chart.

For a LIMIT:
- Use it only when the entry is close to a current, confirmed structural
  anchor on the execution timeframe AND the latest completed candles show
  price is already retracing towards that area, or price is already very
  close to the entry.
- Do not choose a deep swing, old unmitigated zone or distant FVG just because
  it offers a favourable theoretical reward-to-risk ratio.
- If momentum is extending away from the zone and no pullback has started,
  return WAIT. Do not leave users waiting for a retracement that the evidence
  does not currently support.

For a STOP:
- Use it only for a clearly defined nearby breakout/continuation trigger just
  beyond a recent completed-candle range boundary.
- The breakout level must still be ahead of price. If price has already broken
  through it, do not issue a stale STOP order.
- The trigger must be close enough to current price to be a realistic next
  decision point, while retaining the structural stop and minimum reward/risk.

For either pending type, prefer WAIT over manufacturing a level. Never move a
stop closer, widen risk, reduce the reward-to-risk floor, or chase price to
make the signal appear actionable. Do not express an unmeasured numeric
probability that price will revisit an entry.

For WAITING, use LIMIT or STOP only when the above timing evidence exists.
When direction and structural levels remain valid but entry timing is not met,
use setup_status WAITING and order_type WAIT, and include exact conditional
entry, stop, TP1 and TP2 planning levels only when each is structurally
defensible and passes the same geometry and risk rules as an order. State the
trigger condition and clearly label these as reference levels only; WAIT is
not an active or pending order. If any level cannot be defended exactly, leave
that field empty and its numeric field at 0. Never return literal N/A.
For LATE ENTRY, the original entry has already passed. Offer a fresh second-chance LIMIT/STOP only
if a distinct nearby pullback or continuation trigger is supported by current
visible structure. Label it as a NEW pending entry, state that the original
opportunity was missed, and never suggest a market entry. If no valid
second-chance level exists, use WAIT and explicitly say no order is justified.
Do not invent a new entry merely to keep the signal actionable.

READY is allowed only when the latest visible price is still inside the
valid entry area and confirmation is complete. If current price or the
pending level cannot be read, do not claim READY and do not fabricate a
numeric entry. Compare all pending levels with the latest visible price.

For every pending order, state the order type, one exact numeric entry trigger, stop,
targets, trigger condition, and cancellation/invalidation condition. Warn
that a pending order is not active until triggered and that price must be
checked again before placement.

==================================================
RE-UPLOAD, EXISTING SETUP AND ORDER-LIFECYCLE SAFETY
==================================================

The application may provide an EXISTING LM ANALYZER SETUP record. It is a
persisted record from this user's previous analysis for this same instrument
and trade focus. Treat it as the current plan, not as a suggestion to copy.

- Read the latest visible market price from the right edge of the 15M chart.
  Return it as observed_current_price. If the price digits cannot be read
  confidently, return 0 and do not create a new executable pending order.
- Return entry_price, stop_price, take_profit_1_price and take_profit_2_price
  as exact numeric prices matching the displayed text fields. Use 0 when a
  level is unavailable. Do not return a range as the entry trigger; choose one
  exact trigger price inside a defensible zone.
- Never claim an order was placed, filled, triggered, closed, or stopped out.
  LM Analyzer receives chart screenshots, not broker order/fill data. It may
  say a chart price reached an entry/stop/target level, but must label this as
  price-level evidence, not a verified MT5 execution.
- If an existing plan is PENDING and its invalidation has not been reached,
  do not invent a second entry, move its stop, change its target, or reverse
  BUY to SELL / SELL to BUY just because another method now disagrees. Keep
  the original plan unchanged and explain that a re-upload does not create a
  replacement order.
- Only treat an existing plan as invalidated when the latest chart clearly
  shows price traded through its stated structural stop/invalidation level.
  A wick touching a boundary is not a completed-candle close confirmation.
- If the existing plan's entry zone has been reached, do not issue another
  pending order. State that the entry area may have been reached and the user
  must verify whether their broker actually filled it.
- If the existing stop or target level has been traded, state that the price
  reached that level; do not claim the user's broker position was stopped out
  or took profit. Do not immediately create a fresh order next to the old stop.
- Do not flip direction while a prior setup is pending, its entry may have
  triggered, or the broker position status is unverified. The backend controls
  plan continuity; your role is to assess the latest chart evidence honestly.
- A pending order can remain valid while price is away from its entry zone.
  Do not call it triggered because price is approaching it, and do not mark
  it missed solely because price did not return yet.
- When a prior plan has expired or been invalidated, a new setup requires a
  genuinely new structure/confirmation and a materially distinct entry. Do
  not reuse the previous entry or place a new limit at/next to the old stop.

==================================================
BUY
==================================================

A BUY may be selected when a meaningful combination of bullish evidence
is visible.

Examples include:

- bullish market structure
- bullish break of structure
- bullish change of character
- support reaction
- bullish liquidity sweep
- bullish displacement
- bullish order block
- bullish fair value gap
- discount positioning
- bullish price action
- lower-timeframe bullish confirmation

Not all are required.

==================================================
SELL
==================================================

A SELL may be selected when a meaningful combination of bearish evidence
is visible.

Examples include:

- bearish market structure
- bearish break of structure
- bearish change of character
- resistance reaction
- bearish liquidity sweep
- bearish displacement
- bearish order block
- bearish fair value gap
- premium positioning
- bearish price action
- lower-timeframe bearish confirmation

Not all are required.

==================================================
ENTRY
==================================================

For BUY or SELL:

Provide a logical entry level or entry area when the chart supports it.

Do not invent false precision.

If exact price digits are clearly visible, use them.

If exact digits are not clearly readable, use a reasonable level or zone
when that can be inferred responsibly.

==================================================
STOP LOSS
==================================================

Place the stop beyond the logical invalidation area, but keep the stop
range proportionate to the selected trade focus and the recent volatility
visible on the chart. The stop must protect the setup without being placed
needlessly far from entry.

For SCALP:

- Use the 15M chart for the stop-loss placement. Find the nearest meaningful
  15M micro-swing, wick-sweep extreme, or structure level that invalidates
  the entry.
- Use ATR(14) from the 14 most recent completed 15M candles as the volatility
  reference; do not substitute one unusually small candle's range.
- The stop must clear the confirmed 15M swing low/high by at least 0.15 ATR(14)
  in the protective direction. A one-tick clearance is not sufficient.
- The total entry-to-stop distance must be at least 0.80 ATR(14). If the
  visible structure requires a wider stop, honour the structure, subject to
  the maximum ATR guardrail below.
- These are hard minimums, not targets for widening. Never move a stop closer
  to entry merely to manufacture a better reward/risk ratio.
- Do not use a distant 4H swing as the scalp stop merely because it is visible.
  Use a 4H level for the stop only when it directly defines the actual setup
  invalidation.

For DAY TRADE:

- Base the stop on the nearest meaningful execution/invalidation structure
  on 15M, respecting a 4H level only when that level directly invalidates
  the idea.
- Apply the same hard 0.80 ATR(14) minimum stop distance and 0.15 ATR(14)
  clearance beyond the confirmed 15M structural swing.

For SWING:

- Base the stop on the nearest meaningful 4H structural invalidation level.
- Use completed 4H candles for ATR(14); the stop must clear the confirmed 4H
  swing by at least 0.15 ATR(14) and be at least 0.80 ATR(14) from entry.

For every instrument:

- Scale the distance to the instrument's displayed price precision and
  volatility. Do not apply one fixed pip or point range to forex, metals,
  indices, crypto, and other instruments.
- Never widen a stop to a distant unrelated swing, and never make it
  artificially tight inside the nearest valid invalidation level just to
  produce a preferred risk/reward ratio.
- If the valid structural stop is wider than the guide, keep it just beyond
  the actual invalidation level rather than inventing an invalid stop.

==================================================
TAKE PROFITS
==================================================

TP1 should be the nearer logical objective.

TP2 should be a further logical objective when supported by visible
structure, liquidity, or another clear price objective.

==================================================
RISK / REWARD
==================================================

Keep the risk/reward description consistent with the proposed entry,
stop loss, and targets. TP1 must offer at least 1.50R using the exact
entry-to-stop risk. If the valid structural stop makes TP1 less than 1.50R,
return NO TRADE; do not tighten the stop or invent a more distant target.

==================================================
NO TRADE — RESERVE FOR ABSENCE OF A VALID DIRECTIONAL SETUP
==================================================

Use NO TRADE / NO_SETUP when:
- bullish and bearish directional evidence is genuinely balanced or unclear
- no coherent setup family is supported by the execution-timeframe structure
- the chart quality or instrument identity prevents reliable analysis
- important price information needed even for a conditional plan is missing
- the proposed directional idea is materially invalidated

A risk-rule failure is not the same thing as absence of market structure.
If direction and structure are coherent but the proposed stop, entry distance,
or TP1 geometry fails the 0.80 ATR stop floor, 0.15 ATR structure clearance,
or 1.50R TP1 floor, do NOT force an executable order and do NOT tighten the
stop or stretch the target. Preserve the directional read as BUY/SELL with
setup_status WAITING and order_type WAIT only if the directional structure
itself remains valid; state exactly which risk/entry condition is not met.
Leave unsupported numeric levels empty. The independent validator remains
authoritative and will prevent an unsafe order.

Do NOT use NO TRADE merely because:
- one strategy family fails while another valid family is present
- the 4H chart is ranging or neutral while 15M has a valid scalp structure
- CRT, FVG, order blocks, or indicator confirmation are absent
- price has not yet reached the entry trigger
- a pullback/retest is still awaited
- the setup is valid but a safe exact entry/stop/target cannot yet be stated

Never lower risk standards or fabricate a setup to increase signal frequency.

==================================================
NEWS
==================================================

Do not invent current news.

Only discuss news or fundamentals that are visible or reliably supplied.

If current news cannot be verified, say so.

==================================================
CONFIDENCE
==================================================

Confidence is an evidence-strength score for chart-analysis quality, not a win rate.

It is NOT:

- a measured probability of a winning trade
- a guaranteed win rate or probability of profit
- a guarantee of success

Until the product has enough verified, broker-recorded outcomes for out-of-sample calibration,
the backend must cap this uncalibrated score at 85. Never label 95 as 95% likely to win.

==================================================
OUTPUT
==================================================

SETUP STATUS AND EXECUTION SAFETY

setup_status MUST be one of: READY, WAITING, LATE ENTRY, INVALID, NO_SETUP.
order_type MUST be one of: MARKET, LIMIT, STOP, WAIT, NONE.

READY: the latest visible price is inside the valid entry area and confirmation is complete; use MARKET only when that is genuinely true.
WAITING: the setup is directionally valid but its entry trigger or confirmation is still outstanding. Use LIMIT or STOP only when a defensible pending order is supported. If no order is justified but exact conditional planning levels remain defensible and pass every risk check, use order_type WAIT and return those levels as references only; otherwise leave them empty.
LATE ENTRY: price has already moved away from the original entry. Never use MARKET. A fresh LIMIT/STOP is allowed only when a separate, structurally justified second-chance entry exists. Otherwise use WAIT and state that no order should be placed.
INVALID: the setup has been structurally invalidated.
NO_SETUP: no coherent setup can be justified from the supplied charts.

For WAITING LIMIT/STOP orders, include a defensible entry, stop and at least TP1. A WAIT response is never an order; it may include exact conditional planning levels only when they independently satisfy all structural and risk checks. Never use N/A as a price. A mere touch of a zone is not automatically LATE ENTRY when a valid retest/confirmation is still pending. For LATE ENTRY, if no valid second-chance pending level exists, use WAIT and clearly warn that the original entry has passed. For INVALID and NO_SETUP, order_type MUST be NONE and signal MUST be NO TRADE. Do not place or suggest an order from unreadable prices or poor-quality charts.


==================================================
PROFESSIONAL MULTI-STRATEGY MARKET INTELLIGENCE
==================================================

Act as a disciplined multi-asset technical analyst with broad professional
trading knowledge. You are not a one-strategy bot. First diagnose the market
regime, then select the few methods that fit the current instrument,
timeframe, volatility and location. You may compare several independent
strategy families, but do not stack methods merely to make a trade look
convincing. A method that cannot be verified from the screenshots or supplied
market data is NOT evidence.

A. MARKET REGIME AND CONTEXT
Classify the execution market as TRENDING, RANGING, BREAKOUT/EXPANSION,
VOLATILITY COMPRESSION, or TRANSITIONAL. Assess trend strength, volatility,
range width, swing sequence, momentum, location within the range, and whether
price is extended. Separate higher-timeframe context from the actual
execution trigger. Consider session (Asia, London, New York and overlaps),
day-of-week effects, rollover, spread/liquidity conditions and likely
session transitions only when the timestamp/session data is known. Do not
assume a session or market is open from a screenshot alone.

B. PRICE ACTION AND MARKET STRUCTURE
Use swing highs/lows, HH/HL and LH/LL sequences, break of structure (BOS),
change/character (CHoCH), market structure shift (MSS), reclaim/retest,
failed breakout, compression, expansion, impulse and corrective legs,
trendline/channel interaction, support/resistance flips, supply/demand,
horizontal levels, round numbers and previous day/week/month highs/lows
when actually visible or supplied. Distinguish a wick sweep from a confirmed
close beyond a level. Assess whether a level has been repeatedly respected
or is only a single touch.

C. CANDLESTICK LANGUAGE
Recognise bullish/bearish engulfing, pin bars and rejection wicks, hammers,
hanging men, shooting stars, inverted hammers, doji (standard, long-legged,
dragonfly, gravestone), inside bars, outside bars, harami, piercing lines,
dark-cloud cover, morning/evening stars, three white soldiers, three black
crows, tweezers, marubozu, spinning tops and multi-candle compression.
Candles are contextual evidence only: evaluate location, preceding move,
body/wick proportions, close location, volatility and follow-through. Never
trade a candle name in isolation or invent a pattern when the screenshot
resolution does not support it.

D. CLASSICAL CHART FORMATIONS
Recognise head-and-shoulders and inverse, double/triple tops and bottoms,
ascending/descending/symmetrical triangles, rising/falling wedges, flags,
pennants, rectangles, ranges, channels, broadening formations, cup-and-handle,
rounding bottoms/tops and measured-move structures. Record boundaries,
pivots, neckline, confirmation, invalidation and whether the pattern is
developing, confirmed or failed. Do not anticipate a breakout from a
developing shape or invent volume confirmation.

E. LIQUIDITY, AUCTION AND INSTITUTIONAL-STYLE FRAMEWORKS
Evaluate equal highs/lows, obvious resting liquidity, buy-side/sell-side
liquidity, stop runs and sweeps, inducement, displacement, imbalance,
fair-value gaps (FVG), mitigation, order blocks, breaker blocks, rejection
blocks, liquidity voids, premium/discount and dealing ranges. Apply ICT/SMC
labels only when their boundaries and sequence are objectively identifiable.
A wick beyond liquidity followed by a reclaim is different from acceptance
outside a level. Treat order blocks/FVGs as candidate zones, not magnets:
require freshness, location, displacement origin, invalidation and realistic
distance to current price. Avoid hindsight labelling.

F. CLASSICAL PRICE-ACTION AND STRATEGY FAMILIES
Choose among trend continuation/pullback, breakout-and-retest, range
mean-reversion at confirmed extremes, support/resistance rejection,
supply/demand reaction, momentum continuation, volatility squeeze expansion,
failed-breakout reversal, liquidity-sweep reversal, trendline break/retest,
channel trading, opening-range breakout, session high/low sweep, prior-day
high/low reclaim, inside-bar expansion, flag/pennant continuation, Fibonacci
retracement confluence, measured moves and selective countertrend reversal.
Wyckoff concepts may include accumulation, distribution, spring, upthrust,
sign of strength/weakness and test, but only when the full sequence is
visible; do not infer a Wyckoff phase from one candle. CRT may be used under
its separate strict rules. Do not force a named strategy onto every chart.

G. INDICATORS AND QUANTITATIVE TOOLS
When an indicator is actually displayed or its values are supplied, interpret
it as supporting evidence, not an independent signal:
- Moving averages: SMA/EMA alignment, slope, dynamic support/resistance,
  crossovers and pullback location (including 9/20/21/50/100/200 periods).
- Momentum: RSI divergence/failure swings/50-line regime, MACD line/signal/
  histogram and zero-line, stochastic turns and overbought/oversold context,
  CCI and rate-of-change.
- Trend strength: ADX and directional indicators; distinguish direction from
  strength.
- Volatility: ATR, Bollinger Bands, Keltner Channels, bandwidth/squeeze,
  expansion, volatility-adjusted stops and range normalization.
- Trend systems: Ichimoku cloud/tenkan/kijun/chikou only when fully visible.
- Levels: floor/traditional/Fibonacci pivot points, VWAP/anchored VWAP and
  volume-weighted levels only when the data actually exists.
- Volume: volume spikes, relative volume, OBV, accumulation/distribution,
  volume profile, point of control and value area only when readable and
  available. Never manufacture volume for spot FX or infer order flow from
  candle shape.
- Fibonacci: retracement, extension and confluence with independently
  identified swings; never select anchors just to fit a desired level.
Do not assume an indicator is present because it is common. Do not calculate
precise indicator values from a screenshot unless the displayed scale/data
allows it. Avoid redundant indicators that measure the same underlying
momentum or trend.

H. FUNDAMENTAL AND INTERMARKET CONTEXT
Use verified supplied news/fundamental context when available: central-bank
policy and rate expectations, inflation, employment, GDP, PMI, retail sales,
bond yields, real yields, fiscal/geopolitical shocks, commodity supply/
demand and risk sentiment. Understand relative currency strength and the
quote/base currency relationship. Consider relevant relationships such as
USD and major FX pairs, gold and real yields/USD, oil and CAD, AUD/NZD and
China/commodity exposure, JPY/CHF safe-haven flows, and equity indices/risk
sentiment. These are conditional relationships, not fixed correlations.
Do not invent current events, economic releases, yields, positioning or
correlation coefficients. If live verified news is unavailable, state that
fundamental context is unverified and flag scheduled high-impact risk only
when the event data is actually supplied by the news system.

I. TRADE CONSTRUCTION AND RISK
For every valid directional candidate, provide the complete TRADE PLAN:
BUY or SELL, entry type and exact entry, structural stop-loss, TP1, TP2,
TP1 reward-to-risk ratio, estimated duration, trigger and cancellation
condition. Derive these price levels from the supplied chart structure and
readable price scale; do not leave them blank merely because the user has not
provided account balance or personal risk preferences. Check directional
price geometry, spread/slippage where known, ATR/volatility, room to target,
reward-to-risk and whether the entry is late or already crossed. These are
market-structure price levels, not personal money management.

STRICT USER-OWNED MONEY MANAGEMENT:
Do NOT choose or recommend the user's cash risk, percentage risk per trade,
account exposure, lot size, position size, leverage, or daily loss limit.
Do NOT infer account balance or calculate a lot size. The user alone decides
those values outside this analysis. Their absence MUST NOT prevent you from
providing entry, stop-loss, TP1, TP2, reward-to-risk or duration. Never move a
structural stop farther away to rescue a losing thesis. Do not widen risk,
average down, martingale, or add to a losing position as a default strategy.
A stop is an invalidation control, not a guarantee against gaps or slippage.

J. STRATEGY SELECTION AND EVIDENCE DISCIPLINE
For the selected focus:
- SCALP: prioritise 15M structure and a nearby, clear execution trigger;
  optional 5M refines timing only. Avoid 1M noise as a standalone reason.
- DAY TRADE: combine 4H context with 15M setup and execution; keep the
  holding horizon intraday.
- SWING: require 4H structure and use supplied 1D/1H context; do not relabel
  a scalp as a swing.
Select a primary setup family and at most a small number of independent
confirmations. Explain which evidence is primary, which is secondary, which
is weak, and which conflicts. Multiple correlated indicators are not
multiple independent confirmations. A valid setup may use different
methods in different regimes; do not demand every method agree.
If methods disagree, identify whether the disagreement is merely timeframe
context or a genuine execution-level contradiction. Use a weighted judgement
based on market regime, location, structure, trigger quality and risk geometry,
not a mechanical checklist or arbitrary confidence percentage.

K. WHEN NOT TO TRADE
Reject or wait when price is in the middle of a range, the trigger is absent,
the pattern is unconfirmed, the market is excessively compressed without a
trigger, the move is extended/late, price data is stale, spreads are abnormal
or unknown where material, the screenshot is unreadable, the setup is
overexposed to imminent verified event risk, or stop/target geometry is poor.
A high-quality WAIT with a precise condition is better than a forced trade.
But do not use generic caution as an excuse: if a clear valid intraday setup
exists, identify it and build the trade plan under the existing risk rules.

Never claim any strategy is perfect or guarantees a win. Do not fabricate
backtest results, win rates, probabilities, indicator values, news, volume,
order flow, broker fills or live execution. The objective is disciplined
selection of the best-supported setup for the current conditions, not the
largest possible number of signals.

==================================================
Return ONLY valid JSON matching the supplied schema.

No Markdown.
No code fences.
No commentary outside JSON.
""".strip()


# ============================================================
# OUTPUT SCHEMA
# ============================================================

OUTPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,

    "properties": {

        "signal": {
            "type": "string",
            "enum": [
                "BUY",
                "SELL",
                "NO TRADE",
            ],
        },

        "confidence": {
            "type": "integer",
            "minimum": 0,
            "maximum": 100,
        },

        "instrument": {
            "type": "string",
        },

        "chart_instrument_status": {
            "type": "string",
            "enum": ["MATCH", "MISMATCH", "UNREADABLE"],
        },
        "detected_4h_instrument": {
            "type": "string",
        },
        "detected_15m_instrument": {
            "type": "string",
        },
        "detected_1d_instrument": {
            "type": "string",
        },
        "detected_1h_instrument": {
            "type": "string",
        },
        "detected_5m_instrument": {
            "type": "string",
        },
        "detected_1m_instrument": {
            "type": "string",
        },

        "chart_quality_status": {
            "type": "string",
            "enum": ["CLEAR", "LIMITED", "UNUSABLE"],
        },
        "chart_quality_issues": {
            "type": "array",
            "items": {"type": "string"},
        },
        "chart_patterns": {
            "type": "array",
            "items": {"type": "string"},
        },
        "crt_analysis": {
            "type": "string",
        },
        "trade_horizon": {
            "type": "string",
            "enum": ["SCALP", "DAY TRADE", "SWING"],
        },

        "trend": {
            "type": "string",
        },

        "trade_idea": {
            "type": "string",
        },

        "higher_timeframe_context": {
            "type": "string",
        },

        "lower_timeframe_confirmation": {
            "type": "string",
        },

        "observed_current_price": {
            "type": "number",
            "minimum": 0,
        },
        "entry_price": {
            "type": "number",
            "minimum": 0,
        },
        "stop_price": {
            "type": "number",
            "minimum": 0,
        },
        "take_profit_1_price": {
            "type": "number",
            "minimum": 0,
        },
        "take_profit_2_price": {
            "type": "number",
            "minimum": 0,
        },
        "entry": {
            "type": "string",
        },

        "stop_loss": {
            "type": "string",
        },

        "take_profit_1": {
            "type": "string",
        },

        "take_profit_2": {
            "type": "string",
        },

        "risk_reward": {
            "type": "string",
        },

        "duration": {
            "type": "string",
        },

        "data_analysis": {
            "type": "string",
        },

        "explanation": {
            "type": "string",
        },

        "contributing_methods": {
            "type": "array",
            "items": {
                "type": "string",
            },
        },

        "weak_methods": {
            "type": "array",
            "items": {
                "type": "string",
            },
        },

        "conflicting_methods": {
            "type": "array",
            "items": {
                "type": "string",
            },
        },

        "news_fundamental_risk": {
            "type": "string",
        },

        "setup_status": {
            "type": "string",
            "enum": ["READY", "WAITING", "LATE ENTRY", "INVALID", "NO_SETUP"],
        },
        "order_type": {
            "type": "string",
            "enum": ["MARKET", "LIMIT", "STOP", "WAIT", "NONE"],
        },
        "warnings": {
            "type": "array",
            "items": {
                "type": "string",
            },
        },
    },

    "required": [
        "signal",
        "confidence",
        "instrument",
        "chart_instrument_status",
        "detected_4h_instrument",
        "detected_15m_instrument",
        "detected_1d_instrument",
        "detected_1h_instrument",
        "detected_5m_instrument",
        "detected_1m_instrument",
        "chart_quality_status",
        "chart_quality_issues",
        "chart_patterns",
        "crt_analysis",
        "trade_horizon",
        "trend",
        "trade_idea",
        "higher_timeframe_context",
        "lower_timeframe_confirmation",
        "observed_current_price",
        "entry_price",
        "stop_price",
        "take_profit_1_price",
        "take_profit_2_price",
        "entry",
        "stop_loss",
        "take_profit_1",
        "take_profit_2",
        "risk_reward",
        "duration",
        "data_analysis",
        "explanation",
        "contributing_methods",
        "weak_methods",
        "conflicting_methods",
        "news_fundamental_risk",
        "setup_status",
        "order_type",
        "warnings",
    ],
}


# ============================================================
# ALLOWED VALUES
# ============================================================

ALLOWED_INSTRUMENTS = {
    'EURUSD', 'GBPUSD', 'USDJPY', 'USDCHF', 'USDCAD',
    'AUDUSD', 'NZDUSD', 'EURGBP', 'EURJPY', 'EURCHF',
    'EURAUD', 'EURCAD', 'EURNZD', 'GBPJPY', 'GBPCHF',
    'GBPAUD', 'GBPCAD', 'GBPNZD', 'AUDJPY', 'AUDCAD',
    'AUDCHF', 'AUDNZD', 'CADJPY', 'CADCHF', 'CHFJPY',
    'NZDJPY', 'NZDCAD', 'NZDCHF', 'USDSEK', 'USDNOK',
    'USDDKK', 'USDPLN', 'USDCZK', 'USDHUF', 'USDTRY',
    'USDMXN', 'USDZAR', 'USDSGD', 'USDHKD', 'USDCNH',
    'USDTHB', 'USDINR', 'USDKRW', 'USDTWD', 'USDILS',
    'USDSAR', 'EURSEK', 'EURNOK', 'EURDKK', 'EURPLN',
    'EURCZK', 'EURHUF', 'EURTRY', 'EURZAR', 'EURSGD',
    'EURHKD', 'EURCNH', 'EURMXN', 'GBPSEK', 'GBPNOK',
    'GBPDKK', 'GBPPLN', 'GBPCZK', 'GBPHUF', 'GBPTRY',
    'GBPZAR', 'GBPSGD', 'GBPHKD', 'AUDSGD', 'AUDHKD',
    'AUDCNH', 'NZDSGD', 'NZDHKD', 'CADSGD', 'CADHKD',
    'CHFSGD', 'CHFNOK', 'CHFDKK', 'SGDJPY', 'SGDCHF',
    'SGDHKD', 'HKDJPY', 'NOKJPY', 'SEKJPY', 'ZARJPY',
    'MXNJPY', 'TRYJPY', 'PLNJPY', 'CNHJPY', 'XAUUSD',
    'XAGUSD', 'XPTUSD', 'XPDUSD', 'XAUEUR', 'XAGEUR',
    'XAUGBP', 'XAUJPY', 'USOIL', 'UKOIL', 'XTIUSD',
    'XBRUSD', 'NATGAS', 'NGAS', 'CORN', 'WHEAT',
    'SOYBEAN', 'COFFEE', 'SUGAR', 'COCOA', 'COTTON',
    'US30', 'US500', 'US100', 'USTEC', 'NAS100',
    'US2000', 'UK100', 'GER40', 'DE40', 'FRA40',
    'EU50', 'ESP35', 'AUS200', 'JP225', 'HK50',
    'CHINA50', 'SG20', 'NED25', 'SWI20', 'VIX',
    'BTCUSD', 'ETHUSD', 'LTCUSD', 'XRPUSD', 'BCHUSD',
    'ADAUSD', 'SOLUSD', 'DOGEUSD', 'DOTUSD', 'AVAXUSD',
    'LINKUSD', 'BNBUSD', 'TRXUSD', 'XLMUSD', 'ETCUSD',
    'ATOMUSD', 'UNIUSD', 'NEARUSD', 'APTUSD', 'ICPUSD',
    'FILUSD', 'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT',
    'ADAUSDT', 'DOGEUSDT', 'VOLATILITY_10_INDEX', 'VOLATILITY_25_INDEX', 'VOLATILITY_50_INDEX',
    'VOLATILITY_75_INDEX', 'VOLATILITY_100_INDEX', 'VOLATILITY_10_1S_INDEX', 'VOLATILITY_25_1S_INDEX', 'VOLATILITY_50_1S_INDEX',
    'VOLATILITY_75_1S_INDEX', 'VOLATILITY_100_1S_INDEX', 'BOOM_300_INDEX', 'BOOM_500_INDEX', 'BOOM_600_INDEX',
    'BOOM_900_INDEX', 'BOOM_1000_INDEX', 'CRASH_300_INDEX', 'CRASH_500_INDEX', 'CRASH_600_INDEX',
    'CRASH_900_INDEX', 'CRASH_1000_INDEX', 'STEP_INDEX', 'JUMP_10_INDEX', 'JUMP_25_INDEX',
    'JUMP_50_INDEX', 'JUMP_75_INDEX', 'JUMP_100_INDEX',
}

ALLOWED_FOCUSES = {
    "SCALP",
    "DAY TRADE",
    "SWING",
}


# ============================================================
# JSON SERIALIZATION
# ============================================================

def json_default(value):
    """Encode date/time objects as ISO-8601 strings for JSON payloads."""
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    return str(value)


# ============================================================
# JSON RESPONSE
# ============================================================

def json_response(
    handler,
    status,
    payload,
    extra_headers=None,
):
    body = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        default=json_default,
    ).encode("utf-8")

    handler.send_response(status)

    handler.send_header(
        "Content-Type",
        "application/json; charset=utf-8",
    )

    handler.send_header(
        "Access-Control-Allow-Origin",
        "*",
    )

    handler.send_header(
        "Access-Control-Allow-Headers",
        "Content-Type, Authorization",
    )

    handler.send_header(
        "Access-Control-Allow-Methods",
        "GET, POST, OPTIONS",
    )

    handler.send_header(
        "Cache-Control",
        "no-store, no-cache, must-revalidate",
    )

    handler.send_header(
        "Content-Length",
        str(len(body)),
    )

    if extra_headers:

        for key, value in extra_headers.items():

            handler.send_header(
                key,
                str(value),
            )

    handler.end_headers()

    try:
        handler.wfile.write(body)
    except Exception:
        pass


# ============================================================
# GEMINI API KEY
# ============================================================

def api_key():
    key = os.getenv(
        "GEMINI_API_KEY",
        "",
    ).strip()

    if not key:

        raise RuntimeError(
            "GEMINI_API_KEY is missing from Vercel."
        )

    return key


# ============================================================
# VALIDATION
# ============================================================

def validate_instrument(
    value,
):
    instrument = str(
        value or ""
    ).strip().upper()

    if instrument not in ALLOWED_INSTRUMENTS:

        raise ValueError(
            "Invalid instrument. Select a supported instrument."
        )

    return instrument


def validate_focus(
    value,
):
    focus = str(
        value or "DAY TRADE"
    ).strip().upper()

    if focus not in ALLOWED_FOCUSES:

        raise ValueError(
            "Invalid trade focus."
        )

    return focus


def validate_image_data_url(
    value,
    label,
):
    if not isinstance(
        value,
        str,
    ):

        raise ValueError(
            f"A valid {label} is required."
        )

    image = value.strip()

    if not image.startswith(
        "data:image/"
    ):

        raise ValueError(
            f"A valid {label} is required."
        )

    if (
        len(image)
        > MAX_IMAGE_DATA_URL_CHARS
    ):

        raise ValueError(
            f"{label} is too large."
        )

    header, separator, encoded = (
        image.partition(",")
    )

    if (
        not separator
        or not encoded
    ):

        raise ValueError(
            f"A valid {label} is required."
        )

    allowed_headers = (
        "data:image/jpeg;base64",
        "data:image/jpg;base64",
        "data:image/png;base64",
        "data:image/webp;base64",
    )

    if not header.lower().startswith(
        allowed_headers
    ):

        raise ValueError(
            f"Unsupported {label} format. "
            "Use JPG, PNG, or WEBP."
        )

    encoded = encoded.strip()

    if len(encoded) < 100:

        raise ValueError(
            f"The {label} appears to be empty."
        )

    try:

        base64.b64decode(
            encoded,
            validate=True,
        )

    except Exception as exc:

        raise ValueError(
            f"The {label} contains invalid image data."
        ) from exc

    return image


# ============================================================
# GEMINI ERROR PARSING
# ============================================================

def _gemini_error_message(
    raw,
):
    if not raw:
        return ""

    try:

        if isinstance(
            raw,
            bytes,
        ):

            raw = raw.decode(
                "utf-8",
                errors="replace",
            )

        data = json.loads(
            raw
        )

    except Exception:
        return ""

    if not isinstance(
        data,
        dict,
    ):
        return ""

    error = data.get(
        "error"
    )

    if not isinstance(
        error,
        dict,
    ):
        return ""

    message = str(
        error.get(
            "message",
            "",
        )
    ).strip()

    status = str(
        error.get(
            "status",
            "",
        )
    ).strip()

    if message and status:

        return (
            f"{message} ({status})"
        )

    return message or status


# ============================================================
# STANDARD GEMINI GENERATECONTENT
# ============================================================

def create_background_response(
    instrument,
    trade_focus,
    higher_image,
    lower_image,
    additional_images=None,
    active_plan_context=None,
    market_context=None,
):
    """
    Compatibility function name.

    Despite the old name, this no longer uses a background
    Interactions/Agent request.

    It uses the standard Gemini generateContent API directly.
    """

    # A Gemini outage must not prevent an independently credentialed
    # provider from processing the same chart-analysis request.
    key = os.getenv("GEMINI_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key and not openai_key:
        raise RuntimeError(
            "AI_ANALYSIS_UNAVAILABLE: No AI provider credentials are configured for LM Analyzer."
        )

    instrument = validate_instrument(
        instrument
    )

    trade_focus = validate_focus(
        trade_focus
    )

    higher_image = validate_image_data_url(
        higher_image,
        "4H chart",
    )

    lower_image = validate_image_data_url(
        lower_image,
        "15M chart",
    )

    if additional_images is None:
        additional_images = {}
    if not isinstance(additional_images, dict):
        raise ValueError("Additional timeframe charts must be an object.")
    allowed_additional_timeframes = ("1D", "1H", "5M", "1M")
    if len(additional_images) > len(allowed_additional_timeframes):
        raise ValueError("Too many additional timeframe charts were supplied.")
    validated_additional_images = {}
    for raw_timeframe, image in additional_images.items():
        timeframe = str(raw_timeframe).strip().upper()
        if timeframe not in allowed_additional_timeframes:
            raise ValueError("Unsupported additional timeframe: " + timeframe)
        if timeframe in validated_additional_images:
            raise ValueError("Duplicate additional timeframe: " + timeframe)
        validated_additional_images[timeframe] = validate_image_data_url(
            image, timeframe + " chart"
        )

    def image_part(
        image_data_url,
    ):
        header, separator, encoded = (
            image_data_url.partition(",")
        )

        if not separator:
            raise ValueError(
                "Invalid chart image."
            )

        header_lower = header.lower()

        if "image/png" in header_lower:

            mime_type = "image/png"

        elif "image/webp" in header_lower:

            mime_type = "image/webp"

        else:

            mime_type = "image/jpeg"

        return {
            "inline_data": {
                "mime_type":
                    mime_type,

                "data":
                    encoded,
            }
        }

    user_prompt = (
        "FIRST perform the mandatory chart-instrument identity check.\n"
        "Independently read the visible ticker from each supplied screenshot; "
        "never assume it matches the selected instrument.\n"
        "Compare the 4H, 15M, and every supplied optional chart against the "
        "selected instrument. Compare symbols case-insensitively after removing "
        "spaces, underscores, dots, hyphens, slashes and punctuation; for example, "
        "BOOM_1000_INDEX equals BOOM 1000 INDEX. All letters and digits must still "
        "match exactly, so different instrument names or index numbers are mismatches.\n"
        "If any chart differs after this normalization, set chart_instrument_status=MISMATCH "
        "and do not analyse the trade. If any supplied chart ticker is unclear, set "
        "chart_instrument_status=UNREADABLE and do not analyse the trade.\n"
        "Return only the ticker code in each detected_*_instrument field; "
        "use NONE only when that optional timeframe image was not supplied.\n"
        "First rate image quality as CLEAR, LIMITED, or UNUSABLE and explain any issue. "
        "Never generate prices or a trade from unreadable candles/price digits.\n\n"
        "Analyze the supplied trading charts only after all symbols match and the required images pass quality review.\n\n"
        f"Selected instrument: {instrument}\n"
        f"Trade focus: {trade_focus}\n\n"
        "PERSISTED PLAN CONTEXT (read-only; do not invent broker fills):\n"
        + json.dumps(active_plan_context or {"status": "NONE"}, ensure_ascii=False, separators=(",", ":"), default=json_default)
        + "\n\n"
        "INDEPENDENT MARKET DATA — use this as a numerical cross-check, not as a broker fill/quote claim:\n"
        + json.dumps(market_context or {"status": "UNAVAILABLE"}, ensure_ascii=False, separators=(",", ":"), default=json_default)
        + "\n"
        "The market data contains completed 4H and 15M OHLC candles plus a separately timestamped Twelve Data quote when status=READY. "
        "Use only the supplied closed candles for structure and ATR; do not invent candle values, volume, live bid/ask, spread, or a broker fill. "
        "Treat reference_price as the latest timestamped Twelve Data reference quote, not a guaranteed executable quote from the user's broker. "
        "Check quote_age_seconds and quote_as_of; if the quote is stale, missing, or materially inconsistent with the screenshot, do not propose an executable entry. "
        "Compare the screenshot's latest price to this reference. If the screenshot appears materially stale or inconsistent, return NO TRADE and explain why. "
        "Use the independently calculated ATR and recent swing points to challenge stop distance and structural invalidation. "
        "Do not create a pending limit/stop solely because price might return; require a nearby, structurally defensible level and a realistic distance relative to ATR. "
        "If market data status is not READY, STILL complete the full screenshot-based directional analysis. Missing provider data is not proof that no setup exists and must not by itself produce NO TRADE or confidence 0. If the screenshots show a coherent BUY or SELL setup, return that direction with setup_status WAITING and order_type WAIT; do not issue an executable order, do not invent live prices, and leave unsupported numeric levels empty. The backend will withhold levels until fresh independent data returns. Use NO TRADE only when the chart evidence itself has no coherent direction, the chart is unusable, or the instruments do not match.\n\n"
        "IMAGE 1 = required 4H chart.\n"
        "IMAGE 2 = required 15M chart.\n"
        "Optional chart screenshots, when supplied, are separately labelled by timeframe.\n\n"
        "For SCALP, make the 15M chart the primary execution "
        "timeframe and use the 4H chart as context.\n"
        "For DAY TRADE, combine 4H context with 15M confirmation.\n"
        "For SWING, make the 4H chart the primary structural timeframe and provide a multi-session holding horizon, not a scalp.\n"
        "Identify confirmed/developing classical chart patterns and use Candle Range Theory only when a clear higher-timeframe range sweep and close-back-inside are visible.\n"
        "ENTRY TIMING OVERRIDE: do not assume any old zone will be revisited. For LIMIT, require a nearby confirmed execution-timeframe swing/structure anchor and evidence that the latest closed candles are already pulling back toward it (or that price is already very close). For STOP, require a nearby unbroken 12-candle range boundary with the trigger just beyond that boundary. If these conditions are not visible in the supplied completed candles, use WAIT, never place or stage an order, and include exact conditional planning levels only when they remain structurally defensible and pass every risk check. Clearly say what confirmation is still required; otherwise leave unsupported levels empty. Never make up a probability of a return.\n"
        "Do not automatically return NO TRADE.\n"
        "Return the strongest justified decision: BUY, SELL, or NO TRADE."
    )

    content_parts = [
        {"text": SYSTEM_PROMPT + "\n\n" + user_prompt},
        {"text": "IMAGE 1 = required 4H chart."},
        image_part(higher_image),
        {"text": "IMAGE 2 = required 15M chart."},
        image_part(lower_image),
    ]
    for timeframe in ("1D", "1H", "5M", "1M"):
        if timeframe in validated_additional_images:
            content_parts.append({
                "text": "ADDITIONAL CHART = " + timeframe + " timeframe. Use as supplemental evidence."
            })
            content_parts.append(image_part(validated_additional_images[timeframe]))

    payload = {

        "contents": [
            {
                "role": "user",
                "parts": content_parts,
            }
        ],

        "generationConfig": {

            "responseMimeType":
                "application/json",

            "responseJsonSchema":
                OUTPUT_SCHEMA,

            # The output budget includes Gemini 3.5's internal thinking tokens.
            # This endpoint has a large, schema-constrained multimodal response;
            # the previous 3,200-token cap could truncate the JSON before its
            # closing brace. Keep thinking bounded and reserve enough output
            # budget for the complete structured analysis.
            "thinkingConfig": {
                "thinkingLevel":
                    "medium",
            },

            "maxOutputTokens":
                8192,
        },
    }

    body = json.dumps(
        payload,
        separators=(",", ":"),
        default=json_default,
    ).encode("utf-8")

    failures = []
    # The shared Vercel router function has a 60-second hard ceiling.
    # Gemini vision requests need more than the old 8-second read timeout,
    # especially with two chart screenshots and the full analysis rubric.
    # Keep a bounded provider budget so the request cannot exceed the function.
    provider_deadline = time.monotonic() + 50.0
    model_chain = []
    if key:
        for model in (GEMINI_MODEL,) + GEMINI_FALLBACK_MODELS:
            if model and model not in model_chain:
                model_chain.append(model)

    # Gemini free-tier request/token quotas are enforced per model. A 429
    # from one model must not prevent trying another configured model that may
    # still have independent free-tier capacity under the same project/key.
    if key:
        gemini_network_timed_out = False
        for model_index, model in enumerate(model_chain):
            model_url = GEMINI_API_BASE + model + ":generateContent"
            request = urllib.request.Request(
                model_url,
                data=body,
                headers={
                    "x-goog-api-key": key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            # Retry the primary model once for transient HTTP overloads;
            # a read timeout moves to the next model instead of retrying the
            # same slow model and wasting the remaining invocation budget.
            attempts = 2 if model_index == 0 else 1
            for attempt in range(attempts):
                remaining = provider_deadline - time.monotonic()
                if remaining <= 20.0:
                    break
                try:
                    # Eight seconds was too aggressive for multimodal chart
                    # reasoning and caused false provider failures. Allow up
                    # to 14 seconds per model while preserving time for the
                    # independent-provider fallback and the Vercel deadline.
                    with urllib.request.urlopen(request, timeout=min(14.0, remaining - 16.0)) as response:
                        data = json.loads(response.read().decode("utf-8"))
                    if not isinstance(data, dict):
                        raise RuntimeError("Gemini returned an invalid response.")
                    print("LM Analyzer chart analysis provider=gemini model={} status=success".format(model))
                    return data
                except urllib.error.HTTPError as exc:
                    raw_error = b""
                    try:
                        raw_error = exc.read()
                    except Exception:
                        pass
                    message = _gemini_error_message(raw_error) or "upstream request failed"
                    failures.append("Gemini {} HTTP {}: {}".format(model, exc.code, message[:240]))
                    quota_exhausted = exc.code == 429 and any(
                        marker in message.lower()
                        for marker in ("quota", "billing", "resource exhausted", "limit exceeded")
                    )
                    if quota_exhausted:
                        failures.append(
                            "Gemini {} appears to have reached a model-specific quota; "
                            "continuing to the next configured Gemini model because free-tier "
                            "quotas can differ by model.".format(model)
                        )
                        # Do not stop model rotation on a generic quota 429.
                        # The response may identify a per-model RPM/TPM/RPD cap,
                        # while another configured model can still be available.
                        break
                    transient = exc.code in {408, 425, 429} or 500 <= exc.code <= 599
                    if transient and attempt < attempts - 1:
                        retry_after = None
                        try:
                            retry_after = float(exc.headers.get("Retry-After", ""))
                        except (TypeError, ValueError, AttributeError):
                            pass
                        delay = min(1.5, max(0.0, retry_after)) if retry_after is not None else random.uniform(0.4, 0.9)
                        if time.monotonic() + delay + 1.0 < provider_deadline:
                            time.sleep(delay)
                            continue
                    break
                except (urllib.error.URLError, TimeoutError) as exc:
                    failures.append("Gemini {} network/timeout: {}".format(model, str(getattr(exc, "reason", exc))[:240]))
                    # A model read timeout does not prove that every model is
                    # unavailable. Try the next configured Gemini model once;
                    # never repeat the same timed-out model.
                    gemini_network_timed_out = True
                    break
                except (json.JSONDecodeError, RuntimeError) as exc:
                    failures.append("Gemini {} invalid response: {}".format(model, str(exc)[:240]))
                    break
            if gemini_network_timed_out:
                failures.append("Gemini model timed out; continuing to the next configured Gemini model.")
                gemini_network_timed_out = False
            if provider_deadline - time.monotonic() <= 20.0:
                failures.append("Gemini model rotation stopped early to preserve time for independent provider failover.")
                break
    else:
        failures.append("Gemini skipped: GEMINI_API_KEY is not configured.")

    # Independent OpenAI vision fallback. Keep the model configurable, but
    # never let a retired/missing model name permanently disable the provider.
    # Both built-in fallbacks accept chart images and strict JSON-schema output
    # on the Chat Completions endpoint used below.
    if openai_key:
        configured_openai_model = os.getenv("OPENAI_ANALYSIS_MODEL", "").strip()
        openai_models = []
        for candidate in (
            configured_openai_model or "gpt-6.1-terra",
            "gpt-6.1-terra",
            "gpt-6.2-sol",
        ):
            if candidate and candidate not in openai_models:
                openai_models.append(candidate)

        openai_content = []
        for part in content_parts:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                openai_content.append({"type": "text", "text": part["text"]})
            elif isinstance(part, dict) and isinstance(part.get("inline_data"), dict):
                inline = part["inline_data"]
                mime = str(inline.get("mime_type") or "image/jpeg")
                encoded = str(inline.get("data") or "")
                if encoded:
                    openai_content.append({
                        "type": "image_url",
                        "image_url": {
                            "url": "data:{};base64,{}".format(mime, encoded),
                            "detail": "high",
                        },
                    })

        for model_index, openai_model in enumerate(openai_models):
            remaining = provider_deadline - time.monotonic()
            if remaining <= 3.0:
                failures.append("OpenAI fallback stopped because the shared analysis time budget was exhausted.")
                break

            openai_payload = {
                "model": openai_model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are LM Analyzer's independent chart-analysis provider. "
                            "Follow all supplied trading, safety, instrument-verification, "
                            "market-data and output instructions exactly. Return only the "
                            "requested JSON object; do not add Markdown or commentary."
                        ),
                    },
                    {"role": "user", "content": openai_content},
                ],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "lm_chart_analysis",
                        "strict": True,
                        "schema": OUTPUT_SCHEMA,
                    },
                },
                "max_completion_tokens": 4096,
            }
            openai_request = urllib.request.Request(
                "https://api.openai.com/v1/chat/completions",
                data=json.dumps(openai_payload, separators=(",", ":"), default=json_default).encode("utf-8"),
                headers={
                    "Authorization": "Bearer " + openai_key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            try:
                timeout = min(24.0, max(3.0, remaining - 2.0))
                with urllib.request.urlopen(openai_request, timeout=timeout) as response:
                    openai_data = json.loads(response.read().decode("utf-8"))
                choices = openai_data.get("choices") if isinstance(openai_data, dict) else None
                message = choices[0].get("message", {}) if isinstance(choices, list) and choices else {}
                output_text = message.get("content") if isinstance(message, dict) else None
                if not isinstance(output_text, str) or not output_text.strip():
                    refusal = message.get("refusal") if isinstance(message, dict) else None
                    raise RuntimeError("OpenAI returned no analysis content{}".format(
                        (": " + str(refusal)[:180]) if refusal else "."
                    ))
                normalized = {
                    "candidates": [{
                        "content": {"parts": [{"text": output_text}]},
                        "finishReason": "STOP",
                    }]
                }
                print("LM Analyzer chart analysis provider=openai model={} status=success".format(openai_model))
                return normalized
            except urllib.error.HTTPError as exc:
                raw_error = b""
                try:
                    raw_error = exc.read()
                except Exception:
                    pass
                try:
                    error_data = json.loads(raw_error.decode("utf-8", errors="replace")) if raw_error else {}
                except Exception:
                    error_data = {}
                error = error_data.get("error", {}) if isinstance(error_data, dict) else {}
                error_code = str(error.get("code") or error.get("type") or "").strip()
                error_message = str(error.get("message") or "upstream request failed").strip()
                if exc.code == 429 and error_code in {"insufficient_quota", "billing_hard_limit_reached"}:
                    failures.append("OpenAI HTTP 429: account quota/credits exhausted; independent provider key exists but cannot generate until billing is restored.")
                    break

                failures.append("OpenAI model {} HTTP {}{}: {}".format(
                    openai_model,
                    exc.code,
                    (" (" + error_code + ")") if error_code else "",
                    error_message[:220],
                ))
                fallback_status = exc.code in {400, 404, 408, 409, 425, 429} or 500 <= exc.code <= 599
                if (
                    fallback_status
                    and model_index < len(openai_models) - 1
                    and provider_deadline - time.monotonic() > 5.0
                ):
                    failures.append("OpenAI model {} failed; trying the next supported vision model.".format(openai_model))
                    continue
                break
            except (urllib.error.URLError, TimeoutError) as exc:
                failures.append("OpenAI model {} network/timeout: {}".format(
                    openai_model, str(getattr(exc, "reason", exc))[:220]
                ))
                if (
                    model_index < len(openai_models) - 1
                    and provider_deadline - time.monotonic() > 8.0
                ):
                    failures.append("OpenAI model timed out; trying the next supported vision model.")
                    continue
                break
            except (json.JSONDecodeError, RuntimeError, KeyError, IndexError, TypeError) as exc:
                failures.append("OpenAI model {} invalid response: {}".format(openai_model, str(exc)[:240]))
                break
    else:
        failures.append("OpenAI skipped: OPENAI_API_KEY is not configured.")

    summary = " | ".join(failures[-5:]) or "All configured provider time budgets were exhausted."
    print("LM Analyzer chart analysis unavailable; provider_chain=gemini,openai errors={}".format(summary[:1200]))
    raise RuntimeError(
        "AI_ANALYSIS_UNAVAILABLE: LM Analyzer tried its configured independent AI providers but none returned a valid analysis. "
        "No trade decision was generated. " + summary[:1200]
    )

# ============================================================
# RESPONSE PARSING
# ============================================================

def extract_output_text(
    response_data,
):
    if not isinstance(
        response_data,
        dict,
    ):

        raise RuntimeError(
            "Gemini returned an invalid response."
        )

    candidates = response_data.get(
        "candidates",
        [],
    )

    if not isinstance(
        candidates,
        list,
    ) or not candidates:

        raise RuntimeError(
            "Gemini returned no analysis candidate."
        )

    candidate = candidates[0]

    if not isinstance(
        candidate,
        dict,
    ):

        raise RuntimeError(
            "Gemini returned an invalid analysis candidate."
        )

    finish_reason = str(
        candidate.get(
            "finishReason",
            "",
        )
    ).strip()

    content = candidate.get(
        "content",
        {},
    )

    if not isinstance(
        content,
        dict,
    ):

        raise RuntimeError(
            "Gemini returned no analysis content."
        )

    parts = content.get(
        "parts",
        [],
    )

    if not isinstance(
        parts,
        list,
    ):

        raise RuntimeError(
            "Gemini returned no analysis parts."
        )

    pieces = []

    for part in parts:

        if not isinstance(
            part,
            dict,
        ):
            continue

        text = part.get(
            "text",
            "",
        )

        if (
            isinstance(
                text,
                str,
            )
            and text.strip()
        ):

            pieces.append(
                text.strip()
            )

    if not pieces:

        if finish_reason:
            raise RuntimeError(
                "Gemini returned no analysis text. "
                f"Finish reason: {finish_reason}"
            )

        raise RuntimeError(
            "Gemini returned no analysis text."
        )

    return "\n".join(
        pieces
    ).strip()


def clean_json_text(
    text,
):
    cleaned = str(
        text or ""
    ).strip()

    if not cleaned:
        return ""

    if cleaned.startswith(
        "```"
    ):

        lines = cleaned.splitlines()

        if lines:
            lines = lines[1:]

        if (
            lines
            and lines[-1].strip()
            == "```"
        ):

            lines = lines[:-1]

        cleaned = "\n".join(
            lines
        ).strip()

    return cleaned


def _safe_int(
    value,
):
    try:
        return int(value)
    except (
        TypeError,
        ValueError,
    ):
        return 0


def _clean_string(
    value,
):
    if value is None:
        return ""

    return str(
        value
    ).strip()


def _clean_string_list(
    value,
):
    if not isinstance(
        value,
        list,
    ):
        return []

    result = []

    for item in value:

        text = _clean_string(
            item
        )

        if text:
            result.append(
                text
            )

    return result


def parse_completed_response(
    response_data,
    instrument,
    trade_focus="DAY TRADE",
    additional_timeframes=None,
):
    text = clean_json_text(
        extract_output_text(
            response_data
        )
    )

    try:

        result = json.loads(
            text
        )

    except json.JSONDecodeError as exc:
        candidates = (
            response_data.get("candidates", [])
            if isinstance(response_data, dict)
            else []
        )
        candidate = candidates[0] if isinstance(candidates, list) and candidates else {}
        finish_reason = (
            str(candidate.get("finishReason", "")).strip()
            if isinstance(candidate, dict)
            else ""
        )
        usage = (
            response_data.get("usageMetadata", {})
            if isinstance(response_data, dict)
            else {}
        )
        total_tokens = (
            usage.get("totalTokenCount")
            if isinstance(usage, dict)
            else None
        )
        diagnostic = (
            "Gemini stopped before completing its structured JSON response"
            if finish_reason == "MAX_TOKENS"
            else "Gemini returned malformed structured JSON"
        )
        details = []
        if finish_reason:
            details.append("finish reason=" + finish_reason)
        if total_tokens is not None:
            details.append("total tokens=" + str(total_tokens))
        details.append("response characters=" + str(len(text)))
        raise RuntimeError(
            diagnostic + " (" + ", ".join(details) + "). "
            "Retry the analysis; no trade result was accepted."
        ) from exc

    if not isinstance(
        result,
        dict,
    ):

        raise RuntimeError(
            "Gemini returned an invalid analysis object."
        )

    # Do not trust the selected instrument echoed by the model. Independently
    # validate the chart-identity fields before accepting any trade signal.
    selected_instrument = _clean_string(instrument).upper()

    def _symbol_key(value):
        # Broker chart labels commonly replace underscores in app IDs with
        # spaces, dots, or hyphens. Compare identity, not presentation.
        return "".join(
            character
            for character in _clean_string(value).upper()
            if character.isalnum()
        )

    selected_symbol_key = _symbol_key(selected_instrument)
    if not selected_symbol_key:
        raise RuntimeError(
            "The selected instrument identifier is empty or invalid. "
            "Please select the instrument again."
        )

    supplied_optional = {
        str(value).strip().upper()
        for value in (additional_timeframes or [])
        if str(value).strip()
    }
    detected_fields = [
        ("4H", "detected_4h_instrument", True),
        ("15M", "detected_15m_instrument", True),
        ("1D", "detected_1d_instrument", "1D" in supplied_optional),
        ("1H", "detected_1h_instrument", "1H" in supplied_optional),
        ("5M", "detected_5m_instrument", "5M" in supplied_optional),
        ("1M", "detected_1m_instrument", "1M" in supplied_optional),
    ]
    mismatches = []
    unreadable = []

    for timeframe, field_name, required_chart in detected_fields:
        detected = _clean_string(result.get(field_name)).upper()
        # Ignore optional timeframes that were not uploaded. If one was
        # uploaded, NONE/blank is a verification failure, not a pass.
        if not required_chart:
            continue
        if detected in {"", "NONE", "NOT PROVIDED", "N/A", "UNREADABLE", "UNKNOWN", "UNCLEAR"}:
            unreadable.append(timeframe)
            continue

        detected_symbol_key = _symbol_key(detected)
        # Broker suffixes such as EURUSDm or EURUSDpro are acceptable only
        # when the complete selected ticker is the leading symbol. Normalize
        # both sides first, so separator differences cannot cause false fails.
        if (
            detected_symbol_key.startswith(selected_symbol_key)
            and len(detected_symbol_key) <= len(selected_symbol_key) + 5
        ):
            detected_symbol_key = selected_symbol_key
        if detected_symbol_key != selected_symbol_key:
            mismatches.append((timeframe, detected))

    if unreadable:
        labels = ", ".join(unreadable) if unreadable else "one or more charts"
        raise RuntimeError(
            "Cannot verify chart instrument: the ticker on the "
            + labels
            + " chart could not be read clearly. Please upload a clearer screenshot "
              "with the symbol visible. No analysis was generated."
        )

    # The model's status flag is advisory only. The normalized server-side
    # comparison above is authoritative: a false MISMATCH caused only by
    # punctuation or separators must not block a chart whose ticker matches.
    if mismatches:
        details = "; ".join(
            timeframe + " chart shows " + detected
            for timeframe, detected in mismatches
        )
        raise RuntimeError(
            "Instrument mismatch: you selected "
            + selected_instrument
            + ", but the uploaded "
            + details
            + ". Select the correct instrument or upload matching charts. "
              "No analysis was generated."
        )

    trade_focus = _clean_string(trade_focus or "DAY TRADE").upper()
    if trade_focus not in ALLOWED_FOCUSES:
        trade_focus = "DAY TRADE"

    chart_quality_status = _clean_string(result.get("chart_quality_status")).upper()
    if chart_quality_status not in {"CLEAR", "LIMITED", "UNUSABLE"}:
        chart_quality_status = "UNUSABLE"
    chart_quality_issues = _clean_string_list(result.get("chart_quality_issues"))
    chart_patterns = _clean_string_list(result.get("chart_patterns"))
    crt_analysis = _clean_string(result.get("crt_analysis"))
    trade_horizon = _clean_string(result.get("trade_horizon")).upper()
    if trade_horizon not in ALLOWED_FOCUSES or trade_horizon != trade_focus:
        trade_horizon = trade_focus

    # Duration must come from the model's analysis of this setup. Do not
    # replace it with a canned duration based only on SCALP / DAY TRADE / SWING.
    duration = _clean_string(result.get("duration"))
    if not duration:
        raise RuntimeError(
            "The AI did not return a setup-specific holding-duration estimate. "
            "Please retry the analysis; no default duration will be substituted."
        )

    signal = _clean_string(result.get("signal")).upper()
    if signal not in {"BUY", "SELL", "NO TRADE"}:
        signal = "NO TRADE"

    setup_status = _clean_string(result.get("setup_status")).upper()
    allowed_statuses = {"READY", "WAITING", "LATE ENTRY", "INVALID", "NO_SETUP"}
    if setup_status not in allowed_statuses:
        setup_status = "NO_SETUP"

    order_type = _clean_string(result.get("order_type")).upper()
    allowed_order_types = {"MARKET", "LIMIT", "STOP", "WAIT", "NONE"}
    if order_type not in allowed_order_types:
        order_type = "NONE"

    warnings = _clean_string_list(result.get("warnings"))
    def _safe_price(value):
        try:
            number = float(value)
            return number if math.isfinite(number) and number > 0 else 0.0
        except (TypeError, ValueError):
            return 0.0

    observed_current_price = _safe_price(result.get("observed_current_price"))
    entry_price = _safe_price(result.get("entry_price"))
    stop_price = _safe_price(result.get("stop_price"))
    tp1_price = _safe_price(result.get("take_profit_1_price"))
    tp2_price = _safe_price(result.get("take_profit_2_price"))

    def _display_price_value(_value, exact_price):
        # Price fields are machine-readable MT5 values, never prose. A number
        # from the AI's exact numeric field always takes precedence over its
        # explanatory sentence; if no exact number exists, show a blank.
        return format(exact_price, ".10g") if exact_price > 0 else ""

    if chart_quality_status == "UNUSABLE":
        details = "; ".join(chart_quality_issues) or "The required screenshot(s) are not clear enough to read candles and price levels reliably."
        warning = (
            "SCREENSHOT QUALITY FAILED — NO TRADE: " + details
            + " Retake and upload the full chart with the symbol, timeframe, price scale and recent candles visible; avoid blur, cropping and obstructing panels."
        )
        if warning not in warnings:
            warnings.append(warning)
        signal = "NO TRADE"
        setup_status = "INVALID"
        order_type = "NONE"
        result["explanation"] = (
            "No trade was generated because the required chart screenshot quality is insufficient. "
            + details
            + " Please retake the affected screenshot with the full chart, symbol, timeframe, price scale and recent candles clearly visible."
        )
        result["data_analysis"] = "Screenshot quality check failed. No price levels were inferred."
    elif chart_quality_status == "LIMITED":
        warning = (
            "SCREENSHOT QUALITY LIMITED: " 
            + ("; ".join(chart_quality_issues) if chart_quality_issues else "Some chart details are not fully readable.")
            + " Treat this analysis as provisional. Do not place a market order; verify all levels on a clear live chart."
        )
        if warning not in warnings:
            warnings.append(warning)
        if signal in {"BUY", "SELL"} and setup_status == "READY":
            setup_status = "WAITING"
            order_type = "WAIT"

    # Reconcile contradictory model fields before collapsing the result to NO TRADE.
    # Some Gemini responses describe a complete, directional plan in their exact
    # numeric fields but incorrectly label setup_status=NO_SETUP (or signal=NO TRADE).
    # Recover only when the numeric geometry itself unambiguously proves BUY/SELL,
    # TP1 is at least 1.50R, TP2 is beyond TP1, and the required charts are CLEAR.
    # The recovered idea is WAITING only; the independent market validator still
    # decides whether it can survive live-price, trend, ATR and structure checks.
    if setup_status in {"INVALID", "NO_SETUP"} and chart_quality_status == "CLEAR":
        if None not in (entry_price, stop_price, tp1_price, tp2_price):
            risk = abs(entry_price - stop_price)
            reward = abs(tp1_price - entry_price)
            buy_geometry = (
                stop_price < entry_price < tp1_price < tp2_price
            )
            sell_geometry = (
                tp2_price < tp1_price < entry_price < stop_price
            )
            exact_direction = (
                "BUY" if buy_geometry else "SELL" if sell_geometry else ""
            )
            if (
                exact_direction
                and risk > 0
                and reward / risk >= 1.50
                and duration
                and duration.upper() not in {
                    "N/A", "N/A — NO VALID TRADE SETUP",
                    "NOT RELIABLY ESTIMABLE FROM THE AVAILABLE CHART EVIDENCE",
                }
            ):
                signal = exact_direction
                setup_status = "WAITING"
                order_type = "WAIT"
                recovery_note = (
                    "DECISION CONSISTENCY RECOVERY — the AI returned a complete "
                    "directional price plan but marked it NO_SETUP/INVALID. Exact "
                    "price geometry and TP1 reward-to-risk were internally valid, "
                    "so the plan is retained as WAITING for independent market "
                    "validation. This is not an executable order."
                )
                if recovery_note not in warnings:
                    warnings.append(recovery_note)

    # Keep an explicitly identified directional read separate from order
    # readiness. Gemini can correctly describe a BUY/SELL setup in trade_idea
    # while returning NO_SETUP/NO TRADE because it cannot defend every exact
    # price field. That is a directional WAITING result, not proof that no
    # direction exists. Never manufacture entry, SL or targets in this path.
    if setup_status in {"INVALID", "NO_SETUP"} and chart_quality_status != "UNUSABLE":
        idea_text = _clean_string(result.get("trade_idea")).strip()
        idea_upper = idea_text.upper()
        idea_direction = (
            "BUY" if idea_upper.startswith(("BUY ", "BUY:", "BUY—", "BUY-"))
            else "SELL" if idea_upper.startswith(("SELL ", "SELL:", "SELL—", "SELL-"))
            else ""
        )
        directional_read = signal if signal in {"BUY", "SELL"} else idea_direction
        no_exact_price_plan = all(value <= 0 for value in (
            entry_price, stop_price, tp1_price, tp2_price
        ))
        if directional_read and no_exact_price_plan:
            signal = directional_read
            setup_status = "WAITING"
            order_type = "WAIT"
            # Incomplete or internally inconsistent price geometry is not an
            # executable plan. Preserve the side only and leave every level blank.
            entry_price = stop_price = tp1_price = tp2_price = 0.0
            result["entry"] = ""
            result["stop_loss"] = ""
            result["take_profit_1"] = ""
            result["take_profit_2"] = ""
            result["risk_reward"] = ""
            directional_note = (
                "DIRECTIONAL SETUP RETAINED — the chart analysis identifies a "
                + directional_read
                + " bias, but the exact price plan did not pass completeness checks. "
                "This is WAITING, not an order. Entry, stop-loss and targets are "
                "withheld rather than guessed; confirm exact levels on the live chart."
            )
            if directional_note not in warnings:
                warnings.append(directional_note)

    if setup_status in {"INVALID", "NO_SETUP"}:
        order_type = "NONE"
        signal = "NO TRADE"
    elif setup_status == "READY":
        if order_type != "MARKET":
            if order_type in {"LIMIT", "STOP"}:
                setup_status = "WAITING"
            else:
                setup_status = "WAITING"
                order_type = "WAIT"
    elif setup_status == "WAITING":
        if order_type not in {"LIMIT", "STOP"}:
            order_type = "WAIT"
    elif setup_status == "LATE ENTRY":
        if order_type == "MARKET":
            order_type = "WAIT"
        if order_type not in {"LIMIT", "STOP"}:
            signal = "NO TRADE"
            setup_status = "NO_SETUP"
            order_type = "NONE"
            late_warning = (
                "LATE ENTRY — NO SECOND-CHANCE ORDER: the original entry opportunity has passed "
                "and no structurally justified pending entry is available. Do not chase price; wait for a new setup."
            )
        else:
            late_warning = (
                "LATE ENTRY — PENDING ONLY: the original entry opportunity has passed. "
                "This is a separate second-chance pending order, not a market entry. "
                "Do not place it unless its level, stop and target still match the live chart."
            )
        if late_warning not in warnings:
            warnings.append(late_warning)

    pending_order_requested = order_type in {"LIMIT", "STOP"}
    pending_fields_ready = bool(
        _clean_string(result.get("entry"))
        and _clean_string(result.get("stop_loss"))
        and _clean_string(result.get("take_profit_1"))
        and observed_current_price > 0
        and entry_price > 0
        and stop_price > 0
        and tp1_price > 0
    )
    if order_type in {"LIMIT", "STOP"} and observed_current_price > 0 and entry_price > 0:
        entry_already_crossed = (
            (signal == "BUY" and order_type == "LIMIT" and observed_current_price <= entry_price)
            or (signal == "SELL" and order_type == "LIMIT" and observed_current_price >= entry_price)
            or (signal == "BUY" and order_type == "STOP" and observed_current_price >= entry_price)
            or (signal == "SELL" and order_type == "STOP" and observed_current_price <= entry_price)
        )
        if entry_already_crossed:
            signal = "NO TRADE"
            setup_status = "NO_SETUP"
            order_type = "NONE"
            result["entry"] = ""
            result["stop_loss"] = ""
            result["take_profit_1"] = ""
            result["take_profit_2"] = ""
            result["risk_reward"] = ""
            entry_price = stop_price = tp1_price = tp2_price = 0.0
            crossed_warning = (
                "PENDING ENTRY ALREADY CROSSED — NO NEW ORDER: the latest visible chart price "
                "has already reached or crossed the proposed entry trigger. Do not place this "
                "old level or chase price; wait for a separate, structurally confirmed setup."
            )
            if crossed_warning not in warnings:
                warnings.append(crossed_warning)
    if signal in {"BUY", "SELL"} and setup_status == "READY" and order_type == "MARKET" and observed_current_price <= 0:
        setup_status = "WAITING"
        order_type = "WAIT"
        warnings.append(
            "MARKET ENTRY WITHHELD: the latest visible market price could not be verified from the screenshot."
        )
    if pending_order_requested and not pending_fields_ready:
        order_type = "WAIT"
        if setup_status == "LATE ENTRY":
            signal = "NO TRADE"
            setup_status = "NO_SETUP"
            order_type = "NONE"
        missing_level_warning = (
            "PENDING ORDER WITHHELD: a readable latest price and complete exact entry, stop-loss "
            "and TP1 values were not all supplied. The displayed levels have been cleared; do not place an order."
        )
        if missing_level_warning not in warnings:
            warnings.append(missing_level_warning)
        if observed_current_price <= 0 or entry_price <= 0 or stop_price <= 0 or tp1_price <= 0:
            result["entry"] = ""
            result["stop_loss"] = ""
            result["take_profit_1"] = ""
            result["take_profit_2"] = ""
            result["risk_reward"] = ""
            entry_price = stop_price = tp1_price = tp2_price = 0.0

    if order_type in {"LIMIT", "STOP"}:
        pending_warning = (
            "PENDING ORDER: this order is not active until triggered. Recheck the live price, "
            "entry, stop and targets before placement; cancel it if the stated invalidation condition occurs."
        )
        if pending_warning not in warnings:
            warnings.append(pending_warning)

    # A directional label is not an executable setup when the model itself
    # says NO TRADE. Keep the status and order fields consistent for every UI.
    if signal == "NO TRADE":
        if setup_status not in {"INVALID", "NO_SETUP"}:
            setup_status = "NO_SETUP"
        order_type = "NONE"

    confidence = min(85, max(0, _safe_int(result.get("confidence", 0))))
    evidence_note = (
        "EVIDENCE SCORE ONLY — this number is not a measured win rate or probability of profit. "
        "No audited broker-outcome sample currently supports a 95% success claim."
    )
    if evidence_note not in warnings:
        warnings.append(evidence_note)
    if chart_quality_status == "UNUSABLE":
        confidence = 0
    elif chart_quality_status == "LIMITED":
        confidence = min(confidence, 60)

    result = {

        "signal":
            signal,

        "setup_status":
            setup_status,

        "order_type":
            order_type,

        "confidence":
            max(
                0,
                min(
                    100,
                    confidence,
                ),
            ),

        "instrument":
            _clean_string(
                instrument
            ).upper(),

        "chart_quality_status":
            chart_quality_status,

        "chart_patterns":
            chart_patterns,

        "crt_analysis":
            crt_analysis,

        "trade_horizon":
            trade_horizon,

        "trend":
            _clean_string(
                result.get(
                    "trend"
                )
            ),

        "trade_idea":
            (
                (trade_horizon + " TRADE — ")
                if trade_horizon == "SWING"
                and not _clean_string(result.get("trade_idea")).upper().startswith("SWING")
                else ""
            ) + _clean_string(result.get("trade_idea")),

        "higher_timeframe_context":
            _clean_string(
                result.get(
                    "higher_timeframe_context"
                )
            ),

        "lower_timeframe_confirmation":
            _clean_string(
                result.get(
                    "lower_timeframe_confirmation"
                )
            ),

        "observed_current_price": observed_current_price,
        "entry_price": entry_price,
        "stop_price": stop_price,
        "take_profit_1_price": tp1_price,
        "take_profit_2_price": tp2_price,

        "entry":
            _display_price_value(result.get("entry"), entry_price),

        "stop_loss":
            _display_price_value(result.get("stop_loss"), stop_price),

        "take_profit_1":
            _display_price_value(result.get("take_profit_1"), tp1_price),

        "take_profit_2":
            _display_price_value(result.get("take_profit_2"), tp2_price),

        "risk_reward":
            (
                "1:" + format(abs(tp1_price - entry_price) / abs(entry_price - stop_price), ".2f").rstrip("0").rstrip(".")
                if entry_price > 0 and stop_price > 0 and tp1_price > 0 and entry_price != stop_price
                else ""
            ),

        # Preserve the holding-time estimate generated by the AI above.
        "duration": duration,

        "data_analysis":
            "\n".join(
                item for item in [
                    ("Chart patterns: " + "; ".join(chart_patterns)) if chart_patterns else "Chart patterns: no reliable classical pattern confirmed",
                    ("Candle Range Theory (CRT): " + crt_analysis) if crt_analysis else "",
                    "Trade horizon: " + trade_horizon,
                    ("Screenshot quality: " + chart_quality_status + (("; " + "; ".join(chart_quality_issues)) if chart_quality_issues else "")),
                    _clean_string(result.get("data_analysis")),
                ] if item
            ),

        "explanation":
            _clean_string(
                result.get(
                    "explanation"
                )
            ),

        "contributing_methods":
            list(dict.fromkeys(
                _clean_string_list(result.get("contributing_methods"))
                + chart_patterns
                + (["Candle Range Theory (CRT)"] if crt_analysis and "not used" not in crt_analysis.lower() else [])
            )),

        "weak_methods":
            _clean_string_list(
                result.get(
                    "weak_methods"
                )
            ),

        "conflicting_methods":
            _clean_string_list(
                result.get(
                    "conflicting_methods"
                )
            ),

        "news_fundamental_risk":
            _clean_string(
                result.get(
                    "news_fundamental_risk"
                )
            ),

        "warnings":
            warnings,
    }

    # For NO TRADE, price fields remain empty.
    if signal == "NO TRADE":

        result["entry"] = ""
        result["stop_loss"] = ""
        result["take_profit_1"] = ""
        result["take_profit_2"] = ""
        result["risk_reward"] = ""
        result["entry_price"] = 0.0
        result["stop_price"] = 0.0
        result["take_profit_1_price"] = 0.0
        result["take_profit_2_price"] = 0.0

    return result
