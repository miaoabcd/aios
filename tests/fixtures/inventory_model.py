"""Daily-bar inventory experiment with bounded positions and lagged quotes."""

from decimal import Decimal


def replay(bars: list[dict[str, str | int]]) -> list[dict[str, str | int]]:
    tick = Decimal("0.1")
    cash = Decimal(0)
    position = 0
    previous = None
    last_time = -1
    trace: list[dict[str, str | int]] = []
    for bar in bars:
        start = int(bar["t"])
        low, close, high = (Decimal(str(bar[key])) for key in ("l", "c", "h"))
        if start <= last_time or not 0 < low <= close <= high:
            raise ValueError("Invalid or unordered bar")
        if previous is not None:
            # The decision uses the last completed candle and carried inventory.
            center = previous * (1 - Decimal("0.002") * position)
            bid = (center * Decimal("0.99")).quantize(tick)
            ask = (center * Decimal("1.01")).quantize(tick)
            buy = low <= bid and position < 2
            sell = high >= ask and position > -2
            # Both touches have unknown order inside one candle. Skip that bar.
            if buy and not sell:
                position += 1
                cash -= bid
            if sell and not buy:
                position -= 1
                cash += ask
            trace.append(
                {
                    "t": start,
                    "bid": str(bid),
                    "ask": str(ask),
                    "position": position,
                    "equity": str(cash + position * close),
                }
            )
        previous = close
        last_time = start
    return trace
