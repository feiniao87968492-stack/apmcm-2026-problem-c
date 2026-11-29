"""Recording-group comparison of physical acoustic features and estimators."""
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from appendix5_noise import load_clips
from q1 import CALLS, FEATURES, FROZEN_TEST_GROUPS, comparison_scores, macro_f1


PHYSICAL_LABELS = ("Log duration", "Log first fundamental", "Log peak / fundamental",
                   "Log interquartile bandwidth", "Normalized peak position", "Quartile skewness")
ORIGINAL_LABELS = ("Duration", "First fundamental", "Peak frequency", "Spectral Q25",
                   "Spectral Q50", "Spectral Q75")


def model(kind, setting, class_weight=None):
    if kind == "logistic":
        return make_pipeline(StandardScaler(), LogisticRegression(C=setting, max_iter=1000))
    return RandomForestClassifier(n_estimators=400, max_depth=setting, min_samples_leaf=5,
                                  max_features="sqrt", random_state=20261209, class_weight=class_weight)


def logloss(p, labels):
    return -np.log(p[np.arange(len(labels)), labels].clip(1e-15))


def examples(data):
    if not list(data.glob("Supplementary5*.wav")):
        return []
    rows = []
    for call, values in load_clips(data).items():
        frequency = np.fft.rfftfreq(len(values), 1/12000)
        energy = abs(np.fft.rfft(values * np.hanning(len(values))))**2
        cumulative = np.cumsum(energy) / energy.sum()
        q25, q50, q75 = np.interp([.25, .5, .75], cumulative, frequency)
        rows.append(dict(call=call, duration_s=len(values)/12000, peak_hz=frequency[energy.argmax()],
                         q25_hz=q25, q50_hz=q50, q75_hz=q75, bandwidth_hz=q75-q25))
    return rows


def run(data, output):
    frame = pd.read_csv(next(data.glob("Data01*.csv")))
    classes = np.array(sorted(CALLS))
    labels = np.searchsorted(classes, frame.CallType)
    _, groups = np.unique(frame.Date.astype(str) + " | " + frame.Location, return_inverse=True)
    raw = frame[list(FEATURES)].to_numpy()
    duration, fundamental, peak, q25, q50, q75 = raw.T
    iqr = q75 - q25
    physical = np.column_stack((np.log(duration), np.log(fundamental), np.log(peak/fundamental),
                               np.log(iqr), (peak-q25)/iqr, (q75+q25-2*q50)/iqr))
    candidates = {f"{rep}_{kind}": (x, kind, settings)
                  for rep, x in (("original", raw), ("physical", physical))
                  for kind, settings in (("logistic", (.1, 1., 10.)), ("forest", (2, 4)))}
    weighting = {"physical_balanced": "balanced", "physical_balanced_subsample": "balanced_subsample"}
    candidates.update({name: (physical, "forest", (2, 4)) for name in weighting})
    probabilities = {m: np.empty((len(labels), len(classes)))
                     for m in ("fixed_logistic", "prevalence", *candidates)}
    multiplier_name = "physical_forest_tv_multiplier"
    multipliers = (1., 1.25, 1.5, 2., 3., 4.)
    tv = int(np.flatnonzero(classes == "tv")[0])
    decision_weights = np.ones(len(labels))
    settings_rows = []
    outer_fits = {name: [] for name in ("fixed_logistic", *candidates)}
    for fold, held in enumerate(FROZEN_TEST_GROUPS, 1):
        test = np.flatnonzero(np.isin(groups, held))
        train = np.flatnonzero(~np.isin(groups, held))
        fit = model("logistic", 1).fit(raw[train], labels[train])
        probabilities["fixed_logistic"][test] = fit.predict_proba(raw[test])
        outer_fits["fixed_logistic"].append((test, fit))
        probabilities["prevalence"][test] = np.bincount(labels[train], minlength=3) / len(train)
        folds = list(StratifiedGroupKFold(3, shuffle=True, random_state=20261209).split(
            raw[train], labels[train], groups[train]))
        for name, (x, kind, settings) in candidates.items():
            losses, inner_predictions = [], []
            for setting in settings:
                predictions = np.zeros((len(train), len(classes)))
                for a, b in folds:
                    fit = model(kind, setting, weighting.get(name)).fit(x[train[a]], labels[train[a]])
                    predictions[np.ix_(b, fit.classes_)] = fit.predict_proba(x[train[b]])
                losses.append(logloss(predictions, labels[train]).mean())
                inner_predictions.append(predictions)
            best = settings[int(np.argmin(losses))]
            fit = model(kind, best, weighting.get(name)).fit(x[train], labels[train])
            probabilities[name][test] = fit.predict_proba(x[test])
            outer_fits[name].append((test, fit))
            settings_rows.append(dict(fold=fold, model=name, setting=best, inner_log_loss=min(losses)))
            if name == "physical_forest":
                inner = inner_predictions[int(np.argmin(losses))]
                weighted = np.repeat(inner[None], len(multipliers), axis=0)
                weighted[:, :, tv] *= np.array(multipliers)[:, None]
                scores = [macro_f1(classes[labels[train]], classes[p.argmax(axis=1)]) for p in weighted]
                selected = int(np.argmax(scores))
                decision_weights[test] = multipliers[selected]
                settings_rows.append(dict(fold=fold, model=multiplier_name, setting=best,
                                          inner_log_loss=min(losses), tv_multiplier=multipliers[selected],
                                          inner_macro_f1=scores[selected]))

    rows = [np.flatnonzero(groups == g) for g in np.unique(groups)]
    sampled = np.random.default_rng(20261210).integers(len(rows), size=(1000, len(rows)))
    draws = [np.concatenate([rows[i] for i in draw]) for draw in sampled]
    draws = [draw for draw in draws if len(np.unique(labels[draw])) == len(classes)]
    actual = classes[labels]
    hard = {name: classes[p.argmax(axis=1)] for name, p in probabilities.items()}
    decision = probabilities["physical_forest"].copy()
    decision[:, tv] *= decision_weights
    hard[multiplier_name] = classes[decision.argmax(axis=1)]
    probabilities[multiplier_name] = probabilities["physical_forest"]
    baseline = np.array([macro_f1(actual[d], hard["fixed_logistic"][d]) for d in draws])
    records = []
    for name, p in probabilities.items():
        f1, *recall = comparison_scores(actual, hard[name])
        resampled = [macro_f1(actual[d], hard[name][d]) for d in draws]
        lo, hi = np.quantile(resampled-baseline, [.025, .975])
        pred_tv = hard[name] == "tv"
        true_tv = int(np.sum(pred_tv & (actual == "tv")))
        records.append(dict(tv_true_positive=true_tv, tv_predicted=int(pred_tv.sum()),
                            tv_precision=true_tv/pred_tv.sum() if pred_tv.any() else np.nan,model=name, macro_f1=f1, lower_f1_gain=lo, upper_f1_gain=hi,
                            **dict(zip((f"recall_{c}" for c in CALLS), recall)),
                            log_loss=logloss(p, labels).mean(),
                            brier=((p-np.eye(3)[labels])**2).sum(axis=1).mean()))
    scores = pd.DataFrame(records).set_index("model")
    base, prior = scores.loc["fixed_logistic"], scores.loc["prevalence"]
    qualified = scores.loc[[*candidates, multiplier_name]].query(
        "lower_f1_gain > 0 and recall_tv >= @base.recall_tv and log_loss < @prior.log_loss and brier < @prior.brier"
    )
    selected = "fixed_logistic" if qualified.empty else qualified.macro_f1.idxmax()
    scores["selected"] = scores.index == selected
    oof = pd.DataFrame(dict(row=np.arange(1, len(labels)+1), group=groups, actual=actual))
    for name, p in probabilities.items():
        oof[f"{name}_decision"] = hard[name]
        for j, call in enumerate(classes):
            oof[f"{name}_{call}"] = p[:, j]
    oof["tv_decision_multiplier"] = decision_weights
    audit = frame.groupby("CallType")[["F02", "PulseRate"]].count().join(frame.groupby("CallType").size().rename("n"))
    output.mkdir(parents=True, exist_ok=True)
    uses_multiplier = selected == multiplier_name
    estimator = "physical_forest" if uses_multiplier else selected
    predictors, feature_names = (physical, PHYSICAL_LABELS) if estimator.startswith("physical") else (
        raw, ORIGINAL_LABELS
    )
    importance = held_out_importance(
        predictors, feature_names, outer_fits[estimator], actual, hard[selected], classes,
        tv, decision_weights if uses_multiplier else np.ones(len(labels)),
    )
    plot_decisions(frame, actual, hard[selected], classes, selected, importance, output)
    for suffix, table in (("scores", scores.reset_index()), ("settings", pd.DataFrame(settings_rows)),
                          ("oof", oof), ("availability", audit.reset_index()),
                          ("wav", pd.DataFrame(examples(data)))):
        if not table.empty:
            table.to_csv(output / f"core_q1_{suffix}.csv", index=False, lineterminator="\n")

def held_out_importance(predictors, feature_names, fits, actual, decisions, classes, tv, weights):
    """Shuffle one column within each held recording fold using the same fitted model."""
    repeats = 40
    rng = np.random.default_rng(20261211)
    baseline = macro_f1(actual, decisions)
    records = []
    for column, feature in enumerate(feature_names):
        shuffled_labels = np.empty((repeats, len(actual)), dtype=decisions.dtype)
        for test, fit in fits:
            values = predictors[test]
            shuffled = np.repeat(values[None, :, :], repeats, axis=0)
            shuffled[:, :, column] = [rng.permutation(values[:, column]) for _ in range(repeats)]
            probabilities = fit.predict_proba(shuffled.reshape(-1, values.shape[1]))
            probabilities = probabilities.reshape(repeats, len(test), len(classes))
            probabilities[:, :, tv] *= weights[test]
            shuffled_labels[:, test] = classes[probabilities.argmax(axis=2)]
        decreases = [baseline - macro_f1(actual, labels) for labels in shuffled_labels]
        records.append(dict(panel="importance", feature=feature, mean_f1_decrease=np.mean(decreases),
                            shuffle_sd=np.std(decreases, ddof=1), repeats=repeats))
    return records


def plot_distributions(frame, classes, output):
    import json
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch

    colors = ("#ecb66b", "#7cc0ce", "#ec8e5a")
    names = ("Flat", "Modulated", "Two-voice")
    figures = (
        ("core_figure1_duration", ("Duration",), "Duration (s)"),
        ("core_figure1_peak", ("Fpeak",), "Peak frequency (Hz)"),
        ("core_figure1_pulse", ("PulseRate",), "Pulse rate (Pulses/s)"),
        ("core_figure1", ("Q25", "Q50", "Q75"), "Spectral quartiles (Hz)"),
        ("core_figure1_fundamentals", ("F01", "F02"), "Fundamental frequency (Hz)"),
    )
    for stem, features, label in figures:
        grouped = len(features) > 1
        fig, ax = plt.subplots(figsize=(5.7, .85 + .42*len(features)*3), layout="constrained")
        rows = []
        unit = label.rsplit(" (", 1)[1][:-1]
        for i, feature in enumerate(features):
            if i:
                ax.axhline(4*i-1, color="#dddddd", linewidth=.7)
            for j, (call, color) in enumerate(zip(classes, colors)):
                y = 4*i + j
                values = frame.loc[frame.CallType.eq(call), feature].dropna().to_numpy()
                if len(values):
                    ax.boxplot(values, positions=[y], orientation="horizontal", widths=.55,
                               whis=(0, 100), patch_artist=True, manage_ticks=False,
                               boxprops={"facecolor": color, "edgecolor": "#333333"},
                               medianprops={"color": "#222222", "linewidth": 1.25})
                    rows.extend(dict(feature=feature, call=call, value=value,
                                     unit=unit, status="observed") for value in values)
                else:
                    ax.text(.025, y, "NA", transform=ax.get_yaxis_transform(),
                            va="center", color="#333333")
                    rows.append(dict(feature=feature, call=call, value=None,
                                     unit=unit, status="unmeasured"))
        ax.set(xlabel=label, ylim=(4*(len(features)-1)+2.65, -.65), facecolor="white")
        if grouped:
            feature_labels = {"F01": "First fundamental (F01)", "F02": "Second fundamental (F02)"}
            ax.set_yticks([4*i+1 for i in range(len(features))],
                          [feature_labels.get(feature, feature) for feature in features])
            ax.tick_params(axis="y", length=0, pad=6)
            ax.legend(handles=[Patch(facecolor=color, edgecolor="#333333", label=name)
                               for name, color in zip(names, colors)],
                      loc="lower left", bbox_to_anchor=(0, 1.01), ncols=3,
                      frameon=False, borderaxespad=0)
        else:
            ax.set_yticks(range(len(names)), names)
            for tick, color in zip(ax.yaxis.get_major_ticks(), colors):
                tick.tick1line.set_markeredgecolor(color)
                tick.tick1line.set_markersize(5)
                tick.tick1line.set_markeredgewidth(3)
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(axis="x", color="#e7e7e7", linewidth=.7)
        ax.set_axisbelow(True)
        fig.savefig(output / f"{stem}.png", dpi=300, facecolor="white")
        plt.close(fig)
        pd.DataFrame(rows).to_csv(output / f"{stem}.csv", index=False, lineterminator="\n")
        (output / f"{stem}.meta.json").write_text(json.dumps(
            dict(data=f"{stem}.csv", source="Data01", dpi=300, palette=dict(zip(names, colors)),
                 features=features, unit=unit, orientation="horizontal", call_order=list(classes),
                 box="Median and interquartile range", whiskers="Minimum and maximum",
                 missing="NA marks a class with no observed values"), indent=2) + "\n",
            encoding="utf-8", newline="\n")


def plot_decisions(frame, actual, hard, classes, selected, importance, output):
    import json
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap
    from sklearn.metrics import confusion_matrix

    plot_distributions(frame, classes, output)
    counts = confusion_matrix(actual, hard, labels=classes)
    names = ("Flat", "Modulated", "Two-voice")
    colors = ("#ecb66b", "#7cc0ce", "#ec8e5a")
    fig, ax = plt.subplots(figsize=(3.35, 2.65), layout="constrained")
    for i, color in enumerate(colors):
        ax.imshow(counts[i:i+1], cmap=LinearSegmentedColormap.from_list(names[i], ["white", color]),
                  vmin=0, vmax=counts.max(), extent=(-.5, 2.5, i+.5, i-.5), aspect="auto")
    ax.set(title="Grouped holdout", xticks=range(3), yticks=range(3),
           xticklabels=names, yticklabels=names, xlabel="Predicted call", ylabel="Recorded call",
           xlim=(-.5, 2.5), ylim=(2.5, -.5))
    for i, j in np.ndindex(counts.shape):
        ax.text(j, i, str(counts[i, j]), ha="center", va="center", color="#222222")
    ax.spines[["top", "right"]].set_visible(False)
    stem = "core_figure1_confusion"
    fig.savefig(output / f"{stem}.png", dpi=300, facecolor="white")
    plt.close(fig)
    rows = [dict(call=classes[i], predicted=classes[j], count=counts[i, j])
            for i, j in np.ndindex(counts.shape)]
    pd.DataFrame(rows).to_csv(output / f"{stem}.csv", index=False, lineterminator="\n")
    (output / f"{stem}.meta.json").write_text(json.dumps(
        dict(data=f"{stem}.csv", model=selected, dpi=300, palette=dict(zip(names, colors)),
             rows="Recorded call", columns="Predicted call", values="Held-out recording counts"),
        indent=2) + "\n", encoding="utf-8", newline="\n")

    ranked = (pd.DataFrame(importance).drop(columns="panel")
              .sort_values("mean_f1_decrease", ascending=False, kind="stable"))
    row_colors = ("#D1E6DD", "#96BABF", "#7DB5C1", "#A2D0DB", "#E7D2A7", "#ECC087")
    zero_color = "#EFAF8C"
    fig, rank = plt.subplots(figsize=(4.55, 2.65), layout="constrained")
    rank.axvline(0, color=zero_color, linewidth=2.0, zorder=1)
    for y, (row, color) in enumerate(zip(ranked.itertuples(index=False), row_colors)):
        rank.errorbar(row.mean_f1_decrease, y, xerr=row.shuffle_sd, fmt="o",
                      color=color, markeredgecolor="#333333", markersize=5,
                      elinewidth=2.5, capthick=2.0, capsize=4, zorder=2)
    rank.set(title="Feature importance", xlabel="Macro F1 decrease",
             yticks=range(len(ranked)), yticklabels=ranked.feature)
    rank.invert_yaxis()
    rank.spines[["top", "right"]].set_visible(False)
    stem = "core_figure1_importance"
    fig.savefig(output / f"{stem}.png", dpi=300, facecolor="white")
    plt.close(fig)
    ranked.assign(color=row_colors).to_csv(output / f"{stem}.csv", index=False, lineterminator="\n")
    (output / f"{stem}.meta.json").write_text(json.dumps(
        dict(data=f"{stem}.csv", model=selected, dpi=300,
             palette=dict(zip(ranked.feature, row_colors)), reference=dict(x=0, color=zero_color),
             importance="Pooled held-out macro F1 decrease, mean and SD of 40 within-fold shuffles",
             importance_seed=20261211), indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    from argparse import ArgumentParser
    from pathlib import Path

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--output", default=Path("results"), type=Path)
    args = parser.parse_args()
    run(args.data, args.output)
