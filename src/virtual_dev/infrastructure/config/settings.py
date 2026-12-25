"""Env-based settings (secrets + runtime knobs)."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class _ChatProvider:
    MATTERMOST = "mattermost"
    SLACK = "slack"  # placeholder — adapter not yet implemented
    TELEGRAM = "telegram"  # placeholder — adapter not yet implemented


class Settings(BaseSettings):
    """Secrets and per-machine runtime config.

    Values are loaded from the process env, with a fallback to ``.env`` at the
    project root. YAML configs are loaded separately (see :mod:`loader`).
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Jira ---
    jira_url: str = "https://jira.2gis.ru"
    jira_user: str = ""
    jira_token: str = ""

    # --- GitLab ---
    gitlab_url: str = "https://gitlab.2gis.ru"
    gitlab_token: str = ""
    # Override for the bot's GitLab username. Project / group access
    # tokens (and most bot-account PATs without ``api`` scope) can't
    # call GET /api/v4/user, so the auto-resolve falls back to a
    # warning and the Reviewer can't filter the bot's own comments.
    # Set this explicitly to skip the auth() probe entirely.
    gitlab_bot_username: str = ""

    # --- Chat provider ---
    # Which chat adapter to wire. Default mattermost; "slack" /
    # "telegram" are placeholders pending adapter implementations.
    chat_provider: str = _ChatProvider.MATTERMOST

    # --- Mattermost ---
    mattermost_url: str = "https://mm.2gis.one"
    mattermost_token: str = ""
    mattermost_bot_username: str = ""
    # Корпоративный MM часто за self-signed / чужим CA — requests по дефолту
    # отдаёт SSLError. Выключение verify возвращает прежнее поведение; для
    # правильного пути укажи путь до корпоративного CA-bundle в CA_FILE.
    mattermost_ssl_verify: bool = True
    mattermost_ssl_ca_file: str = ""

    # --- Confluence ---
    confluence_url: str = "https://confluence.2gis.ru"
    confluence_user: str = ""
    confluence_token: str = ""

    # --- Professor LLM-Wiki (read-only MCP) ---
    # Streamable-HTTP MCP endpoint, including the /mcp path, and a
    # Professor registry token (persona=developer, no can_propose).
    # Both empty = integration disabled. Exactly one value = startup
    # error, not a later 401 in the middle of a model run.
    professor_mcp_url: str = ""
    professor_mcp_token: str = ""

    # --- LLM / Claude gateway ---
    # By default the bot uses the local `claude` CLI login (Claude Max) — leave
    # both empty. To route Claude Agent SDK through a corporate Anthropic-
    # compatible gateway, set:
    #   ANTHROPIC_BASE_URL — base BEFORE /v1/messages
    #                        (e.g. https://ai-openai-proxy.k8s.n3.2gis.io/anthropic)
    #   ANTHROPIC_API_KEY  — sent as x-api-key (this gateway rejects Bearer)
    # When base_url is set, the container also forces
    # CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1, because the strict gateway
    # rejects Claude Code's beta request fields (e.g. context_management →
    # 400 "Extra inputs are not permitted"). Do NOT set ANTHROPIC_AUTH_TOKEN.
    anthropic_base_url: str = ""
    anthropic_api_key: str = ""

    # --- Runtime ---
    # DSN format: postgresql+asyncpg://user:pass@host:5432/dbname
    # For local dev with docker-compose: see docker-compose.yaml
    # Tests use sqlite+aiosqlite:///:memory: directly (not via settings).
    db_dsn: str = "postgresql+asyncpg://sd_bots:qwerty123@localhost:5432/ai_dev"
    workspaces_dir: str = "./workspaces"
    # Wall-clock ceiling for one Claude Agent SDK run (analyst/dev
    # iteration). max_turns bounds turn count, not time — a wedged CLI
    # would otherwise hang its worker forever.
    code_agent_run_timeout_seconds: int = 3600
    # Bus lease = how long a claimed message stays invisible to other
    # consumers. It is a LIVENESS window, not a work deadline: the
    # consuming runner heartbeats it forward every
    # ``bus_lease_renew_interval_seconds`` while its handler runs, so a
    # run may legitimately take far longer than the lease. Keep the
    # renew interval well under the lease (a few missed renewals in a
    # row should not cost the claim) — and the lease itself short
    # enough that a killed pod's work is picked up promptly.
    bus_lease_seconds: int = 300
    bus_lease_renew_interval_seconds: int = 60
    # Sentence-embedding model for MR-history similarity search. Empty →
    # the fastembed adapter's default (multilingual MiniLM, 384 dim).
    # NB: changing the model invalidates stored vectors — mr_history
    # filters by model_name, so old rows just stop matching.
    embedder_model: str = ""

    # --- Bot identity used when committing / opening MRs.
    # Commits are authored with this name + email. GitLab attributes a commit
    # to the account whose VERIFIED email matches dev_git_author_email — so
    # DEV_GIT_AUTHOR_EMAIL must be the email registered on the bot's own GitLab
    # account (Аида / @uk.datamining.aidev). If it points at another account's
    # email, commits show up under that account (e.g. Uk.DM.GitLab.Bot).
    dev_git_author_name: str = "Аида Нейронова"
    dev_git_author_email: str = "uk.datamining.aidev@2gis.ru"
    dev_branch_prefix: str = "ai-dev"
    dev_mr_draft: bool = False  # open MRs as open; set DEV_MR_DRAFT=true for draft

    web_host: str = "0.0.0.0"
    web_port: int = 8080
    # Bearer token required for destructive dashboard endpoints (currently
    # POST /kill). When empty, those endpoints are allowed only from
    # loopback — so the default localhost setup keeps working without any
    # config, but the moment WEB_HOST is set to 0.0.0.0 / a routable IP,
    # ADMIN_TOKEN must be set or the kill-switch refuses.
    admin_token: str = ""

    log_level: str = Field(default="INFO")
    # Rotated file sink alongside stderr. Empty disables file logging.
    # Path is created on demand; rotation is by size, retained for a
    # week — enough to debug the bot's recent decisions without filling
    # the disk on a long-running deploy.
    log_file: str = ""
    log_file_rotation: str = "20 MB"
    log_file_retention: str = "7 days"

    # --- Deploy-specific overrides (replaces config/local.yaml) ---
    # All deploy-specific values now live in the environment alongside
    # the secrets — there's no second uncommitted file to track.
    #
    # Chat handle of the team-lead the bot escalates to. Falls back
    # to whatever's in agents.yaml; in practice that's empty so set
    # this in your .env.
    escalation_user: str = ""
    # Default team channel for broadcasts (e.g. "Plan ready" pings).
    # Same fallback contract as escalation_user.
    default_team_channel: str = ""
    # Per-developer-machine paths to repo checkouts. JSON-encoded:
    # ``REPO_LOCAL_PATHS={"bellingshausen": "/Users/x/bellingshausen"}``
    # Empty value → fall back to ``workspaces_dir/<key>`` (for cloned
    # repos) or whatever's in repositories.yaml.
    repo_local_paths: dict[str, str] = Field(default_factory=dict)

    # --- Phase 3 ---
    # How often Reviewer / DevOps scan open MRs. Tight enough for feedback,
    # loose enough not to hammer the GitLab API.
    review_poll_interval_seconds: int = 180
    pipeline_poll_interval_seconds: int = 120
    # When False, Communicator sends messages outside working hours anyway.
    # Set False only for demos / manual smoke tests — with the default True
    # the bot stays silent nights and weekends (agents retry next tick).
    communicator_respect_working_hours: bool = True

    # --- Phase 3.8 (clarification tree) ---
    # AnswerCoalescer poll cadence + idle-window before triggering LLM
    # classification. The window also lives in agents.yaml so it's
    # tunable per-environment, but the env value here is the runtime
    # default we use when constructing the worker.
    answer_coalesce_poll_interval_seconds: int = 60
    answer_coalesce_window_seconds: int = 600
    # MM REST catch-up cadence. The bot's WebSocket can miss events
    # during reconnects; this safety-net replays missed posts via
    # ``GET /channels/{id}/posts?since=...`` — both clarification
    # fragments (idempotent on mm_post_id UNIQUE) and review-thread
    # comments (idempotent via processed_thread_posts). Tighter than
    # the WS reconnect cap so we close the gap within ~1 min even
    # when the WS is fully down.
    mm_catchup_poll_interval_seconds: int = 60
    # Recovery sweep cadence — looks for tasks stuck in CODING longer
    # than ~30 min and re-publishes plan.ready. Tight enough to recover
    # within a coffee break, loose enough not to thrash on a long
    # legitimate dev run.
    recovery_sweep_interval_seconds: int = 600

    # --- Sprint metrics (Grafana dashboard) ---
    # Jira board whose sprints are measured ("Добыча данных", DM + BOTS).
    # 0 disables the collector.
    sprint_metrics_board_id: int = 803
    # Only sprints named like «26 Q4 S5 (30.11 - 13.12)» are team sprints;
    # helper sprints (Challenge tasks, etc.) are ignored.
    sprint_metrics_name_regex: str = r"^\d{2} Q\d S\d+ \("
    sprint_metrics_poll_interval_seconds: int = 3600
    # The duty's queue (alerts, reactions, alert tasks of the running sprint) is refreshed more often.
    sprint_metrics_alerts_interval_seconds: int = 1800
    # Team members whose time, MRs and availability are measured (Jira
    # logins == GitLab usernames). Explicit list: the Jira group is wrong.
    sprint_metrics_team: str = (
        "an.volobuev,g.golovin,k.mikhaylets,d.kozhevnikov,g.kostyuk,k.klimovskikh,"
        "k.merkulova,d.gorbunov,m.stepanov,e.yakovlev,a.gulvanyuk,a.kuchin,d.boyarshin"
    )
    # Team's own GitLab groups; MRs elsewhere count as "foreign repo".
    sprint_metrics_gitlab_groups: str = "sd-data-mining,sd-bots"
    # Vacations / sick leave. Planeta has no service tokens: a lead's
    # session cookie. Empty = availability unknown.
    planeta_url: str = "https://planeta.2gis.ru"
    planeta_cookie: str = ""
    # Personal norm of hours logged per day, "login=hours,..."; everyone else 6.
    # The tech lead's task capacity is half of a developer's (Dec 2026).
    sprint_metrics_hours_per_day: str = "g.golovin=4,an.volobuev=0"
    # First day of the DM duty (YYYY-MM-DD). Empty = the alert process is not
    # running yet: alert numbers are shown on the dashboard without a verdict.
    sprint_metrics_duty_start: str = ""
    # Working day of the person on duty, local time of their Mattermost profile ("10-19").
    sprint_metrics_duty_work_hours: str = "10-19"
    # Open requests (core-dino cards and requests without a card) are looked for since this date.
    sprint_metrics_requests_since: str = "2026-09-01"
    # The full DoR (as in Jira Structure 925) applies to sprints starting on or after this date.
    sprint_metrics_dor_full_since: str = "2026-12-14"
    # Jira field «Заказчик» (text) that the DoR asks for in DM issues.
    sprint_metrics_customer_field: str = "customfield_32545"
    # Open MRs older than this (days) go to the duty's «Брошенные MR» list.
    sprint_metrics_mr_stale_days: int = 30
    # «DM. Распределительная пещера»: the only way in; its queue is part of «Вход в процесс».
    sprint_metrics_cave_sprint_id: int = 3024
    # /api/flow answers are kept this long (seconds): one dashboard asks the same thing dozens of times.
    flow_api_cache_seconds: int = 60
    # Container tasks the bot labels dm-container in the running sprint: «Ревью в команде (...)»,
    # «[support] <name> - Q4 S6», «Support <name> — 26 Q3 S5». Empty = off.
    sprint_metrics_container_regex: str = (
        r"^\s*Ревью в команде \(|^\s*\[?support\]?\s+\S+.*\bQ\d\s*S\d|^\s*\[?support\]?\s+(?:\d\d\s*)?Q\d\s*S\d"
    )
    # Manual XmR limits for «not above usual» norms (metric key -> limit), when the process or a
    # metric's definition changed. Raising a norm is Andrey's decision. JSON in env.
    flow_baseline_overrides: dict[str, float] = {}
    # A user token to read the core-dino group dm-duty if the app refuses the bot (optional).
    sprint_metrics_dino_token: str = ""
