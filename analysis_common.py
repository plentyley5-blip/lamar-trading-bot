import base64
import json
import os
import random
import urllib.error
import urllib.request
import time


# ============================================================
# GEMINI CONFIGURATION
# ============================================================

GEMINI_MODEL = "gemini-3.5-flash-lite"

GEMINI_GENERATE_URL = (
    "https://generativelanguage.googleapis.com/v1beta/"
    "models/gemini-3.5-flash-lite:generateContent"
)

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
horizon in the trade idea and duration.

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

For WAITING, use LIMIT or STOP when the chart supports a precise pending
order; otherwise use WAIT. For LATE ENTRY, the original entry has already
passed. Offer a fresh second-chance LIMIT/STOP only if a distinct pullback or
continuation trigger is supported by current visible structure. Label it as
a NEW pending entry, clearly state that the original opportunity was missed,
and never suggest a market entry. If no valid second-chance level exists,
use WAIT and explicitly say no pending order is justified. Do not invent a
new entry merely to keep the signal actionable.

READY is allowed only when the latest visible price is still inside the
valid entry area and confirmation is complete. If current price or the
pending level cannot be read, do not claim READY and do not fabricate a
numeric entry. Compare all pending levels with the latest visible price.

For every pending order, state the order type, exact entry/zone, stop,
targets, trigger condition, and cancellation/invalidation condition. Warn
that a pending order is not active until triggered and that price must be
checked again before placement.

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
- Place the stop just beyond that level with a small, defensible buffer.
  Estimate the buffer from the nearby candle range and instrument volatility;
  do not add a large arbitrary buffer.
- As a guide, aim for an entry-to-stop distance around 0.5 to 1.0 times the
  typical recent 15M candle range when the visible structure permits it.
  This is a guide, not a fixed pip limit or a reason to put the stop inside
  the invalidation level.
- Do not use a distant 4H swing as the scalp stop merely because it is visible.
  Use a 4H level for the stop only when it directly defines the actual setup
  invalidation.

For DAY TRADE:

- Base the stop on the nearest meaningful execution/invalidation structure
  on 15M, respecting a 4H level only when that level directly invalidates
  the idea.

For SWING:

- Base the stop on the nearest meaningful 4H structural invalidation level,
  with only a modest buffer beyond it.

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
stop loss, and targets.

==================================================
NO TRADE
==================================================

Use NO TRADE when:

- directional evidence is genuinely unclear
- bullish and bearish evidence are materially balanced
- the setup is too weak
- the chart quality prevents reliable analysis
- important information is missing
- the proposed idea is materially invalidated

Do NOT use NO TRADE merely because one method is weak.

==================================================
NEWS
==================================================

Do not invent current news.

Only discuss news or fundamentals that are visible or reliably supplied.

If current news cannot be verified, say so.

==================================================
CONFIDENCE
==================================================

Confidence is confidence in the quality of the chart analysis.

It is NOT:

- guaranteed win rate
- guaranteed probability of profit
- guarantee of success

==================================================
TRADE-SETUP CONTINUITY — HIGHEST PRIORITY
==================================================

Every analysis request may include PRIOR LM TRADE SETUP CONTEXT. This is
the user's existing recommendation history for this instrument. It is not
proof that an order was placed or filled at the broker.

When PRIOR SETUP CONTEXT exists, you MUST review it before proposing anything
new. Do not treat a repeat screenshot as permission to create another trade.

- If PRIOR SETUP CONTEXT status is RECONCILIATION_REQUIRED, the user has not yet
  confirmed that recommendations created before lifecycle tracking are clear
  from MT5. Choose UNCERTAIN, return WAIT / NO TRADE, and do not generate
  Entry, Stop Loss, Take Profit or any pending order. The server blocks a new
  setup until the user confirms MT5 is clear for this instrument.
- If the prior setup is PENDING and its entry has not been reached and its
  structural invalidation has not occurred, choose MAINTAIN_EXISTING. Keep
  its original direction, entry, stop and targets. Do not move the limit
  closer to its stop and do not issue a second order.
- If the prior setup is TRIGGERED or otherwise marked as an open/active
  recommendation, do not issue a new entry or reverse the direction merely
  because a new screenshot looks different. Review only the existing trade's
  structure and risk. If the prior thesis is still valid, maintain it.
- If the prior pending order has become invalid or the market has clearly
  crossed its stop/invalidation boundary, choose CANCEL_EXISTING or report
  STOP_TOUCHED. Do not immediately create another order at or near the old
  stop. A fresh setup requires a materially new structure and a distinct
  entry area.
- Respect the server-supplied expires_at for a pending LIMIT/STOP. If that
  time has passed without a verified entry touch, the pending idea has expired:
  choose CANCEL_EXISTING, do not extend the old order, and do not chase price.
  The user must confirm the old order is cancelled or was never placed.
- Review every visible M15 candle after last_chart_bar_time, not only the
  newest candle, for entry, stop and target touches. If a pending entry was
  never touched but TP1/TP2 was already reached, the order is missed and must
  be cancelled; do not keep waiting for a stale retrace or re-enter near the
  target. If entry and stop/target are touched within the same candle and the
  sequence cannot be proven, return UNCERTAIN and require the user to check MT5.
- If the new chart contradicts the prior direction but does not clearly prove
  the prior setup invalid, choose UNCERTAIN and keep the prior setup protected.
  Never flip BUY to SELL or SELL to BUY just because the model sees a new
  pattern in the same upload.
- If the previous entry or stop may have been touched but the visible candles
  do not prove the order of events, return UNCERTAIN. Do not claim a broker
  fill, stop execution, or position closure from a screenshot.
- A setup that has reached TP1 is still an active trade-management situation.
  Do not treat TP1 as permission to issue a fresh opposite or duplicate order.
- For a new setup, the prior setup must be terminal/cancelled/stopped or
  clearly invalidated, and the new entry must be structurally distinct from
  the prior entry/stop zone. Never recycle the previous trade at its stop.

You MUST report:
- setup_review_action: NEW_SETUP, MAINTAIN_EXISTING, CANCEL_EXISTING, or UNCERTAIN.
- observed_previous_setup_event: NONE, ENTRY_TOUCHED, STOP_TOUCHED, TP1_TOUCHED,
  TP2_TOUCHED, INVALIDATED, or UNCERTAIN.
- observed_current_price: exact latest visible price marker, or empty if unreadable.
- observed_latest_15m_high and observed_latest_15m_low: high/low of the latest
  visible 15-minute candle, or empty if unreadable.
- observed_latest_15m_time: the latest visible 15-minute candle timestamp
  including its date when the chart shows it; otherwise empty.

Do not invent current prices or candle timestamps. If these values cannot
be read, say so and choose UNCERTAIN when a prior setup exists. The server
uses these observations to reconcile the stored setup; your self-reported
action alone cannot override the previous setup state.

==================================================
OUTPUT
==================================================

SETUP STATUS AND EXECUTION SAFETY

setup_status MUST be one of: READY, WAITING, LATE ENTRY, INVALID, NO_SETUP.
order_type MUST be one of: MARKET, LIMIT, STOP, WAIT, NONE.

READY: the latest visible price is inside the valid entry area and confirmation is complete; use MARKET only when that is genuinely true.
WAITING: the setup is valid but its pullback/retest/breakout confirmation has not occurred; use LIMIT or STOP only when a defensible pending level exists, otherwise WAIT.
LATE ENTRY: price has already moved away from the original entry. Never use MARKET. A fresh LIMIT/STOP is allowed only when a separate, structurally justified second-chance entry exists. Otherwise use WAIT and state that no order should be placed.
INVALID: the setup has been structurally invalidated.
NO_SETUP: no coherent setup can be justified from the supplied charts.

For WAITING, a LIMIT/STOP order must include a defensible entry, stop and at least TP1; a mere touch of a zone is not automatically LATE ENTRY when a valid retest/confirmation is still pending. For LATE ENTRY, if no valid second-chance pending level exists, use WAIT and clearly warn that the original entry has passed. For INVALID and NO_SETUP, order_type MUST be NONE and signal MUST be NO TRADE. Do not place or suggest an order from unreadable prices or poor-quality charts.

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
        "setup_review_action": {
            "type": "string",
            "enum": ["NEW_SETUP", "MAINTAIN_EXISTING", "CANCEL_EXISTING", "UNCERTAIN"],
        },
        "observed_previous_setup_event": {
            "type": "string",
            "enum": ["NONE", "ENTRY_TOUCHED", "STOP_TOUCHED", "TP1_TOUCHED", "TP2_TOUCHED", "INVALIDATED", "UNCERTAIN"],
        },
        "observed_current_price": {"type": "string"},
        "observed_latest_15m_high": {"type": "string"},
        "observed_latest_15m_low": {"type": "string"},
        "observed_latest_15m_time": {"type": "string"},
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
        "setup_review_action",
        "observed_previous_setup_event",
        "observed_current_price",
        "observed_latest_15m_high",
        "observed_latest_15m_low",
        "observed_latest_15m_time",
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
    previous_setup=None,
):
    """
    Compatibility function name.

    Despite the old name, this no longer uses a background
    Interactions/Agent request.

    It uses the standard Gemini generateContent API directly.
    """

    key = api_key()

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
        "selected instrument.\n"
        "If any chart differs, set chart_instrument_status=MISMATCH and do not "
        "analyse the trade. If any supplied chart ticker is unclear, set "
        "chart_instrument_status=UNREADABLE and do not analyse the trade.\n"
        "Return only the ticker code in each detected_*_instrument field; "
        "use NONE only when that optional timeframe image was not supplied.\n"
        "First rate image quality as CLEAR, LIMITED, or UNUSABLE and explain any issue. "
        "Never generate prices or a trade from unreadable candles/price digits.\n\n"
        "Analyze the supplied trading charts only after all symbols match and the required images pass quality review.\n\n"
        f"Selected instrument: {instrument}\n"
        f"Trade focus: {trade_focus}\n\n"
        "PRIOR SETUP CONTEXT (server-stored, user/instrument-specific):\n"
        + json.dumps(previous_setup if isinstance(previous_setup, dict) else {"status": "NONE"}, ensure_ascii=False, separators=(",", ":"))
        + "\n\n"
        "IMAGE 1 = required 4H chart.\n"
        "IMAGE 2 = required 15M chart.\n"
        "Optional chart screenshots, when supplied, are separately labelled by timeframe.\n\n"
        "For SCALP, make the 15M chart the primary execution "
        "timeframe and use the 4H chart as context.\n"
        "For DAY TRADE, combine 4H context with 15M confirmation.\n"
        "For SWING, make the 4H chart the primary structural timeframe and provide a multi-session holding horizon, not a scalp.\n"
        "Identify confirmed/developing classical chart patterns and use Candle Range Theory only when a clear higher-timeframe range sweep and close-back-inside are visible.\n"
        "For WAITING or LATE ENTRY, provide a justified pending LIMIT/STOP when possible; never chase a missed market entry.\n\n"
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

            "thinkingConfig": {
                "thinkingLevel":
                    "medium",
            },

            "maxOutputTokens":
                3200,
        },
    }

    body = json.dumps(
        payload,
        separators=(",", ":"),
    ).encode("utf-8")

    request = urllib.request.Request(

        GEMINI_GENERATE_URL,

        data=body,

        headers={
            "x-goog-api-key":
                key,

            "Content-Type":
                "application/json",

            "Accept":
                "application/json",
        },

        method="POST",
    )

    # Keep the complete Gemini retry sequence inside the Vercel router's
    # 60-second execution window. A slow provider call must not strand the job
    # in "processing" after the platform terminates the function.
    max_attempts = 3
    request_budget_seconds = 42.0
    deadline = time.monotonic() + request_budget_seconds
    last_error = None

    for attempt in range(max_attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 1.0:
            break

        request_timeout = min(28.0, remaining)

        try:
            with urllib.request.urlopen(
                request,
                timeout=request_timeout,
            ) as response:
                raw = response.read().decode("utf-8")
                data = json.loads(raw)

                if not isinstance(data, dict):
                    raise RuntimeError(
                        "Gemini returned an invalid response."
                    )

                return data

        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:
                pass

            message = _gemini_error_message(raw)
            last_error = exc
            transient = exc.code in {408, 425, 429} or 500 <= exc.code <= 599

            # Respect Google's Retry-After header when it is a short numeric
            # delay; otherwise use exponential backoff with jitter.
            if transient and attempt < max_attempts - 1:
                retry_after = None
                try:
                    retry_after = float(exc.headers.get("Retry-After", ""))
                except (TypeError, ValueError, AttributeError):
                    pass

                backoff = min(6.0, 1.5 * (2 ** attempt))
                delay = min(8.0, retry_after) if retry_after is not None and retry_after >= 0 else backoff + random.uniform(0.0, 0.5)
                if time.monotonic() + delay + 1.0 < deadline:
                    time.sleep(delay)
                    continue

            if exc.code == 400:
                raise RuntimeError(
                    "Gemini rejected the request: "
                    + (message or "invalid request")
                ) from exc

            if exc.code in {401, 403}:
                raise RuntimeError(
                    "The Gemini API key was rejected: "
                    + (message or "access denied")
                ) from exc

            if exc.code == 404:
                raise RuntimeError(
                    "The Gemini model was not found: "
                    + (message or GEMINI_MODEL)
                ) from exc

            if exc.code == 429:
                raise RuntimeError(
                    "Gemini quota or rate limit reached: "
                    + (message or "quota exceeded")
                ) from exc

            if 500 <= exc.code <= 599 or exc.code in {408, 425}:
                detail = message or "upstream service error"
                raise RuntimeError(
                    "Gemini is temporarily unavailable after "
                    f"{attempt + 1} attempt(s) (HTTP {exc.code}): {detail}"
                ) from exc

            raise RuntimeError(
                "Gemini request failed: "
                + (message or "unknown error")
            ) from exc

        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            if attempt < max_attempts - 1:
                backoff = min(6.0, 1.5 * (2 ** attempt)) + random.uniform(0.0, 0.5)
                if time.monotonic() + backoff + 1.0 < deadline:
                    time.sleep(backoff)
                    continue
            raise RuntimeError(
                "Gemini could not be reached within the analysis time limit: "
                + str(getattr(exc, "reason", exc))[:240]
            ) from exc

        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "Gemini returned invalid JSON."
            ) from exc

    if isinstance(last_error, urllib.error.HTTPError):
        message = _gemini_error_message(getattr(last_error, "headers", None))
        raise RuntimeError(
            "Gemini is temporarily unavailable after "
            f"{max_attempts} attempts (HTTP {last_error.code})."
        ) from last_error

    raise RuntimeError(
        "Gemini could not complete the request within the analysis time limit."
    ) from last_error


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

        raise RuntimeError(
            "Gemini returned invalid analysis JSON."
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
    check_status = _clean_string(result.get("chart_instrument_status")).upper()
    if check_status not in {"MATCH", "MISMATCH", "UNREADABLE"}:
        check_status = "UNREADABLE"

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

        compact = "".join(character for character in detected if character.isalnum())
        # Broker suffixes such as EURUSDm or EURUSDpro are acceptable only
        # when the complete selected ticker is the leading symbol.
        if compact.startswith(selected_instrument) and len(compact) <= len(selected_instrument) + 5:
            compact = selected_instrument
        if compact != selected_instrument:
            mismatches.append((timeframe, detected))

    if check_status == "UNREADABLE" or unreadable:
        labels = ", ".join(unreadable) if unreadable else "one or more charts"
        raise RuntimeError(
            "Cannot verify chart instrument: the ticker on the "
            + labels
            + " chart could not be read clearly. Please upload a clearer screenshot "
              "with the symbol visible. No analysis was generated."
        )

    if check_status == "MISMATCH" or mismatches:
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
        raise RuntimeError(
            "Instrument mismatch: Gemini detected that at least one uploaded "
            "chart does not match the selected "
            + selected_instrument
            + ". Please check the 4H, 15M, and optional chart uploads. "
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

    pending_fields_ready = bool(
        _clean_string(result.get("entry"))
        and _clean_string(result.get("stop_loss"))
        and _clean_string(result.get("take_profit_1"))
    )
    if order_type in {"LIMIT", "STOP"} and not pending_fields_ready:
        order_type = "WAIT"
        if setup_status == "LATE ENTRY":
            signal = "NO TRADE"
            setup_status = "NO_SETUP"
            order_type = "NONE"
        missing_level_warning = (
            "PENDING ORDER WITHHELD: a defensible entry, stop-loss and TP1 were not all supplied. "
            "Do not place an order from incomplete levels."
        )
        if missing_level_warning not in warnings:
            warnings.append(missing_level_warning)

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

    setup_review_action = _clean_string(result.get("setup_review_action")).upper()
    if setup_review_action not in {"NEW_SETUP", "MAINTAIN_EXISTING", "CANCEL_EXISTING", "UNCERTAIN"}:
        setup_review_action = "UNCERTAIN"
    observed_previous_setup_event = _clean_string(result.get("observed_previous_setup_event")).upper()
    if observed_previous_setup_event not in {"NONE", "ENTRY_TOUCHED", "STOP_TOUCHED", "TP1_TOUCHED", "TP2_TOUCHED", "INVALIDATED", "UNCERTAIN"}:
        observed_previous_setup_event = "UNCERTAIN"
    observed_current_price = _clean_string(result.get("observed_current_price"))
    observed_latest_15m_high = _clean_string(result.get("observed_latest_15m_high"))
    observed_latest_15m_low = _clean_string(result.get("observed_latest_15m_low"))
    observed_latest_15m_time = _clean_string(result.get("observed_latest_15m_time"))

    confidence = _safe_int(result.get("confidence", 0))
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

        "setup_review_action":
            setup_review_action,

        "observed_previous_setup_event":
            observed_previous_setup_event,

        "observed_current_price":
            observed_current_price,

        "observed_latest_15m_high":
            observed_latest_15m_high,

        "observed_latest_15m_low":
            observed_latest_15m_low,

        "observed_latest_15m_time":
            observed_latest_15m_time,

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

        "entry":
            _clean_string(
                result.get(
                    "entry"
                )
            ),

        "stop_loss":
            _clean_string(
                result.get(
                    "stop_loss"
                )
            ),

        "take_profit_1":
            _clean_string(
                result.get(
                    "take_profit_1"
                )
            ),

        "take_profit_2":
            _clean_string(
                result.get(
                    "take_profit_2"
                )
            ),

        "risk_reward":
            _clean_string(
                result.get(
                    "risk_reward"
                )
            ),

        "duration":
            (
                "Multi-session swing horizon: typically multiple days and potentially weeks; hold only while the 4H structural thesis and invalidation remain intact."
                if trade_horizon == "SWING"
                else _clean_string(result.get("duration"))
            ),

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

    return result
