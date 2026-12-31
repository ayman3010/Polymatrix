"""Fresh strategy factories, fold-restricted fitting, fixed execution suites."""
from __future__ import annotations

from .provenance import source_hashes

from dataclasses import asdict, dataclass
import importlib
from pathlib import Path
from typing import Callable, Iterator

from .config import Config, scenarios
from .data import Dataset, digest, write_json
from .engine import Journal, Simulator
from .evaluation import summarize
from .policy import Fold, Registry, fingerprint
from .types import Event, Label, Market, NoTrade, SECOND


@dataclass(frozen=True)
class FitData:
    """Factory receives only the training partition, with purged official labels."""

    markets: tuple[Market, ...]
    labels: tuple[Label, ...]
    events: Callable[[], Iterator[Event]]
    cutoff_us: int
    scan: Callable | None = None


def load_factory(specification: str):
    module, name = specification.split(":", 1)
    imported = importlib.import_module(module)
    source = Path(imported.__file__)
    return getattr(imported, name), {"module": specification, "source": str(source), "sha256": digest(source)}


def training_partition(dataset: Dataset, fold: Fold, max_lookback_us: int, target_horizon_us: int, config=None):
    cutoff = fold.validation_start - max(3600 * SECOND, max_lookback_us, target_horizon_us)
    labels = {l.market: l for l in dataset.labels()}
    markets = tuple(m for m in dataset.markets if m.slug in labels
                    and fold.training_example(m, m.end_us, labels[m.slug].published_us,
                                              max_lookback_us, target_horizon_us))
    allowed = {m.slug for m in markets}

    def events():
        for event in dataset.events():
            if event.receipt_us >= cutoff:
                break
            if event.kind == "venue":
                continue
            if event.market in allowed or (not event.market and event.kind in {"spot", "twap60"}
                                            and fold.train_start - max_lookback_us <= event.receipt_us):
                yield event
    def scan(observer):
        class Collect:
            def on_decision(self, view):
                observer(view)
                return []
        Simulator(markets, Collect(), config or Config(), fold.train_start, cutoff,
                  journal=Journal(retain=False), store_equity=False).run(events(), [])
    return FitData(markets, tuple(labels[m.slug] for m in markets), events, cutoff, scan)


def run(dataset: Dataset, output: Path, config: Config, *, factory_spec=None, registration=None,
        registry_path=None, fold: Fold | None = None, suite=False):
    if factory_spec and (fold is None or registration is None or registry_path is None):
        raise ValueError("Custom strategies require a chronological fold and complete preregistration")
    output.mkdir(parents=True, exist_ok=False)
    factory, strategy_code = (load_factory(factory_spec) if factory_spec else (None, {"module": "NoTrade"}))
    chosen = scenarios(config) if suite else {"baseline": config}
    infra_hashes = source_hashes()
    registry = Registry(registry_path) if registry_path else None
    registration = dict(registration or {})
    if factory_spec:
        actual = {f"{m.asset}:{(m.end_us - m.start_us) // (60 * SECOND)}m" for m in dataset.markets}
        if not actual.issubset(set(registration.get("universe", []))):
            raise ValueError("Registration universe must cover the dataset series, e.g. btc:5m")
    if registry:
        registration["strategy_source"] = strategy_code
        registration["execution_suite"] = {k: asdict(v) for k, v in chosen.items()}
        registration["infra_hashes"] = infra_hashes
        trial = registry.register(registration)
        registry.record(trial, "started", str(output))
    else:
        trial = "infrastructure_no_trade"
    if fold:
        start, end = fold.validation_start, fold.validation_end
        if not dataset.policy.start_us <= fold.train_start < fold.train_end <= dataset.policy.end_us:
            raise ValueError("Training prefix is outside the normalized bundle")
        if not dataset.policy.start_us <= start < end <= dataset.policy.end_us:
            raise ValueError("Validation partition is outside the normalized bundle")
        fit = training_partition(dataset, fold, int(registration.get("max_lookback_us", 0)),
                                 int(registration.get("target_horizon_us", 0)), config)
        markets = [m for m in dataset.markets if fold.evaluation_market(m)]
    else:
        start, end = dataset.policy.start_us, dataset.policy.end_us
        markets, fit = dataset.markets, None
    allowed = {m.slug for m in markets}
    labels = [l for l in dataset.labels() if l.market in allowed]

    def evaluation_events():
        for event in dataset.events():
            if event.market in allowed or (not event.market and start - config.history_us <= event.receipt_us < end):
                yield event

    manifest = {"trial": trial, "registration": registration, "strategy": strategy_code,
                "dataset_manifest_sha256": digest(dataset.path / "manifest.json"), "infra_hashes": infra_hashes,
                "fold": asdict(fold) if fold else None, "start_us": start, "end_us": end,
                "training_cutoff_us": fit.cutoff_us if fit else None,
                "scenarios": {k: asdict(v) for k, v in chosen.items()}}
    write_json(output / "run_manifest.json", manifest)
    summaries = {}
    try:
        for name, settings in chosen.items():
            strategy = factory(fit, registration.get("parameters", {})) if factory else NoTrade()
            if not hasattr(strategy, "on_decision"):
                raise TypeError("Factory must return a Strategy with on_decision(view)")
            journal = Journal(output / name)
            result = Simulator(markets, strategy, settings, start, end, journal=journal).run(evaluation_events(), labels)
            metrics = summarize(result, labels, start, end)
            write_json(output / name / "metrics.json", metrics)
            write_json(output / name / "result.json", result)
            summaries[name] = {k: metrics[k] for k in ("pnl_lower", "pnl_upper", "mean_daily_return", "uncertain_fills", "unknown_settlement")}
        write_json(output / "summary.json", summaries)
        if registry:
            registry.record(trial, "complete", str(output))
    except Exception as error:
        write_json(output / "failure.json", {"error": type(error).__name__, "detail": str(error)})
        if registry:
            registry.record(trial, "failed", str(error))
        raise
    return summaries
