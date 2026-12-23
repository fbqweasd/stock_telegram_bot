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
SERIES_KEYS = stock_api.SERIES_KEYS


def _strip_today(daily, ticker):
    """Drop the current (possibly incomplete) market-local daily bar."""
    today = toss_api.market_local_date_str(time.time(), ticker)
    keep = [i for i, ts in enumerate(daily["timestamps"])
            if toss_api.market_local_date_str(ts, ticker) != today]
    return {key: [daily[key][i] for i in keep] for key in SERIES_KEYS}


def _direction_hit(recommendation, forward_return, hold_band=2.5):
    if recommendation in ("BUY", "STRONG BUY"):
        return forward_return > 0
    if recommendation in ("SELL", "STRONG SELL"):
        return forward_return < 0
    return abs(forward_return) <= hold_band


def _rate(hits, count):
    return round(hits / count * 100, 2) if count else None


def _net_forward_return(recommendation, gross_forward_return, cost_bps=10.0):
    """Subtract round-trip cost from directional signals; HOLD trades nothing."""
    if recommendation == "HOLD":
        return gross_forward_return
    return gross_forward_return - cost_bps / 100.0


def _directional_stats(evaluations):
    rows = [row for row in evaluations if row["recommendation"] != "HOLD"]
    if not rows:
        return {"count": 0, "hit_rate": None, "avg_forward_return": None}
    hits = sum(1 for row in rows
               if _direction_hit(row["recommendation"], row["forward_return"]))
    return {
        "count": len(rows),
        "hit_rate": _rate(hits, len(rows)),
        "avg_forward_return": round(
            sum(row["forward_return"] for row in rows) / len(rows), 2),
    }


def split_folds(evaluations, folds):
    """Split chronological evaluations into contiguous, roughly equal groups."""
    if not evaluations:
        return []
    folds = max(1, int(folds))
    if folds <= 1:
        return [list(evaluations)]
    base, remainder = divmod(len(evaluations), folds)
    groups = []
    start = 0
    for index in range(folds):
        size = base + (1 if index < remainder else 0)
        groups.append(list(evaluations[start:start + size]))
        start += size
    return groups


def _iter_folds(evaluations, folds):
    for fold_number, rows in enumerate(split_folds(evaluations, folds), start=1):
        if rows:
            yield fold_number, rows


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

    # HOLD는 방향성 신호가 아니므로 신뢰도 구간 검증에서 제외합니다.
    for label, low, high in CONFIDENCE_BANDS:
        rows = [row for row in evaluations
                if low <= row["confidence"] <= high
                and row["recommendation"] != "HOLD"]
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


def run_backtest(ticker, years=5, horizon=5, step=1, min_bars=120, data=None,
                 cost_bps=10.0, folds=4):
    """Run a no-look-ahead backtest for one ticker and return raw evaluations + summary."""
    daily = data or stock_api._get_daily_data(ticker, range_str=f"{years}y")
    params = {"years": years, "horizon": horizon, "step": step, "min_bars": min_bars,
              "cost_bps": cost_bps, "folds": folds}
    if not daily:
        return {"ticker": ticker, "error": "no daily data", "params": params,
                "fold_results": []}

    series = _strip_today(daily, ticker)
    closes = series["closes"]
    size = len(closes)
    if size < min_bars + horizon:
        return {"ticker": ticker, "error": f"not enough bars ({size})", "params": params,
                "fold_results": []}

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
        gross = round(forward, 4)
        recommendation = analysis["recommendation"]
        net = round(_net_forward_return(recommendation, gross, cost_bps), 4)
        evaluations.append({
            "index": t,
            "date": toss_api.market_local_date_str(series["timestamps"][t], ticker),
            "recommendation": recommendation,
            "confidence": analysis["confidence"],
            "score": analysis["score"],
            "gross_forward_return": gross,
            "forward_return": net,
        })

    fold_results = [
        {
            "fold": fold_number,
            "start_date": rows[0]["date"],
            "end_date": rows[-1]["date"],
            "results": summarize(rows),
        }
        for fold_number, rows in _iter_folds(evaluations, folds)
    ]

    return {
        "ticker": ticker,
        "params": params,
        "bars": size,
        "evaluations": evaluations,
        "results": summarize(evaluations),
        "fold_results": fold_results,
    }


def _format_result(result):
    ticker = result["ticker"]
    if result.get("error"):
        return f"{ticker}: {result['error']}"
    params = result["params"]
    summary = result["results"]
    lines = [
        f"{ticker}: {result['bars']} bars, {summary['evaluations']} evaluations "
        f"(horizon {params['horizon']}d, step {params['step']}, "
        f"cost {params.get('cost_bps', 0)} bps)",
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
    fold_rows = list(_iter_folds(result.get("evaluations", []), params.get("folds", 1)))
    if fold_rows:
        lines.append("walk-forward folds (contiguous time segments):")
        for fold_number, rows in fold_rows:
            stats = _directional_stats(rows)
            hit = f"{stats['hit_rate']:.2f}" if stats["hit_rate"] is not None else "-"
            avg = (f"{stats['avg_forward_return']:.2f}"
                   if stats["avg_forward_return"] is not None else "-")
            lines.append(f"fold {fold_number} {rows[0]['date']}~{rows[-1]['date']}: "
                         f"dir n={stats['count']} hit={hit}% avg={avg}%")
    return "\n".join(lines)


def _aggregate_folds(results, folds):
    """Combine tickers into date-disjoint walk-forward folds."""
    evaluations = [
        row for result in results if not result.get("error")
        for row in result.get("evaluations", [])
    ]
    if not evaluations:
        return [], []
    folds = max(1, int(folds))
    dates = sorted({row["date"] for row in evaluations})
    base, remainder = divmod(len(dates), folds)
    fold_summary = []
    fold_rows = []
    start = 0
    for index in range(folds):
        size = base + (1 if index < remainder else 0)
        if size <= 0:
            break
        group_dates = dates[start:start + size]
        start += size
        low, high = group_dates[0], group_dates[-1]
        combined = [row for row in evaluations if low <= row["date"] <= high]
        if not combined:
            continue
        fold_summary.append({
            "fold": index + 1,
            "start_date": low,
            "end_date": high,
            "results": summarize(combined),
        })
        fold_rows.append(combined)
    return fold_summary, fold_rows


def _fold_count(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer")
    if number < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Technical predictor backtest")
    parser.add_argument("--ticker", action="append", default=[], help="ticker (repeatable)")
    parser.add_argument("--tickers", help="comma-separated tickers")
    parser.add_argument("--years", type=int, default=5)
    parser.add_argument("--horizon", type=int, default=5)
    parser.add_argument("--step", type=int, default=1)
    parser.add_argument("--min-bars", type=int, default=120)
    parser.add_argument("--cost-bps", type=float, default=10.0,
                        help="round-trip transaction cost in basis points")
    parser.add_argument("--folds", type=_fold_count, default=4,
                        help="number of walk-forward folds (minimum 1)")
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
              "step": args.step, "min_bars": args.min_bars,
              "cost_bps": args.cost_bps, "folds": args.folds}
    results = [run_backtest(ticker, **params) for ticker in tickers]
    for result in results:
        print(_format_result(result))
        print()

    fold_summary, fold_rows = _aggregate_folds(results, args.folds)
    if fold_summary:
        print("walk-forward folds (contiguous time segments, combined across tickers):")
        for fold, rows in zip(fold_summary, fold_rows):
            stats = _directional_stats(rows)
            hit = f"{stats['hit_rate']:.2f}" if stats["hit_rate"] is not None else "-"
            avg = (f"{stats['avg_forward_return']:.2f}"
                   if stats["avg_forward_return"] is not None else "-")
            baseline = fold["results"]["baseline"].get("up_ratio")
            print(f"fold {fold['fold']} {fold['start_date']}~{fold['end_date']}: "
                  f"dir n={stats['count']} hit={hit}% avg={avg}% "
                  f"baseline up={baseline}%")
        print()

    if args.json_path:
        payload = {
            "ticker": tickers[0] if len(tickers) == 1 else None,
            "params": params,
            "results": results,
            "fold_summary": fold_summary,
        }
        with open(args.json_path, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        print(f"JSON written to {args.json_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
