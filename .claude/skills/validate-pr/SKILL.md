---
name: validate-pr
description: End-to-end validation of a Pixels pull request on a fresh FEVM workspace. Covers lint and unit tests, bundle deploy, the install job, PR-specific scenarios, impact-based regression checks (gateway, viewer/OHIF, MONAI, serving, STOW, Genie, dashboard, Lakebase), a code review, and a report posted to the PR after confirmation, with teardown on a full pass. Use when asked to validate, test, or verify a PR end to end, or to "run the PR on FEVM".
license: Databricks License
---

# Validate a Pixels Pull Request

Usage: `/validate-pr <PR> --profile <fevm-profile> [--catalog <c>] [--full] [--resume] [--skip-deploy] [--keep]`

Repo: `databricks-industry-solutions/pixels`.

| Name | Meaning |
|---|---|
| `TOOLS_DIR` | The checkout this skill lives in (`main` or newer). It holds `scripts/validate/`. |
| `PR_DIR` | The PR head checkout. Everything that gets built and deployed comes from here. |
| `RUN` | `$TOOLS_DIR/.validate/pr-<PR>/`, the run state. It is git-ignored. |

The scripts always run from `TOOLS_DIR`, because older PR branches don't have them.

## Ground rules

- **One PR per workspace.** The user creates a fresh FEVM workspace and runs `databricks auth login --profile <name>`.
  - Never pick a profile yourself. If `--profile` is missing, list `databricks auth profiles` and ask.
  - Apps, the serving endpoint, Lakebase, the Genie space and the vector search endpoint all have hardcoded names. Two installs in one workspace would clobber each other, and `uninstall.py` would delete both.
- **Evidence or it didn't happen.** Every PASS needs a result file, a command output excerpt, or a run URL. Never mark a surface as passing from reading code.
- **Browser checks use token injection, never an SSO login.** Built-in browser panes (Omnigent, chrome-devtools MCP) cannot complete the FEVM Okta SSO login; the user can't sign in through them either. Don't ask the user to log in. Use `scripts/validate/ohif_check.py`, or a Playwright script that follows its pattern: headless Chrome with the CLI profile's OAuth token attached to requests for the app's own origin only. Databricks Apps accept that token. Never send the token to any other origin.
- **Outward-facing actions need confirmation.** Ask the user before posting a PR comment or review, and before teardown. Never approve or request changes on the PR.
- **Persist state after every phase** in `$RUN/state.json`: phase, profile, catalog, schema, warehouse_id, run_id, app URLs, and the verdict per gate. `--resume` reads it and continues from the first phase that isn't done.
- **Stop at the first failed gate** (Phase 1 or Phase 3), but still write the report. Phases 4 and 5 run every check, even after failures.

## Phase 0: Preflight

```bash
mkdir -p $RUN/results
gh pr view <PR> -R databricks-industry-solutions/pixels --json number,title,headRefName,headRefOid,baseRefName,isCrossRepository,author
git -C $TOOLS_DIR fetch origin pull/<PR>/head:pr-<PR>
git -C $TOOLS_DIR worktree add ../pixels-pr<PR> pr-<PR>   # PR_DIR; reuse it on --resume
$TOOLS_DIR/.venv/bin/python $TOOLS_DIR/scripts/validate/preflight.py --profile <P> [--catalog <C>]
```

- If `$TOOLS_DIR/.venv` doesn't exist, run `make dev` in `TOOLS_DIR` first.
- If `preflight.py` reports `fresh_workspace: FAIL`, stop and tell the user. Pass `--allow-existing` only on `--resume`.
- Catalog: use `--catalog` if given. If preflight lists exactly one candidate, use it. Otherwise ask the user.
- Schema is `pixels_pr<PR>` and target is `prod`, the path customers use (per CLAUDE.md Deployment).
- Record the PR head SHA. If it changes during the run, tell the user. The results apply to the SHA you tested.

## Phase 1: Static gates (in `PR_DIR`)

Launch Phase 2 in the background **first**, then run these in order. Record each in `$RUN/results/static_<name>.json`.

1. `make dev`
2. **Style:** run `make style`, then `git status --porcelain`. If pre-commit rewrote files, it's a **FAIL**: list the files and revert them with `git checkout -- .`.
3. **Build:** `make build`, then `make render-dashboard CATALOG=<C> SCHEMA=pixels_pr<PR> PROFILE=<P>`. Validation fails without the rendered dashboard. The viewer host is derived from the workspace ID, so this works before the apps exist.
4. **Bundle validate:** `databricks bundle validate -t prod -p <P> --var catalog=<C> --var schema=pixels_pr<PR>`
5. **Unit tests** via Databricks Connect serverless against the same workspace. Run them in the background, at the same time as Phase 3; they take 10–25 min.
   ```bash
   .venv/bin/pip install -q fastapi httpx pytest-asyncio psutil   # test-only deps missing from the [dev] extra
   .venv/bin/pip wheel . --no-deps -w wheels -q && mv wheels/databricks_pixels*.whl wheels/databricks_pixels.zip
   # If the PR doesn't modify conftest.py, use TOOLS_DIR's env-aware conftest as a plugin.
   # Copy it into its own directory: TOOLS_DIR's root holds a stray tracked dbx/ folder
   # that would shadow the real package if TOOLS_DIR were on PYTHONPATH.
   mkdir -p $RUN/conftest_plugin && cp $TOOLS_DIR/conftest.py $RUN/conftest_plugin/
   DATABRICKS_CONFIG_PROFILE=<P> DATABRICKS_SERVERLESS_COMPUTE_ID=auto \
   PIXELS_TEST_CATALOG=<C> PIXELS_TEST_SCHEMA=pixels_pr<PR>_unittest PYTHONPATH=$RUN/conftest_plugin \
     .venv/bin/pytest -p conftest --noconftest -o consider_namespace_packages=true \
       tests/dbx --import-mode=importlib -W ignore::DeprecationWarning -rA -q -p no:cacheprovider
   ```
   - Keep `-o consider_namespace_packages=true`. Without it, pytest registers `tests/dbx/__init__.py` as a top-level package named `dbx`, which shadows `dbx.pixels`, and every module fails with `ModuleNotFoundError: No module named 'dbx.pixels'`.
   - If the PR modifies `conftest.py`, drop the plugin flags and use the PR's own conftest.
   - macOS has no `timeout` command. Use the Bash tool's timeout instead.
   - On failures, run the same tests on `origin/main` in `TOOLS_DIR`. A test that fails there too is **PRE-EXISTING**, not a PR regression.

**Gate:** a style, build or validate failure stops the run (report only, no deploy). A new unit-test failure doesn't stop the install; it makes the final verdict FAIL. If `mode` is `docs_only`, stop here with a PASS.

## Phase 2: Test plan (background, in parallel with Phase 1)

Spawn the `pixels-pr-analyst` subagent with `PR`, `PR_DIR`, `TOOLS_DIR` and `OUT=$RUN/test-plan.json`. Give it the PR, not your own guesses about what might be broken.

When it returns, read `test-plan.json` and sanity-check it:
- Every surface from `impact.py` is present.
- Every scenario has a concrete `expect`.
- No scenario points at a route or table that doesn't exist.

Fix small gaps yourself. With `--full`, set `regression_surfaces` to every surface in `impact-map.yml`.

## Phase 3: Deploy & install (in `PR_DIR`)

Skip this phase with `--skip-deploy`. That needs an existing install recorded in `state.json`.

```bash
make deploy CATALOG=<C> SCHEMA=pixels_pr<PR> PROFILE=<P> TARGET=prod
# deploy_vars from the test plan become extra --var flags, e.g.
#   databricks bundle deploy ... --var nifti_segmentation_table=""   (disables NIfTI routes; enabled by default)
databricks bundle run pixels_install -t prod -p <P> --no-wait --var catalog=<C> --var schema=pixels_pr<PR> [deploy vars]
```

- **Upload failures:** `failed to upload … IO exception when reading file uploaded by client (400)` is a transient, slow-uplink failure; bundle sync uploads files in parallel through `/api/2.0/workspace/import`. To diagnose, time a 9 MB `databricks workspace import` against this workspace and against another one. Retry the deploy when uploads are fast again. Don't change sync rules.
- `make deploy` only forwards `catalog` and `schema`. When `deploy_vars` isn't empty, run `make build render-dashboard CATALOG=… SCHEMA=… PROFILE=…` first, then `databricks bundle deploy -t prod -p <P> --auto-approve` with every `--var`.
- Take the run ID from the printed Run URL, save it, then watch in the background:
  ```bash
  $TOOLS_DIR/.venv/bin/python $TOOLS_DIR/scripts/validate/watch_install.py --profile <P> --run-id <RUN_ID> --poll 120
  ```
  Use `run_in_background`, so you're notified when it exits. A full install takes 60–120 min; GPU endpoint provisioning is the slow part.
- **Use the wait:** run the `code-review` skill on the PR (`/code-review <PR> high`, no `--comment`). Save the findings to `$RUN/review.json` as `[{file, line, summary, failure_scenario, category}]`.
- **Triage a failed task.** The watcher's JSON includes `error` and `error_trace_tail` for each failed task.
  - **Transient:** GPU capacity or quota, `RESOURCE_EXHAUSTED`, Lakebase or app provisioning timeouts, `TEMPORARILY_UNAVAILABLE`, or an app start race. Repair once:
    `databricks jobs repair-run <RUN_ID> --rerun-tasks <task_key> -p <P>`, then watch again.
  - **Product failure:** an error in Pixels code or notebooks, or a second failure after a repair. Mark Phase 3 FAIL and quote the trace in the report. If the PR diff touches the failing task, say so.
- **Gate:** `validate_install` SUCCESS is the baseline. Record the app URLs for both apps with `databricks apps get … -p <P>`.

## Phase 4: PR scenarios

Run every `pr_scenarios` entry from the test plan:
1. Fill in the placeholders from `state.json`.
2. Execute the steps.
3. Compare the result against `expect`.
4. Write `$RUN/results/scenario_<id>.json` with status, the command, an output excerpt (≤ 2 KB), and links.

Notes:
- **Browser scenarios:** batch them for the browser tester in Phase 5.
- **High-cost scenarios:** a GPU run or a full workflow job only runs if it's the PR's main claim, or with `--full`. Otherwise it's SKIP with a reason.
- **Unclear result:** if a scenario fails and the cause is unclear, spend at most 2–3 commands on diagnosis (app logs, `get-run-output`, a SQL count). Record what you found. Don't fix code.

## Phase 5: Regressions

```bash
$TOOLS_DIR/.venv/bin/python $TOOLS_DIR/scripts/validate/check_surfaces.py --profile <P> \
  --catalog <C> --schema pixels_pr<PR> --surfaces <script surfaces, comma-separated> \
  [--nifti auto|enabled|disabled] --out $RUN/results
```

- **Script surfaces:** every `kind: script` surface in `regression_surfaces`. Leave out `serving_inference` unless the plan includes it.
- **Agent surfaces**, in parallel with the script:
  - `browser_ohif`: spawn `pixels-browser-tester` with `VIEWER_URL`, `PROFILE`, `TOOLS_DIR`, the browser scenarios, and `OUT_DIR=$RUN/browser`. It runs `scripts/validate/ohif_check.py`, a headless Chromium with the workspace token injected for the viewer origin, so no SSO login is needed. Then it inspects the screenshot. First-time setup: `.venv/bin/pip install playwright pillow`.
  - `redaction`, `wsi`: submit the notebook named in `impact-map.yml` as a one-off serverless job pointed at `<C>.pixels_pr<PR>`. PASS means the run succeeds and output rows are written.
  - `vlm`: `GET {viewer_url}/vlm/models`, then one `POST /vlm/analyze` on a demo instance. Use the request shape from `src/dbx/pixels/common/routes.py`.
- A surface that fails for a reason the PR obviously can't cause (FEVM quota, a missing foundation model) is **BLOCKED**, not FAIL. Give the reason.

## Phase 6: Report

1. Fill in `report-template.md` to produce `$RUN/report.md`.
2. Show the user the verdict and the per-surface table.
3. Ask, with AskUserQuestion, whether to:
   - **(a)** post the PR comment: `gh pr comment <PR> -R databricks-industry-solutions/pixels --body-file $RUN/comment.md`. `comment.md` is the report's "PR comment" section.
   - **(b)** post a review with inline findings: build `$RUN/review-payload.json` with `{"commit_id": <tested SHA>, "event": "COMMENT", "body": <summary + findings not on diff lines>, "comments": [{"path", "line", "side": "RIGHT", "body"}]}`, using only findings on lines inside the diff, then run `gh api -X POST repos/databricks-industry-solutions/pixels/pulls/<PR>/reviews --input $RUN/review-payload.json`.
   - **(c)** neither.

Verdict:
- **PASS**: every gate passes, and no scenario or surface FAILs. WARN, SKIP (with a reason) and PRE-EXISTING are allowed.
- **FAIL**: anything else.
- **BLOCKED**: environment problems prevented a decision.

## Phase 7: Teardown

- **Verdict PASS and no `--keep`:** ask for confirmation, then run
  `$TOOLS_DIR/scripts/validate/teardown.sh --profile <P> --catalog <C> --schema pixels_pr<PR> --bundle-dir <PR_DIR> --yes`.
  Then remove the worktree with `git worktree remove <PR_DIR>`.
- **Otherwise:** keep everything. Print the resource list (app URLs, job run URL, endpoint, schema) and the exact teardown command for later.
- In both cases, tell the user the FEVM workspace itself expires on its own lifecycle.
