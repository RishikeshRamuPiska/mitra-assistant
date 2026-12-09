# Deploying Mitra

The pipeline: every push and PR is linted and tested; a push to `main` also builds the image, pushes it to GitHub
Container Registry, and deploys the demo to Render.

```
push / PR ──► ci-cd.yml: test (ruff + pytest)
push to main ──► test ──► image (docker build, push ghcr.io/<owner>/<repo>:<sha> and :latest)
                     └──► deploy (POST the Render deploy hook, then poll <DEMO_URL>/healthz until it answers)
```

- **Workflow:** [.github/workflows/ci-cd.yml](../.github/workflows/ci-cd.yml).
- **Image:** [Dockerfile](../Dockerfile). Python 3.12 slim, a non-root user, one uvicorn worker on `$PORT` (8000 by
  default), `APP_PROFILE=prod`. No secrets are in the image.
- **Host:** [render.yaml](../render.yaml), a Render Blueprint for one free web service built from the Dockerfile.
  The health check is `/healthz`. Render switches traffic to a new version only once it answers, so a broken build
  never replaces the running one.
- **Deploys only after the tests pass.** `autoDeploy` is off in render.yaml, and the `deploy` job triggers Render
  through its deploy hook after `test` and `image` succeed.

## One-time setup

1. **Render.** Choose New → Blueprint and pick this repository. Render reads `render.yaml` and asks for the
   `sync: false` values:
   - `SARVAM_API_KEY`: required.
   - `DEMO_ACCESS_CODE`: optional. With it set, the demo page asks visitors for the code, so only people you give it
     to can spend your Sarvam credits.
   - `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`: optional, for traces.
2. **Deploy hook.** In the Render service, open Settings → Deploy Hook and copy the URL.
3. **GitHub.** In the repository, open Settings → Environments → `production` (the workflow creates the environment
   on its first run, or you can add it first) and set:
   - Secret `RENDER_DEPLOY_HOOK_URL`: the hook URL.
   - Variable `DEMO_URL`: the service URL, e.g. `https://mitra.onrender.com`. The deploy job polls its `/healthz`,
     and GitHub links it from the run.

   Without the hook secret, the deploy job prints a notice and skips, so CI still passes on a fork.
4. **Image visibility (optional).** GHCR packages start private. To let anyone `docker pull` the image, make the
   package public under your profile → Packages → the package → Package settings.

## What runs where

| | Demo (Render) | Behind the real app |
|---|---|---|
| `BACKEND_API_URL` | `demo` (default) | the backend's `/api/v1` URL |
| `AUTH_MODE` | `demo` (default) | `supabase`, with `SUPABASE_JWKS_URI` and `SUPABASE_ISSUER_URI` |
| `REDIS_URL` | blank: in-process | a Redis URL, needed once there is more than one instance |
| Voice | off (`voice.enabled=false` in the prod profile) | needs a UDP path for WebRTC (a TURN server) |

Notes on the free host:
- **In-process sessions.** With `REDIS_URL` blank, sessions, rate limits and the flag cache live in the process
  (`core/session/kv.py`). That is fine on one instance, but a restart clears every conversation. To keep them, add a
  Render Key Value (Redis-compatible) instance and set `REDIS_URL` to its internal URL.
- **Cold starts.** A free Render service sleeps after 15 minutes idle, and the first request after that takes about a
  minute.
- **Spend cap.** Demo mode caps the turns of every visitor together at `demo.global-per-minute` (20), because anyone
  can open a new browser to get a fresh per-user limit.

## Run the image locally

```bash
docker build -t mitra .
docker run --rm -p 8000:8000 --env-file .env mitra     # http://localhost:8000
docker compose up --build                              # the same, with Redis
```

## Roll back

Render keeps every deploy: open the service's Events, pick the last good deploy and choose Rollback. Each pushed image
is also tagged with its commit (`ghcr.io/<owner>/<repo>:<sha>`). Running that image anywhere reproduces the version.

## Evals in CI

[.github/workflows/evals.yml](../.github/workflows/evals.yml) is started by hand (Actions → "Evals: Mitra" → Run
workflow). It plays the scenarios or goal tasks against the made-up catalogue on a GitHub runner and keeps the run's
files (`report.html`, every conversation) as an artifact for 30 days. Repository secrets: `SARVAM_API_KEY` (required),
`OPENAI_API_KEY` (the judge), `LANGFUSE_*` (publish the run), `EVALS_SLACK_WEBHOOK_URL` (a message when it ends).
