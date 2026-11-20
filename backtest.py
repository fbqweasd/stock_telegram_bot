"""Repeatable backtest for the technical predictor.

Evaluates predict_buy_sell_prices on historical daily bars without look-ahead:
only bars up to the evaluation date are passed to the predictor, and the
forward return uses the close `horizon` bars later.
"""

import argparse
import json
import math
import time

import toss_api
import stock_api
import predictor

RECOMMENDATIONS = ("STRONG BUY", "BUY", "HOLD", "SELL", "STRONG SELL")
CONFIDENCE_BANDS = (("25-49", 25, 49), ("50-69", 50, 69), ("70-95", 70, 95))
SERIES_KEYS = ("timestamps", "closes", "highs", "lows", "opens", "volumes")


def _strip_today(daily, ticker):
    """Drop the current (possibly incomplete) market-local daily bar."""
    today = toss_api._market_local_date_str(time.time(), ticker)
    keep = [i for i, ts in enumerate(daily["timestamps"])
            if toss_api._market_local_date_str(ts, ticker) != today]
    return {key: [daily[key][i] for i in keep] for key in SERIES_KEYS}


def _direction_hit(recommendation, forward_return, hold_band=2.5):
    if recommendation in ("BUY", "STRONG BUY"):
        return forward_return > 0
    if recommendation in ("SELL", "STRONG SELL"):
        return forward_return < 0
    return abs(forward_return) <= hold_band


def _rate(hits, count):
    return round(hits / count * 100, 2) if count else None


def summarize(evaluations):
    summary = {
        "evaluations": len(evaluations),
        "recommendations": {},
        "baseline": {},
        "confidence_bands": {},
    }
    if not evaluations:
        return summary

    for recommendation in RECOMMENDATIONS:
        rows = [row for row in evaluations if row["recommendation"] == recommendation]
        if not rows:
            continue
        hits = sum(1 for row in rows if _direction_hit(recommendation, row["forward_return"]))
        summary["recommendations"][recommendation] = {
            "count": len(rows),
            "hit_rate": _rate(hits, len(rows)),
            "avg_forward_return": round(sum(row["forward_return"] for row in rows) / len(rows), 2),
        }

    up = sum(1 for row in evaluations if row["forward_return"] > 0)
    summary["baseline"] = {
        "up_ratio": _rate(up, len(evaluations)),
        "avg_forward_return": round(
            sum(row["forward_return"] for row in evaluations) / len(evaluations), 2),
    }

    for label, low, high in CONFIDENCE_BANDS:
        rows = [row for row in evaluations if low <= row["confidence"] <= high]
        if not rows:
            continue
        hits = sum(1 for row in rows
                   if _direction_hit(row["recommendation"], row["forward_return"]))
        summary["confidence_bands"][label] = {
            "count": len(rows),
            "hit_rate": _rate(hits, len(rows)),
            "avg_forward_return": round(sum(row["forward_return"] for row in rows) / len(rows), 2),
        }

    return summary


def run_backtest(ticker, years=5, horizon=5, step=1, min_bars=120, data=None):
    """Run a no-look-ahead backtest for one ticker and return raw evaluations + summary."""
    daily = data or stock_api._get_daily_data(ticker, range_str=f"{years}y")
    if not daily:
        return {"ticker": ticker, "error": "no daily data", "params": {
            "years": years, "horizon": horizon, "step": step, "min_bars": min_bars}}

    series = _strip_today(daily, ticker)
    closes = series["closes"]
    size = len(closes)
    params = {"years": years, "horizon": horizon, "step": step, "min_bars": min_bars}
    if size < min_bars + horizon:
        return {"ticker": ticker, "error": f"not enough bars ({size})", "params": params}

    evaluations = []
    last_t = size - horizon - 1
    for t in range(min_bars - 1, last_t + 1, step):
        stock_data = {
            "ticker": ticker,
            "currency": daily.get("currency", "USD"),
            "current_price": closes[t],
            "closes": closes[:t + 1],
            "highs": series["highs"][:t + 1],
            "lows": series["lows"][:t + 1],
            "opens": series["opens"][:t + 1],
            "volumes": series["volumes"][:t + 1],
        }
        analysis = predictor.predict_buy_sell_prices(stock_data)
        if "error" in analysis:
            continue
        forward = (closes[t + horizon] / closes[t] - 1) * 100
        if not math.isfinite(forward):
            continue
        evaluations.append({
            "index": t,
            "date": toss_api._market_local_date_str(series["timestamps"][t], ticker),
            "recommendation": analysis["recommendation"],
            "confidence": analysis["confidence"],
            "score": analysis["score"],
            "forward_return": round(forward, 4),
        })

    return {
        "ticker": ticker,
        "params": params,
        "bars": size,
        "evaluations": evaluations,
        "results": summarize(evaluations),
    }


def _format_result(result):
    ticker = result["ticker"]
    if result.get("error"):
        return f"{ticker}: {result['error']}"
    params = result["params"]
    summary = result["results"]
    lines = [
        f"{ticker}: {result['bars']} bars, {summary['evaluations']} evaluations "
        f"(horizon {params['horizon']}d, step {params['step']})",
        f"{'recommendation':<14}{'n':>6}{'hit %':>9}{'avg fwd %':>12}",
    ]
    for recommendation in RECOMMENDATIONS:
        row = summary["recommendations"].get(recommendation)
        if not row:
            continue
        hit = f"{row['hit_rate']:.2f}" if row["hit_rate"] is not None else "-"
        lines.append(f"{recommendation:<14}{row['count']:>6}{hit:>9}{row['avg_forward_return']:>12.2f}")
    baseline = summary["baseline"]
    lines.append(f"baseline up ratio: {baseline.get('up_ratio')}% / "
                 f"avg forward: {baseline.get('avg_forward_return')}%")
    for label, row in summary["confidence_bands"].items():
        lines.append(f"confidence {label}: n={row['count']}, hit={row['hit_rate']}%, "
                     f"avg={row['avg_forward_return']}%")
    return "\n".join(lines)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Technical predictor backtest")
    parser.add_argument("--ticker", action="append", default=[], help="ticker (repeatable)")
    parser.add_argument("--tickers", help="comma-separated tickers")
    parser.add_argument("--years", type=int, default=5)
    parser.add_argument("--horizon", type=int, default=5)
    parser.add_argument("--step", type=int, default=1)
    parser.add_argument("--min-bars", type=int, default=120)
    parser.add_argument("--json", dest="json_path", help="write full results as UTF-8 JSON")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    tickers = list(args.ticker)
    if args.tickers:
        tickers.extend(t for t in args.tickers.split(",") if t.strip())
    tickers = list(dict.fromkeys(t.strip().upper() for t in tickers if t.strip()))
    if not tickers:
        raise SystemExit("--ticker or --tickers is required")

    params = {"years": args.years, "horizon": args.horizon,
              "step": args.step, "min_bars": args.min_bars}
    results = [run_backtest(ticker, **params) for ticker in tickers]
    for result in results:
        print(_format_result(result))
        print()

    if args.json_path:
        payload = {
            "ticker": tickers[0] if len(tickers) == 1 else None,
            "params": params,
            "results": results,
        }
        with open(args.json_path, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        print(f"JSON written to {args.json_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
