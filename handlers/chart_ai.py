"""Premium LM AI analysis for the currently selected live chart. No order execution."""
import base64, binascii, json, math, re, os, datetime as dt, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from analysis_common import GEMINI_API_BASE, GEMINI_MODEL, GEMINI_FALLBACK_MODELS, api_key, json_response
from api.user_security import extract_bearer_token, verify_access_token, is_owner_user
from handlers.subscription_access import has_lm_analyzer_access
from handlers.market_candles import _candles as fetch_provider_candles, INTERVALS as MARKET_INTERVALS
from service_cache import read_shared_cache, write_shared_cache, claim_shared_cache_refresh, release_shared_cache_refresh, claim_provider_credits

MAX_BODY=2400000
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
    conversation_context=str(payload.get("conversation_context") or "").strip()
    if len(conversation_context)>6000: conversation_context=conversation_context[-6000:]
    image_data_url=str(payload.get("image_data_url") or "").strip()
    image=None
    if image_data_url:
        match=re.fullmatch(r"data:image/(jpeg|jpg|png|webp);base64,([A-Za-z0-9+/=]+)",image_data_url)
        if not match: raise ValueError("Attach a valid JPEG, PNG or WebP chart image.")
        mime_suffix=match.group(1).lower()
        encoded=match.group(2)
        try:
            decoded=base64.b64decode(encoded,validate=True)
        except (binascii.Error,ValueError):
            raise ValueError("The attached chart image is not valid base64 data.")
        if not decoded or len(decoded)>1500000: raise ValueError("The attached chart image must be 1.5 MB or smaller.")
        valid_signature=(
            (mime_suffix in {"jpeg","jpg"} and decoded.startswith(b"\\xff\\xd8\\xff")) or
            (mime_suffix=="png" and decoded.startswith(b"\\x89PNG\\r\\n\\x1a\\n")) or
            (mime_suffix=="webp" and len(decoded)>=12 and decoded[:4]==b"RIFF" and decoded[8:12]==b"WEBP")
        )
        if not valid_signature: raise ValueError("The attached file does not match its image format.")
        image={"mime_type":"image/jpeg" if mime_suffix in {"jpeg","jpg"} else "image/"+mime_suffix,"data":encoded}
    return symbol,timeframe,candles,question,drawings,image,conversation_context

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


def _ask_gemini(prompt,image=None):
    key=api_key(); models=[]
    for model in (GEMINI_MODEL,)+tuple(GEMINI_FALLBACK_MODELS):
        if model and model not in models: models.append(model)
    parts=[{"text":prompt}]
    if isinstance(image,dict) and image.get("data") and image.get("mime_type"):
        parts.append({"inlineData":{"mimeType":image["mime_type"],"data":image["data"]}})
    payload={"contents":[{"role":"user","parts":parts}],
             "generationConfig":{"temperature":0.15,"responseMimeType":"application/json"}}
    data=json.dumps(payload,separators=(",",":"),ensure_ascii=False).encode("utf-8")
    last=""
    for model in models:
        req=urllib.request.Request(GEMINI_API_BASE+urllib.parse.quote(model,safe="")+":generateContent",data=data,
            headers={"x-goog-api-key":key,"Content-Type":"application/json","Accept":"application/json"},method="POST")
        try:
            with urllib.request.urlopen(req,timeout=28 if image else 16) as response:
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

def _clean_result(raw,allowed_times=None):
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
    for d in (raw.get("annotations") if isinstance(raw.get("annotations"),list) else [])[:40]:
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
                    if allowed_times is not None and t not in allowed_times: continue
                    anchors.append({"price":p,"time":t[:48]})
                item["anchors"]=anchors
            if d.get("color_hex") is not None:
                color=str(d.get("color_hex") or "")
                if re.fullmatch(r"#[0-9A-Fa-f]{6}",color): item["color_hex"]=color.upper()
            if kind=="horizontal_line" and "price" not in item: continue
            if kind in {"trendline","rectangle"} and len(item.get("anchors",[]))!=2: continue
            if kind in {"text","arrow"} and len(item.get("anchors",[]))<1: continue
            annotations.append(item)
        except (TypeError,ValueError): continue
    reasoning=raw.get("reasoning") if isinstance(raw.get("reasoning"),list) else []
    indicator=None
    candidate=raw.get("indicator")
    if isinstance(candidate,dict):
        name=str(candidate.get("name") or "").strip()[:80]
        description=str(candidate.get("description") or "").strip()[:600]
        rules=candidate.get("rules") if isinstance(candidate.get("rules"),list) else []
        clean_rules=[str(rule).strip()[:180] for rule in rules[:8] if str(rule).strip()]
        if name and description:
            indicator={"name":name,"description":description,"rules":clean_rules}
    return {"bias":bias,"signal":signal,"confidence":confidence,
            "summary":str(raw.get("summary") or "No sufficiently clear setup was identified.")[:1200],
            "reasoning":[str(x)[:500] for x in reasoning[:8]],
            "levels":{"entry":entry,"stop_loss":stop,"targets":targets},
            "annotations":annotations,
            "indicator":indicator,
            "warning":str(raw.get("warning") or "This is scenario analysis, not a guarantee.")[:500]}

class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self): json_response(self,204,{})
    def do_GET(self): json_response(self,405,{"error":"Method not allowed."})
    def do_POST(self):
        try:
            user=verify_access_token(extract_bearer_token(self)); user_id=str(user.get("id") or "").strip()
            if not user_id: json_response(self,401,{"error":"Sign in to use LM AI."}); return
            if not is_owner_user(user) and not has_lm_analyzer_access(user_id):
                json_response(self,403,{"error":"Your LM Analyzer trial has expired. View plans to use LM AI.","code":"subscription_required"}); return
            symbol,timeframe,client_candles,question,drawings,image,conversation_context=_validate(_read_body(self))
            market_payload, market_updated_at = _current_market_candles(symbol, timeframe)
            candles = market_payload.get("candles") if isinstance(market_payload, dict) else None
            if not isinstance(candles, list) or len(candles) < 20:
                raise RuntimeError("The market-data provider did not return enough current candles for a reliable analysis.")
            # Client OHLC is validated for request integrity, but the provider/cache response is authoritative.
            indicator_request=bool(re.search(r"\\b(build|create|make|write|generate|indicator|overlay|script)\\b",question,re.I))
            prompt=("You are LM AI inside the LM Analyzer chart workspace. You are a chart analyst and native chart-indicator builder. "
                "Use the supplied OHLC as the only authority for actual prices and times. The attached screenshot, if present, is a visual reference for the requested setup or indicator; "
                "do not copy unverified screenshot prices into the live chart. Do not claim hidden order flow, order-book liquidity, news or certain future movement. "
                "Distinguish directional bias from a confirmed entry. Return WAIT unless entry, invalidation stop and at least one justified target exist. Never invent prices. "
                "If the user asks to build/create/write an indicator, return an indicator object with a concise name, description and up to 8 plain-language rules. "
                "Create native chart overlays as annotations, not executable code. These overlays are bounded drawing instructions that the app renders on the chart. "
                "Allowed annotations: horizontal_line {price,label,color_hex}, trendline {anchors:[{time,price},{time,price}],label,color_hex}, "
                "rectangle {anchors:[{time,price},{time,price}],label,color_hex}, text and arrow with anchors. "
                "For every anchor time, copy an exact timestamp from the supplied OHLC list. Never make up a timestamp. "
                "For boxes, choose price bounds grounded in OHLC. If a requested session window or pattern is not represented by the loaded candles, say so and do not fabricate the overlay. "
                "Return JSON only with bias, signal, confidence, summary, reasoning, levels, annotations and indicator (null when no indicator was requested; otherwise {name,description,rules}). "
                "Never send orders, execute code, or claim that an indicator is installed until the user applies the overlays.\n"
                "Indicator requested: "+str(indicator_request)+"\n"
                "Question: "+question+"\nConversation so far: "+conversation_context+"\n"
                "Instrument: "+symbol+"\nTimeframe: "+timeframe+"\nChart candle timestamps are UTC; respect any explicit session timezone in the user's request. "
                "Existing drawings: "+json.dumps(drawings,separators=(",",":"))+"\nOHLC oldest-to-newest: "+json.dumps(candles,separators=(",",":")))
            raw,model=_ask_gemini(prompt,image)
            result=_clean_result(raw,{str(c.get("time") or "") for c in candles})
            json_response(self,200,{"symbol":symbol,"timeframe":timeframe,"model":model,
                "market_data_provider":"Twelve Data","market_data_updated_at":market_updated_at,
                "server_time":datetime.now(timezone.utc).isoformat(),"analysis":result})
        except ValueError as exc: json_response(self,400,{"error":str(exc)})
        except RuntimeError as exc: json_response(self,503,{"error":str(exc)[:220]})
        except Exception as exc:
            print("chart_ai error:",type(exc).__name__,str(exc)[:160])
            json_response(self,500,{"error":"LM AI chart analysis is temporarily unavailable."})
    def log_message(self,*_args): return
