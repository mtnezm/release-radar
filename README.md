<img src="static/icon.svg" width="96" align="right" alt="">

# Release Radar

Self-hosted alerts for when shows, movies and music you follow become available. You get a notification when:

- a new season or new episodes of a show land on **your** streaming platforms
- a movie starts streaming on one of your platforms (subscription or free, not rent/buy)
- an artist puts out a new release (via MusicBrainz)

Alerts go to **ntfy**, **Telegram** and/or **email**.

## Run it

```sh
mkdir release-radar && cd release-radar
curl -O https://raw.githubusercontent.com/mtnezm/release-radar/main/docker-compose.yml
docker compose up -d
```

Or without Compose:

```sh
docker run -d --name release-radar -p 8080:8080 -v ./data:/data ghcr.io/mtnezm/release-radar:latest
```

Open <http://localhost:8080>. The first visit creates the admin account, **so do this before you expose the instance to anyone else**.

## Setup

1. **Settings**: paste a [Streaming Availability API](https://www.movieofthenight.com/about/api) key. Keys from RapidAPI and keys bought direct both work. The free plan is enough. Choose how often to check (daily, weekly, every two weeks, monthly, or only when you press Check now).
2. **Platforms**: choose your country and the services you subscribe to.
3. **Notifications**: fill in at least one channel and press **Test**. For a protected ntfy topic, enter an access token (`tk_…`) or `user:password`.
4. Search for shows, movies or artists and add them. The first check of a new item only records what's already out, so it won't alert about past seasons or releases.

## Configuration

| Variable         | Default | Purpose                                                        |
|------------------|---------|----------------------------------------------------------------|
| `PORT`           | `8080`  | Port to listen on                                              |
| `DATA_DIR`       | `/data` | Where the SQLite database lives                                |
| `SECURE_COOKIES` | off     | Set to `1` when you serve it over HTTPS, so the session cookie is only sent over HTTPS |

Everything else is configured in the web UI and stored in `data/radar.db`. That file holds your API key and notification credentials: back it up, but don't share it.

## Exposing it publicly

Put it behind a reverse proxy that provides HTTPS (Caddy, Traefik, nginx…), and set `SECURE_COOKIES=1`. There's one user account. Failed logins are slowed and handled one at a time, and they're logged with the client IP. If you use fail2ban or CrowdSec, point it at the container logs.

## Develop

```sh
pip install -r requirements.txt
DATA_DIR=./data python app.py
```

CI runs on every push and pull request:

- **Lint:** ruff, including its security rules, plus ShellCheck, Hadolint and actionlint
- **Security:** Gitleaks over the full git history, and pip-audit for the dependencies
- **Image checks:** a smoke test of the built image, then a Trivy scan that fails on fixable HIGH/CRITICAL issues

Nothing is published unless all of these pass.

Releases are automatic. Each push to `main` publishes `latest` (amd64 + arm64), and the version is bumped based on the commit messages since the last release ([Conventional Commits](https://www.conventionalcommits.org)):

| Commits since the last release           | Bump  |
|------------------------------------------|-------|
| `feat!:` or a `BREAKING CHANGE:` footer   | major |
| `feat:`                                   | minor |
| anything else                             | patch |
| only `docs:` `ci:` `chore:` `test:` `style:` `build:` | no release |

A release creates the `vX.Y.Z` git tag, a GitHub release with notes, and the image tags `X.Y.Z` and `X.Y`.
