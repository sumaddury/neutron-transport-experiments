"""Parse surface_mesh batch traces (``python -m surface_mesh.cli.batch_trace``) for notebooks.

A trace directory holds ``sample.npz`` and ``settings.json``. Unlike the CSG
traces in data/batch-convergence (running means), the per-batch arrays here
are each batch's own value; ``running_mean_se`` converts them.

    from surface_mesh_batches import load_mesh_trace
    trace = load_mesh_trace("data/surface-mesh-batches/smoke_box_r2")
    trace.df.head()
"""

from dataclasses import dataclass
import json
from pathlib import Path

import numpy as np
import pandas as pd


@dataclass
class MeshBatchTrace:
    settings: dict            # run settings (model_variant, particles, batches, seed, ...)
    coordinates: np.ndarray   # (N, 3) vertex positions, cm, mesh-local frame
    faces: np.ndarray         # (F, 3) vertex indices per triangle, outward-oriented
    flux: np.ndarray          # (B,) tally value of each batch
    gradient: np.ndarray      # (B, N, 3) dT/dx_k of each batch (vertex, xyz)
    dJ: np.ndarray            # (B, N, 3) Jacobian term of gradient
    datt: np.ndarray          # (B, N, 3) attenuation term; gradient = dJ + datt
    particles: np.ndarray     # (B,) particles in each batch (they vary under adaptive_batches)
    df: pd.DataFrame          # per batch: batch, particles, T_batch, T, T_std (running
                              # particle-weighted mean and its SE)

@dataclass
class BatchedNpz:
    names: list[str]
    metadata: dict
    df: pd.DataFrame

def load_batched(path: str) -> BatchedNpz:
    d = np.load(path)
    
    names = list(d["parameter_names"])
    metadata = json.loads(str(d["metadata"]))
    df = pd.DataFrame({
        "batch" : d["batch"],
        "T" : d["tally_mean"],
        "T_std" : d["tally_std_dev"]
    })
    for key in ("gradient", "dJ", "datt"):
        for i, name in enumerate(names):
            df[f"{key}_{name}"] = d[key][:, i]
        
    return BatchedNpz(names, metadata, df)

def running_mean_se(values, weights=None):
    """Running mean and standard error of the mean over axis 0 (SE is NaN at batch 1).

    With ``weights`` (particles per batch) the mean is particle-weighted and
    SE^2 = sum_b n_b (x_b - mean)^2 / ((B - 1) N), as in adaptive_batches.pooled.
    """
    values = np.asarray(values, dtype=float)
    shape = (-1, *([1] * (values.ndim - 1)))
    w = np.ones(len(values)) if weights is None else np.asarray(weights, dtype=float)
    b = np.arange(1, len(values) + 1).reshape(shape)
    total = np.cumsum(w).reshape(shape)
    w = w.reshape(shape)
    mean = np.cumsum(w * values, axis=0) / total
    with np.errstate(invalid="ignore", divide="ignore"):
        variance = (np.cumsum(w * values ** 2, axis=0) / total - mean ** 2) / (b - 1)
        se = np.sqrt(np.maximum(variance, 0))
    se[0] = np.nan
    return mean, se


def load_mesh_trace(directory) -> MeshBatchTrace:
    directory = Path(directory)
    settings = json.loads((directory / "settings.json").read_text())
    with np.load(directory / "sample.npz") as d:
        flux = d["batch_flux"]
        particles = (d["batch_particles"] if "batch_particles" in d.files
                     else np.full(len(flux), settings["particles"]))
        T, T_std = running_mean_se(flux, particles)
        df = pd.DataFrame({"batch": np.arange(1, len(flux) + 1), "particles": particles,
                           "T_batch": flux, "T": T, "T_std": T_std})
        return MeshBatchTrace(settings, d["coordinates"], d["faces"], flux, d["batch_gradient"],
                              d["batch_dJ"], d["batch_datt"], particles, df)


def vertex_normals(coordinates, faces):
    """Area-weighted outward unit normal at each vertex, (N, 3)."""
    x = np.asarray(coordinates)
    face_normals = np.cross(x[faces[:, 1]] - x[faces[:, 0]], x[faces[:, 2]] - x[faces[:, 0]])
    normals = np.zeros_like(x, dtype=float)
    for corner in range(3):
        np.add.at(normals, faces[:, corner], face_normals)
    return normals / np.linalg.norm(normals, axis=1, keepdims=True)


def normal_components(trace: MeshBatchTrace, values=None):
    """Per-batch derivative along each vertex normal, (B, N). Defaults to trace.gradient.

    Summing over vertices gives the derivative for moving every vertex outward
    by the same distance (dT/dr for a sphere mesh).
    """
    values = trace.gradient if values is None else values
    return np.einsum("bkc,kc->bk", values, vertex_normals(trace.coordinates, trace.faces))


def total_relative_noise(batch_gradient, weights=None):
    """Debiased total relative noise rho of the batch-mean gradient (inf while noise dominates).

    rho = sqrt(sum_i SE_i^2) / ||g||, with ||g||^2 estimated as ||mean||^2 - sum_i SE_i^2.
    ``weights`` (particles per batch) gives the particle-weighted estimate.
    """
    g = np.asarray(batch_gradient, dtype=float).reshape(len(batch_gradient), -1)
    mean, se = running_mean_se(g, weights)
    noise2 = np.sum(se[-1] ** 2)
    signal2 = np.sum(mean[-1] ** 2) - noise2
    return float(np.sqrt(noise2 / signal2)) if signal2 > 0 else np.inf


@dataclass
class OptimizationRun:
    name: str
    settings: dict             # int_run settings (particles, batches, adaptive_batches, ...)
    evaluations: pd.DataFrame  # one row per transport evaluation (see load_optimization_run)
    trials: pd.DataFrame       # one row per optimizer update


def _simulation_seconds(log_path):
    """OpenMC's 'Total time in simulation' from a transport.log, or NaN."""
    for line in Path(log_path).read_text().splitlines():
        if "Total time in simulation" in line:
            return float(line.split("=")[1].split()[0])
    return np.nan


def load_optimization_run(directory, name=None) -> OptimizationRun:
    """Parse a surface_mesh optimizer output directory (``python -m surface_mesh``).

    ``evaluations`` columns: evaluation, iteration (0 = initial mesh), mesh, T, T_std,
    T_rse, batches, particles, histories, cumulative_histories, rho (total relative
    noise of the gradient; needs record_batches), sim_seconds (OpenMC transport time),
    adaptive_status (last sizer decision, adaptive runs only).
    """
    directory = Path(directory)
    history = json.loads((directory / "history.json").read_text())
    trials = pd.DataFrame([{key: t.get(key) for key in (
        "iteration", "status", "gradient_evaluation", "candidate_evaluation",
        "predicted_change", "observed_tally_change", "difference_std_dev")}
        for t in history["trials"]])
    iteration_of = {0: 0}
    if len(trials):
        iteration_of.update(trials.dropna(subset=["candidate_evaluation"]).astype(
            {"candidate_evaluation": int}).set_index("candidate_evaluation")["iteration"].to_dict())
    rows = []
    for e in history["evaluations"]:
        if e.get("status") != "complete":
            continue
        folder = directory / e["directory"]
        with np.load(folder / "sample.npz") as s:
            weights = s["batch_particles"] if "batch_particles" in s.files else None
            rho = (total_relative_noise(s["batch_gradient"], weights)
                   if "batch_gradient" in s.files else np.nan)
            status = str(s["adaptive_status"][-1]) if "adaptive_status" in s.files else None
            histories = int(weights.sum()) if weights is not None else e["num_realizations"] * e["particles"]
        rows.append(dict(evaluation=e["index"], iteration=iteration_of.get(e["index"]),
                         mesh=e["mesh"], T=e["tally_mean"], T_std=e["tally_std_dev"],
                         batches=e["num_realizations"], particles=e["particles"], rho=rho,
                         histories=histories,
                         sim_seconds=_simulation_seconds(folder / "transport.log"),
                         adaptive_status=status))
    evaluations = pd.DataFrame(rows)
    evaluations["T_rse"] = evaluations["T_std"] / evaluations["T"].abs()
    evaluations["cumulative_histories"] = evaluations["histories"].cumsum()
    return OptimizationRun(name or directory.name, history["int_run"], evaluations, trials)


# --- adaptive_batches strategy experiments (data/adaptive-batch-strategies) ---------------

STRATEGY_ORDER = ["fixed", "sequential", "bootstrap", "geometric", "predictive", "stein"]


@dataclass
class Reference:
    """A long equal-batch run standing in for the true flux and gradient."""
    flux: float
    flux_se: float
    gradient: np.ndarray   # (3N,) flattened vertex gradient
    gradient_se2: float    # sum of squared per-element standard errors
    particles: int


def load_reference(directory, drop_largest=0) -> Reference:
    """Pool a reference trace, optionally without the ``drop_largest`` batches whose
    gradient lies farthest (squared distance) from the elementwise median batch."""
    trace = load_mesh_trace(directory)
    g = trace.gradient.reshape(len(trace.flux), -1)
    distance = np.sum((g - np.median(g, axis=0)) ** 2, axis=1)
    keep = np.sort(np.argsort(distance)[:len(g) - drop_largest])
    g_mean, g_se = running_mean_se(g[keep], trace.particles[keep])
    f_mean, f_se = running_mean_se(trace.flux[keep], trace.particles[keep])
    return Reference(float(f_mean[-1]), float(f_se[-1]), g_mean[-1], float(np.sum(g_se[-1] ** 2)),
                     int(trace.particles[keep].sum()))


def strategy_trace(trace: MeshBatchTrace, reference: Reference) -> pd.DataFrame:
    """Per batch: running estimates of the error (est_*) and the error against the reference.

    actual_rho = sqrt(||g_b - g_ref||^2 - sum SE_ref^2) / ||g||, with
    ||g||^2 = ||g_ref||^2 - sum SE_ref^2, removes the reference's own expected noise
    (clipped at 0); actual_flux_rel does the same with the reference flux SE.
    """
    g = trace.gradient.reshape(len(trace.flux), -1)
    mean, se = running_mean_se(g, trace.particles)
    noise2 = np.sum(se ** 2, axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        est_rho = np.where(np.sum(mean ** 2, axis=1) > noise2,
                           np.sqrt(noise2 / (np.sum(mean ** 2, axis=1) - noise2)), np.inf)
    norm2 = np.sum(reference.gradient ** 2) - reference.gradient_se2
    d2 = np.sum((mean - reference.gradient) ** 2, axis=1) - reference.gradient_se2
    df = trace.df.rename(columns={"T": "flux", "T_std": "flux_se"}).drop(columns="T_batch")
    df["cumulative_particles"] = np.cumsum(trace.particles)
    df["est_flux_rel"] = df["flux_se"] / df["flux"].abs()
    df["est_rho"] = est_rho
    df["actual_flux_rel"] = np.sqrt(np.maximum(
        (df["flux"] - reference.flux) ** 2 - reference.flux_se ** 2, 0)) / reference.flux
    df["actual_rho"] = np.sqrt(np.maximum(d2, 0) / norm2)
    return df


def load_strategy_runs(directory, reference: Reference):
    """Parse ``runs/<strategy>/seed_<s>`` batch traces.

    Returns (summary, traces): summary has one row per run (strategy, seed, status,
    batches, particles, max_batch, seconds = summed batch transport time, and the
    final row of its trace); traces maps (strategy, seed) to ``strategy_trace``
    plus per-batch ``seconds``.
    """
    rows, traces = [], {}
    for folder in sorted(Path(directory).glob("*/seed_*")):
        strategy, seed = folder.parent.name, int(folder.name.split("_")[1])
        if not (folder / "sample.npz").exists():
            continue
        df = strategy_trace(load_mesh_trace(folder), reference)
        with np.load(folder / "sample.npz") as s:
            df["seconds"] = s["batch_seconds"]
            status = str(s["adaptive_status"][-1])
        traces[strategy, seed] = df
        last = df.iloc[-1]
        rows.append(dict(strategy=strategy, seed=seed, status=status, batches=len(df),
                         particles=int(last["cumulative_particles"]),
                         max_batch=int(df["particles"].max()), seconds=df["seconds"].sum(),
                         est_flux_rel=last["est_flux_rel"], actual_flux_rel=last["actual_flux_rel"],
                         est_rho=last["est_rho"], actual_rho=last["actual_rho"]))
    summary = pd.DataFrame(rows)
    summary["strategy"] = pd.Categorical(summary["strategy"],
                                         [s for s in STRATEGY_ORDER if s in set(summary["strategy"])])
    return summary.sort_values(["strategy", "seed"], ignore_index=True), traces
