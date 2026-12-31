"""Observation-time BTC features and future official TWAP60 targets.

Run from the repository root with --output pointing to a new directory.
Bounded backward-only filling; no future interpolation or receipt-time causality.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from server.backtesting.tools.build_reference_dataset import sha256

HORIZONS = (5, 10, 20, 30, 60, 120, 300)
SPOT_LAGS = (1, 5, 10, 20, 30, 60, 120, 300)
VOL_WINDOWS = (10, 30, 60, 120, 300)
GAP_LAGS = (5, 10, 30, 60)
MIN_VOL_COVERAGE = 0.95
FEATURES = (["spot", "twap60"] + [f"spot_return_{k}s" for k in SPOT_LAGS]
            + [f"twap60_return_{k}s" for k in HORIZONS]
            + [f"spot_rv_{k}s" for k in VOL_WINDOWS] + ["gap"]
            + [f"gap_change_{k}s" for k in GAP_LAGS])


def calculate(frame: pd.DataFrame, max_age: int = 2) -> pd.DataFrame:
    """Input is a complete one-second UTC grid, including NaNs for missing prices."""
    if not isinstance(frame.index, pd.DatetimeIndex) or not frame.index.is_unique:
        raise ValueError("Expected unique DatetimeIndex")
    if len(frame) > 1 and not (frame.index.to_series().diff().iloc[1:] == pd.Timedelta(seconds=1)).all():
        raise ValueError("Input must include every second, including missing observations")
    raw = frame.copy()
    frame = frame.copy()
    out = raw.copy()
    for feed in ("spot", "twap60"):
        observed = raw[feed].notna()
        last = pd.Series(frame.index, index=frame.index).where(observed).ffill()
        age = (pd.Series(frame.index, index=frame.index) - last).dt.total_seconds()
        frame[feed] = raw[feed].ffill().where(age <= max_age)
        out[feed] = frame[feed]
        out[f"{feed}_age_seconds"] = age
        out[f"{feed}_filled"] = ~observed & frame[feed].notna()
        receipt = f"{feed}_received_at"
        if receipt in out:
            out[receipt] = raw[receipt].where(observed).ffill().where(frame[feed].notna())
        out[f"{feed}_filled_seconds_300s"] = out[f"{feed}_filled"].rolling(301, min_periods=1).sum()
    # Candidate anchors require actual observations in both feeds.
    out["row_valid"] = raw.twap60.notna() & raw.spot.notna()
    for feed, lags in (("spot", SPOT_LAGS), ("twap60", HORIZONS)):
        for k in lags:
            out[f"{feed}_return_{k}s"] = np.log(frame[feed] / frame[feed].shift(k))
    r = np.log(frame.spot / frame.spot.shift(1))
    filled_return = r.notna() & (out.spot_filled | out.spot_filled.shift(1).eq(True))
    for k in VOL_WINDOWS:
        count = r.notna().rolling(k, min_periods=k).sum()
        ready = (np.arange(len(frame)) >= k) & count.ge(np.ceil(MIN_VOL_COVERAGE * k))
        squared_sum = r.pow(2).rolling(k, min_periods=1).sum()
        out[f"spot_rv_{k}s"] = np.sqrt(squared_sum * k / count).where(ready)
        out[f"spot_rv_{k}s_valid_intervals"] = count
        out[f"spot_rv_{k}s_coverage"] = count / k
        out[f"spot_rv_{k}s_filled_intervals"] = filled_return.rolling(k, min_periods=k).sum()
    out["gap"] = np.log(frame.spot / frame.twap60)
    for k in GAP_LAGS:
        out[f"gap_change_{k}s"] = (out.gap - out.gap.shift(k))
    out["features_valid"] = out[FEATURES].notna().all(axis=1)
    out["retained"] = out.row_valid & out.features_valid
    # Piecewise-constant spot on [u,u+1): integral over [t-60,t).
    out["reconstructed_twap60"] = frame.spot.shift(1).rolling(60, min_periods=60).mean()
    out["reconstruction_error_bps"] = 10000 * np.log(out.reconstructed_twap60 / frame.twap60)
    for h in HORIZONS:
        valid = out.row_valid & frame.twap60.shift(-h).notna()
        out[f"valid_{h}s"] = valid
        out[f"target_age_seconds_{h}s"] = out.twap60_age_seconds.shift(-h).where(valid)
        out[f"target_filled_{h}s"] = (out.twap60_filled.shift(-h).eq(True) & valid)
        out[f"target_timestamp_{h}s"] = pd.Series(frame.index + pd.Timedelta(seconds=h), index=frame.index).where(valid)
        ret = np.log(frame.twap60.shift(-h) / raw.twap60).where(valid)
        out[f"return_{h}s"] = ret
        out[f"up_{h}s"] = (ret > 0).astype("Int8").where(valid)
        if h < 60:
            overlap = frame.spot.shift(1).rolling(60 - h, min_periods=60 - h).sum()
            predicted = (overlap + h * frame.spot) / 60
        else:
            predicted = frame.spot
        baseline = np.log(predicted / raw.twap60).where(out.row_valid)
        out[f"flat_spot_return_{h}s"] = baseline
        out[f"residual_{h}s"] = ret - baseline
    return out


def write_parquet(con, frame, path):
    con.register("output_frame", frame)
    con.execute("COPY output_frame TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(path)])
    con.unregister("output_frame")


def missing_periods(series: pd.Series, feed: str) -> pd.DataFrame:
    missing = series.isna().to_numpy()
    starts = np.flatnonzero(missing & ~np.r_[False, missing[:-1]])
    ends = np.flatnonzero(missing & ~np.r_[missing[1:], False])
    return pd.DataFrame({"feed": feed, "missing_start": series.index[starts],
                         "missing_end": series.index[ends], "missing_seconds": ends - starts + 1})


def load_feed(con, paths, feed):
    con.execute("CREATE OR REPLACE TEMP TABLE raw AS SELECT * FROM read_parquet(?)", [[str(p) for p in paths]])
    audit = con.execute("""SELECT count(*) AS raw_rows,
        count(*) FILTER(WHERE observationsTimestamp IS NULL) null_timestamps,
        count(*) FILTER(WHERE observationsTimestamp <> date_trunc('second', observationsTimestamp)) subsecond_timestamps,
        count(*) FILTER(WHERE try_cast(price AS DECIMAL(38,0)) IS NULL OR try_cast(price AS DECIMAL(38,0))<=0) invalid_prices,
        count(*) FILTER(WHERE receiveMicrosecondTimestamp IS NULL) missing_receipt,
        count(*) FILTER(WHERE receiveMicrosecondTimestamp<observationsTimestamp) negative_receipt_delay,
        quantile_cont(epoch(receiveMicrosecondTimestamp-observationsTimestamp),[0.5,0.99]) receipt_delay_seconds
        FROM raw""").fetchdf().iloc[0].to_dict()
    if audit["null_timestamps"] or audit["subsecond_timestamps"]:
        raise ValueError(f"{feed}: expected whole-second observations; inspect timestamps before alignment")
    frame = con.execute("""SELECT observationsTimestamp,
        CASE WHEN count(DISTINCT try_cast(price AS DECIMAL(38,0)))=1
          AND count(*) FILTER(WHERE try_cast(price AS DECIMAL(38,0)) IS NULL OR try_cast(price AS DECIMAL(38,0))<=0)=0
          THEN cast(min(try_cast(price AS DECIMAL(38,0))) AS DOUBLE)/1e18 END price,
        min(receiveMicrosecondTimestamp) received,
        count(*) reports, count(DISTINCT try_cast(price AS DECIMAL(38,0))) distinct_prices
        FROM raw GROUP BY observationsTimestamp ORDER BY observationsTimestamp""").fetchdf()
    audit["duplicates_collapsed"] = int((frame.reports - 1).sum())
    audit["conflicting_observations"] = int((frame.distinct_prices > 1).sum())
    audit["first_observation"] = str(frame.observationsTimestamp.min())
    audit["last_observation"] = str(frame.observationsTimestamp.max())
    audit["spacing_seconds_quantiles"] = frame.observationsTimestamp.diff().dt.total_seconds().quantile([0,.5,.95,.99,1]).to_dict()
    frame = frame.set_index("observationsTimestamp")[["price", "received"]]
    frame.index = frame.index.tz_localize("UTC")
    frame["received"] = frame.received.dt.tz_localize("UTC")
    return frame.rename(columns={"price": feed, "received": f"{feed}_received_at"}), audit


def json_default(value):
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    return str(value)


def build(root: Path, output: Path, max_age: int = 2):
    output.mkdir(parents=True, exist_ok=False)
    (output / "daily").mkdir()
    con = duckdb.connect()
    con.execute("SET threads=4")
    con.execute("SET TimeZone='UTC'")
    sources, audits, frames = [], {}, []
    for feed in ("spot", "twap60"):
        paths = sorted((root / "chainlink" / feed / "BTCUSD").glob("*.parquet"))
        if not paths:
            raise ValueError(f"No {feed} files")
        for path in paths:
            sources.append({"path": str(path.resolve()), "bytes": path.stat().st_size, "sha256": sha256(path)})
        frame, audits[feed] = load_feed(con, paths, feed)
        frames.append(frame)
        print(f"Loaded {feed}: {len(frame):,} observation timestamps", flush=True)
    start = min(f.index.min() for f in frames)
    end = max(f.index.max() for f in frames)
    grid = pd.date_range(start, end, freq="s", name="observationsTimestamp")
    frame = pd.concat(frames, axis=1).reindex(grid)
    gaps = pd.concat([missing_periods(frame[feed], feed) for feed in ("spot", "twap60")], ignore_index=True)
    write_parquet(con, gaps, output / "missing_periods.parquet")
    summaries, runs, reconstruction = [], [], []
    for day in pd.date_range(start.normalize(), end.normalize(), freq="D"):
        tomorrow = day + pd.Timedelta(days=1)
        chunk = frame.loc[day-pd.Timedelta(seconds=300 + max_age):tomorrow+pd.Timedelta(seconds=300)]
        values = calculate(chunk, max_age)
        values = values.loc[(values.index >= day) & (values.index < tomorrow)]
        retained = values.loc[values.retained]
        write_parquet(con, retained.reset_index(), output / "daily" / f"{day:%Y-%m-%d}.parquet")
        summary = {"date": str(day.date()), "grid_rows": len(values), "retained_rows": len(retained), "feature_valid_rows": int(retained.features_valid.sum()),
                   "excluded_rows": int((~values.retained).sum()),
                   "observed_anchor_rows": int(values.row_valid.sum()),
                   "observed_anchors_missing_features": int((values.row_valid & ~values.features_valid).sum())}
        for feed in ("spot", "twap60"):
            summary[f"{feed}_filled_anchor_rows"] = int(retained[f"{feed}_filled"].sum())
            summary[f"{feed}_missing_seconds"] = int(frame.loc[values.index, feed].isna().sum())
        for feature in FEATURES:
            summary[f"missing_{feature}"] = int((values.row_valid & values[feature].isna()).sum())
        for k in VOL_WINDOWS:
            summary[f"partial_rv_{k}s_rows"] = int(retained[f"spot_rv_{k}s_coverage"].lt(1).sum())
        # Day-bounded intervals make both retained and excluded periods inspectable.
        flags = values.retained.to_numpy()
        boundaries = np.r_[0, np.flatnonzero(flags[1:] != flags[:-1]) + 1, len(flags)]
        for a,b in zip(boundaries[:-1], boundaries[1:]):
            runs.append({"start": values.index[a], "end": values.index[b-1], "seconds": int(b-a), "retained": bool(flags[a])})
        errors = retained.reconstruction_error_bps.dropna().to_numpy()
        reconstruction.extend(errors.tolist())
        for h in HORIZONS:
            summary[f"valid_{h}s"] = int(retained[f"valid_{h}s"].sum())
            summary[f"filled_target_{h}s"] = int(retained[f"target_filled_{h}s"].sum())
            summary[f"missing_target_{h}s"] = int((~retained[f"valid_{h}s"]).sum())
            summary[f"ties_{h}s"] = int(retained[f"return_{h}s"].eq(0).sum())
        summaries.append(summary)
        print(f"{day.date()}: {len(retained):,}/{len(values):,} retained rows", flush=True)
    daily = pd.DataFrame(summaries)
    write_parquet(con, daily, output / "coverage_by_day.parquet")
    write_parquet(con, pd.DataFrame(runs), output / "feature_coverage_periods.parquet")
    totals = {col: int(daily[col].sum()) for col in daily if col != "date"}
    manifest = {"schema_version": 4, "created_at": datetime.now(timezone.utc).isoformat(),
        "builder_sha256": sha256(Path(__file__)), "sources": sources, "source_audit": audits,
        "features": FEATURES, "horizons_seconds": HORIZONS,
        "policy": {"clock": "observationsTimestamp, UTC; instantaneous availability assumed; receipt retained only as metadata",
          "alignment": f"Exact seconds; backward-only forward fill up to {max_age}s age; real spot AND TWAP anchors only",
          "features": "Returns and gap changes need endpoints only. Retain only actual anchors with all 27 features available, after 300s warmup; no stretched windows.",
          "volatility": "sqrt(k/n * sum(valid 1-second log spot returns squared over (t-k,t])); n>=ceil(0.95*k). Coverage counted after bounded filling; unannualized. Record valid and filled interval counts.",
          "gap": "log(spot/twap60); gap_change_k=gap_t-gap_t-k",
          "targets": "Official log(twap60_t+h/twap60_t); nullable up=int(return>0); real current endpoint; future endpoint may use bounded prior observations; interior gaps irrelevant; target age/fill flags recorded",
          "baseline": "Piecewise-constant spot integral over [t+h-60,t) plus h*spot_t for h<60, divided by 60; spot_t for h>=60",
          "residual": "return_h-flat_spot_return_h; reconstructed baseline is a proxy, not official TWAP",
          "gaps": f"Carry prior prices at most {max_age}s; longer outages are left missing. Endpoint features ignore interior gaps. RV allows at most 5% missing intervals and is scaled, assuming similar squared returns in missing intervals.",
          "partitions": "UTC days; 300s plus fill-age historical padding, 300s future padding; no model splits or normalization"},
        "totals": totals,
        "reconstruction_error_bps": ({"n": len(reconstruction), "mean": float(np.mean(reconstruction)),
           "mae": float(np.mean(np.abs(reconstruction))), "abs_p99": float(np.quantile(np.abs(reconstruction), .99))} if reconstruction else {}),
        "versions": {"duckdb": duckdb.__version__, "numpy": np.__version__, "pandas": pd.__version__}}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2, default=json_default) + "\n")
    lines = ["# BTC observation-time predictive dataset", "", f"Coverage: {start} to {end}.",
        f"Retained {totals['retained_rows']:,} of {totals['grid_rows']:,} seconds ({totals['retained_rows']/totals['grid_rows']:.2%}). Complete-feature rows: {totals['feature_valid_rows']:,}.",
        "", f"Short missing periods use prior values with at most {max_age}s age. Real spot AND TWAP anchors only; short-gap filling permitted inside features and at future target endpoints, with target age/fill flags. Rows require all 27 features; return/gap features need endpoints only; volatility requires 95% interval coverage and scales by window length / valid intervals. Baselines and future targets retain separate availability. Receipt-time delays are NOT enforced.",
        "Overlapping rows are not independent samples. Exclusions can bias regime coverage; validate by day before fitting models.",
        "", "## Source issues", ""]
    for feed in ("spot", "twap60"):
        g = gaps[gaps.feed == feed]
        lines.append(f"- {feed}: {len(g):,} missing/invalid periods, {int(g.missing_seconds.sum()):,} missing seconds, longest {int(g.missing_seconds.max()) if len(g) else 0}s; {audits[feed]['duplicates_collapsed']} duplicate timestamp reports collapsed; {audits[feed]['conflicting_observations']} conflicts excluded.")
    lines += ["", "## Exclusions and volatility approximations", "",
        f"Actual both-feed anchors: {totals['observed_anchor_rows']:,}. Excluded for unavailable features: {totals['observed_anchors_missing_features']:,}.",
        "Missing-feature counts overlap; they must not be summed.", "", "| Feature | Unavailable at observed anchors |", "|---|---:|"]
    for feature in FEATURES:
        if totals[f"missing_{feature}"]:
            lines.append(f"| {feature} | {totals[f'missing_{feature}']:,} |")
    lines += ["", "| Volatility window | Retained rows with less than 100% interval coverage |", "|---|---:|"]
    for k in VOL_WINDOWS:
        lines.append(f"| {k}s | {totals[f'partial_rv_{k}s_rows']:,} |")
    lines += ["", "## Usable labels", "", "| Horizon | Valid rows | Filled endpoints | Missing targets | Exact ties |", "|---|---:|---:|---:|---:|"]
    for h in HORIZONS:
        lines.append(f"| {h}s | {totals[f'valid_{h}s']:,} | {totals[f'filled_target_{h}s']:,} | {totals[f'missing_target_{h}s']:,} | {totals[f'ties_{h}s']:,} |")
    lines += ["", "## Daily coverage", "", "| UTC day | Grid seconds | Retained | Complete features | Valid 10s targets | Valid 300s targets |", "|---|---:|---:|---:|---:|---:|"]
    for s in summaries:
        lines.append(f"| {s['date']} | {s['grid_rows']:,} | {s['retained_rows']:,} | {s['feature_valid_rows']:,} | {s['valid_10s']:,} | {s['valid_300s']:,} |")
    lines += ["", "## Longest missing periods", "", "| Feed | First missing second | Last missing second | Missing seconds |", "|---|---|---|---:|"]
    for row in gaps.nlargest(20, "missing_seconds").itertuples():
        lines.append(f"| {row.feed} | {row.missing_start} | {row.missing_end} | {row.missing_seconds} |")
    lines += ["", "## Baseline reconstruction", "", json.dumps(manifest['reconstruction_error_bps']),
        "", "Errors compare the trailing piecewise-constant spot proxy with official TWAP60 where the proxy and official TWAP are available. Baseline forecasts remain approximate.",
        "", "Full intervals: missing_periods.parquet and feature_coverage_periods.parquet. Daily counts: coverage_by_day.parquet. Sources, formulas, audits and versions: manifest.json."]
    (output / "report.md").write_text("\n".join(lines) + "\n")
    con.close()
    print(json.dumps(totals, indent=2), flush=True)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("server/backtesting/data/pmdata"))
    parser.add_argument("--output", type=Path, required=True, help="New output directory; existing directories are refused")
    parser.add_argument("--max-age-seconds", type=int, choices=range(0, 6), default=2)
    args = parser.parse_args()
    build(args.root, args.output, args.max_age_seconds)
