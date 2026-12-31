"""Plot recorded canonical Up/Yes best quotes for a collected market slug."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path

from server.backtesting.replay.archive_inputs import Market, digest


def find_market(slug: str, root: Path, dataset: Path | None = None):
    candidates = [dataset / "dataset.json"] if dataset else sorted(root.rglob("dataset.json"))
    matches = []
    for path in candidates:
        metadata = json.loads(path.read_text())
        for market in metadata.get("markets", []):
            if market["slug"] == slug:
                matches.append((path.parent, metadata, market))
    if not matches:
        raise ValueError(f"No collected order-book dataset contains {slug!r} under {dataset or root}")
    if len(matches) > 1:
        print(f"Found {len(matches)} copies; using {matches[0][0]}. Use --dataset to choose another.")
    return matches[0]


def read_quotes(dataset: Path, metadata: dict, market: dict, side: str):
    """Read explicit quote fields or full snapshots; never infer quotes from trades."""
    filename = metadata.get("events_file", "events.jsonl")
    if filename not in {"events.jsonl", "events.jsonl.gz"}:
        raise ValueError("Unsupported events filename")
    path = dataset / filename
    if digest(path) != metadata["events_sha256"]:
        raise ValueError("Dataset checksum mismatch")

    token = Market.from_dict(market).yes_token
    field = f"best_{side}"
    level_field = f"{side}s"
    empty_sentinel = 0 if side == "bid" else 1
    selector = max if side == "bid" else min
    quotes = []
    opener = gzip.open if filename.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if event["market"] != market["condition_id"] or event["token"] != token:
                continue
            if not market["start_us"] <= event["received_us"] < market["end_us"]:
                continue
            payload = event["payload"]
            if event["kind"] == "book":
                levels = payload[level_field]
                if isinstance(levels, str):
                    levels = json.loads(levels)
                normalized = [
                    (float(level["price"]), float(level["size"]))
                    if isinstance(level, dict)
                    else (float(level[0]), float(level[1]))
                    for level in levels
                ]
                quote = selector((price for price, size in normalized if size > 0), default=None)
            elif event["kind"] in {"price_change", "best_bid_ask"} and payload.get(field) is not None:
                quote = float(payload[field])
                if quote == empty_sentinel:
                    quote = None
            else:
                continue
            if quote is not None and not 0 < quote < 1:
                raise ValueError(f"Invalid reported {side}: {quote}")
            hour, _, sequence = event["identity"].rpartition(":")
            quotes.append(
                (
                    event["received_us"],
                    event["exchange_us"],
                    hour,
                    int(sequence) if sequence.isdigit() else -1,
                    event["identity"],
                    quote,
                )
            )
    quotes.sort(key=lambda quote: quote[:-1])
    by_time = {}
    for quote in quotes:
        by_time[quote[0]] = quote[-1]
    outcome = market["outcomes"][market["tokens"].index(token)]
    return list(by_time.items()), len(quotes), outcome


def plot_ask(quotes, slug: str, max_points: int | None):
    import pandas as pd
    import plotly.express as px

    rows = [(timestamp, quote) for timestamp, quote in quotes if quote is not None]
    if not rows:
        raise ValueError("This market has no recorded ask quotes inside its trading window")
    frame = pd.DataFrame(rows, columns=["timestamp_us", "best_ask"])
    frame["timestamp"] = (frame["timestamp_us"] // 1000).astype("int64")
    frame["ts"] = pd.to_datetime(frame["timestamp"], unit="ms", utc=True)
    frame = frame.sort_values("timestamp")
    if max_points is not None and len(frame) > max_points:
        frame = frame.iloc[:: max(1, len(frame) // max_points)].copy()
    figure = px.line(
        frame,
        x="ts",
        y="best_ask",
        title=f"Best Ask Over Time ({slug})",
        hover_data={"ts": True, "best_ask": True, "timestamp": True},
    )
    figure.update_layout(xaxis_title="Time", yaxis_title="Best Ask", template="plotly_white")
    grid = dict(showgrid=True, gridcolor="rgba(0, 0, 0, 0.4)", gridwidth=1)
    figure.update_xaxes(dtick=30000, **grid)
    figure.update_yaxes(dtick=0.1, range=[0, 1], **grid)
    return figure, len(rows)


def plot_bid(quotes, market: dict, outcome: str, max_gap_seconds: float, show: bool):
    import matplotlib

    if not show:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    if not any(quote is not None for _, quote in quotes):
        raise ValueError("This market has no recorded bid quotes inside its trading window")
    times, prices = [], []
    start, end = market["start_us"], market["end_us"]
    for index, (timestamp, quote) in enumerate(quotes):
        times.append((timestamp - start) / 1e6)
        prices.append(float("nan") if quote is None else quote)
        next_time = quotes[index + 1][0] if index + 1 < len(quotes) else end
        expiry = min(next_time, timestamp + max_gap_seconds * 1e6, end)
        times.append((expiry - start) / 1e6)
        prices.append(float("nan") if quote is None else quote)
        if expiry < next_time:
            times.append((expiry - start) / 1e6)
            prices.append(float("nan"))
    figure, axis = plt.subplots(figsize=(12, 5), layout="constrained")
    axis.step(times, prices, where="post", color="#2563eb", linewidth=1.2)
    axis.set(
        xlim=(0, (end - start) / 1e6),
        ylim=(0, 1),
        xlabel="Seconds after market opening (receive time)",
        ylabel=f"{outcome} best bid ($ per share)",
        title=(f"{market['slug']}\n"
               f"{datetime.fromtimestamp(start / 1e6, timezone.utc):%Y-%m-%d %H:%M UTC}"),
    )
    axis.yaxis.set_major_formatter("${x:.2f}")
    axis.grid(alpha=0.2)
    figure.text(
        0.01,
        0.005,
        f"Recorded quotes, not execution-validated depth. Gaps > {max_gap_seconds:g}s are broken. Source: PendulumFlow.",
        fontsize=8,
        color="#555555",
    )
    return figure


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug", help="For example btc-updown-5m-1788811500")
    parser.add_argument("--side", choices=("bid", "ask"), required=True)
    parser.add_argument("--data-root", type=Path, default=Path("server/backtesting/data"))
    parser.add_argument("--dataset", type=Path, help="Folder containing dataset.json")
    parser.add_argument("--out", type=Path, help="Ask: HTML. Bid: PNG, SVG, or PDF")
    parser.add_argument("--max-points", type=int, help="Downsample a dense ask plot")
    parser.add_argument("--max-gap-seconds", type=float, default=5, help="Break bid lines after this gap")
    parser.add_argument("--show", action="store_true", help="Also open the bid plot interactively")
    args = parser.parse_args()
    if args.max_points is not None and args.max_points <= 0:
        parser.error("--max-points must be positive")
    if args.max_gap_seconds <= 0:
        parser.error("--max-gap-seconds must be positive")
    try:
        dataset, metadata, market = find_market(args.slug, args.data_root, args.dataset)
        quotes, observations, outcome = read_quotes(dataset, metadata, market, args.side)
        if args.side == "ask":
            figure, plotted = plot_ask(quotes, args.slug, args.max_points)
            print(f"Dataset: {dataset}\nQuotes: {observations:,} ({plotted:,} non-empty)")
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                figure.write_html(args.out, include_plotlyjs="cdn")
                print(f"Saved: {args.out.resolve()}")
            figure.show()
        else:
            figure = plot_bid(quotes, market, outcome, args.max_gap_seconds, args.show)
            output = args.out or Path("server/backtesting/results/plots") / f"{args.slug}_best_bid.png"
            output.parent.mkdir(parents=True, exist_ok=True)
            figure.savefig(output, dpi=160)
            print(f"Dataset: {dataset}\nQuotes: {observations:,}\nGraph: {output.resolve()}")
            if args.show:
                import matplotlib.pyplot as plt
                plt.show()
            import matplotlib.pyplot as plt
            plt.close(figure)
    except (ValueError, OSError, ImportError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
