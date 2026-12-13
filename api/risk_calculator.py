"""Authenticated AI-assisted, read-only position-size estimate for LM Analyzer.

This endpoint does not connect to a brokerage account and never places orders.
The response is an estimate based on common retail contract assumptions; broker
symbol specifications and account-currency conversions can materially change it.
"""
import json
import math
import urllib.error
import urllib.request
import time
from http.server import BaseHTTPRequestHandler

from analysis_common import GEMINI_API_BASE, GEMINI_MODEL, GEMINI_FALLBACK_MODELS, api_key, json_response, validate_instrument
from api.user_security import extract_bearer_token, verify_access_token

MAX_REQUEST_BYTES = 16 * 1024
MAX_ACCOUNT_EQUITY = 1_000_000_000_000.0
MIN_RISK_PERCENT = 0.1
MAX_RISK_PERCENT = 2.0
MAX_TIMEOUT_SECONDS = 45


class RequestValidationError(ValueError):
    pass


def _read_json(handler):
    try:
        size = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError) as exc:
        raise RequestValidationError("Invalid request length.") from exc
    if size <= 0:
        raise RequestValidationError("Request body is empty.")
    if size > MAX_REQUEST_BYTES:
        raise RequestValidationError("Risk calculator request is too large.")
    try:
        body = json.loads(handler.rfile.read(size).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RequestValidationError("Request body must be valid JSON.") from exc
    if not isinstance(body, dict):
        raise RequestValidationError("Request body must be a JSON object.")
    return body


def _number(body, field, required=True):
    value = body.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise RequestValidationError("Enter a valid " + field.replace("_", " ") + ".")
        return None
    if isinstance(value, bool):
        raise RequestValidationError("Invalid numeric value for " + field.replace("_", " ") + ".")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise RequestValidationError("Invalid numeric value for " + field.replace("_", " ") + ".") from exc
    if not math.isfinite(result):
        raise RequestValidationError("Invalid numeric value for " + field.replace("_", " ") + ".")
    return result


def _validate_input(body):
    try:
        instrument = validate_instrument(body.get("instrument"))
    except ValueError as exc:
        raise RequestValidationError(str(exc)) from exc

    direction = str(body.get("direction", "")).strip().upper()
    if direction not in ("BUY", "SELL"):
        raise RequestValidationError("Risk sizing is only available for a BUY or SELL result, not NO TRADE.")

    equity = _number(body, "account_equity")
    if equity <= 0 or equity > MAX_ACCOUNT_EQUITY:
        raise RequestValidationError("Account equity must be greater than zero and within the supported range.")

    currency = str(body.get("account_currency", "USD")).strip().upper()
    if len(currency) != 3 or not currency.isalpha() or not currency.isascii():
        raise RequestValidationError("Account currency must be a three-letter code such as USD or UGX.")

    risk_percent = _number(body, "risk_percent")
    if risk_percent < MIN_RISK_PERCENT or risk_percent > MAX_RISK_PERCENT:
        raise RequestValidationError("Risk per trade must be between 0.1% and 2%.")

    entry = _number(body, "entry")
    stop = _number(body, "stop_loss")
    tp1 = _number(body, "take_profit_1")
    tp2 = _number(body, "take_profit_2", required=False)
    if any(x <= 0 for x in (entry, stop, tp1)) or (tp2 is not None and tp2 <= 0):
        raise RequestValidationError("Entry, stop-loss and take-profit prices must be greater than zero.")
    if entry == stop:
        raise RequestValidationError("Entry and stop-loss cannot be the same price.")
    if direction == "BUY":
        if stop >= entry:
            raise RequestValidationError("For a BUY, stop-loss must be below entry.")
        if tp1 <= entry or (tp2 is not None and tp2 <= entry):
            raise RequestValidationError("For a BUY, take-profit levels must be above entry.")
    else:
        if stop <= entry:
            raise RequestValidationError("For a SELL, stop-loss must be above entry.")
        if tp1 >= entry or (tp2 is not None and tp2 >= entry):
            raise RequestValidationError("For a SELL, take-profit levels must be below entry.")

    risk_cash = equity * (risk_percent / 100.0)
    return {
        "instrument": instrument,
        "direction": direction,
        "account_equity": equity,
        "account_currency": currency,
        "risk_percent": risk_percent,
        "cash_risk_limit": risk_cash,
        "entry": entry,
        "stop_loss": stop,
        "take_profit_1": tp1,
        "take_profit_2": tp2,
    }


def _risk_reward(entry, stop, target):
    if target is None:
        return None
    risk_distance = abs(entry - stop)
    if risk_distance <= 0:
        return None
    return round(abs(target - entry) / risk_distance, 3)


def _json_text_from_gemini(data):
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini did not return a risk estimate. Please try again.")
    content = candidates[0].get("content") or {}
    parts = content.get("parts") or []
    snippets = [part.get("text", "").strip() for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str) and part.get("text", "").strip()]
    if not snippets:
        raise RuntimeError("Gemini returned an empty risk estimate. Please try again.")
    raw = "\n".join(snippets).strip()
    if raw.startswith("```"):
        rows = raw.splitlines()
        if rows:
            rows = rows[1:]
        if rows and rows[-1].strip() == "```":
            rows = rows[:-1]
        raw = "\n".join(rows).strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Gemini returned an unreadable estimate. Please try again.") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("Gemini returned an invalid risk estimate. Please try again.")
    return parsed


def _ask_gemini(values):
    """Ask Gemini for the per-standard-lot stop exposure under explicit retail assumptions.

    The model does not choose the final lot size. The server calculates that
    deterministically from the user's cash-risk budget and rounds DOWN to 0.01.
    """
    key = api_key()
    data = values
    prompt = f"""You are LM Analyzer's conservative instrument contract and position-risk estimator.
This calculation is AI-assisted and READ-ONLY. Do not execute a trade and do not claim broker data is available.

Your task is to estimate the CASH LOSS in the user's ACCOUNT CURRENCY if exactly 1.00 standard lot of the stated instrument is opened at entry and stopped at stop-loss. You must estimate the loss from the instrument's standard retail contract economics, not choose the final lot size.

USER INPUTS
- Instrument: {data['instrument']}
- Direction: {data['direction']}
- Account equity: {data['account_equity']:.8f} {data['account_currency']}
- User risk allowance: {data['risk_percent']:.4f}% = {data['cash_risk_limit']:.8f} {data['account_currency']}
- Entry: {data['entry']:.10f}
- Stop loss: {data['stop_loss']:.10f}
- TP1: {data['take_profit_1']:.10f}
- TP2: {('not supplied' if data['take_profit_2'] is None else format(data['take_profit_2'], '.10f'))}
- Stop distance: {abs(data['entry'] - data['stop_loss']):.10f}

CONTRACT ASSUMPTIONS
1. Major/minor Forex pairs: normally 100,000 base-currency units per 1.00 standard lot.
2. XAUUSD: a common retail CFD assumption is 100 troy ounces per 1.00 lot.
3. XAGUSD: a common retail CFD assumption is 5,000 troy ounces per 1.00 lot.
4. BTCUSD/ETHUSD and non-standard symbols: contract units vary widely. Only estimate if you can name a clear, plausible retail contract-unit assumption; otherwise set can_estimate=false.
5. For non-USD account currencies or FX pairs where quote currency differs from account currency, account-currency conversion is required. Use only a reasonable indicative conversion when you can state it. Do not present it as a live quote. If conversion cannot be estimated responsibly, set can_estimate=false.
6. Do not pretend these assumptions are the user's exact broker contract. Broker specifications can differ.

CALCULATION
- Estimate the cash loss for 1.00 lot from entry to stop in the account currency, including any conversion assumption.
- Return that value as cash_loss_for_1_standard_lot.
- The server, not you, will calculate the final volume as:
  floor((cash risk budget / cash_loss_for_1_standard_lot) / 0.01) * 0.01
- Your task is only to estimate the cash loss for 1.00 lot. Do not reject an otherwise valid contract estimate because the user's risk budget is too small for 0.01 lot. The server will calculate a risk-compliant volume when possible. If that volume is below 0.01, the server will show 0.01 only as a clearly labelled MINIMUM-VOLUME REFERENCE and mark it as ABOVE the selected risk budget. It must never be described as risk-compliant in that case.
- The server calculates TP cash estimates from the locked price distances and the same per-lot loss basis. Do not invent separate TP money values.
- Check that the stop-loss side and trade direction are coherent. If not, set can_estimate=false.

Return JSON only:
{{
  "can_estimate": true or false,
  "cash_loss_for_1_standard_lot": positive number or null,
  "contract_assumption": "specific contract units per 1.00 standard lot",
  "currency_conversion_assumption": "conversion used, or not required",
  "explanation": "concise explanation of the contract estimate",
  "warning": "short plain-language warning that this is not a live broker quote"
}}

Be conservative. Do not return a recommended_lot_size. Do not assume the account has an MT5 connection. Do not request or use live MT5 data."""

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.0,
            "maxOutputTokens": 700,
        },
    }
    model_chain = []
    for model in (GEMINI_MODEL,) + tuple(GEMINI_FALLBACK_MODELS):
        if model and model not in model_chain:
            model_chain.append(model)

    deadline = time.monotonic() + 45.0
    failures = []
    for model in model_chain:
        remaining = deadline - time.monotonic()
        if remaining <= 2.0:
            break
        model_url = GEMINI_API_BASE + model + ":generateContent"
        request = urllib.request.Request(
            model_url,
            data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            headers={"x-goog-api-key": key, "Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=min(14.0, remaining - 1.0)) as response:
                response_data = json.loads(response.read().decode("utf-8", errors="replace"))
            if not isinstance(response_data, dict):
                raise RuntimeError("Gemini returned an invalid risk estimate.")
            return _json_text_from_gemini(response_data)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise RuntimeError("The AI service rejected its configuration. Please contact support.") from exc
            if exc.code == 429:
                failures.append("AI request quota reached")
            else:
                failures.append("Gemini model {} returned HTTP {}".format(model, exc.code))
        except (urllib.error.URLError, TimeoutError):
            failures.append("Gemini model {} could not be reached".format(model))
        except (UnicodeDecodeError, json.JSONDecodeError, RuntimeError):
            failures.append("Gemini model {} returned an invalid estimate".format(model))

    if any("quota" in item.lower() for item in failures):
        raise RuntimeError("The AI risk calculator has reached its request limit. Please try again later.")
    raise RuntimeError("The AI risk calculator is temporarily unavailable. Please try again.")



def _build_response(values, ai):
    """Return a risk-compliant lot where possible, otherwise a labelled 0.01 reference.

    A volume below 0.01 cannot normally be sent to a retail broker using a
    0.01 step. Hiding that fact as "no safe lot size" was confusing. We now
    return the assumed 0.01 minimum as a REFERENCE when it exceeds the user's
    target, and expose an explicit flag so the UI never calls it safe.
    """
    ai_can_estimate = ai.get("can_estimate") is True
    try:
        loss_per_lot = float(ai.get("cash_loss_for_1_standard_lot"))
    except (TypeError, ValueError, OverflowError):
        loss_per_lot = float("nan")

    valid_loss = (
        math.isfinite(loss_per_lot)
        and loss_per_lot > 0
        and loss_per_lot <= 1_000_000_000_000
    )
    can_estimate = ai_can_estimate and valid_loss

    minimum_lot = 0.01
    volume_step = 0.01
    lots = None
    estimated_loss = None
    within_risk_budget = False
    if can_estimate:
        raw_lots = values["cash_risk_limit"] / loss_per_lot
        if not math.isfinite(raw_lots) or raw_lots <= 0:
            can_estimate = False
        else:
            risk_compliant_lots = math.floor(raw_lots / volume_step + 1e-10) * volume_step
            # Cap extreme values, keeping the same 0.01 step.
            risk_compliant_lots = min(risk_compliant_lots, 1000.0)
            if risk_compliant_lots >= minimum_lot:
                lots = round(risk_compliant_lots, 2)
            else:
                # Do not hide the minimum tradable-volume reference. It may
                # exceed the requested risk; the response explicitly says so.
                lots = minimum_lot
            estimated_loss = lots * loss_per_lot
            tolerance = max(1e-8, values["cash_risk_limit"] * 1e-8)
            within_risk_budget = estimated_loss <= values["cash_risk_limit"] + tolerance

    if not can_estimate or lots is None or estimated_loss is None or not math.isfinite(estimated_loss) or estimated_loss <= 0:
        can_estimate = False
        lots = None
        estimated_loss = None
        within_risk_budget = False
        lot_value = None
        lot_size_type = "unavailable"
        sizing_status = "no_responsible_estimate"
    else:
        lot_value = f"{lots:.2f}".rstrip("0").rstrip(".")
        lot_size_type = "risk_compliant" if within_risk_budget else "minimum_volume_reference"
        sizing_status = "risk_compliant" if within_risk_budget else "minimum_lot_exceeds_risk"

    rr1 = _risk_reward(values["entry"], values["stop_loss"], values["take_profit_1"])
    rr2 = _risk_reward(values["entry"], values["stop_loss"], values["take_profit_2"])
    estimated_tp1 = estimated_loss * rr1 if estimated_loss is not None and rr1 is not None else None
    estimated_tp2 = estimated_loss * rr2 if estimated_loss is not None and rr2 is not None else None

    contract_assumption = str(ai.get("contract_assumption", "")).strip()[:500]
    conversion_assumption = str(ai.get("currency_conversion_assumption", "")).strip()[:500]
    assumptions = "Contract assumption: " + (contract_assumption or "not supplied by the AI model.")
    if conversion_assumption:
        assumptions += " Currency conversion: " + conversion_assumption
    assumptions += " Assumed minimum volume/step: 0.01 lot; broker rules may differ."

    explanation = str(ai.get("explanation", "")).strip()[:900]
    if can_estimate and not within_risk_budget:
        explanation = (
            "The estimated volume that fits your selected risk is below the assumed 0.01 minimum. "
            "The displayed 0.01 lot is a minimum-volume reference only: its estimated stop-loss exposure is "
            f"{estimated_loss:.4f} {values['account_currency']} versus your "
            f"{values['cash_risk_limit']:.4f} {values['account_currency']} risk budget "
            f"({(estimated_loss / values['account_equity']) * 100.0:.4f}% of equity). "
            "It is NOT within your selected risk. Reduce the stop distance, increase the risk budget only "
            "after considering the risk, or use a broker that supports smaller volume."
        )
    elif can_estimate and not explanation:
        explanation = (
            "The AI estimated the standard-lot stop exposure and the server calculated a volume "
            "that stays within your selected cash-risk budget."
        )
    elif not can_estimate:
        explanation = explanation or (
            "The AI could not establish a responsible standard contract or account-currency estimate. "
            "A 0.01 volume reference cannot be calculated safely without that estimate."
        )

    warning = str(ai.get("warning", "")).strip()[:800] or (
        "This is an AI estimate based on common retail contract assumptions, not live broker data. "
        "Actual contract size, account-currency conversion, spread, commission, swaps, slippage, "
        "gaps and volume rules may differ. Verify your broker's contract specification before placing an order. "
        "LM Analyzer does not execute this trade."
    )
    if can_estimate:
        warning = (
            warning + " The displayed volume assumes a 0.01-lot minimum and step. "
            "If marked MINIMUM-VOLUME REFERENCE, it exceeds the selected risk budget and is not a safe-risk recommendation."
        )[:1000]

    cash_risk = values["cash_risk_limit"]
    return {
        "can_estimate": can_estimate,
        "recommended_lot_size": lot_value,
        "lot_size_type": lot_size_type,
        "sizing_status": sizing_status,
        "within_risk_budget": within_risk_budget,
        "minimum_volume_assumption": minimum_lot,
        "estimated_cash_loss_at_stop": round(estimated_loss, 4) if estimated_loss is not None else None,
        "estimated_profit_at_tp1": round(estimated_tp1, 4) if estimated_tp1 is not None else None,
        "estimated_profit_at_tp2": round(estimated_tp2, 4) if estimated_tp2 is not None else None,
        "estimated_cash_loss_for_1_standard_lot": round(loss_per_lot, 6) if valid_loss else None,
        "account_equity": round(values["account_equity"], 4),
        "account_currency": values["account_currency"],
        "risk_percent": values["risk_percent"],
        "cash_risk_limit": round(cash_risk, 4),
        "actual_estimated_risk_percent": round((estimated_loss / values["account_equity"]) * 100.0, 4) if estimated_loss is not None else None,
        "risk_reward_tp1": rr1,
        "risk_reward_tp2": rr2,
        "volume_step_assumption": volume_step,
        "explanation": explanation,
        "assumptions": assumptions,
        "warning": warning,
        "mode": "ai_estimate_only",
    }

class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        json_response(self, 204, {})

    def do_GET(self):
        json_response(self, 200, {"status": "LM Analyzer risk calculator online", "mode": "estimate_only"})

    def do_POST(self):
        try:
            access_token = extract_bearer_token(self)
            user = verify_access_token(access_token)
            if not isinstance(user, dict) or not str(user.get("id", "")).strip():
                raise RequestValidationError("Please sign in again before using Risk Calculator.")
            from api.user_security import is_owner_user
            from handlers.subscription_access import has_lm_analyzer_access
            if not is_owner_user(user) and not has_lm_analyzer_access(str(user.get("id"))):
                json_response(self, 403, {"error": "Your LM Analyzer trial has expired. View plans to use Risk Calculator.", "code": "subscription_required"})
                return
            body = _read_json(self)
            values = _validate_input(body)
            ai = _ask_gemini(values)
            response = _build_response(values, ai)
            json_response(self, 200, response)
        except RequestValidationError as exc:
            json_response(self, 400, {"error": str(exc)})
        except ValueError as exc:
            json_response(self, 401, {"error": str(exc) or "Your session is invalid. Please sign in again."})
        except RuntimeError as exc:
            json_response(self, 502, {"error": str(exc) or "AI risk calculator is temporarily unavailable."})
        except Exception:
            json_response(self, 500, {"error": "The AI risk calculator is temporarily unavailable. Please try again."})


def handler_entrypoint(request, context=None):
    return handler
