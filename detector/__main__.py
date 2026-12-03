import argparse
from pathlib import Path

from .data import prepare
from .experiment import evaluate, infer, train
from .models import MODEL_NAMES


def main():
    parser = argparse.ArgumentParser(description="Seven-counter sample-level attack/benign detectors")
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare", help="audit PoCs and SimPoint captures; retain individual samples")
    prep.add_argument("--results", type=Path, default=Path("results"))
    prep.add_argument("--benign-dirs", nargs="+", type=Path)
    prep.add_argument("--output", type=Path, default=Path("detector/artifacts/samples_v2"))
    fit = commands.add_parser("train", help="fit and calibrate on train/validation only")
    fit.add_argument("--data", type=Path, default=Path("detector/artifacts/samples_v2"))
    fit.add_argument("--output", type=Path, default=Path("detector/artifacts/detectors_v2"))
    fit.add_argument("--models", nargs="+", choices=MODEL_NAMES, default=list(MODEL_NAMES))
    fit.add_argument("--epochs", type=int, default=30)
    fit.add_argument("--threads", type=int, default=2)
    fit.add_argument("--seed", type=int, default=42)
    check = commands.add_parser("evaluate", help="evaluate saved, frozen models on held-out test samples")
    check.add_argument("--experiment", type=Path, default=Path("detector/artifacts/detectors_v2"))
    check.add_argument("--data", type=Path)
    check.add_argument("--threads", type=int, default=2)
    check.add_argument("--chunk-size", type=int, default=4096)
    pred = commands.add_parser("predict", help="predict with a saved detector and existing threshold")
    pred.add_argument("--experiment", type=Path, default=Path("detector/artifacts/detectors_v2"))
    pred.add_argument("--data", type=Path, required=True)
    pred.add_argument("--model", choices=MODEL_NAMES, required=True)
    pred.add_argument("--output", type=Path, required=True)
    exp = commands.add_parser("explain", help="exact TreeSHAP for the saved CART on held-out samples")
    exp.add_argument("--experiment", type=Path, default=Path("detector/artifacts/detectors_v2"))
    exp.add_argument("--data", type=Path)
    exp.add_argument("--output", type=Path)
    exp.add_argument("--background-size", type=int, help="optional training background subsample; default: whole CART fitting cohort")
    exp.add_argument("--test-population", choices=("all", "common"), default="all")
    exp.add_argument("--chunk-size", type=int, default=256)
    exp.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.command == "prepare":
        meta = prepare(args.results, args.output, args.benign_dirs)
        print(f"Prepared {meta['samples']} samples from {len(meta['runs'])} captures in {args.output}")
    elif args.command == "train":
        train(args.data, args.output, args.models, args.seed, args.epochs, args.threads)
    elif args.command == "evaluate":
        if args.threads < 1 or args.chunk_size < 1:
            parser.error("threads and chunk-size must be positive")
        evaluate(args.experiment, args.data, args.threads, args.chunk_size)
    elif args.command == "explain":
        from .explain import explain
        explain(args.experiment, args.data, args.output, args.background_size,
                args.test_population, args.chunk_size, args.seed)
    else:
        infer(args.experiment, args.data, args.model, args.output)


if __name__ == "__main__":
    main()
