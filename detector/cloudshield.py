"""LLMSC attack-KDE path; LSTM predicts seven next-sample counters, never labels."""

import copy

import numpy as np
import torch
from sklearn.neighbors import KernelDensity
from sklearn.preprocessing import StandardScaler
from torch import nn
from torch.nn.utils.rnn import pad_sequence

from .data import sequence_ranges
from .models import configure_torch


class CounterPredictor(nn.Module):
    def __init__(self, features=7, hidden=256):
        super().__init__()
        self.lstm = nn.LSTM(features, hidden, batch_first=True)
        self.head = nn.Linear(hidden, features)

    def forward(self, x, state=None):
        values, state = self.lstm(x, state)
        return self.head(values), state


def prediction_errors(bundle, data, split=None, label=None, chunk_size=1024):
    """e[t] = standardized x[t] - prediction from earlier samples only."""
    errors = np.full((len(data["x"]), 7), np.nan, dtype=np.float64)
    model, scaler = bundle["model"], bundle["scaler"]
    model.eval()
    with torch.no_grad():
        for lo, hi in sequence_ranges(data, split, label):
            state = None
            for start in range(lo, hi - 1, chunk_size):
                end = min(start + chunk_size, hi - 1)
                inputs = scaler.transform(data["x"][start:end])
                targets = scaler.transform(data["x"][start + 1:end + 1])
                predictions, state = model(torch.tensor(inputs[None], dtype=torch.float32), state)
                errors[start + 1:end + 1] = targets - predictions[0].numpy()
    return errors


def fit_predictor(data, seed=42, epochs=30, threads=2, hidden=256, chunk_size=128, batch_size=16):
    configure_torch(seed, threads)
    fit_ids = np.flatnonzero((data["split"] == 0) & (data["y"] == 0))
    scaler = StandardScaler().fit(data["x"][fit_ids])
    ranges = sequence_ranges(data, split=0, label=0)
    if not ranges or not sequence_ranges(data, split=1, label=0):
        raise ValueError("CloudShield requires benign training and validation sequences")
    model = CounterPredictor(hidden=hidden)
    bundle = {"name": "cloudshield", "model": model, "scaler": scaler,
              "params": {"hidden": hidden, "layers": 1, "learning_rate": 0.001,
                         "batch_size": batch_size, "chunk_size": chunk_size,
                         "optimizer": "Adam(amsgrad=True)", "patience": 5,
                         "objective": "benign next-step MSE; signed residual attack KDE"},
              "fit_ids": fit_ids, "history": []}
    optimizer = torch.optim.Adam(model.parameters(), lr=0.001, amsgrad=True)
    rng = np.random.default_rng(seed)
    best_state, best_loss, stale = None, float("inf"), 0
    for epoch in range(epochs):
        model.train()
        total_error, total_values = 0.0, 0
        order = rng.permutation(len(ranges))
        for offset in range(0, len(order), batch_size):
            sequences = [torch.tensor(scaler.transform(data["x"][lo:hi]), dtype=torch.float32)
                         for lo, hi in [ranges[i] for i in order[offset:offset + batch_size]]]
            lengths = torch.tensor([len(x) - 1 for x in sequences])
            inputs = pad_sequence([x[:-1] for x in sequences], batch_first=True)
            targets = pad_sequence([x[1:] for x in sequences], batch_first=True)
            state = None
            for start in range(0, inputs.shape[1], chunk_size):
                end = min(start + chunk_size, inputs.shape[1])
                mask = torch.arange(start, end)[None, :] < lengths[:, None]
                optimizer.zero_grad()
                pred, state = model(inputs[:, start:end], state)
                squared = (pred - targets[:, start:end]).square() * mask[:, :, None]
                count = int(mask.sum()) * 7
                loss = squared.sum() / count
                loss.backward()
                nn.utils.clip_grad_norm_(model.parameters(), 5.0)
                optimizer.step()
                state = tuple(s.detach() for s in state)
                total_error += float(squared.detach().sum())
                total_values += count
        validation_errors = prediction_errors(bundle, data, split=1, label=0)
        valid = np.isfinite(validation_errors).all(axis=1)
        validation_loss = float(np.square(validation_errors[valid]).mean())
        if not np.isfinite(validation_loss):
            raise ValueError("nonfinite CloudShield validation MSE")
        bundle["history"].append({"epoch": epoch + 1,
                                  "train_mse": total_error / total_values,
                                  "validation_benign_mse": validation_loss})
        print(f"  CloudShield epoch {epoch + 1}: benign validation MSE={validation_loss:.6g}", flush=True)
        if validation_loss < best_loss - 1e-6:
            best_loss, best_state, stale = validation_loss, copy.deepcopy(model.state_dict()), 0
        else:
            stale += 1
        if stale >= 5:
            break
    model.load_state_dict(best_state)
    model.eval()
    errors = prediction_errors(bundle, data, split=0, label=1)
    kde_ids = np.flatnonzero(np.isfinite(errors).all(axis=1))
    if not len(kde_ids):
        raise ValueError("no training attack residuals for KDE")
    bundle["kde_fit_ids"] = kde_ids
    return bundle, errors[kde_ids]


def fit_kde(bundle, training_errors, bandwidth):
    return {**bundle, "kde": KernelDensity(kernel="gaussian", bandwidth=bandwidth).fit(training_errors),
            "params": {**bundle["params"], "bandwidth": bandwidth}}


def kde_scores(bundle, errors, chunk_size=4096):
    values = np.full(len(errors), np.nan)
    valid = np.flatnonzero(np.isfinite(errors).all(axis=1))
    for start in range(0, len(valid), chunk_size):
        ids = valid[start:start + chunk_size]
        values[ids] = bundle["kde"].score_samples(errors[ids])
    if not np.isfinite(values[valid]).all():
        raise ValueError("nonfinite attack-KDE scores")
    return values
