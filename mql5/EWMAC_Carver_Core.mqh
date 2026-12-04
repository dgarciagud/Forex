//| Cálculo común de los indicadores EWMAC_Carver: mismas fórmulas que live/strategies/ewmac_qqq.py (cartera,
//| multiplicadores por lado y capital min(CapitalEUR, equity)). No envía órdenes.
input int    FastSpan        = 8;        // regla 1: EMA rápida
input int    SlowSpan        = 32;       // regla 1: EMA lenta
input double FcScalar        = 69.45;    // regla 1: escalar
input bool   UseCombo        = true;     // forecast combinado con la regla 2
input int    FastSpan2       = 16;       // regla 2: EMA rápida
input int    SlowSpan2       = 64;       // regla 2: EMA lenta
input double FcScalar2       = 46.62;    // regla 2: escalar
input double Fdm             = 1.035;    // multiplicador del forecast combinado
input double FcCap           = 20.0;
input double Tau             = 0.20;
input double BufferFrac      = 0.10;
input double MinBufferUnits  = 1.0;
input double MaxLeverage     = 3.0;
input double MultLargos      = 0.4733;   // multiplicador de la cartera para largos (config_cartera.toml)
input double MultCortos      = 0.3802;   // multiplicador de la cartera para cortos
input double CapitalEUR      = 1727;     // se usa min(CapitalEUR, equity), como live.cartera; 0 = equity
input double CapitalUSDFijo  = 0.0;      // capital en USD (0 = equity actual de la cuenta)
input string ConvSymbol      = "EURUSD";
input double FixedFx         = 1.16;
input int    StartHM         = 1630;
input int    LastHM          = 2255;
input int    EarlyCloseHM    = 1955;
input string ExtraEarlyDays  = "";
input int    MaxBars         = 5000;     // velas M5 calculadas
input int    VolDays         = 2600;
input long   Magic           = 280001;   // mágico de QQQ en live.cartera (271127 = EA antiguo)
input double MaxSpread       = 0.07;

#define WARM 301
double cF1[], cF2[], cF[], cPos[], cVol[], cLo[], cHi[], cT[];
double cE0[], cE1[], cE2[], cE3[];
int    cStart = 0;

int HM(datetime t) { MqlDateTime s; TimeToStruct(t, s); return s.hour * 100 + s.min; }
datetime Day0(datetime t) { return t - (t % 86400); }
double Clip(double x, double c) { return MathMax(-c, MathMin(c, x)); }

bool IsEarlyCloseDay(datetime t)
{
   MqlDateTime s; TimeToStruct(t, s);
   if(s.mon == 11 && s.day_of_week == 5 && s.day >= 23 && s.day <= 29) return true;
   bool monThu = (s.day_of_week >= 1 && s.day_of_week <= 4);
   if(monThu && ((s.mon == 7 && s.day == 3) || (s.mon == 12 && s.day == 24))) return true;
   return ExtraEarlyDays != "" && StringFind(ExtraEarlyDays, TimeToString(t, TIME_DATE)) >= 0;
}

double CapUSD()
{
   if(CapitalUSDFijo > 0) return CapitalUSDFijo;
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   if(CapitalEUR > 0) eq = MathMin(CapitalEUR, eq);
   if(AccountInfoString(ACCOUNT_CURRENCY) == SymbolInfoString(_Symbol, SYMBOL_CURRENCY_PROFIT)) return eq;
   double fx = 0.0;
   if(ConvSymbol != "") fx = SymbolInfoDouble(ConvSymbol, SYMBOL_BID);
   return eq * (fx > 0 ? fx : FixedFx);
}

//--- posición real del EA (solo lectura)
double RealPos()
{
   double net = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong tk = PositionGetTicket(i);
      if(tk == 0 || PositionGetString(POSITION_SYMBOL) != _Symbol || PositionGetInteger(POSITION_MAGIC) != Magic) continue;
      double vol = PositionGetDouble(POSITION_VOLUME);
      net += (PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? vol : -vol);
   }
   return net;
}

//--- calcula las últimas MaxBars velas; índice del gráfico con 0 = la más antigua
bool CoreCompute(const int total, const datetime &time[], const double &close[])
{
   MqlRates d[];
   ArraySetAsSeries(d, false);
   int nd = CopyRates(_Symbol, PERIOD_D1, 1, VolDays, d);
   if(nd < 60 || total < WARM + 100) return false;
   double sig[], hist[];                                    // sig[i]: σ conocida tras el cierre del día d[i]
   ArrayResize(sig, nd); ArrayInitialize(sig, 0.0);
   ArrayResize(hist, nd);
   int nh = 0, k = 0;
   double sum = 0, m = 0, v = 0, a = 2.0 / 33.0;
   for(int i = 1; i < nd; i++)
   {
      double r = d[i].close / d[i - 1].close - 1.0;
      if(k == 0) { m = r; v = r * r; }
      else { double dm = r - m; m += a * dm; v = (1 - a) * (v + a * dm * dm); }
      k++;
      if(k < 20) continue;
      hist[nh] = MathSqrt(v); nh++;
      sum += hist[nh - 1];
      if(nh > 2500) sum -= hist[nh - 2501];
      if(i >= 59) sig[i] = 0.7 * hist[nh - 1] + 0.3 * sum / MathMin(nh, 2500);
   }
   ArrayResize(cE0, total); ArrayResize(cE1, total); ArrayResize(cE2, total); ArrayResize(cE3, total);
   ArrayResize(cF1, total); ArrayResize(cF2, total); ArrayResize(cF, total); ArrayResize(cPos, total);
   ArrayResize(cVol, total); ArrayResize(cLo, total); ArrayResize(cHi, total); ArrayResize(cT, total);
   ArrayInitialize(cF1, 0); ArrayInitialize(cF2, 0); ArrayInitialize(cF, 0); ArrayInitialize(cPos, 0);
   ArrayInitialize(cVol, 0); ArrayInitialize(cLo, 0); ArrayInitialize(cHi, 0); ArrayInitialize(cT, 0);
   cStart = MathMax(0, total - MaxBars);
   double al[4], e[4];
   al[0] = 2.0 / (FastSpan + 1.0);  al[1] = 2.0 / (SlowSpan + 1.0);
   al[2] = 2.0 / (FastSpan2 + 1.0); al[3] = 2.0 / (SlowSpan2 + 1.0);
   ArrayInitialize(e, close[cStart]);
   double cap = CapUSD();
   double contr = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_CONTRACT_SIZE);
   double step  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   if(step <= 0 || contr <= 0) return false;
   double cur = 0;
   int j = 0;
   for(int i = cStart; i < total; i++)
   {
      int hm = HM(time[i]);
      bool cash = (hm >= StartHM && hm <= LastHM);
      if(i == cStart || Day0(time[i]) != Day0(time[i - 1])) cur = 0;
      // 1) posición durante la vela i: se decide con la vela anterior, ya cerrada
      if(cash && i >= cStart + WARM)
      {
         datetime day = Day0(time[i]);
         while(j + 1 < nd && Day0(d[j + 1].time) < day) j++;
         double s = (Day0(d[j].time) < day) ? sig[j] : 0.0;
         cVol[i] = s;
         if(hm >= EarlyCloseHM && IsEarlyCloseDay(time[i])) cur = 0;
         else if(s > 0)
         {
            double px = close[i - 1];
            double g1 = Clip(FcScalar  * (cE0[i - 1] - cE1[i - 1]) / (s * px), FcCap);
            double g2 = Clip(FcScalar2 * (cE2[i - 1] - cE3[i - 1]) / (s * px), FcCap);
            double g  = UseCombo ? Clip((g1 + g2) / 2.0 * Fdm, FcCap) : g1;
            double wAvg = Tau / (s * 16.0), un = px * contr;
            double lev = Clip(g / 10.0 * wAvg, MaxLeverage);
            double mu = lev > 0 ? MultLargos : (lev < 0 ? MultCortos : MathMax(MultLargos, MultCortos));
            double T = lev * mu * cap / un;
            double b = MathMax(BufferFrac * wAvg * mu * cap / un, MinBufferUnits * step);
            if(cur < T - b)      cur = MathCeil((T - b) / step - 1e-9) * step;
            else if(cur > T + b) cur = MathFloor((T + b) / step + 1e-9) * step;
            cT[i] = T; cLo[i] = T - b; cHi[i] = T + b;
         }
      }
      cPos[i] = cash ? cur : 0.0;
      // 2) medias con el cierre de la vela i (solo velas de contado)
      if(cash) for(int q = 0; q < 4; q++) e[q] += al[q] * (close[i] - e[q]);
      cE0[i] = e[0]; cE1[i] = e[1]; cE2[i] = e[2]; cE3[i] = e[3];
      // 3) forecast al cierre de la vela i
      if(cVol[i] > 0)
      {
         cF1[i] = Clip(FcScalar  * (e[0] - e[1]) / (cVol[i] * close[i]), FcCap);
         cF2[i] = Clip(FcScalar2 * (e[2] - e[3]) / (cVol[i] * close[i]), FcCap);
         cF[i]  = UseCombo ? Clip((cF1[i] + cF2[i]) / 2.0 * Fdm, FcCap) : cF1[i];
      }
   }
   return true;
}
