# 0001: Adopting the bdc-assist image standard

Dec 1, 2026. Step 4 (jobs) of `bdc-assist/ci` `STANDARD.md`. Packaging and CI, plus a lockfile-only security upgrade; no application code changed.

| Choice | Why |
| --- | --- |
| One image, two CLIs (`build-kg`, `load-redis-graph`); default `CMD` is `build-kg --help`. | Spec: one repo builds one image; a job image's default prints the CLI help and the deployment sets the real command. |
| `HOME=/tmp` in the image. | Read-only root: library caches need a writable place; in a Job `/tmp` is an `emptyDir`. |
| `certifi` 2026.7.22 → 2026.11.20 in `uv.lock`. | Trivy: fixable CRITICAL (GHSA-6q48-6c7w-9gw2), which fails the image build. Tests pass (40 passed, 8 FalkorDB tests skipped without a server). |
| `.env.example` added (`FALKORDB_URL`, `FALKORDB_TEST_URL`). | Spec: each repo lists every variable it reads. |
| Package name stays `dug-bot-kg`. | Renaming is a step 6 question in the spec. |
