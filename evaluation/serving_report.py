"""Render serving evidence offline and optionally log it to local MLflow."""

import argparse
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

from pydantic import BaseModel


ARTIFACTS = ("manifest.json", "summary.json", "requests.csv", "gpu.csv", "telemetry.json")


class Options(BaseModel):
    runs: list[Path]
    output: Path
    mlflow_uri: str | None = None


def load_runs(paths: list[Path]) -> list[dict]:
    result = []
    for path in paths:
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
        result.append({"run": path.name, "manifest": manifest, "summary": summary})
    return result


def plot_runs(runs, output):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    matplotlib.rcParams["svg.hashsalt"] = "inspector-a2"
    measured = [run for run in runs if run["summary"]["status"] == "ok" and run["summary"].get("metrics")]
    labels = [f'{r["manifest"]["profile"]}\n{r["summary"]["metrics"]["max_in_flight"]} in flight'
              for r in measured]
    metrics = [r["summary"]["metrics"] for r in measured]
    fig, axes = plt.subplots(1, 3, figsize=(max(11, len(labels) * 2.35), 4.4), layout="constrained")
    values = [("Completed throughput", "Requests / s", [m["requests_per_second"] for m in metrics]),
              ("Client E2E, p95", "Seconds", [m["e2e_seconds"]["p95"] for m in metrics]),
              ("Client TTFT, p95", "Seconds", [m["ttft_seconds"]["p95"] for m in metrics])]
    for axis, (title, unit, series) in zip(axes, values):
        present = [(i, value) for i, value in enumerate(series) if value is not None]
        if present:
            positions, numbers = zip(*present)
            bars = axis.bar(positions, numbers, color="#26766c")
            axis.bar_label(bars, fmt="%.3f", padding=3)
        axis.set_xticks(range(len(labels)), labels, fontsize=8)
        axis.set_ylabel(unit)
        axis.set_title(title)
        axis.margins(y=0.23)
        if not present:
            axis.text(0.5, 0.5, "No measurement", ha="center", va="center", transform=axis.transAxes)
    fig.suptitle("Document AI Inspector · A2 serving baseline")
    fig.savefig(output / "serving-comparison.svg", metadata={"Date": None})
    plt.close(fig)


def log_runs(paths, runs, uri, output):
    from mlflow import MlflowClient

    target = urlsplit(uri)
    if not (uri.startswith("sqlite:///") or
            (target.scheme == "http" and target.hostname in {"localhost", "127.0.0.1", "::1"}
             and target.username is None and target.password is None and not target.query and not target.fragment)):
        raise ValueError("use SQLite or a loopback MLflow server")
    client = MlflowClient(tracking_uri=uri)
    experiment = client.get_experiment_by_name("serving-a2")
    location = (output / "mlflow-artifacts").resolve().as_uri() if uri.startswith("sqlite:///") else None
    experiment_id = experiment.experiment_id if experiment else client.create_experiment(
        "serving-a2", artifact_location=location,
    )
    receipts = []
    for path, item in zip(paths, runs):
        manifest, summary = item["manifest"], item["summary"]
        spec = manifest["profile_config"]
        run = client.create_run(experiment_id, tags={"benchmark.synthetic_only": "true",
                                "benchmark.status": summary["status"]}, run_name=item["run"])
        run_id = run.info.run_id
        try:
            params = {key: manifest.get(key) for key in ("engine", "model", "profile", "image_digest",
                                                         "model_revision", "git_sha", "server_max_seqs")}
            params.update(spec, runtime_version=summary.get("runtime_version"))
            for key, value in params.items():
                if value is not None:
                    client.log_param(run_id, key, str(value))
            metrics = summary.get("metrics", {})
            for key in ("successful", "error_fraction", "max_in_flight", "requests_per_second",
                        "input_tokens_per_second", "output_tokens_per_second"):
                if metrics.get(key) is not None:
                    client.log_metric(run_id, key, metrics[key])
            for key in ("e2e_seconds", "ttft_seconds", "tpot_seconds"):
                if (value := metrics.get(key, {}).get("p95")) is not None:
                    client.log_metric(run_id, key + "_p95", value)
            for name in ARTIFACTS:
                client.log_artifact(run_id, str(path / name))
            client.set_terminated(run_id, "FINISHED" if summary["status"] == "ok" else "FAILED")
        except Exception:
            client.set_terminated(run_id, "FAILED")
            raise
        receipts.append({"run": item["run"], "mlflow_run_id": run_id})
    return receipts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--mlflow-uri")
    options = Options.model_validate(vars(parser.parse_args(argv)))
    try:
        runs = load_runs(options.runs)
        options.output.mkdir(parents=True, exist_ok=True)
        (options.output / "summary.json").write_text(json.dumps(runs, indent=2) + "\n", encoding="utf-8")
        plot_runs(runs, options.output)
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        print(json.dumps({"status": "failed", "error": "report_generation_failed"}))
        return 2
    if options.mlflow_uri:
        try:
            receipts = log_runs(options.runs, runs, options.mlflow_uri, options.output)
        except Exception:
            print(json.dumps({"status": "failed", "error": "mlflow_tracking_failed", "local_report_saved": True}))
            return 1
        (options.output / "tracking.json").write_text(json.dumps(receipts, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "ok", "runs": len(runs)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
