//+------------------------------------------------------------------+
//| LM AUTO TRADER                                                   |
//| LM Analyzer signal execution bridge for MetaTrader 5             |
//|                                                                  |
//| SAFETY DEFAULTS: auto trading OFF; live trading OFF.              |
//| First validation must be performed on an MT5 DEMO account.       |
//+------------------------------------------------------------------+
#property strict
#property version   "2.00"
#property description "Autonomous LM SCALPER M1/M5 engine with MT5 telemetry and managed account bridge."

#include <Trade/Trade.mqh>

input string InpApiBase = "https://lamar-trading-bot.vercel.app/api/mt5_trader";
input bool   InpEnableAutoTrading = false;
input bool   InpAllowLiveTrading = false;
input double InpRiskPercent = 0.50;
input double InpMaxDailyLossPercent = 2.0;
input int    InpMaxOpenPositions = 2;
input int    InpMaxTradesPerDay = 3;
input double InpMaximumLot = 0.10;
input int    InpMinimumConfidence = 75;
input int    InpMaximumSignalAgeMinutes = 10;
input int    InpMaxEntryDeviationPoints = 50;
input int    InpMaxSpreadPoints = 100;
input int    InpMaximumSlippagePoints = 20;
input int    InpPollIntervalSeconds = 15;
input bool   InpUseAutonomousScalper = true;   // Original LM SCALPER M1/M5 strategy
input bool   InpUseLMAnalyzerSignals = false;  // Optional legacy signal bridge
input int    InpMaxSpreadFxPoints = 30;
input int    InpMaxSpreadGoldPoints = 100;
input int    InpMaxHoldingMinutes = 15;
input int    InpNewsBlockMinutes = 20;
input bool   InpUseEconomicCalendar = true;
input double InpProfitTargetUSD = 50.0;
input int    InpProfitTargetCycle = 1;
input ulong  InpMagicNumber = 26112701;

#define LM_API_TIMEOUT_MS 5000
#define LM_RISK_BUFFER 0.85

CTrade g_trade;
string g_device_token = "";
string g_state_file = "";
datetime g_last_deal_time = 0;
ulong g_last_deal_ticket = 0;
bool g_server_live_enabled = false;
datetime g_last_configure = 0;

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
      Print("LM AUTO TRADER: WebRequest failed. Error=", GetLastError(),
            ". Add https://lamar-trading-bot.vercel.app to MT5 allowed URLs.");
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
   if(handle == INVALID_HANDLE)
   {
      Print("LM AUTO TRADER: Could not save local account state. Error=", GetLastError());
      return;
   }
   FileWriteString(handle, g_device_token + "\r\n");
   FileWriteString(handle, IntegerToString((long)g_last_deal_time) + "\r\n");
   FileWriteString(handle, IntegerToString((long)g_last_deal_ticket) + "\r\n");
   FileClose(handle);
}

bool ConfigureServer()
{
   if(g_device_token == "") return false;
   string body = StringFormat(
      "{\"action\":\"configure\",\"account_login\":%I64d,\"broker_server\":\"%s\","
      "\"auto_trade_enabled\":%s,\"risk_per_trade\":%.4f,\"max_daily_loss_percent\":%.4f,"
      "\"max_open_positions\":%d,\"max_trades_per_day\":%d,\"max_lot\":%.4f,"
      "\"min_confidence\":%d,\"max_signal_age_minutes\":%d,"
      "\"max_entry_deviation_points\":%d,\"max_spread_points\":%d}",
      AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)),
      (InpEnableAutoTrading ? "true" : "false"), InpRiskPercent, InpMaxDailyLossPercent,
      InpMaxOpenPositions, InpMaxTradesPerDay, InpMaximumLot, InpMinimumConfidence,
      InpMaximumSignalAgeMinutes, InpMaxEntryDeviationPoints, InpMaxSpreadPoints);
   string response;
   int status = HttpRequest("POST", "", body, g_device_token, response);
   if(status != 200)
   {
      Print("LM AUTO TRADER: Could not save risk settings. HTTP ", status, " ", response);
      return false;
   }
   g_last_configure = TimeCurrent();
   return true;
}

bool IsTradingPermissionAvailable()
{
   if(!InpEnableAutoTrading) return false;
   if(!TerminalInfoInteger(TERMINAL_CONNECTED)) return false;
   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED)) return false;
   if(!MQLInfoInteger(MQL_TRADE_ALLOWED)) return false;
   if(!AccountInfoInteger(ACCOUNT_TRADE_ALLOWED)) return false;
   if(!AccountInfoInteger(ACCOUNT_TRADE_EXPERT)) return false;

   ENUM_ACCOUNT_TRADE_MODE mode = (ENUM_ACCOUNT_TRADE_MODE)AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(mode == ACCOUNT_TRADE_MODE_REAL)
   {
      if(!InpAllowLiveTrading || !g_server_live_enabled)
      {
         Print("LM AUTO TRADER: Live trading is blocked. The EA input and server-side live authorization must both be enabled.");
         return false;
      }
   }
   else if(mode != ACCOUNT_TRADE_MODE_DEMO && mode != ACCOUNT_TRADE_MODE_CONTEST)
   {
      return false;
   }
   return true;
}

string ResolveBrokerSymbol(const string base_symbol)
{
   if(SymbolSelect(base_symbol, true)) return base_symbol;
   string match = "";
   int total = SymbolsTotal(false);
   for(int i = 0; i < total; i++)
   {
      string candidate = SymbolName(i, false);
      if(StringLen(candidate) < StringLen(base_symbol)) continue;
      if(StringSubstr(candidate, 0, StringLen(base_symbol)) == base_symbol)
      {
         if(match != "") return "";
         match = candidate;
      }
   }
   if(match != "" && SymbolSelect(match, true)) return match;
   return "";
}

int VolumeDigits(const double step)
{
   for(int digits = 0; digits <= 8; digits++)
   {
      if(MathAbs(NormalizeDouble(step, digits) - step) < 0.000000001)
         return digits;
   }
   return 2;
}

double RoundVolumeDown(const string symbol, const double requested)
{
   double min_volume = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MIN);
   double max_volume = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MAX);
   double step = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
   if(step <= 0.0 || min_volume <= 0.0 || max_volume <= 0.0) return 0.0;
   double capped = MathMin(requested, MathMin(max_volume, InpMaximumLot));
   double rounded = MathFloor((capped + 1e-10) / step) * step;
   rounded = NormalizeDouble(rounded, VolumeDigits(step));
   if(rounded < min_volume || rounded > max_volume) return 0.0;
   return rounded;
}

int CountOurOpenPositions()
{
   int count = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) == InpMagicNumber) count++;
   }
   return count;
}

bool HasAnyPositionOnSymbol(const string symbol)
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) == symbol) return true;
   }
   return false;
}

int CountOurEntriesToday(double &today_net)
{
   today_net = 0.0;
   MqlDateTime parts;
   TimeToStruct(TimeCurrent(), parts);
   parts.hour = 0;
   parts.min = 0;
   parts.sec = 0;
   datetime day_start = StructToTime(parts);
   if(!HistorySelect(day_start, TimeCurrent())) return -1;
   int entries = 0;
   int total = HistoryDealsTotal();
   for(int i = 0; i < total; i++)
   {
      ulong ticket = HistoryDealGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)HistoryDealGetInteger(ticket, DEAL_MAGIC) != InpMagicNumber) continue;
      today_net += HistoryDealGetDouble(ticket, DEAL_PROFIT)
                 + HistoryDealGetDouble(ticket, DEAL_COMMISSION)
                 + HistoryDealGetDouble(ticket, DEAL_SWAP);
      ENUM_DEAL_ENTRY entry = (ENUM_DEAL_ENTRY)HistoryDealGetInteger(ticket, DEAL_ENTRY);
      if(entry == DEAL_ENTRY_IN || entry == DEAL_ENTRY_INOUT) entries++;
   }
   for(int p = PositionsTotal() - 1; p >= 0; p--)
   {
      ulong position_ticket = PositionGetTicket(p);
      if(position_ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber) continue;
      today_net += PositionGetDouble(POSITION_PROFIT) + PositionGetDouble(POSITION_SWAP);
   }
   return entries;
}

double FloatingOurPnl()
{
   double value = 0.0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber) continue;
      value += PositionGetDouble(POSITION_PROFIT) + PositionGetDouble(POSITION_SWAP);
   }
   return value;
}

bool DailyRiskAllowsAnotherTrade()
{
   double today_net = 0.0;
   int entries = CountOurEntriesToday(today_net);
   if(entries < 0)
   {
      Print("LM AUTO TRADER: Could not read today's trade history. New order blocked.");
      return false;
   }
   if(entries >= InpMaxTradesPerDay)
   {
      Print("LM AUTO TRADER: Daily trade-count limit reached.");
      return false;
   }
   double balance = AccountInfoDouble(ACCOUNT_BALANCE);
   double starting_balance = balance - (today_net - FloatingOurPnl());
   if(starting_balance <= 0.0) starting_balance = AccountInfoDouble(ACCOUNT_EQUITY);
   double max_loss_cash = starting_balance * InpMaxDailyLossPercent / 100.0;
   if(today_net <= -max_loss_cash)
   {
      Print("LM AUTO TRADER: Daily loss limit reached. New orders are blocked until the next broker-server day.");
      return false;
   }
   return true;
}

bool CalculateSafeVolume(const string symbol, const bool is_buy, const double market_price,
                         const double stop_loss, double &volume_out)
{
   double equity = AccountInfoDouble(ACCOUNT_EQUITY);
   if(equity <= 0.0) return false;
   double risk_cash = equity * InpRiskPercent / 100.0 * LM_RISK_BUFFER;
   ENUM_ORDER_TYPE order_type = is_buy ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   double one_lot_loss = 0.0;
   if(!OrderCalcProfit(order_type, symbol, 1.0, market_price, stop_loss, one_lot_loss))
   {
      Print("LM AUTO TRADER: Broker could not calculate stop-loss exposure. Trade blocked.");
      return false;
   }
   if(one_lot_loss >= 0.0 || !MathIsValidNumber(one_lot_loss)) return false;
   double raw_volume = risk_cash / MathAbs(one_lot_loss);
   double volume = RoundVolumeDown(symbol, raw_volume);
   if(volume <= 0.0)
   {
      Print("LM AUTO TRADER: Safe position size is below broker minimum or exceeds no configured volume.");
      return false;
   }
   double actual_loss = 0.0;
   if(!OrderCalcProfit(order_type, symbol, volume, market_price, stop_loss, actual_loss)) return false;
   if(actual_loss >= 0.0 || MathAbs(actual_loss) > risk_cash * 1.001) return false;

   double margin = 0.0;
   if(!OrderCalcMargin(order_type, symbol, volume, market_price, margin))
   {
      Print("LM AUTO TRADER: Broker could not calculate required margin. Trade blocked.");
      return false;
   }
   double free_margin = AccountInfoDouble(ACCOUNT_MARGIN_FREE);
   if(margin <= 0.0 || margin > free_margin * 0.50)
   {
      Print("LM AUTO TRADER: Insufficient free-margin safety buffer. Trade blocked.");
      return false;
   }
   volume_out = volume;
   return true;
}

bool ClaimSignal(const string signal_id)
{
   string body = StringFormat(
      "{\"action\":\"claim\",\"signal_id\":\"%s\",\"account_login\":%I64d,\"broker_server\":\"%s\"}",
      signal_id, AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)));
   string response;
   int status = HttpRequest("POST", "", body, g_device_token, response);
   if(status != 200)
   {
      if(status != 400) Print("LM AUTO TRADER: Signal claim failed (HTTP ", status, "). ", response);
      return false;
   }
   return (StringFind(response, "\"claimed\":true") >= 0);
}

void ReportExecution(const string signal_id, const bool executed, const ulong order_ticket,
                     const ulong position_id, const double requested_volume,
                     const double filled_volume, const double fill_price, const string reason)
{
   string body;
   if(executed)
   {
      body = StringFormat(
         "{\"action\":\"report\",\"signal_id\":\"%s\",\"status\":\"executed\","
         "\"order_ticket\":%I64u,\"position_id\":%I64u,\"requested_volume\":%.8f,"
         "\"filled_volume\":%.8f,\"fill_price\":%.10f,\"account_login\":%I64d,\"broker_server\":\"%s\"}",
         signal_id, order_ticket, position_id, requested_volume, filled_volume, fill_price,
         AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)));
   }
   else
   {
      body = StringFormat(
         "{\"action\":\"report\",\"signal_id\":\"%s\",\"status\":\"rejected\","
         "\"reason\":\"%s\",\"account_login\":%I64d,\"broker_server\":\"%s\"}",
         signal_id, JsonEscape(reason), AccountInfoInteger(ACCOUNT_LOGIN),
         JsonEscape(AccountInfoString(ACCOUNT_SERVER)));
   }
   string response;
   int status = HttpRequest("POST", "", body, g_device_token, response);
   if(status != 200) Print("LM AUTO TRADER: Execution report did not reach server. HTTP ", status, " ", response);
}

void ProcessSignal(string &fields[])
{
   if(ArraySize(fields) != 9) return;
   string signal_id = fields[1];
   string instrument = fields[2];
   string direction = fields[3];
   double signal_entry = StringToDouble(fields[4]);
   double sl = StringToDouble(fields[5]);
   double tp = StringToDouble(fields[6]);
   int confidence = (int)StringToInteger(fields[7]);
   datetime created = (datetime)StringToInteger(fields[8]);

   if(!IsTradingPermissionAvailable()) return;
   if(confidence < InpMinimumConfidence) return;
   if(created <= 0 || TimeCurrent() - created > InpMaximumSignalAgeMinutes * 60 || created > TimeCurrent() + 60) return;
   if(signal_entry <= 0.0 || sl <= 0.0 || tp <= 0.0) return;
   bool is_buy = (direction == "BUY");
   if(!is_buy && direction != "SELL") return;
   if(is_buy && !(sl < signal_entry && tp > signal_entry)) return;
   if(!is_buy && !(tp < signal_entry && sl > signal_entry)) return;

   string symbol = ResolveBrokerSymbol(instrument);
   if(symbol == "")
   {
      Print("LM AUTO TRADER: Could not resolve one unambiguous broker symbol for ", instrument, ".");
      return;
   }
   MqlTick tick;
   if(!SymbolInfoTick(symbol, tick) || tick.ask <= 0.0 || tick.bid <= 0.0) return;
   double point = SymbolInfoDouble(symbol, SYMBOL_POINT);
   int digits = (int)SymbolInfoInteger(symbol, SYMBOL_DIGITS);
   if(point <= 0.0) return;
   double market_price = is_buy ? tick.ask : tick.bid;
   double spread_points = (tick.ask - tick.bid) / point;
   if(spread_points > InpMaxSpreadPoints)
   {
      Print("LM AUTO TRADER: Spread filter blocked ", symbol, ".");
      return;
   }
   if(MathAbs(market_price - signal_entry) / point > InpMaxEntryDeviationPoints)
   {
      Print("LM AUTO TRADER: Price moved outside the allowed entry deviation for ", symbol, ". No chasing.");
      return;
   }
   sl = NormalizeDouble(sl, digits);
   tp = NormalizeDouble(tp, digits);
   if(is_buy && !(sl < tick.bid && tp > tick.ask)) return;
   if(!is_buy && !(sl > tick.ask && tp < tick.bid)) return;
   long stops_level = SymbolInfoInteger(symbol, SYMBOL_TRADE_STOPS_LEVEL);
   if(stops_level > 0)
   {
      if(MathAbs(market_price - sl) / point < stops_level || MathAbs(tp - market_price) / point < stops_level)
      {
         Print("LM AUTO TRADER: Broker stop-distance rules block this setup.");
         return;
      }
   }
   if(CountOurOpenPositions() >= InpMaxOpenPositions) return;
   if(HasAnyPositionOnSymbol(symbol))
   {
      Print("LM AUTO TRADER: An existing position already uses ", symbol, ". No netting/hedging collision allowed.");
      return;
   }
   if(!DailyRiskAllowsAnotherTrade()) return;

   double volume = 0.0;
   if(!CalculateSafeVolume(symbol, is_buy, market_price, sl, volume)) return;
   if(!ClaimSignal(signal_id)) return;

   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpMaximumSlippagePoints);
   if(!g_trade.SetTypeFillingBySymbol(symbol))
   {
      ReportExecution(signal_id, false, 0, 0, volume, 0, 0, "Broker filling mode could not be configured.");
      return;
   }
   string comment = "LM-" + StringSubstr(signal_id, 0, 20);
   bool sent = is_buy ? g_trade.Buy(volume, symbol, 0.0, sl, tp, comment)
                      : g_trade.Sell(volume, symbol, 0.0, sl, tp, comment);
   uint retcode = g_trade.ResultRetcode();
   bool filled = sent && (retcode == TRADE_RETCODE_DONE || retcode == TRADE_RETCODE_DONE_PARTIAL);
   if(!filled)
   {
      string reason = StringFormat("Broker rejected the order. Retcode=%u; %s", retcode, g_trade.ResultRetcodeDescription());
      ReportExecution(signal_id, false, 0, 0, volume, 0, 0, reason);
      Print("LM AUTO TRADER: ", reason);
      return;
   }

   ulong deal_ticket = g_trade.ResultDeal();
   ulong order_ticket = g_trade.ResultOrder();
   if(order_ticket == 0) order_ticket = deal_ticket;
   ulong position_id = 0;
   double filled_volume = g_trade.ResultVolume();
   double fill_price = g_trade.ResultPrice();
   if(deal_ticket > 0 && HistoryDealSelect(deal_ticket))
   {
      position_id = (ulong)HistoryDealGetInteger(deal_ticket, DEAL_POSITION_ID);
      if(filled_volume <= 0.0) filled_volume = HistoryDealGetDouble(deal_ticket, DEAL_VOLUME);
      if(fill_price <= 0.0) fill_price = HistoryDealGetDouble(deal_ticket, DEAL_PRICE);
   }
   ReportExecution(signal_id, true, order_ticket, position_id, volume,
                   MathMax(filled_volume, 0.001), MathMax(fill_price, market_price), "");
   Print("LM AUTO TRADER: Executed ", direction, " ", symbol, " volume=", DoubleToString(filled_volume, 2),
         " SL=", DoubleToString(sl, digits), " TP1=", DoubleToString(tp, digits),
         " risk cap=", DoubleToString(InpRiskPercent, 2), "%");
}

void PollServer()
{
   if(g_device_token == "") return;
   string response;
   int status = HttpRequest("GET", "?action=poll", "", g_device_token, response);
   if(status != 200)
   {
      if(status != 401) Print("LM AUTO TRADER: Signal polling failed. HTTP ", status, " ", response);
      return;
   }
   string lines[];
   int line_count = StringSplit(response, StringGetCharacter("\n", 0), lines);
   if(line_count <= 0) return;
   g_server_live_enabled = false;
   for(int i = 0; i < line_count; i++)
   {
      string line = lines[i];
      StringTrimLeft(line);
      StringTrimRight(line);
      if(line == "") continue;
      string fields[];
      int count = StringSplit(line, StringGetCharacter("|", 0), fields);
      if(count <= 0) continue;
      if(fields[0] == "STATE")
      {
         g_server_live_enabled = (StringFind(line, "LIVE=1") >= 0);
         if(count >= 2 && fields[1] != "ACTIVE" && fields[1] != "AUTO_DISABLED")
            Print("LM AUTO TRADER: Server state: ", line);
      }
      else if(fields[0] == "SIGNAL")
      {
         ProcessSignal(fields);
         return;
      }
   }
}


#include "LM_SCALPER_ENGINE.mqh"

void SyncAccountSnapshot()
{
   if(g_device_token == "") return;

   string positions_json = "";
   int included = 0;
   for(int i = PositionsTotal() - 1; i >= 0 && included < 50; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0) continue;
      ulong magic = (ulong)PositionGetInteger(POSITION_MAGIC);
      if(magic != InpMagicNumber) continue;

      ulong position_id = (ulong)PositionGetInteger(POSITION_IDENTIFIER);
      string symbol = PositionGetString(POSITION_SYMBOL);
      ENUM_POSITION_TYPE position_type = (ENUM_POSITION_TYPE)PositionGetInteger(POSITION_TYPE);
      string direction = (position_type == POSITION_TYPE_BUY ? "BUY" : "SELL");
      double volume = PositionGetDouble(POSITION_VOLUME);
      double price_open = PositionGetDouble(POSITION_PRICE_OPEN);
      double stop_loss = PositionGetDouble(POSITION_SL);
      double take_profit = PositionGetDouble(POSITION_TP);
      double profit = PositionGetDouble(POSITION_PROFIT);
      double swap = PositionGetDouble(POSITION_SWAP);
      datetime opened_at = (datetime)PositionGetInteger(POSITION_TIME);

      if(included > 0) positions_json += ",";
      positions_json += StringFormat(
         "{\"ticket\":%I64u,\"position_id\":%I64u,\"symbol\":\"%s\",\"direction\":\"%s\","
         "\"volume\":%.8f,\"price_open\":%.10f,\"stop_loss\":%.10f,\"take_profit\":%.10f,"
         "\"profit\":%.8f,\"swap\":%.8f,\"magic_number\":%I64u,\"opened_at_epoch\":%I64d}",
         ticket, position_id, JsonEscape(symbol), direction, volume, price_open,
         stop_loss, take_profit, profit, swap, magic, (long)opened_at);
      included++;
   }

   string body = StringFormat(
      "{\"action\":\"snapshot\",\"account_login\":%I64d,\"broker_server\":\"%s\","
      "\"balance\":%.8f,\"equity\":%.8f,\"floating_profit\":%.8f,\"credit\":%.8f,"
      "\"margin\":%.8f,\"free_margin\":%.8f,\"margin_level\":%.8f,"
      "\"currency\":\"%s\",\"leverage\":%I64d,\"terminal_connected\":%s,"
      "\"terminal_build\":%I64d,\"positions\":[%s]}",
      AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)),
      AccountInfoDouble(ACCOUNT_BALANCE), AccountInfoDouble(ACCOUNT_EQUITY),
      AccountInfoDouble(ACCOUNT_PROFIT), AccountInfoDouble(ACCOUNT_CREDIT),
      AccountInfoDouble(ACCOUNT_MARGIN), AccountInfoDouble(ACCOUNT_MARGIN_FREE),
      AccountInfoDouble(ACCOUNT_MARGIN_LEVEL), JsonEscape(AccountInfoString(ACCOUNT_CURRENCY)),
      AccountInfoInteger(ACCOUNT_LEVERAGE),
      (TerminalInfoInteger(TERMINAL_CONNECTED) ? "true" : "false"),
      TerminalInfoInteger(TERMINAL_BUILD), positions_json);

   string response;
   int status = HttpRequest("POST", "", body, g_device_token, response);
   if(status != 200)
      Print("LM AUTO TRADER: Account telemetry sync failed. HTTP ", status, " ", response);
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
      if(deal_time < g_last_deal_time || (deal_time == g_last_deal_time && ticket <= g_last_deal_ticket)) continue;
      bool deal_synced = true;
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
               "{\"action\":\"deal\",\"magic_number\":%I64u,\"deal_ticket\":%I64u,\"position_id\":%I64u,"
               "\"symbol\":\"%s\",\"deal_entry\":\"%s\",\"deal_type\":\"%s\",\"volume\":%.8f,"
               "\"price\":%.10f,\"profit\":%.8f,\"commission\":%.8f,\"swap\":%.8f,"
               "\"deal_time_epoch\":%I64d,\"account_login\":%I64d,\"broker_server\":\"%s\"}",
               InpMagicNumber, ticket, position_id, JsonEscape(symbol), entry, deal_type, volume,
               price, profit, commission, swap, (long)deal_time,
               AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)));
            string response;
            int status = HttpRequest("POST", "", body, g_device_token, response);
            deal_synced = (status == 200 || status == 409);
            if(!deal_synced)
               Print("LM AUTO TRADER: Deal history sync failed for ticket ", ticket, ". HTTP ", status,
                     ". Cursor retained so it can retry.");
         }
      }
      if(!deal_synced) break;
      g_last_deal_time = deal_time;
      g_last_deal_ticket = ticket;
      changed = true;
   }
   if(changed) SaveState();
}

int OnInit()
{
   if(InpRiskPercent < 0.1 || InpRiskPercent > 1.0 ||
      InpMaxDailyLossPercent < 0.5 || InpMaxDailyLossPercent > 5.0 ||
      InpMaxOpenPositions < 1 || InpMaxOpenPositions > 3 ||
      InpMaxTradesPerDay < 1 || InpMaxTradesPerDay > 10 ||
      InpMaximumLot < 0.01 || InpMaximumLot > 5.0 ||
      InpMinimumConfidence < 50 || InpMinimumConfidence > 100 ||
      InpMaximumSignalAgeMinutes < 1 || InpMaximumSignalAgeMinutes > 120 ||
      InpMaxEntryDeviationPoints < 1 || InpMaxEntryDeviationPoints > 2000 ||
      InpMaxSpreadPoints < 1 || InpMaxSpreadPoints > 2000 ||
      InpMaxSpreadFxPoints < 1 || InpMaxSpreadFxPoints > 2000 ||
      InpMaxSpreadGoldPoints < 1 || InpMaxSpreadGoldPoints > 2000 ||
      InpMaxHoldingMinutes < 1 || InpMaxHoldingMinutes > 1440 ||
      InpNewsBlockMinutes < 0 || InpNewsBlockMinutes > 240 ||
      InpProfitTargetUSD < 0.0 || InpProfitTargetUSD > 1000000.0 ||
      InpProfitTargetCycle < 1 ||
      InpMaximumSlippagePoints < 0 || InpMaximumSlippagePoints > 1000 ||
      InpPollIntervalSeconds < 5 || InpPollIntervalSeconds > 60)
   {
      Print("LM AUTO TRADER: One or more risk settings are outside permitted limits.");
      return INIT_PARAMETERS_INCORRECT;
   }
   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpMaximumSlippagePoints);
   LoadState();
   if(g_device_token == "")
      Print("LM AUTO TRADER: Waiting for direct account authentication from LM Analyzer. Enter broker, server, login and MT5 password in the app; the connector will provision this terminal's token.");
   if(InpProfitTargetUSD > 0.0 && AccountInfoString(ACCOUNT_CURRENCY) != "USD")
   {
      Print("LM AUTO TRADER: The persistent $50 profit target currently requires a USD-denominated account. Trading startup blocked.");
      return INIT_FAILED;
   }
   if(InpUseAutonomousScalper && !InitScalperIndicators())
      Print("LM AUTO TRADER: No scalping symbols are ready. Check broker symbols and M1/M5 history.");
   if(g_device_token != "" && !ConfigureServer())
      Print("LM AUTO TRADER: Risk settings could not be synchronized; no trades will be opened until sync succeeds.");
   ProfitTargetIsLocked();
   EventSetTimer(InpPollIntervalSeconds);
   Print("LM AUTO TRADER initialized. Auto trading: ", (InpEnableAutoTrading ? "ON" : "OFF"),
         ". Account type: ", AccountModeText(), ". Waiting for app-authorized account token if not yet provisioned.");
   if(g_device_token == "")
      Print("LM AUTO TRADER is waiting for the password-authenticated account connector. No trades will be opened.");
   else if(!InpEnableAutoTrading)
      Print("LM AUTO TRADER account is provisioned but idle. Start trading from the app.");
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   ReleaseScalperIndicators();
   if(g_device_token != "" && reason == REASON_REMOVE)
   {
      // Disable server execution only when the user deliberately removes the EA.
      string body = StringFormat(
         "{\"action\":\"configure\",\"account_login\":%I64d,\"broker_server\":\"%s\","
         "\"auto_trade_enabled\":false,\"risk_per_trade\":%.4f,\"max_daily_loss_percent\":%.4f,"
         "\"max_open_positions\":%d,\"max_trades_per_day\":%d,\"max_lot\":%.4f,"
         "\"min_confidence\":%d,\"max_signal_age_minutes\":%d,"
         "\"max_entry_deviation_points\":%d,\"max_spread_points\":%d}",
         AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)),
         InpRiskPercent, InpMaxDailyLossPercent, InpMaxOpenPositions, InpMaxTradesPerDay,
         InpMaximumLot, InpMinimumConfidence, InpMaximumSignalAgeMinutes,
         InpMaxEntryDeviationPoints, InpMaxSpreadPoints);
      string response;
      HttpRequest("POST", "", body, g_device_token, response);
   }
   SaveState();
}



datetime g_last_news_command_poll = 0;

double NewsNormalizeVolume(const string symbol, const double value)
{
   double step = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
   if(step <= 0.0) return 0.0;
   int digits = 0;
   double x = step;
   while(digits < 8 && MathAbs(x - MathRound(x)) > 0.00000001)
   {
      x *= 10.0;
      digits++;
   }
   return NormalizeDouble(MathFloor(value / step + 0.000000001) * step, digits);
}

void ReportNewsCommand(const string command_id, const string status,
                       const string reason, const ulong ticket1, const ulong ticket2)
{
   if(g_device_token == "" || command_id == "") return;
   string body;
   if(status == "placed")
   {
      body = StringFormat(
         "{\"action\":\"news_report\",\"account_login\":%I64d,\"broker_server\":\"%s\","
         "\"command_id\":\"%s\",\"status\":\"placed\",\"order_tickets\":[%I64u,%I64u]}",
         AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)),
         JsonEscape(command_id), ticket1, ticket2);
   }
   else
   {
      body = StringFormat(
         "{\"action\":\"news_report\",\"account_login\":%I64d,\"broker_server\":\"%s\","
         "\"command_id\":\"%s\",\"status\":\"rejected\",\"reason\":\"%s\"}",
         AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)),
         JsonEscape(command_id), JsonEscape(reason));
   }
   string response;
   int http = HttpRequest("POST", "", body, g_device_token, response);
   if(http != 200)
      Print("LM AUTO TRADER NEWS: Could not report command ", command_id,
            ". HTTP ", http, ". Check backend status before retrying.");
}

bool PlaceConfirmedNewsPendingOrders(const string command_id,
                                     const string symbol,
                                     const string direction,
                                     const string order_type_text,
                                     const double entry_raw,
                                     const double stop_raw,
                                     const double tp1_raw,
                                     const double tp2_raw,
                                     const double risk_percent,
                                     const double max_lot,
                                     const datetime expiry,
                                     ulong &ticket1,
                                     ulong &ticket2,
                                     string &failure)
{
   ticket1 = 0;
   ticket2 = 0;
   failure = "";

   if(!AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) ||
      !TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) ||
      !MQLInfoInteger(MQL_TRADE_ALLOWED))
   {
      failure = "MT5 terminal or account trading permission is disabled.";
      return false;
   }
   if(AccountModeText() == "real" && !InpAllowLiveTrading)
   {
      failure = "Live-account order permission is disabled in the EA settings.";
      return false;
   }
   if(!SymbolSelect(symbol, true))
   {
      failure = "The news instrument is not available in Market Watch.";
      return false;
   }

   MqlTick tick;
   if(!SymbolInfoTick(symbol, tick) || tick.ask <= 0.0 || tick.bid <= 0.0 || tick.ask < tick.bid)
   {
      failure = "A valid broker quote is not available for the news instrument.";
      return false;
   }

   int digits = (int)SymbolInfoInteger(symbol, SYMBOL_DIGITS);
   double point = SymbolInfoDouble(symbol, SYMBOL_POINT);
   double entry = NormalizeDouble(entry_raw, digits);
   double sl = NormalizeDouble(stop_raw, digits);
   double tp1 = NormalizeDouble(tp1_raw, digits);
   double tp2 = NormalizeDouble(tp2_raw, digits);
   if(point <= 0.0 || entry <= 0.0 || sl <= 0.0 || tp1 <= 0.0 || tp2 <= 0.0)
   {
      failure = "The confirmed news setup contains invalid prices.";
      return false;
   }

   ENUM_ORDER_TYPE pending_type;
   if(order_type_text == "BUY_STOP" && direction == "BUY") pending_type = ORDER_TYPE_BUY_STOP;
   else if(order_type_text == "BUY_LIMIT" && direction == "BUY") pending_type = ORDER_TYPE_BUY_LIMIT;
   else if(order_type_text == "SELL_STOP" && direction == "SELL") pending_type = ORDER_TYPE_SELL_STOP;
   else if(order_type_text == "SELL_LIMIT" && direction == "SELL") pending_type = ORDER_TYPE_SELL_LIMIT;
   else
   {
      failure = "The confirmed direction and pending-order type do not match.";
      return false;
   }

   if(direction == "BUY" && !(sl < entry && tp1 > entry && tp2 > tp1))
   {
      failure = "BUY entry, stop-loss and target geometry is invalid.";
      return false;
   }
   if(direction == "SELL" && !(sl > entry && tp1 < entry && tp2 < tp1))
   {
      failure = "SELL entry, stop-loss and target geometry is invalid.";
      return false;
   }

   double min_distance = (double)SymbolInfoInteger(symbol, SYMBOL_TRADE_STOPS_LEVEL) * point;
   if(min_distance < point) min_distance = point;
   if(MathAbs(entry - sl) < min_distance ||
      MathAbs(entry - tp1) < min_distance ||
      MathAbs(entry - tp2) < min_distance)
   {
      failure = "The confirmed news levels violate the broker minimum stop distance.";
      return false;
   }
   if(pending_type == ORDER_TYPE_BUY_STOP && entry < tick.ask + min_distance)
   {
      failure = "BUY STOP entry is no longer above the current ask by the broker minimum distance.";
      return false;
   }
   if(pending_type == ORDER_TYPE_BUY_LIMIT && entry > tick.ask - min_distance)
   {
      failure = "BUY LIMIT entry is no longer below the current ask by the broker minimum distance.";
      return false;
   }
   if(pending_type == ORDER_TYPE_SELL_STOP && entry > tick.bid - min_distance)
   {
      failure = "SELL STOP entry is no longer below the current bid by the broker minimum distance.";
      return false;
   }
   if(pending_type == ORDER_TYPE_SELL_LIMIT && entry < tick.bid + min_distance)
   {
      failure = "SELL LIMIT entry is no longer above the current bid by the broker minimum distance.";
      return false;
   }

   if(expiry <= TimeTradeServer() + 10)
   {
      failure = "The confirmed news order window has already expired.";
      return false;
   }
   long expiration_modes = SymbolInfoInteger(symbol, SYMBOL_EXPIRATION_MODE);
   if((expiration_modes & SYMBOL_EXPIRATION_SPECIFIED) == 0)
   {
      failure = "This broker does not support specified-expiration pending orders for the instrument.";
      return false;
   }

   double risk = AccountInfoDouble(ACCOUNT_EQUITY) * risk_percent / 100.0 * LM_RISK_BUFFER;
   if(risk <= 0.0 || risk_percent <= 0.0 || max_lot <= 0.0)
   {
      failure = "The account risk budget or maximum lot is invalid.";
      return false;
   }
   double one_lot_loss = 0.0;
   ENUM_ORDER_TYPE market_side = (direction == "BUY" ? ORDER_TYPE_BUY : ORDER_TYPE_SELL);
   if(!OrderCalcProfit(market_side, symbol, 1.0, entry, sl, one_lot_loss))
   {
      failure = "The broker could not calculate the loss at the confirmed stop-loss.";
      return false;
   }
   one_lot_loss = MathAbs(one_lot_loss);
   if(one_lot_loss <= 0.0)
   {
      failure = "The confirmed stop-loss does not produce a valid risk estimate.";
      return false;
   }

   double volume_min = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MIN);
   double volume_max = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MAX);
   double volume_step = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
   if(volume_min <= 0.0 || volume_step <= 0.0 || volume_max < volume_min)
   {
      failure = "Broker volume limits are unavailable.";
      return false;
   }
   double requested_total = MathMin(max_lot, MathMin(volume_max, risk / one_lot_loss));
   double total_volume = NewsNormalizeVolume(symbol, requested_total);
   double volume1 = NewsNormalizeVolume(symbol, total_volume / 2.0);
   double volume2 = NewsNormalizeVolume(symbol, total_volume - volume1);
   if(volume1 < volume_min || volume2 < volume_min)
   {
      failure = "The account risk budget is too small for two separate TP1/TP2 orders at this broker's minimum lot.";
      return false;
   }

   double margin1 = 0.0, margin2 = 0.0;
   if(!OrderCalcMargin(pending_type, symbol, volume1, entry, margin1) ||
      !OrderCalcMargin(pending_type, symbol, volume2, entry, margin2))
   {
      failure = "The broker could not calculate pending-order margin.";
      return false;
   }
   if(margin1 + margin2 > AccountInfoDouble(ACCOUNT_MARGIN_FREE))
   {
      failure = "Insufficient free margin for both news pending orders.";
      return false;
   }

   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpMaximumSlippagePoints);
   g_trade.SetTypeFillingBySymbol(symbol);
   string short_id = StringSubstr(command_id, 0, 8);
   string comment1 = "LM NEWS " + short_id + " TP1";
   string comment2 = "LM NEWS " + short_id + " TP2";
   bool first_ok = false;
   bool second_ok = false;

   if(pending_type == ORDER_TYPE_BUY_STOP)
   {
      first_ok = g_trade.BuyStop(volume1, entry, symbol, sl, tp1, ORDER_TIME_SPECIFIED, expiry, comment1);
      if(first_ok) ticket1 = g_trade.ResultOrder();
      if(first_ok && ticket1 > 0)
      {
         second_ok = g_trade.BuyStop(volume2, entry, symbol, sl, tp2, ORDER_TIME_SPECIFIED, expiry, comment2);
         if(second_ok) ticket2 = g_trade.ResultOrder();
      }
   }
   else if(pending_type == ORDER_TYPE_BUY_LIMIT)
   {
      first_ok = g_trade.BuyLimit(volume1, entry, symbol, sl, tp1, ORDER_TIME_SPECIFIED, expiry, comment1);
      if(first_ok) ticket1 = g_trade.ResultOrder();
      if(first_ok && ticket1 > 0)
      {
         second_ok = g_trade.BuyLimit(volume2, entry, symbol, sl, tp2, ORDER_TIME_SPECIFIED, expiry, comment2);
         if(second_ok) ticket2 = g_trade.ResultOrder();
      }
   }
   else if(pending_type == ORDER_TYPE_SELL_STOP)
   {
      first_ok = g_trade.SellStop(volume1, entry, symbol, sl, tp1, ORDER_TIME_SPECIFIED, expiry, comment1);
      if(first_ok) ticket1 = g_trade.ResultOrder();
      if(first_ok && ticket1 > 0)
      {
         second_ok = g_trade.SellStop(volume2, entry, symbol, sl, tp2, ORDER_TIME_SPECIFIED, expiry, comment2);
         if(second_ok) ticket2 = g_trade.ResultOrder();
      }
   }
   else
   {
      first_ok = g_trade.SellLimit(volume1, entry, symbol, sl, tp1, ORDER_TIME_SPECIFIED, expiry, comment1);
      if(first_ok) ticket1 = g_trade.ResultOrder();
      if(first_ok && ticket1 > 0)
      {
         second_ok = g_trade.SellLimit(volume2, entry, symbol, sl, tp2, ORDER_TIME_SPECIFIED, expiry, comment2);
         if(second_ok) ticket2 = g_trade.ResultOrder();
      }
   }

   if(!first_ok || ticket1 == 0 || !second_ok || ticket2 == 0)
   {
      string first_reason = g_trade.ResultRetcodeDescription();
      if(ticket1 > 0)
      {
         if(!g_trade.OrderDelete(ticket1))
            Print("LM AUTO TRADER NEWS: Rollback failed for orphan TP1 pending order #", ticket1,
                  ". Manual cancellation may be required.");
      }
      failure = "Broker rejected one or both pending orders. " + first_reason;
      return false;
   }

   Print("LM AUTO TRADER NEWS: Confirmed ", direction, " pending orders placed for ",
         symbol, ". TP1 ticket=", ticket1, ", TP2 ticket=", ticket2,
         ", expiry=", TimeToString(expiry, TIME_DATE|TIME_MINUTES));
   return true;
}

void PollConfirmedNewsCommands()
{
   if(g_device_token == "") return;
   if(TimeCurrent() - g_last_news_command_poll < 10) return;
   if(!AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) ||
      !TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) ||
      !MQLInfoInteger(MQL_TRADE_ALLOWED)) return;
   if(AccountModeText() == "real" && !InpAllowLiveTrading) return;
   g_last_news_command_poll = TimeCurrent();

   string body = StringFormat(
      "{\"action\":\"news_claim\",\"account_login\":%I64d,\"broker_server\":\"%s\"}",
      AccountInfoInteger(ACCOUNT_LOGIN), JsonEscape(AccountInfoString(ACCOUNT_SERVER)));
   string response;
   int http = HttpRequest("POST", "", body, g_device_token, response);
   if(http != 200)
   {
      if(http != 400) Print("LM AUTO TRADER NEWS: Command poll failed. HTTP ", http, " ", response);
      return;
   }

   string command_id = GetJsonString(response, "id");
   if(command_id == "") return;
   string symbol = GetJsonString(response, "symbol");
   string direction = GetJsonString(response, "direction");
   string order_type = GetJsonString(response, "order_type");
   double entry = StringToDouble(GetJsonString(response, "entry"));
   double sl = StringToDouble(GetJsonString(response, "stop_loss"));
   double tp1 = StringToDouble(GetJsonString(response, "take_profit_1"));
   double tp2 = StringToDouble(GetJsonString(response, "take_profit_2"));
   double risk_percent = StringToDouble(GetJsonString(response, "risk_percent"));
   double max_lot = StringToDouble(GetJsonString(response, "max_lot"));
   datetime expiry = (datetime)StringToInteger(GetJsonString(response, "expires_at_epoch"));

   ulong ticket1 = 0, ticket2 = 0;
   string failure = "";
   bool placed = PlaceConfirmedNewsPendingOrders(
      command_id, symbol, direction, order_type, entry, sl, tp1, tp2,
      risk_percent, max_lot, expiry, ticket1, ticket2, failure);
   if(placed)
      ReportNewsCommand(command_id, "placed", "", ticket1, ticket2);
   else
   {
      Print("LM AUTO TRADER NEWS: Pending order setup rejected for ", symbol, ". ", failure);
      ReportNewsCommand(command_id, "rejected", failure, 0, 0);
   }
}

void OnTimer()
{
   if(g_device_token == "")
   {
      // The Windows connector writes the app-issued token to this account's
      // terminal Common\\Files state file after MT5 password authentication.
      LoadState();
      if(g_device_token == "") return;
      if(!ConfigureServer())
      {
         g_device_token = "";
         Print("LM AUTO TRADER: Token was found but backend configuration failed. Waiting for connector retry.");
         return;
      }
      Print("LM AUTO TRADER: Direct MT5 account authentication completed. Backend terminal sync is active.");
   }
   if(TimeCurrent() - g_last_configure > 60) ConfigureServer();
   PollConfirmedNewsCommands();
   ManageOpenScalpPositions();
   bool profit_locked = ProfitTargetIsLocked();
   if(profit_locked) CloseAllOurPositions("persistent profit target");
   else ScanScalpingSymbols();
   if(InpUseLMAnalyzerSignals) PollServer();
   SyncOpenScalpTradeRecords();
   SyncAccountSnapshot();
   SyncRecentDeals();
}

void OnTick()
{
   // Deliberately empty. Signal polling is timer-based; no trade is initiated
   // from arbitrary chart ticks, and no unrelated/manual position is modified.
}
