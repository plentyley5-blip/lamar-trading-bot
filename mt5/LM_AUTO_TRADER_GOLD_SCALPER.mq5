//+------------------------------------------------------------------+
//| LM AUTO TRADER - AUTONOMOUS GOLD SCALPER                          |
//| Continuous Gold market intelligence + active position manager.   |
//|                                                                  |
//| Uses the existing authenticated LM MT5 link and Start/Stop state. |
//| Orders have an emergency broker-side SL; normal exits are dynamic |
//| (reversal, profit lock, basket target), with no fixed take-profit. |
//+------------------------------------------------------------------+
#property strict
#property version   "1.10"
#property description "Autonomous XAUUSD scalper with rapid reversal and dynamic profit management."

#include <Trade/Trade.mqh>

input string InpApiBase = "https://lamar-trading-bot.vercel.app/api/mt5_trader";
input string InpOneTimeLinkCode = "";
input string InpGoldSymbol = "";                 // Blank = attached XAUUSD chart symbol.
input bool   InpEnableAutoTrading = true;        // Server Start Bot control is still required.
input bool   InpAllowLiveTrading = true;         // Server-side live authorization is also required.
input double InpMinimumBalance = 5.00;           // In account currency; broker margin rules still apply.
input double InpRiskPercent = 0.25;
input double InpMaxDailyLossPercent = 2.0;
input double InpMaximumLot = 0.03;
input int    InpMaxOpenPositions = 3;
input int    InpMaxTradesPerDay = 80;
input int    InpMaxSpreadPoints = 120;
input int    InpMaximumSlippagePoints = 25;
input int    InpDecisionIntervalMs = 500;
input int    InpReentryCooldownSeconds = 2;
input double InpMinProfitToClose = 0.00;         // Net account-currency profit, after booked entry commission.
input double InpTrailArmProfit = 0.20;
input double InpTrailGivebackPercent = 40.0;
input double InpBasketTargetMoney = 2.00;        // Session target in account currency.
input double InpEmergencyStopATR = 3.0;          // Emergency stop only; no fixed TP is placed.
input double InpMinimumEntrySpacingATR = 0.35;
input int    InpMinEntryScore = 68;
input int    InpMinReversalScore = 64;
input int    InpMinScoreAdvantage = 10;
input ulong  InpMagicNumber = 26112701;

#define LM_API_TIMEOUT_MS 4000
#define LM_TIMER_SECONDS 1
#define LM_RISK_BUFFER 0.85

CTrade g_trade;
string g_device_token = "";
string g_state_file = "";
string g_symbol = "";
bool g_server_active = false;
bool g_server_live_enabled = false;
bool g_session_target_hit = false;
bool g_daily_loss_hit = false;
datetime g_session_start = 0;
datetime g_day_start = 0;
datetime g_last_snapshot = 0;
datetime g_last_server_poll = 0;
datetime g_last_deal_sync = 0;
datetime g_last_deal_time = 0;
ulong g_last_deal_ticket = 0;
uint g_last_decision_ms = 0;
uint g_last_entry_ms = 0;
uint g_last_exit_ms = 0;
double g_prev_bid = 0.0;
double g_tick_delta = 0.0;

int g_ema_fast_m1 = INVALID_HANDLE;
int g_ema_slow_m1 = INVALID_HANDLE;
int g_ema_fast_m5 = INVALID_HANDLE;
int g_ema_slow_m5 = INVALID_HANDLE;
int g_rsi_m1 = INVALID_HANDLE;
int g_macd_m1 = INVALID_HANDLE;
int g_atr_m1 = INVALID_HANDLE;
int g_momentum_m1 = INVALID_HANDLE;

ulong g_peak_tickets[];
double g_peak_profits[];

string JsonEscape(string value)
{
   StringReplace(value, "\\", "\\\\");
   StringReplace(value, "\"", "\\\"");
   StringReplace(value, "\r", " ");
   StringReplace(value, "\n", " ");
   return value;
}

string GetJsonString(const string source, const string key)
{
   string marker = "\"" + key + "\"";
   int p = StringFind(source, marker);
   if(p < 0) return "";
   p = StringFind(source, ":", p + StringLen(marker));
   if(p < 0) return "";
   p++;
   while(p < StringLen(source))
   {
      ushort c = StringGetCharacter(source, p);
      if(c != ' ' && c != '\t' && c != '\r' && c != '\n') break;
      p++;
   }
   if(p >= StringLen(source) || StringGetCharacter(source, p) != '"') return "";
   p++;
   int end = p;
   while(end < StringLen(source))
   {
      ushort c = StringGetCharacter(source, end);
      if(c == '"' && (end == p || StringGetCharacter(source, end - 1) != '\\')) break;
      end++;
   }
   if(end >= StringLen(source)) return "";
   return StringSubstr(source, p, end - p);
}

int HttpRequest(const string method, const string path, const string body,
                const string bearer, string &response)
{
   string url = InpApiBase + path;
   string headers = "Content-Type: application/json\r\n";
   if(bearer != "") headers += "Authorization: Bearer " + bearer + "\r\n";
   headers += "X-LM-Account-Login: " + IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN)) + "\r\n";
   headers += "X-LM-Broker-Server: " + AccountInfoString(ACCOUNT_SERVER) + "\r\n";

   char request_data[];
   ArrayResize(request_data, 0);
   if(body != "")
   {
      int copied = StringToCharArray(body, request_data, 0, WHOLE_ARRAY, CP_UTF8);
      if(copied > 0) ArrayResize(request_data, copied - 1);
   }
   char result_data[];
   string result_headers = "";
   ResetLastError();
   int status = WebRequest(method, url, headers, LM_API_TIMEOUT_MS,
                           request_data, result_data, result_headers);
   if(status == -1)
   {
      Print("LM AUTO TRADER: WebRequest error ", GetLastError(),
            ". Allow https://lamar-trading-bot.vercel.app in MT5 WebRequest settings.");
      response = "";
      return -1;
   }
   response = CharArrayToString(result_data, 0, -1, CP_UTF8);
   return status;
}

string AccountModeText()
{
   ENUM_ACCOUNT_TRADE_MODE mode = (ENUM_ACCOUNT_TRADE_MODE)AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(mode == ACCOUNT_TRADE_MODE_REAL) return "real";
   if(mode == ACCOUNT_TRADE_MODE_CONTEST) return "contest";
   return "demo";
}

double AccountMoneyMultiplier()
{
   string currency = AccountInfoString(ACCOUNT_CURRENCY);
   StringToUpper(currency);
   // Exness-style cent accounts quote USD cents as USC.
   if(currency == "USC") return 100.0;
   return 1.0;
}

double MoneyUnits(const double usd_value)
{
   return usd_value * AccountMoneyMultiplier();
}

double MinimumBalanceRequired()
{
   return MoneyUnits(InpMinimumBalance);
}

string MakeStateFileName()
{
   string server = AccountInfoString(ACCOUNT_SERVER);
   StringReplace(server, " ", "_");
   StringReplace(server, "/", "_");
   StringReplace(server, "\\", "_");
   StringReplace(server, ":", "_");
   return StringFormat("LM_AUTO_TRADER_%I64d_%s.dat",
                       AccountInfoInteger(ACCOUNT_LOGIN), server);
}

void LoadState()
{
   g_state_file = MakeStateFileName();
   int handle = FileOpen(g_state_file, FILE_READ | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE) return;
   if(!FileIsEnding(handle)) g_device_token = FileReadString(handle);
   if(!FileIsEnding(handle)) g_last_deal_time = (datetime)StringToInteger(FileReadString(handle));
   if(!FileIsEnding(handle)) g_last_deal_ticket = (ulong)StringToInteger(FileReadString(handle));
   FileClose(handle);
}

void SaveState()
{
   int handle = FileOpen(g_state_file, FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE) return;
   FileWriteString(handle, g_device_token + "\r\n");
   FileWriteString(handle, IntegerToString((long)g_last_deal_time) + "\r\n");
   FileWriteString(handle, IntegerToString((long)g_last_deal_ticket) + "\r\n");
   FileClose(handle);
}

bool LinkTerminal()
{
   if(StringLen(InpOneTimeLinkCode) < 40)
   {
      Print("LM AUTO TRADER: Enter a fresh one-time link code from the signed-in LM Analyzer account.");
      return false;
   }
   string body = StringFormat(
      "{\"action\":\"link\",\"link_code\":\"%s\",\"account_login\":%I64d,\"broker_server\":\"%s\",\"account_mode\":\"%s\"}",
      JsonEscape(InpOneTimeLinkCode), AccountInfoInteger(ACCOUNT_LOGIN),
      JsonEscape(AccountInfoString(ACCOUNT_SERVER)), AccountModeText());
   string response;
   int status = HttpRequest("POST", "", body, "", response);
   if(status != 200)
   {
      Print("LM AUTO TRADER: Link failed. HTTP ", status, " ", response);
      return false;
   }
   g_device_token = GetJsonString(response, "device_token");
   if(StringLen(g_device_token) < 40) return false;
   SaveState();
   Print("LM AUTO TRADER: MT5 account linked. Start Bot in LM Analyzer to authorize a session.");
   return true;
}

string ResolveGoldSymbol()
{
   string candidate = InpGoldSymbol;
   if(candidate == "") candidate = _Symbol;
   string upper = candidate;
   StringToUpper(upper);
   if(StringFind(upper, "XAUUSD") == 0 && SymbolSelect(candidate, true)) return candidate;

   if(SymbolSelect("XAUUSD", true)) return "XAUUSD";
   string found = "";
   int total = SymbolsTotal(false);
   for(int i = 0; i < total; i++)
   {
      string name = SymbolName(i, false);
      string normalized = name;
      StringToUpper(normalized);
      if(StringFind(normalized, "XAUUSD") != 0) continue;
      if(found != "") return ""; // Ambiguous broker aliases: require explicit chart symbol.
      found = name;
   }
   if(found != "" && SymbolSelect(found, true)) return found;
   return "";
}

bool ReadBuffer(const int handle, const int buffer, const int shift, double &value)
{
   if(handle == INVALID_HANDLE) return false;
   double data[];
   ArrayResize(data, 1);
   if(CopyBuffer(handle, buffer, shift, 1, data) != 1) return false;
   value = data[0];
   return MathIsValidNumber(value);
}

bool CreateIndicators()
{
   g_ema_fast_m1 = iMA(g_symbol, PERIOD_M1, 8, 0, MODE_EMA, PRICE_CLOSE);
   g_ema_slow_m1 = iMA(g_symbol, PERIOD_M1, 21, 0, MODE_EMA, PRICE_CLOSE);
   g_ema_fast_m5 = iMA(g_symbol, PERIOD_M5, 8, 0, MODE_EMA, PRICE_CLOSE);
   g_ema_slow_m5 = iMA(g_symbol, PERIOD_M5, 21, 0, MODE_EMA, PRICE_CLOSE);
   g_rsi_m1 = iRSI(g_symbol, PERIOD_M1, 7, PRICE_CLOSE);
   g_macd_m1 = iMACD(g_symbol, PERIOD_M1, 8, 21, 5, PRICE_CLOSE);
   g_atr_m1 = iATR(g_symbol, PERIOD_M1, 14);
   g_momentum_m1 = iMomentum(g_symbol, PERIOD_M1, 5, PRICE_CLOSE);
   return g_ema_fast_m1 != INVALID_HANDLE && g_ema_slow_m1 != INVALID_HANDLE &&
          g_ema_fast_m5 != INVALID_HANDLE && g_ema_slow_m5 != INVALID_HANDLE &&
          g_rsi_m1 != INVALID_HANDLE && g_macd_m1 != INVALID_HANDLE &&
          g_atr_m1 != INVALID_HANDLE && g_momentum_m1 != INVALID_HANDLE;
}

void ReleaseIndicators()
{
   if(g_ema_fast_m1 != INVALID_HANDLE) IndicatorRelease(g_ema_fast_m1);
   if(g_ema_slow_m1 != INVALID_HANDLE) IndicatorRelease(g_ema_slow_m1);
   if(g_ema_fast_m5 != INVALID_HANDLE) IndicatorRelease(g_ema_fast_m5);
   if(g_ema_slow_m5 != INVALID_HANDLE) IndicatorRelease(g_ema_slow_m5);
   if(g_rsi_m1 != INVALID_HANDLE) IndicatorRelease(g_rsi_m1);
   if(g_macd_m1 != INVALID_HANDLE) IndicatorRelease(g_macd_m1);
   if(g_atr_m1 != INVALID_HANDLE) IndicatorRelease(g_atr_m1);
   if(g_momentum_m1 != INVALID_HANDLE) IndicatorRelease(g_momentum_m1);
}

bool ConfigureServer()
{
   if(g_device_token == "") return false;
   string body = StringFormat(
      "{\"action\":\"configure\",\"account_login\":%I64d,\"broker_server\":\"%s\","
      "\"risk_per_trade\":%.4f,\"max_daily_loss_percent\":%.4f,"
      "\"max_open_positions\":%d,\"max_trades_per_day\":%d,\"max_lot\":%.4f,"
      "\"min_confidence\":%d,\"max_signal_age_minutes\":10,"
      "\"max_entry_deviation_points\":2000,\"max_spread_points\":%d}",
      AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)),
      InpRiskPercent, InpMaxDailyLossPercent, InpMaxOpenPositions,
      MathMin(InpMaxTradesPerDay, 300), InpMaximumLot, InpMinEntryScore, InpMaxSpreadPoints);
   string response;
   int status = HttpRequest("POST", "", body, g_device_token, response);
   if(status != 200)
   {
      Print("LM AUTO TRADER: Backend risk configuration failed. HTTP ", status, " ", response);
      return false;
   }
   return true;
}

void PollRuntimeState()
{
   if(g_device_token == "") return;
   string response;
   int status = HttpRequest("GET", "?action=runtime_state", "", g_device_token, response);
   if(status != 200)
   {
      g_server_active = false;
      g_server_live_enabled = false;
      if(status != 401) Print("LM AUTO TRADER: Runtime state unavailable (HTTP ", status, "). New entries paused.");
      return;
   }
   g_server_active = (StringFind(response, "STATE|ACTIVE") >= 0);
   g_server_live_enabled = (StringFind(response, "LIVE=1") >= 0);
   if(!g_server_active && StringFind(response, "AUTO_DISABLED") >= 0)
      Print("LM AUTO TRADER: Session stopped from LM Analyzer.");
   if(StringFind(response, "LIVE_BLOCKED") >= 0)
      Print("LM AUTO TRADER: Server-side live authorization is OFF. Real-account entries are blocked.");
   g_last_server_poll = TimeCurrent();
}

bool TradingPermissions()
{
   if(!InpEnableAutoTrading || !g_server_active) return false;
   if(!TerminalInfoInteger(TERMINAL_CONNECTED) ||
      !TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) ||
      !MQLInfoInteger(MQL_TRADE_ALLOWED) ||
      !AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) ||
      !AccountInfoInteger(ACCOUNT_TRADE_EXPERT)) return false;

   ENUM_ACCOUNT_TRADE_MODE mode = (ENUM_ACCOUNT_TRADE_MODE)AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(mode == ACCOUNT_TRADE_MODE_REAL)
      return InpAllowLiveTrading && g_server_live_enabled;
   return (mode == ACCOUNT_TRADE_MODE_DEMO || mode == ACCOUNT_TRADE_MODE_CONTEST);
}

double PositionNetProfit()
{
   double net = PositionGetDouble(POSITION_PROFIT) + PositionGetDouble(POSITION_SWAP);
   ulong identifier = (ulong)PositionGetInteger(POSITION_IDENTIFIER);
   if(identifier > 0 && HistorySelectByPosition(identifier))
   {
      int deals = HistoryDealsTotal();
      for(int i = 0; i < deals; i++)
      {
         ulong deal = HistoryDealGetTicket(i);
         if(deal > 0) net += HistoryDealGetDouble(deal, DEAL_COMMISSION);
      }
   }
   return net;
}

int FindPeak(const ulong ticket)
{
   for(int i = 0; i < ArraySize(g_peak_tickets); i++)
      if(g_peak_tickets[i] == ticket) return i;
   int n = ArraySize(g_peak_tickets);
   ArrayResize(g_peak_tickets, n + 1);
   ArrayResize(g_peak_profits, n + 1);
   g_peak_tickets[n] = ticket;
   g_peak_profits[n] = -1.0e9;
   return n;
}

int CountManagedPositions()
{
   int count = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) == InpMagicNumber &&
         PositionGetString(POSITION_SYMBOL) == g_symbol) count++;
   }
   return count;
}

int CountManagedPositionsBySide(const bool buy_side)
{
   int count = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber ||
         PositionGetString(POSITION_SYMBOL) != g_symbol) continue;
      ENUM_POSITION_TYPE side = (ENUM_POSITION_TYPE)PositionGetInteger(POSITION_TYPE);
      if((buy_side && side == POSITION_TYPE_BUY) || (!buy_side && side == POSITION_TYPE_SELL)) count++;
   }
   return count;
}

double ManagedFloatingNet()
{
   double total = 0.0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber ||
         PositionGetString(POSITION_SYMBOL) != g_symbol) continue;
      total += PositionNetProfit();
   }
   return total;
}

double ManagedNetSince(const datetime from_time)
{
   double total = 0.0;
   if(HistorySelect(from_time, TimeCurrent()))
   {
      for(int i = 0; i < HistoryDealsTotal(); i++)
      {
         ulong deal = HistoryDealGetTicket(i);
         if(deal == 0 || (ulong)HistoryDealGetInteger(deal, DEAL_MAGIC) != InpMagicNumber) continue;
         if(HistoryDealGetString(deal, DEAL_SYMBOL) != g_symbol) continue;
         total += HistoryDealGetDouble(deal, DEAL_PROFIT)
                + HistoryDealGetDouble(deal, DEAL_COMMISSION)
                + HistoryDealGetDouble(deal, DEAL_SWAP);
      }
   }
   return total + ManagedFloatingNet();
}

bool DailyRiskAllows()
{
   double daily_net = ManagedNetSince(g_day_start);
   double day_start_balance = AccountInfoDouble(ACCOUNT_BALANCE) - daily_net;
   if(day_start_balance <= 0.0) day_start_balance = AccountInfoDouble(ACCOUNT_BALANCE);
   if(daily_net <= -(day_start_balance * InpMaxDailyLossPercent / 100.0))
   {
      g_daily_loss_hit = true;
      Print("LM AUTO TRADER: Daily drawdown guard reached. New entries stopped.");
      return false;
   }
   return !g_daily_loss_hit;
}

bool SpreadAllows(const MqlTick &tick)
{
   double point = SymbolInfoDouble(g_symbol, SYMBOL_POINT);
   if(point <= 0.0) return false;
   return ((tick.ask - tick.bid) / point <= InpMaxSpreadPoints);
}

bool CalculateVolume(const bool is_buy, const double entry, const double emergency_sl, double &volume)
{
   double equity = AccountInfoDouble(ACCOUNT_EQUITY);
   if(equity < MinimumBalanceRequired()) return false;
   double risk_cash = equity * InpRiskPercent / 100.0 * LM_RISK_BUFFER;
   ENUM_ORDER_TYPE order_type = is_buy ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   double one_lot_loss = 0.0;
   if(!OrderCalcProfit(order_type, g_symbol, 1.0, entry, emergency_sl, one_lot_loss) ||
      one_lot_loss >= 0.0 || !MathIsValidNumber(one_lot_loss)) return false;

   double step = SymbolInfoDouble(g_symbol, SYMBOL_VOLUME_STEP);
   double minimum = SymbolInfoDouble(g_symbol, SYMBOL_VOLUME_MIN);
   double maximum = SymbolInfoDouble(g_symbol, SYMBOL_VOLUME_MAX);
   if(step <= 0.0 || minimum <= 0.0 || maximum < minimum) return false;
   double raw = risk_cash / MathAbs(one_lot_loss);
   double capped = MathMin(raw, MathMin(maximum, InpMaximumLot));
   double rounded = MathFloor((capped + 1e-10) / step) * step;
   int digits = 2;
   for(int d = 0; d <= 8; d++)
      if(MathAbs(NormalizeDouble(step, d) - step) < 1e-9) { digits = d; break; }
   rounded = NormalizeDouble(rounded, digits);
   if(rounded < minimum || rounded <= 0.0) return false;

   double actual_loss = 0.0;
   if(!OrderCalcProfit(order_type, g_symbol, rounded, entry, emergency_sl, actual_loss)) return false;
   if(actual_loss >= 0.0 || MathAbs(actual_loss) > risk_cash * 1.002) return false;

   double margin = 0.0;
   if(!OrderCalcMargin(order_type, g_symbol, rounded, entry, margin)) return false;
   if(margin <= 0.0 || margin > AccountInfoDouble(ACCOUNT_MARGIN_FREE) * 0.45) return false;
   volume = rounded;
   return true;
}

bool CloseTicket(const ulong ticket, const string reason)
{
   if(!PositionSelectByTicket(ticket)) return false;
   if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber ||
      PositionGetString(POSITION_SYMBOL) != g_symbol) return false;
   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpMaximumSlippagePoints);
   bool ok = g_trade.PositionClose(ticket, InpMaximumSlippagePoints);
   uint code = g_trade.ResultRetcode();
   if(ok && (code == TRADE_RETCODE_DONE || code == TRADE_RETCODE_DONE_PARTIAL))
   {
      g_last_exit_ms = GetTickCount();
      Print("LM AUTO TRADER: Closed #", ticket, " — ", reason,
            "; retcode=", code, "; ", g_trade.ResultRetcodeDescription());
      return true;
   }
   Print("LM AUTO TRADER: Close failed for #", ticket, "; retcode=", code,
         "; ", g_trade.ResultRetcodeDescription());
   return false;
}

void CloseAllManaged(const string reason)
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) == InpMagicNumber &&
         PositionGetString(POSITION_SYMBOL) == g_symbol)
         CloseTicket(ticket, reason);
   }
}

bool GetMarketScores(int &buy_score, int &sell_score, double &atr)
{
   double f1, s1, f5, s5, rsi0, rsi1, macd0, signal0, momentum0;
   if(!ReadBuffer(g_ema_fast_m1, 0, 0, f1) ||
      !ReadBuffer(g_ema_slow_m1, 0, 0, s1) ||
      !ReadBuffer(g_ema_fast_m5, 0, 0, f5) ||
      !ReadBuffer(g_ema_slow_m5, 0, 0, s5) ||
      !ReadBuffer(g_rsi_m1, 0, 0, rsi0) ||
      !ReadBuffer(g_rsi_m1, 0, 1, rsi1) ||
      !ReadBuffer(g_macd_m1, 0, 0, macd0) ||
      !ReadBuffer(g_macd_m1, 1, 0, signal0) ||
      !ReadBuffer(g_momentum_m1, 0, 0, momentum0) ||
      !ReadBuffer(g_atr_m1, 0, 0, atr)) return false;
   if(atr <= 0.0 || rsi0 <= 0.0 || rsi0 >= 100.0) return false;

   MqlTick tick;
   if(!SymbolInfoTick(g_symbol, tick) || tick.bid <= 0.0) return false;
   double mid = (tick.bid + tick.ask) * 0.5;
   buy_score = 50;
   sell_score = 50;

   if(f1 > s1) buy_score += 13; else sell_score += 13;
   if(f5 > s5) buy_score += 17; else sell_score += 17;
   if(rsi0 > 53.0 && rsi0 < 76.0) buy_score += 10;
   if(rsi0 < 47.0 && rsi0 > 24.0) sell_score += 10;
   if(rsi0 > rsi1 + 0.25) buy_score += 6;
   if(rsi0 < rsi1 - 0.25) sell_score += 6;
   if(macd0 > signal0) buy_score += 12; else if(macd0 < signal0) sell_score += 12;
   if(momentum0 > 100.015) buy_score += 8;
   if(momentum0 < 99.985) sell_score += 8;
   if(mid > f1) buy_score += 7; else if(mid < f1) sell_score += 7;

   MqlRates candle[1];
   if(CopyRates(g_symbol, PERIOD_M1, 1, 1, candle) == 1)
   {
      if(candle[0].close > candle[0].open) buy_score += 5;
      else if(candle[0].close < candle[0].open) sell_score += 5;
   }

   double delta = (g_prev_bid > 0.0 ? tick.bid - g_prev_bid : 0.0);
   if(delta > 0.0) buy_score += 4;
   if(delta < 0.0) sell_score += 4;
   if(g_tick_delta > 0.0 && delta < g_tick_delta) sell_score += 2; // early loss of upward acceleration
   if(g_tick_delta < 0.0 && delta > g_tick_delta) buy_score += 2;  // early loss of downward acceleration
   g_tick_delta = delta;
   g_prev_bid = tick.bid;

   buy_score = (int)MathMin(100, buy_score);
   sell_score = (int)MathMin(100, sell_score);
   return true;
}

int CurrentDirection(const int buy_score, const int sell_score)
{
   if(buy_score >= InpMinEntryScore && buy_score - sell_score >= InpMinScoreAdvantage) return 1;
   if(sell_score >= InpMinEntryScore && sell_score - buy_score >= InpMinScoreAdvantage) return -1;
   return 0;
}

void ManageOpenPositions(const int buy_score, const int sell_score)
{
   int direction = CurrentDirection(buy_score, sell_score);
   bool reversal_to_sell = (sell_score >= InpMinReversalScore &&
                           sell_score - buy_score >= InpMinScoreAdvantage);
   bool reversal_to_buy = (buy_score >= InpMinReversalScore &&
                          buy_score - sell_score >= InpMinScoreAdvantage);

   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber ||
         PositionGetString(POSITION_SYMBOL) != g_symbol) continue;

      ENUM_POSITION_TYPE side = (ENUM_POSITION_TYPE)PositionGetInteger(POSITION_TYPE);
      bool should_reverse = (side == POSITION_TYPE_BUY && reversal_to_sell) ||
                            (side == POSITION_TYPE_SELL && reversal_to_buy);
      double net_profit = PositionNetProfit();

      int peak_index = FindPeak(ticket);
      if(net_profit > g_peak_profits[peak_index]) g_peak_profits[peak_index] = net_profit;
      bool trail_exit = (g_peak_profits[peak_index] >= MoneyUnits(InpTrailArmProfit) &&
                         net_profit > MoneyUnits(InpMinProfitToClose) &&
                         net_profit <= g_peak_profits[peak_index] * (1.0 - InpTrailGivebackPercent / 100.0));

      if(should_reverse && net_profit >= MoneyUnits(InpMinProfitToClose))
         CloseTicket(ticket, "early reversal detected; securing available net profit");
      else if(trail_exit)
         CloseTicket(ticket, "profit-lock trail protected a favourable move");
   }

   // In a hedging account the new direction may be opened while an older
   // opposite position is left alone until it can be closed profitably.
   // Netting accounts are gated in OpenPosition because the broker nets volume.
}

double LastEntryPrice(const bool is_buy)
{
   double selected = 0.0;
   datetime latest = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber ||
         PositionGetString(POSITION_SYMBOL) != g_symbol) continue;
      ENUM_POSITION_TYPE side = (ENUM_POSITION_TYPE)PositionGetInteger(POSITION_TYPE);
      if((is_buy && side != POSITION_TYPE_BUY) || (!is_buy && side != POSITION_TYPE_SELL)) continue;
      datetime opened = (datetime)PositionGetInteger(POSITION_TIME);
      if(opened >= latest)
      {
         latest = opened;
         selected = PositionGetDouble(POSITION_PRICE_OPEN);
      }
   }
   return selected;
}

int CountTradesToday()
{
   MqlDateTime tm;
   TimeToStruct(TimeCurrent(), tm);
   tm.hour = 0; tm.min = 0; tm.sec = 0;
   datetime start = StructToTime(tm);
   if(!HistorySelect(start, TimeCurrent())) return InpMaxTradesPerDay;
   int count = 0;
   for(int i = 0; i < HistoryDealsTotal(); i++)
   {
      ulong deal = HistoryDealGetTicket(i);
      if(deal == 0 || (ulong)HistoryDealGetInteger(deal, DEAL_MAGIC) != InpMagicNumber ||
         HistoryDealGetString(deal, DEAL_SYMBOL) != g_symbol) continue;
      ENUM_DEAL_ENTRY entry = (ENUM_DEAL_ENTRY)HistoryDealGetInteger(deal, DEAL_ENTRY);
      if(entry == DEAL_ENTRY_IN || entry == DEAL_ENTRY_INOUT) count++;
   }
   return count;
}

bool OpenPosition(const bool is_buy, const double atr)
{
   if(!TradingPermissions() || !DailyRiskAllows()) return false;
   if(AccountInfoDouble(ACCOUNT_EQUITY) < MinimumBalanceRequired()) return false;
   if(CountManagedPositions() >= InpMaxOpenPositions) return false;
   if(CountTradesToday() >= InpMaxTradesPerDay) return false;
   if((uint)(GetTickCount() - g_last_entry_ms) < 2000) return false;
   if((uint)(GetTickCount() - g_last_exit_ms) < (uint)(InpReentryCooldownSeconds * 1000)) return false;
   bool hedging_account =
      ((ENUM_ACCOUNT_MARGIN_MODE)AccountInfoInteger(ACCOUNT_MARGIN_MODE) == ACCOUNT_MARGIN_MODE_RETAIL_HEDGING);
   if(!hedging_account)
   {
      if(is_buy && CountManagedPositionsBySide(false) > 0) return false;
      if(!is_buy && CountManagedPositionsBySide(true) > 0) return false;
   }

   MqlTick tick;
   if(!SymbolInfoTick(g_symbol, tick) || !SpreadAllows(tick)) return false;
   double point = SymbolInfoDouble(g_symbol, SYMBOL_POINT);
   int digits = (int)SymbolInfoInteger(g_symbol, SYMBOL_DIGITS);
   double entry = is_buy ? tick.ask : tick.bid;
   double distance = MathMax(atr * InpEmergencyStopATR,
                             (double)SymbolInfoInteger(g_symbol, SYMBOL_TRADE_STOPS_LEVEL) * point * 1.5);
   double sl = NormalizeDouble(is_buy ? entry - distance : entry + distance, digits);
   if(sl <= 0.0) return false;

   double last_entry = LastEntryPrice(is_buy);
   if(last_entry > 0.0 && MathAbs(entry - last_entry) < atr * InpMinimumEntrySpacingATR) return false;

   double volume = 0.0;
   if(!CalculateVolume(is_buy, entry, sl, volume))
   {
      Print("LM AUTO TRADER: Entry skipped; broker minimum lot or free margin exceeds the configured risk for this account.");
      return false;
   }

   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpMaximumSlippagePoints);
   if(!g_trade.SetTypeFillingBySymbol(g_symbol)) return false;

   string comment = is_buy ? "LM-AUTO-GOLD-BUY" : "LM-AUTO-GOLD-SELL";
   bool sent = is_buy ? g_trade.Buy(volume, g_symbol, 0.0, sl, 0.0, comment)
                      : g_trade.Sell(volume, g_symbol, 0.0, sl, 0.0, comment);
   uint code = g_trade.ResultRetcode();
   if(!sent || (code != TRADE_RETCODE_DONE && code != TRADE_RETCODE_DONE_PARTIAL))
   {
      Print("LM AUTO TRADER: Order rejected. ", code, " ", g_trade.ResultRetcodeDescription());
      return false;
   }
   g_last_entry_ms = GetTickCount();
   Print("LM AUTO TRADER: Opened ", (is_buy ? "BUY " : "SELL "), g_symbol,
         " volume=", DoubleToString(g_trade.ResultVolume(), 3),
         "; emergency SL=", DoubleToString(sl, digits), "; no fixed TP.");
   return true;
}

void CheckSessionTargets()
{
   double session_net = ManagedNetSince(g_session_start);
   if(!g_session_target_hit && session_net >= MoneyUnits(InpBasketTargetMoney))
   {
      g_session_target_hit = true;
      Print("LM AUTO TRADER: Session profit target reached (", DoubleToString(session_net, 2),
            "). Closing managed Gold positions and pausing new entries.");
   }
   if(g_session_target_hit) CloseAllManaged("session profit target reached");

   if(!g_daily_loss_hit) DailyRiskAllows();
   if(g_daily_loss_hit) CloseAllManaged("daily loss protection");
}

void RefreshDayBoundary()
{
   MqlDateTime parts;
   TimeToStruct(TimeCurrent(), parts);
   parts.hour = 0; parts.min = 0; parts.sec = 0;
   datetime today = StructToTime(parts);
   if(today != g_day_start)
   {
      g_day_start = today;
      g_daily_loss_hit = false;
      Print("LM AUTO TRADER: New broker-server day. Daily risk guard reset.");
   }
}

void EvaluateMarket()
{
   RefreshDayBoundary();
   uint now_ms = GetTickCount();
   if((uint)(now_ms - g_last_decision_ms) < (uint)InpDecisionIntervalMs) return;
   g_last_decision_ms = now_ms;

   int buy_score = 0, sell_score = 0;
   double atr = 0.0;
   if(!GetMarketScores(buy_score, sell_score, atr)) return;

   CheckSessionTargets();
   if(g_session_target_hit || g_daily_loss_hit) return;

   ManageOpenPositions(buy_score, sell_score);
   if(!TradingPermissions()) return;

   int direction = CurrentDirection(buy_score, sell_score);
   if(direction == 0) return;
   if(direction == 1)
      OpenPosition(true, atr);
   else if(direction == -1)
      OpenPosition(false, atr);
}

void SyncRecentDeals()
{
   if(g_device_token == "") return;
   datetime now = TimeCurrent();
   datetime from = (g_last_deal_time > 0 ? g_last_deal_time - 2 : now - 30 * 86400);
   if(!HistorySelect(from, now)) return;
   int total = HistoryDealsTotal();
   bool changed = false;
   for(int i = 0; i < total; i++)
   {
      ulong ticket = HistoryDealGetTicket(i);
      if(ticket == 0) continue;
      datetime deal_time = (datetime)HistoryDealGetInteger(ticket, DEAL_TIME);
      if(deal_time < g_last_deal_time ||
         (deal_time == g_last_deal_time && ticket <= g_last_deal_ticket)) continue;
      bool synced = true;
      if((ulong)HistoryDealGetInteger(ticket, DEAL_MAGIC) == InpMagicNumber)
      {
         ulong position_id = (ulong)HistoryDealGetInteger(ticket, DEAL_POSITION_ID);
         if(position_id > 0)
         {
            string symbol = HistoryDealGetString(ticket, DEAL_SYMBOL);
            string entry = EnumToString((ENUM_DEAL_ENTRY)HistoryDealGetInteger(ticket, DEAL_ENTRY));
            string deal_type = EnumToString((ENUM_DEAL_TYPE)HistoryDealGetInteger(ticket, DEAL_TYPE));
            double volume = HistoryDealGetDouble(ticket, DEAL_VOLUME);
            double price = HistoryDealGetDouble(ticket, DEAL_PRICE);
            double profit = HistoryDealGetDouble(ticket, DEAL_PROFIT);
            double commission = HistoryDealGetDouble(ticket, DEAL_COMMISSION);
            double swap = HistoryDealGetDouble(ticket, DEAL_SWAP);
            string body = StringFormat(
               "{\\"action\\":\\"deal\\",\\"strategy\\":\\"gold_scalper\\","
               "\\"magic_number\\":%I64u,\\"deal_ticket\\":%I64u,\\"position_id\\":%I64u,"
               "\\"symbol\\":\\"%s\\",\\"deal_entry\\":\\"%s\\",\\"deal_type\\":\\"%s\\","
               "\\"volume\\":%.8f,\\"price\\":%.10f,\\"profit\\":%.8f,"
               "\\"commission\\":%.8f,\\"swap\\":%.8f,\\"deal_time_epoch\\":%I64d,"
               "\\"account_login\\":%I64d,\\"broker_server\\":\\"%s\\"}",
               InpMagicNumber, ticket, position_id, JsonEscape(symbol), entry, deal_type,
               volume, price, profit, commission, swap, (long)deal_time,
               AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)));
            string response;
            int status = HttpRequest("POST", "", body, g_device_token, response);
            synced = (status == 200 || status == 409);
            if(!synced)
               Print("LM AUTO TRADER: Deal ledger sync failed for #", ticket,
                     ". HTTP ", status, ". Cursor retained for retry.");
         }
      }
      if(!synced) break;
      g_last_deal_time = deal_time;
      g_last_deal_ticket = ticket;
      changed = true;
   }
   if(changed) SaveState();
   g_last_deal_sync = now;
}

string BuildGoldSpecsJson()
{
   double tick_size = SymbolInfoDouble(g_symbol, SYMBOL_TRADE_TICK_SIZE);
   double tick_loss = SymbolInfoDouble(g_symbol, SYMBOL_TRADE_TICK_VALUE_LOSS);
   double tick_profit = SymbolInfoDouble(g_symbol, SYMBOL_TRADE_TICK_VALUE_PROFIT);
   double step = SymbolInfoDouble(g_symbol, SYMBOL_VOLUME_STEP);
   double minimum = SymbolInfoDouble(g_symbol, SYMBOL_VOLUME_MIN);
   double maximum = SymbolInfoDouble(g_symbol, SYMBOL_VOLUME_MAX);
   if(tick_size <= 0.0 || tick_loss <= 0.0 || tick_profit <= 0.0 ||
      step <= 0.0 || minimum <= 0.0 || maximum < minimum) return "{}";
   return StringFormat(
      "{\"XAUUSD\":{\"instrument\":\"XAUUSD\",\"symbol\":\"%s\","
      "\"tick_size\":%.10f,\"tick_value_loss\":%.10f,\"tick_value_profit\":%.10f,"
      "\"volume_step\":%.8f,\"volume_min\":%.8f,\"volume_max\":%.8f}}",
      JsonEscape(g_symbol), tick_size, tick_loss, tick_profit, step, minimum, maximum);
}

void SyncAccountSnapshot()
{
   if(g_device_token == "") return;
   string positions = "[";
   int included = 0;
   for(int i = PositionsTotal() - 1; i >= 0 && included < 60; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      string symbol = PositionGetString(POSITION_SYMBOL);
      long type = PositionGetInteger(POSITION_TYPE);
      if(included > 0) positions += ",";
      positions += StringFormat(
         "{\"ticket\":%I64u,\"symbol\":\"%s\",\"side\":\"%s\","
         "\"volume\":%.8f,\"open_price\":%.10f,\"stop_loss\":%.10f,"
         "\"take_profit\":%.10f,\"profit\":%.8f,\"swap\":%.8f,"
         "\"magic_number\":%I64u,\"opened_at_epoch\":%I64d}",
         ticket, JsonEscape(symbol), (type == POSITION_TYPE_BUY ? "BUY" : "SELL"),
         PositionGetDouble(POSITION_VOLUME), PositionGetDouble(POSITION_PRICE_OPEN),
         PositionGetDouble(POSITION_SL), PositionGetDouble(POSITION_TP),
         PositionGetDouble(POSITION_PROFIT), PositionGetDouble(POSITION_SWAP),
         (ulong)PositionGetInteger(POSITION_MAGIC),
         (long)PositionGetInteger(POSITION_TIME));
      included++;
   }
   positions += "]";
   string body = StringFormat(
      "{\"action\":\"account_snapshot\",\"account_login\":%I64d,\"broker_server\":\"%s\","
      "\"currency\":\"%s\",\"balance\":%.8f,\"equity\":%.8f,\"margin\":%.8f,"
      "\"free_margin\":%.8f,\"floating_profit\":%.8f,\"ea_auto_trade_enabled\":%s,"
      "\"positions\":%s,\"symbol_specs\":%s}",
      AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)),
      JsonEscape(AccountInfoString(ACCOUNT_CURRENCY)), AccountInfoDouble(ACCOUNT_BALANCE),
      AccountInfoDouble(ACCOUNT_EQUITY), AccountInfoDouble(ACCOUNT_MARGIN),
      AccountInfoDouble(ACCOUNT_MARGIN_FREE), AccountInfoDouble(ACCOUNT_PROFIT),
      (InpEnableAutoTrading ? "true" : "false"), positions, BuildGoldSpecsJson());
   string response;
   int status = HttpRequest("POST", "", body, g_device_token, response);
   if(status != 200) Print("LM AUTO TRADER: Account snapshot sync failed. HTTP ", status, " ", response);
   else g_last_snapshot = TimeCurrent();
}

int OnInit()
{
   if(InpRiskPercent < 0.1 || InpRiskPercent > 1.0 ||
      InpMaxDailyLossPercent < 0.5 || InpMaxDailyLossPercent > 5.0 ||
      InpMaximumLot < 0.01 || InpMaximumLot > 5.0 ||
      InpMaxOpenPositions < 1 || InpMaxOpenPositions > 3 ||
      InpMaxTradesPerDay < 1 || InpMaxTradesPerDay > 300 ||
      InpMaxSpreadPoints < 1 || InpMaxSpreadPoints > 3000 ||
      InpDecisionIntervalMs < 100 || InpDecisionIntervalMs > 2000 ||
      InpReentryCooldownSeconds < 2 || InpReentryCooldownSeconds > 5 ||
      InpMinProfitToClose < 0.0 || InpBasketTargetMoney <= 0.0 ||
      InpTrailGivebackPercent < 10.0 || InpTrailGivebackPercent > 80.0 ||
      InpMinEntryScore < 55 || InpMinEntryScore > 95 ||
      InpMinReversalScore < 55 || InpMinReversalScore > 95 ||
      InpMinScoreAdvantage < 3 || InpMinScoreAdvantage > 40)
   {
      Print("LM AUTO TRADER: Invalid strategy or risk input.");
      return INIT_PARAMETERS_INCORRECT;
   }
   g_symbol = ResolveGoldSymbol();
   if(g_symbol == "")
   {
      Print("LM AUTO TRADER: Attach this EA to one unambiguous XAUUSD broker symbol (e.g. XAUUSDm or XAUUSDc).");
      return INIT_FAILED;
   }
   if(!CreateIndicators())
   {
      Print("LM AUTO TRADER: Gold indicators could not be initialized.");
      ReleaseIndicators();
      return INIT_FAILED;
   }

   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpMaximumSlippagePoints);
   LoadState();
   if(g_device_token == "" && !LinkTerminal()) return INIT_FAILED;

   ConfigureServer();
   PollRuntimeState();
   g_session_start = TimeCurrent();
   MqlDateTime parts;
   TimeToStruct(g_session_start, parts);
   parts.hour = 0; parts.min = 0; parts.sec = 0;
   g_day_start = StructToTime(parts);
   EventSetTimer(LM_TIMER_SECONDS);
   SyncAccountSnapshot();

   Print("LM AUTO TRADER GOLD SCALPER initialized for ", g_symbol,
         ". Continuous market scoring enabled. App Start Bot is required; real accounts also require server live authorization.");
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   ReleaseIndicators();
   SyncAccountSnapshot();
   SaveState();
}

void OnTimer()
{
   if(g_device_token == "") return;
   if(TimeCurrent() - g_last_server_poll >= 2) PollRuntimeState();
   if(g_last_snapshot == 0 || TimeCurrent() - g_last_snapshot >= 10) SyncAccountSnapshot();
   if(g_last_deal_sync == 0 || TimeCurrent() - g_last_deal_sync >= 5) SyncRecentDeals();
   EvaluateMarket();
}

void OnTick()
{
   EvaluateMarket();
}
