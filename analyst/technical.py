"""指定日收盤後的純計算。輸入必須先由 indicators 依日曆與品質檢核。"""

from decimal import Decimal

ZERO = Decimal(0)
RATIOS = ("23.6", "38.2", "50", "61.8", "78.6", "100")
LOOKBACK = 60
SIDE = 2
MIN_GAP = 5
MIN_GAIN = Decimal("0.05")
MIN_DAYS = 2 * SIDE + MIN_GAP + 1
HOLD = 5


def mean(values):
    return sum(values, ZERO) / len(values)


def rsi_pair(closes):
    """Wilder RSI14。前日及當日都保留未捨入值，完全無變動時不定義。"""
    if len(closes) < 15:
        return None, None
    diffs = [b - a for a, b in zip(closes, closes[1:])]
    gain = mean([max(x, ZERO) for x in diffs[:14]])
    loss = mean([max(-x, ZERO) for x in diffs[:14]])

    def value():
        return 100 * gain / (gain + loss) if gain + loss else None

    previous = None
    for delta in diffs[14:]:
        previous = value()
        gain = (13 * gain + max(delta, ZERO)) / 14
        loss = (13 * loss + max(-delta, ZERO)) / 14
    return previous, value()


def relative_volume(volumes):
    """基期為當日以前二十個交易日。"""
    if len(volumes) < 21:
        return None
    base = mean(volumes[-21:-1])
    return volumes[-1] / base if base > 0 else None


def change_percent(volumes, lag):
    if lag <= 0 or len(volumes) <= lag or volumes[-lag - 1] <= 0:
        return None
    base = volumes[-lag - 1]
    return (volumes[-1] - base) * 100 / base


def swing(days, lows, highs):
    """以已確認的交替轉折選最近合格上漲段。同日雙轉折不推斷盤中先後。"""
    pivots = []
    for i in range(SIDE, len(days) - SIDE):
        neighbors = [j for j in range(i - SIDE, i + SIDE + 1) if j != i]
        lo = all(lows[i] < lows[j] for j in neighbors)
        hi = all(highs[i] > highs[j] for j in neighbors)
        if lo == hi:
            continue
        if pivots and pivots[-1][0] == lo:
            old = pivots[-1][1]
            if (lo and lows[i] >= lows[old]) or (hi and highs[i] <= highs[old]):
                continue
            pivots.pop()
        pivots.append((lo, i))

    params = dict(
        轉折左右日數=SIDE, 最低間隔=MIN_GAP, 最低漲幅百分比=str(MIN_GAIN * 100), 最長視窗=LOOKBACK
    )
    for j in range(len(pivots) - 1, 0, -1):
        is_low, top = pivots[j]
        if is_low:
            continue
        bottom = pivots[j - 1][1]
        low, high = lows[bottom], highs[top]
        if top - bottom < MIN_GAP or high < low * (1 + MIN_GAIN):
            continue
        info = params | dict(
            起日=days[bottom],
            低點=str(low),
            低點確認日=days[bottom + SIDE],
            迄日=days[top],
            高點=str(high),
            高點確認日=days[top + SIDE],
            交易日間隔=top - bottom,
        )
        if min(lows[bottom + 1 :]) < low:
            return info | dict(有效=False, 理由="已跌破波段低點")
        if max(highs[bottom:top]) > high or max(highs[top + 1 :]) > high:
            return info | dict(有效=False, 理由="高點已被超越，等待新轉折確認")
        return info | dict(有效=True, 理由="最近確認的低高轉折符合間隔、漲幅且未破底或突破高點")
    return params | dict(有效=False, 理由="沒有符合轉折、間隔與漲幅的上漲波段")


def retracements(wave):
    if not wave["有效"]:
        return {}
    high, low = Decimal(wave["高點"]), Decimal(wave["低點"])
    return {p: high - (high - low) * Decimal(p) / 100 for p in RATIOS}


def stabilization(days, closes, lows, highs, wave, levels, momentum_up, volume_up):
    """評估本日狀態，不回填轉折確認日前的結果。"""
    details = dict(動能回升=momentum_up, 成交量高於前二十日均量=volume_up, 初步有效日數=HOLD)
    # 先有確定波段，再找回測支撐、收盤回升的交易日。
    start = max(days.index(wave["高點確認日"]), len(days) - 1 - HOLD)
    for i in range(start, len(days)):
        if not closes[i - 2] > closes[i - 1] < closes[i]:
            continue
        for ratio, support in levels.items():
            if not lows[i] <= support <= closes[i]:
                continue
            # 初步日只選當日收復的最高一層。後續失守不能把門檻移到較低一層。
            if min(closes[i:]) < support:
                break
            breakout = i < len(days) - 1 and closes[-1] > highs[i]
            details.update(
                初步日=days[i],
                支撐比例=ratio,
                支撐價=str(support),
                初步日高點=str(highs[i]),
                收盤突破初步日高點=breakout,
            )
            if breakout and momentum_up and volume_up:
                return "確認訊號", details
            return "初步止跌", details
    return "尚未止跌", details


def ema_series(values, period):
    """以首 n 筆算術平均初始化，結果第一筆對應第 n 日。"""
    if type(period) is not int or period < 1:
        raise ValueError("EMA 期間必須是正整數")
    if len(values) < period:
        return []
    result = [mean(values[:period])]
    for value in values[period:]:
        result.append(result[-1] + (value - result[-1]) * 2 / (period + 1))
    return result


def macd(fast, slow):
    """EMA12 從第 12 日開始，慢線及 DIF 從第 26 日開始。"""
    if len(slow) < 9:
        raise ValueError("MACD 需要至少 34 個收盤價")
    differences = [x - y for x, y in zip(fast[14:], slow, strict=True)]
    signal = ema_series(differences, 9)
    return differences[-1], signal[-1], differences[-1] - signal[-1], signal[0]


def bollinger(closes):
    if len(closes) != 20:
        raise ValueError("布林通道需要連續 20 個收盤價")
    middle = mean(closes)
    width = mean([(v - middle) ** 2 for v in closes]).sqrt() * 2
    return middle + width, middle, middle - width
