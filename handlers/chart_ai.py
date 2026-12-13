"""Premium LM AI analysis for the currently selected live chart. No order execution."""
import json, math, re, os, datetime as dt, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from analysis_common import GEMINI_API_BASE, GEMINI_MODEL, GEMINI_FALLBACK_MODELS, api_key, json_response
from api.user_security import extract_bearer_token, verify_access_token, is_owner_user
from handlers.subscription_access import has_active_subscription
from handlers.market_candles import _candles as fetch_provider_candles, INTERVALS as MARKET_INTERVALS
from service_cache import read_shared_cache, write_shared_cache, claim_shared_cache_refresh, release_shared_cache_refresh, claim_provider_credits

MAX_BODY=180000
MAX_CANDLES=180
ALLOWED_TIMEFRAMES={"1min","5min","15min","30min","1h","4h","1day"}
ALLOWED_DRAWINGS={"horizontal_line","trendline","rectangle","text","arrow"}

def _read_body(handler):
    length=int(handler.headers.get("Content-Length","0") or "0")
    if length<=0 or length>MAX_BODY: raise ValueError("Chart AI request is empty or too large.")
    payload=json.loads(handler.rfile.read(length).decode("utf-8"))
    if not isinstance(payload,dict): raise ValueError("Chart AI request must be an object.")
    return payload

def _num(value,label):
    try: n=float(value)
    except (TypeError,ValueError) as exc: raise ValueError("Invalid "+label+".") from exc
    if not math.isfinite(n): raise ValueError("Invalid "+label+".")
    return n

def _validate(payload):
    symbol=str(payload.get("symbol") or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9._-]{3,20}",symbol): raise ValueError("Select a valid chart instrument.")
    timeframe=str(payload.get("timeframe") or "").strip().lower()
    if timeframe not in ALLOWED_TIMEFRAMES: raise ValueError("Select a supported chart timeframe.")
    raw=payload.get("candles")
    if not isinstance(raw,list) or len(raw)<20 or len(raw)>MAX_CANDLES:
        raise ValueError("At least 20 and no more than 180 candles are required.")
    candles=[]; previous=""
    for item in raw:
        if not isinstance(item,dict): raise ValueError("Invalid candle data.")
        stamp=str(item.get("time") or "").strip()
        if not stamp or len(stamp)>48 or (previous and stamp<previous): raise ValueError("Candle timestamps must be present and ordered.")
        previous=stamp
        o=_num(item.get("open"),"open price"); h=_num(item.get("high"),"high price")
        l=_num(item.get("low"),"low price"); c=_num(item.get("close"),"close price")
        if min(o,h,l,c)<=0 or h<max(o,c,l) or l>min(o,c,h): raise ValueError("Candle OHLC values are inconsistent.")
        candles.append({"time":stamp,"open":o,"high":h,"low":l,"close":c})
    question=str(payload.get("question") or "Analyse this chart and explain the most likely scenarios.").strip()
    if len(question)>1200: raise ValueError("The chart-analysis question is too long.")
    raw_drawings=payload.get("drawings") or []
    if not isinstance(raw_drawings,list) or len(raw_drawings)>80: raise ValueError("Invalid chart drawings.")
    drawings=[]
    for d in raw_drawings:
        if not isinstance(d,dict): continue
        kind=str(d.get("type") or "").lower()
        if kind in ALLOWED_DRAWINGS:
            drawings.append({"type":kind,"label":str(d.get("label") or "")[:80],
                             "price":d.get("price"),"anchors":d.get("anchors") if isinstance(d.get("anchors"),list) else []})
    return symbol,timeframe,candles,question,drawings

def _current_market_candles(symbol, timeframe):
    """Use the same provider/cache as LM Chart and refuse stale AI inputs."""
    interval = MARKET_INTERVALS.get(timeframe)
    if not interval:
        raise ValueError("This chart timeframe is not available from the current market-data provider.")
    cache_key = "market_candles_" + symbol + "_" + interval
    cached = read_shared_cache(cache_key)
    cache_payload = cached.get("payload") if isinstance(cached, dict) else None
    cache_stamp = str(cached.get("updated_at") or "") if isinstance(cached, dict) else ""

    def age_seconds(stamp):
        try:
            parsed = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return (dt.datetime.now(dt.timezone.utc) - parsed).total_seconds()
        except Exception:
            return 10**9

    age = age_seconds(cache_stamp)
    if isinstance(cache_payload, dict) and age <= 55:
        return cache_payload, cache_stamp
    if not claim_shared_cache_refresh(cache_key, lock_seconds=25):
        if isinstance(cache_payload, dict) and age <= 55:
            return cache_payload, cache_stamp
        raise RuntimeError("Market candles are refreshing. Retry the LM AI analysis shortly.")
    try:
        credits = claim_provider_credits(1, credit_limit=8, window_seconds=60)
        if credits < 1:
            release_shared_cache_refresh(cache_key)
            if isinstance(cache_payload, dict) and age <= 90:
                return cache_payload, cache_stamp
            raise RuntimeError("The shared market-data refresh allowance is temporarily used. Retry shortly.")
        result = fetch_provider_candles(symbol, interval, os.environ.get("TWELVE_DATA_API_KEY", "").strip())
        write_shared_cache(cache_key, result)
        return result, str(result.get("updated_at") or "")
    except Exception:
        release_shared_cache_refresh(cache_key)
        raise


def _ask_gemini(prompt):
    key=api_key(); models=[]
    for model in (GEMINI_MODEL,)+tuple(GEMINI_FALLBACK_MODELS):
        if model and model not in models: models.append(model)
    payload={"contents":[{"role":"user","parts":[{"text":prompt}]}],
             "generationConfig":{"temperature":0.15,"responseMimeType":"application/json"}}
    data=json.dumps(payload,separators=(",",":"),ensure_ascii=False).encode("utf-8")
    last=""
    for model in models:
        req=urllib.request.Request(GEMINI_API_BASE+urllib.parse.quote(model,safe="")+":generateContent",data=data,
            headers={"x-goog-api-key":key,"Content-Type":"application/json","Accept":"application/json"},method="POST")
        try:
            with urllib.request.urlopen(req,timeout=16) as response:
                response_data=json.loads(response.read().decode("utf-8","replace"))
            parts=(((response_data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
            text="\n".join(str(p.get("text") or "") for p in parts if isinstance(p,dict)).strip()
            text=re.sub(r"^\s*\x60{3}(?:json)?\s*|\s*\x60{3}\s*$","",text,flags=re.I)
            result=json.loads(text)
            if not isinstance(result,dict): raise RuntimeError("The AI returned an invalid analysis.")
            return result,model
        except urllib.error.HTTPError as exc:
            last="Gemini returned HTTP {}.".format(exc.code)
            if exc.code not in (429,500,502,503,504): break
        except (urllib.error.URLError,TimeoutError) as exc: last="Gemini network timeout: "+str(exc)[:120]
        except (json.JSONDecodeError,RuntimeError) as exc: last=str(exc)[:180]; break
    raise RuntimeError(last or "LM AI could not complete the chart analysis.")

def _clean_result(raw):
    bias=str(raw.get("bias") or "NEUTRAL").upper()
    if bias not in {"BULLISH","BEARISH","NEUTRAL"}: bias="NEUTRAL"
    signal=str(raw.get("signal") or "WAIT").upper()
    if signal not in {"BUY","SELL","WAIT"}: signal="WAIT"
    try: confidence=max(0,min(100,int(raw.get("confidence",0))))
    except (TypeError,ValueError): confidence=0
    levels=raw.get("levels") if isinstance(raw.get("levels"),dict) else {}
    def price(k):
        try:
            value=float(levels.get(k))
            return value if math.isfinite(value) and value>0 else None
        except (TypeError,ValueError): return None
    entry=price("entry"); stop=price("stop_loss")
    targets=[]
    for v in (levels.get("targets") if isinstance(levels.get("targets"),list) else [])[:3]:
        try:
            n=float(v)
            if math.isfinite(n) and n>0: targets.append(n)
        except (TypeError,ValueError): pass
    if signal in {"BUY","SELL"} and not (entry and stop and targets): signal="WAIT"
    annotations=[]
    for d in (raw.get("annotations") if isinstance(raw.get("annotations"),list) else [])[:30]:
        if not isinstance(d,dict): continue
        kind=str(d.get("type") or "").lower()
        if kind not in ALLOWED_DRAWINGS: continue
        item={"type":kind,"label":str(d.get("label") or "")[:80]}
        try:
            if d.get("price") not in (None,""):
                p=float(d["price"])
                if not math.isfinite(p) or p<=0: continue
                item["price"]=p
            if isinstance(d.get("anchors"),list):
                anchors=[]
                for a in d["anchors"][:2]:
                    if not isinstance(a,dict): continue
                    p=float(a.get("price",0)); t=str(a.get("time") or "")
                    if not math.isfinite(p) or p<=0 or not t: continue
                    anchors.append({"price":p,"time":t[:48]})
                item["anchors"]=anchors
            if kind=="horizontal_line" and "price" not in item: continue
            if kind in {"trendline","rectangle"} and len(item.get("anchors",[]))!=2: continue
            annotations.append(item)
        except (TypeError,ValueError): continue
    reasoning=raw.get("reasoning") if isinstance(raw.get("reasoning"),list) else []
    return {"bias":bias,"signal":signal,"confidence":confidence,
            "summary":str(raw.get("summary") or "No sufficiently clear setup was identified.")[:1200],
            "reasoning":[str(x)[:500] for x in reasoning[:8]],
            "levels":{"entry":entry,"stop_loss":stop,"targets":targets},
            "annotations":annotations,
            "warning":str(raw.get("warning") or "This is scenario analysis, not a guarantee.")[:500]}

class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self): json_response(self,204,{})
    def do_GET(self): json_response(self,405,{"error":"Method not allowed."})
    def do_POST(self):
        try:
            user=verify_access_token(extract_bearer_token(self)); user_id=str(user.get("id") or "").strip()
            if not user_id: json_response(self,401,{"error":"Sign in to use LM AI."}); return
            if not is_owner_user(user) and not has_active_subscription(user_id):
                json_response(self,403,{"error":"LM AI chart analysis requires an active LM Analyzer subscription. Open View Plans to unlock it.","code":"subscription_required"}); return
            symbol,timeframe,client_candles,question,drawings=_validate(_read_body(self))
            market_payload, market_updated_at = _current_market_candles(symbol, timeframe)
            candles = market_payload.get("candles") if isinstance(market_payload, dict) else None
            if not isinstance(candles, list) or len(candles) < 20:
                raise RuntimeError("The market-data provider did not return enough current candles for a reliable analysis.")
            # Client OHLC is validated for request integrity, but the provider/cache response is authoritative.
            prompt=("You are LM AI, a cautious chart analysis assistant. Analyse only supplied OHLC and drawings. "
                "Do not claim hidden order flow, actual order-book liquidity, news or certain future movement. "
                "Distinguish bias from confirmed entry. Return WAIT unless entry, invalidation stop and at least one justified target exist. "
                "Never invent missing prices. Return JSON only with bias (BULLISH/BEARISH/NEUTRAL), signal (BUY/SELL/WAIT), confidence (0-100), "
                "summary, reasoning (array), levels {entry:number|null, stop_loss:number|null, targets:number[]}, annotations (array). "
                "Allowed annotations: horizontal_line {price,label}, trendline {anchors:[{time,price},{time,price}],label}, "
                "rectangle {anchors:[{time,price},{time,price}],label}, text and arrow with anchors. Never send orders.\n"
                "Question: "+question+"\nInstrument: "+symbol+"\nTimeframe: "+timeframe+"\nDrawings: "
                +json.dumps(drawings,separators=(",",":"))+"\nOHLC oldest-to-newest: "+json.dumps(candles,separators=(",",":")))
            raw,model=_ask_gemini(prompt); result=_clean_result(raw)
            json_response(self,200,{"symbol":symbol,"timeframe":timeframe,"model":model,
                "market_data_provider":"Twelve Data","market_data_updated_at":market_updated_at,
                "server_time":datetime.now(timezone.utc).isoformat(),"analysis":result})
        except ValueError as exc: json_response(self,400,{"error":str(exc)})
        except RuntimeError as exc: json_response(self,503,{"error":str(exc)[:220]})
        except Exception as exc:
            print("chart_ai error:",type(exc).__name__,str(exc)[:160])
            json_response(self,500,{"error":"LM AI chart analysis is temporarily unavailable."})
    def log_message(self,*_args): return
