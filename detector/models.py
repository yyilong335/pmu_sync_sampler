"""Paper-derived pointwise detectors. CloudShield lives in cloudshield.py."""

import copy

import numpy as np
import torch
from sklearn.decomposition import PCA
from sklearn.ensemble import IsolationForest
from sklearn.linear_model import LogisticRegression, Perceptron
from sklearn.neighbors import KNeighborsClassifier, LocalOutlierFactor
from sklearn.preprocessing import StandardScaler
from sklearn.svm import OneClassSVM, SVC
from sklearn.tree import DecisionTreeClassifier
from torch import nn

MODEL_NAMES = ("knn", "decision_tree", "svm", "logistic", "perceptron", "mlp",
               "isolation_forest", "one_class_svm", "lof", "pca", "cloudshield")
BENIGN_ONLY = {"isolation_forest", "one_class_svm", "lof", "pca"}
SOURCES = {
    "knn": "2019 SoK (IBk); PerSpectron comparison",
    "decision_tree": "PerSpectron CART comparison; 2019 SoK uses J48 instead",
    "svm": "2019 SoK (SMO); sklearn SVC adaptation, kernel recorded",
    "logistic": "PerSpectron comparison",
    "perceptron": "PerSpectron core learning algorithm; software seven-counter adaptation",
    "mlp": "Depoix-Altmeyer / HPCache / PerSpectron NN comparisons",
    "isolation_forest": "CloudShield standalone comparison / LLMSC ADbenchmark.py",
    "one_class_svm": "CloudShield standalone comparison / LLMSC ADbenchmark.py",
    "lof": "CloudShield standalone comparison / LLMSC ADbenchmark.py",
    "pca": "CloudShield standalone comparison / LLMSC ADbenchmark.py",
    "cloudshield": "LLMSC known-attack path: benign LSTM next-step predictor + signed residual attack KDE",
}


def configure_torch(seed, threads):
    torch.set_num_threads(threads)
    torch.manual_seed(seed)
    torch.use_deterministic_algorithms(True)


class FeedForward(nn.Module):
    def __init__(self, features=7, hidden=32):
        super().__init__()
        self.layers = nn.Sequential(nn.Linear(features, hidden), nn.ReLU(), nn.Linear(hidden, 1))

    def forward(self, x):
        return self.layers(x).squeeze(-1)


def configurations(name):
    if name == "knn":
        return [{"n_neighbors": k} for k in (3, 5, 11)]
    if name == "decision_tree":
        return [{"max_depth": depth, "min_samples_leaf": 2} for depth in (4, 8, None)]
    if name == "svm":
        return [{"kernel": kernel, "C": 1.0, "gamma": "scale"} for kernel in ("linear", "rbf")]
    if name == "logistic":
        return [{"C": c} for c in (0.1, 1.0, 10.0)]
    if name == "perceptron":
        return [{"alpha": a, "penalty": "l2"} for a in (0.0001, 0.001)]
    if name == "isolation_forest":
        return [{"n_estimators": 1000, "max_samples": "auto"}]
    if name == "one_class_svm":
        return [{"kernel": "rbf", "nu": nu, "gamma": "scale"} for nu in (0.01, 0.1)]
    if name == "lof":
        return [{"n_neighbors": k} for k in (20, 500)]
    if name == "pca":
        return [{"n_components": k} for k in (1, 3, 5, 6)]
    if name == "mlp":
        return [{"hidden": 32, "learning_rate": 0.001, "batch_size": 128, "patience": 5}]
    raise ValueError(f"unknown pointwise detector: {name}")


def fit_candidate(name, params, data, train_ids, val_ids, seed=42, epochs=30, threads=2):
    fit_ids = train_ids[data["y"][train_ids] == 0] if name in BENIGN_ONLY else train_ids
    if not len(fit_ids):
        raise ValueError(f"{name}: no fitting samples")
    scaler = StandardScaler().fit(data["x"][fit_ids])
    x = scaler.transform(data["x"][fit_ids])
    y = data["y"][fit_ids]
    p = dict(params)
    if name == "knn":
        p["n_neighbors"] = min(p["n_neighbors"], len(x))
        model = KNeighborsClassifier(**p, n_jobs=threads)
    elif name == "decision_tree":
        model = DecisionTreeClassifier(**p, random_state=seed, class_weight="balanced")
    elif name == "svm":
        model = SVC(**p, class_weight="balanced", cache_size=512, random_state=seed)
    elif name == "logistic":
        model = LogisticRegression(**p, max_iter=2000, class_weight="balanced", random_state=seed)
    elif name == "perceptron":
        model = Perceptron(**p, max_iter=1000, tol=1e-3, class_weight="balanced", random_state=seed)
    elif name == "isolation_forest":
        model = IsolationForest(**p, random_state=seed, n_jobs=threads)
    elif name == "one_class_svm":
        model = OneClassSVM(**p, cache_size=512)
    elif name == "lof":
        p["n_neighbors"] = min(p["n_neighbors"], len(x) - 1)
        if p["n_neighbors"] < 1:
            raise ValueError("LOF requires at least two benign training samples")
        model = LocalOutlierFactor(**p, novelty=True, n_jobs=threads)
    elif name == "pca":
        p["n_components"] = min(p["n_components"], len(x), x.shape[1] - 1)
        model = PCA(**p, svd_solver="full")
    elif name == "mlp":
        configure_torch(seed, threads)
        model = FeedForward(hidden=p["hidden"])
        tx = torch.tensor(x, dtype=torch.float32)
        targets = torch.tensor(y, dtype=torch.float32)
        vx = torch.tensor(scaler.transform(data["x"][val_ids]), dtype=torch.float32)
        vy = torch.tensor(data["y"][val_ids], dtype=torch.float32)
        optimizer = torch.optim.Adam(model.parameters(), lr=p["learning_rate"])
        counts = np.bincount(y, minlength=2)
        pos_weight = torch.tensor(float(counts[0] / counts[1]))
        loss_fn = nn.BCEWithLogitsLoss(pos_weight=pos_weight)
        best, best_loss, stale, history = None, float("inf"), 0, []
        generator = torch.Generator().manual_seed(seed)
        for epoch in range(epochs):
            model.train()
            for ids in torch.randperm(len(tx), generator=generator).split(p["batch_size"]):
                optimizer.zero_grad()
                loss = loss_fn(model(tx[ids]), targets[ids])
                loss.backward()
                optimizer.step()
            model.eval()
            with torch.no_grad():
                validation_loss = float(nn.functional.binary_cross_entropy_with_logits(model(vx), vy))
            if not np.isfinite(validation_loss):
                raise ValueError("nonfinite MLP loss")
            history.append({"epoch": epoch + 1, "validation_bce": validation_loss})
            if validation_loss < best_loss - 1e-6:
                best_loss, best, stale = validation_loss, copy.deepcopy(model.state_dict()), 0
            else:
                stale += 1
            if stale >= p["patience"]:
                break
        model.load_state_dict(best)
        model.eval()
        return {"name": name, "model": model, "scaler": scaler, "params": p,
                "fit_ids": np.asarray(fit_ids), "history": history}
    else:
        raise ValueError(name)
    model.fit(x, y) if name not in BENIGN_ONLY else model.fit(x)
    return {"name": name, "model": model, "scaler": scaler, "params": p,
            "fit_ids": np.asarray(fit_ids), "history": []}


def point_scores(bundle, x, chunk_size=4096):
    result = np.empty(len(x), dtype=np.float64)
    for start in range(0, len(x), chunk_size):
        values = bundle["scaler"].transform(x[start:start + chunk_size])
        name, model = bundle["name"], bundle["model"]
        if name == "mlp":
            with torch.no_grad():
                scores = torch.sigmoid(model(torch.tensor(values, dtype=torch.float32))).numpy()
        elif name == "pca":
            scores = np.square(values - model.inverse_transform(model.transform(values))).mean(axis=1)
        elif name in BENIGN_ONLY:
            scores = -model.score_samples(values)
        elif name in ("svm", "perceptron"):
            scores = model.decision_function(values)
        else:
            column = int(np.flatnonzero(model.classes_ == 1)[0])
            scores = model.predict_proba(values)[:, column]
        result[start:start + len(values)] = scores
    if not np.isfinite(result).all():
        raise ValueError(f"{bundle['name']}: nonfinite pointwise scores")
    return result
