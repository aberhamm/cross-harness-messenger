# Contributing

Open an issue first for anything larger than a small fix, so the approach can be agreed before you write code.

## Tests

```sh
python -m unittest discover -s tests
```

Most suites are POSIX-only and skip themselves on Windows, so a run on Windows covers a subset. CI runs the full set on Linux and macOS, plus a Windows job.

## Lint

CI installs a pinned ruff and runs it over the whole repo, then byte-compiles the sources:

```sh
python -m pip install "ruff==0.17.6"
ruff check .
python -m compileall -q src tests demo
```

(Check `.github/workflows/ci.yml` for the current pinned version.)

## Hygiene

```sh
bash scripts/hygiene.sh
```

This scans tracked files and git history for private paths, hostnames, tokens and similar. To add patterns of your own, put them in an untracked `.hygiene-private` file in the repo root (see the header of `scripts/hygiene.sh` for the format). Deliberate matches go in `scripts/hygiene.allow`.

## OMP extension

`extensions/omp/chm.ts` must stay in step with the Python OMP transport (`src/cross_harness_messenger/transports/omp.py`). Change both together.

The extension ships in the wheel (`force-include` in `pyproject.toml` puts it at `cross_harness_messenger/extensions/omp/chm.ts`), and `chm omp install` copies it into OMP. Editable installs and source checkouts resolve it from `extensions/omp/` instead. Its build id is a hash of the file itself, so any edit changes it and `chm doctor` flags sessions still running the old copy. Bump `VERSION` in the extension only when the record format changes.
