"""Application configuration.

pydantic-settings is the single source of truth for every environment
variable.  No ``os.environ`` calls appear anywhere in the codebase.
All variables are documented in ``.env.example``.
"""

from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # ── Core ─────────────────────────────────────────────────────────────────
    ENVIRONMENT: Literal["development", "test", "production"] = "development"
    SECRET_KEY: str
    DATABASE_URL: str
    REDIS_URL: str = "redis://localhost:6379"
    ALLOWED_ORIGINS: str = "http://localhost:3000"
    LOG_LEVEL: str = "info"
    METRICS_TOKEN: str = ""  # static bearer token for /metrics scrape jobs

    # ── JWT ───────────────────────────────────────────────────────────────────
    JWT_SECRET_KEY: str = ""
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    # A just-used refresh token works once more for this long, in case the
    # phone lost signal before the reply arrived. 0 turns this off.
    REFRESH_TOKEN_GRACE_SECONDS: int = 60

    # ── Identifier hashing ───────────────────────────────────────────────────
    # Minimum 32 random bytes, base64-encoded.  Used to salt SHA-256 hashes of
    # every login identifier (Privy DIDs, email addresses, and legacy phone
    # numbers) so that a raw rainbow table cannot reverse stored hashes even if
    # the database is compromised.  The env var keeps its historical name.
    PHONE_HASH_SALT: str = ""

    # ── Privy authentication (email OTP) ─────────────────────────────────────
    # Privy (https://privy.io) is the primary login provider: the frontend runs
    # the email OTP flow and posts the resulting tokens to POST /auth/privy/verify.
    #
    # PRIVY_APP_ID           — Privy application ID.  Doubles as the JWT ``aud``
    #                          claim; MUST be identical to the frontend's
    #                          NEXT_PUBLIC_PRIVY_APP_ID or every token fails the
    #                          audience check.
    # PRIVY_VERIFICATION_KEY — ES256 public key (PEM SPKI, "-----BEGIN PUBLIC
    #                          KEY-----" …), copied from the Privy Dashboard under
    #                          Configuration > App settings.  Verifies both the
    #                          access token and the identity token.
    #
    # Leave both empty to disable Privy login (POST /auth/privy/verify then 401s).
    PRIVY_APP_ID: str = ""
    PRIVY_VERIFICATION_KEY: str = ""

    # ── SMS gateway ───────────────────────────────────────────────────────────
    # Phone login is unused (Privy email login replaced it). While this is
    # false, /auth/otp/* and the voice OTP callback answer 404.
    PHONE_LOGIN_ENABLED: bool = False
    SMS_GATEWAY: str = "console"  # console | africastalking
    AFRICASTALKING_API_KEY: str = ""
    AFRICASTALKING_USERNAME: str = ""
    # Optional sender ID or shortcode registered with your mobile network.
    # Required for Kenya (Safaricom rejects unregistered alphanumeric senders).
    # Set to your AT-assigned shortcode (e.g. "20880") or registered alphanumeric ID.
    # Leave empty to use Africa's Talking's default shared sender.
    AFRICASTALKING_SENDER_ID: str = ""
    # Voice OTP fallback via Africa's Talking outbound call (TTS).
    # Enable when SMS is carrier-rejected (e.g. Safaricom Kenya rejects unregistered).
    AFRICASTALKING_VOICE_ENABLED: bool = False
    # AT-assigned virtual phone number for outbound voice calls (e.g. "+254711082XXX").
    # Required when AFRICASTALKING_VOICE_ENABLED=true.
    AFRICASTALKING_VOICE_NUMBER: str = ""
    # Publicly reachable base URL of this server — used to build AT voice callback URLs.
    # Must be accessible from the internet when AFRICASTALKING_VOICE_ENABLED=true.
    # Example: https://api.crisismap.matata.org
    APP_PUBLIC_URL: str = ""

    # ── Email delivery ────────────────────────────────────────────────────────
    # EMAIL_PROVIDER=console  — prints to stdout; no network call (default, dev/CI).
    # EMAIL_PROVIDER=smtp     — sends via any SMTP server (Mailpit locally,
    #                           Postal / any MTA in production).
    #
    # Dev default points at the Mailpit container (docker-compose service
    # "mailpit").  In production point at your self-hosted Postal instance.
    EMAIL_PROVIDER: str = "console"  # console | smtp

    # SMTP connection settings — only required when EMAIL_PROVIDER=smtp.
    SMTP_HOST: str = "mailpit"  # docker-compose service name in dev
    SMTP_PORT: int = 1025  # Mailpit SMTP port (dev); Postal default 25/587
    SMTP_USERNAME: str = ""  # leave empty for Mailpit (no auth needed)
    SMTP_PASSWORD: str = ""  # leave empty for Mailpit (no auth needed)
    SMTP_USE_TLS: bool = False  # set True when using Postal with TLS (port 587)
    SMTP_USE_STARTTLS: bool = False  # set True for STARTTLS (port 587 on many MTAs)

    # The envelope / display From address for all outgoing mail.
    NOTIFICATION_FROM_EMAIL: str = "noreply@crisismap.matata.org"

    # ── Content moderation ────────────────────────────────────────────────────
    # MODERATION_PROVIDER=mock        — no AWS required (default, dev/CI).
    # MODERATION_PROVIDER=rekognition — AWS Rekognition; Free Tier: 5k images/month.
    MODERATION_PROVIDER: str = "mock"

    # ── Photo privacy (faces and identity documents) ──────────────────────────
    # PHOTO_PRIVACY_PROVIDER=mock  — photos are stored unchanged (default, dev/CI).
    # PHOTO_PRIVACY_PROVIDER=local — the AI worker hides faces and ID documents, on
    #                                this server (needs the tesseract binary).
    PHOTO_PRIVACY_PROVIDER: str = "mock"

    # ── Object storage (S3 / MinIO / Cloudflare R2) ───────────────────────────
    # STORAGE_BACKEND=mock — in-memory, no credentials needed (default, dev/CI).
    # STORAGE_BACKEND=s3   — AWS S3, MinIO, or any S3-compatible service.
    STORAGE_BACKEND: Literal["mock", "s3"] = "mock"

    # ── AWS credentials (used by Rekognition and/or S3) ───────────────────────
    AWS_REGION: str = "us-east-1"
    AWS_ACCESS_KEY_ID: str | None = None
    AWS_SECRET_ACCESS_KEY: str | None = None

    # ── S3 / MinIO bucket ─────────────────────────────────────────────────────
    S3_BUCKET_NAME: str | None = None
    # Leave empty for AWS S3.  MinIO / R2 example: http://localhost:9000
    S3_ENDPOINT_URL: str | None = None
    # Storage-only credentials. Fall back to AWS_* when unset; set them when
    # photos live in MinIO / R2 while Rekognition still needs real AWS keys.
    S3_ACCESS_KEY_ID: str | None = None
    S3_SECRET_ACCESS_KEY: str | None = None

    # ── GIS worker ────────────────────────────────────────────────────────────
    # Geocoding provider for landmark-based building matching (spec §9.2 step 3).
    # nominatim — free OpenStreetMap Nominatim API (default, no key required).
    # google    — Google Maps Geocoding API (requires GOOGLE_GEOCODING_API_KEY).
    # mock      — deterministic stub for tests and CI.
    GEOCODING_PROVIDER: str = "nominatim"

    # Required only when GEOCODING_PROVIDER=google.
    GOOGLE_GEOCODING_API_KEY: str = ""

    # Optional ISO 3166-1 alpha-2 country code to bias geocoding results toward
    # the deployment country (e.g. "ke" for Kenya, "ug" for Uganda, "ng" for
    # Nigeria).  Leave empty to allow global geocoding with no country bias —
    # required for multi-country or global deployments.
    GEOCODING_COUNTRY_CODE: str = ""

    # Contact shown in the Nominatim User-Agent, as its usage policy requires
    # an identifiable application. A URL or an email both work.
    GEOCODING_CONTACT: str = "https://github.com/Kubu-Ventures/Matata-backend"

    # Geocoding results are cached in Redis, keyed by a SHA-256 of the
    # normalised landmark text (the text itself is never stored).
    GEOCODING_CACHE_TTL_S: int = 30 * 24 * 3600  # a found location
    GEOCODING_CACHE_MISS_TTL_S: int = 24 * 3600  # "no result", retried daily

    # Nearest-neighbour building search radius in metres (spec §9.2).
    # Expanded dynamically to min(accuracy_m * 1.5, 100) when GPS accuracy > 50 m.
    BUILDING_FOOTPRINT_SEARCH_RADIUS_M: int = 30

    # Reports one reporter token may submit per hour (spec §5.4 sets 10).
    # Raise it temporarily for field tests where one phone files many reports.
    REPORT_SUBMISSIONS_PER_HOUR: int = 10

    # Photos a reporter may send for one report per hour, replacements included.
    REPORT_PHOTO_UPLOADS_PER_HOUR: int = 5

    # Per-IP hourly limits on new anonymous sessions and on reports sent from
    # anonymous sessions, so nobody can flood the map by opening new sessions.
    # Generous because many phones on one mobile network or training Wi-Fi
    # share an address. 0 turns a limit off.
    ANONYMOUS_SESSIONS_PER_IP_PER_HOUR: int = 120
    ANONYMOUS_REPORTS_PER_IP_PER_HOUR: int = 120

    # Days a report photo is kept before the retention sweep deletes it from
    # storage (app/workers/retention_tasks.py). 0 keeps photos indefinitely
    # (the default); the report record itself is never deleted by the sweep.
    PHOTO_RETENTION_DAYS: int = 0

    # Reported GPS accuracy assumed when a client sends none, used to turn
    # distances into match probabilities (see GISService._probabilities).
    GPS_DEFAULT_ACCURACY_M: float = 15.0

    # API keys for partner services that call GET /gis/building/match from
    # their own servers, as comma-separated ``name:key`` pairs, e.g.
    # ``mapper-bot:3f9c...``. A caller sending a known key in ``X-API-Key``
    # gets its own, larger rate limit (see app/core/rate_limits.py); callers
    # without a key share the per-IP public limit. Empty: no partner keys.
    PARTNER_API_KEYS: str = ""

    # ── Celery ────────────────────────────────────────────────────────────────
    # Both default to REDIS_URL when left empty, so no change is needed for
    # development.  Override in production to use separate Redis databases or
    # a dedicated broker such as RabbitMQ.
    CELERY_BROKER_URL: str = ""
    CELERY_RESULT_BACKEND: str = ""

    # ── AI / Vision worker ─────────────────────────────────────────────────────
    # VISION_PROVIDER=mock        — deterministic stub (default, dev/CI).
    # VISION_PROVIDER=openai      — GPT-4o (requires OPENAI_API_KEY).
    # VISION_PROVIDER=anthropic   — Claude, model ANTHROPIC_VISION_MODEL
    #                               (requires ANTHROPIC_API_KEY).
    # VISION_PROVIDER=ollama      — local open-source model via Ollama (free, no key).
    #                               Requires Ollama running locally with a
    #                               vision-capable model (e.g. `ollama pull llava`).
    VISION_PROVIDER: str = "mock"
    OPENAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    # Claude model for photo assessment. claude-haiku-5-5 costs far less per
    # photo; claude-opus-5-5 is the most capable current Opus.
    ANTHROPIC_VISION_MODEL: str = "claude-opus-5-5"
    # Ollama — only required when VISION_PROVIDER=ollama.
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_VISION_MODEL: str = "llava"
    # Alert ops when the AI queue depth exceeds this value.
    AI_PROCESSING_QUEUE_ALERT_DEPTH: int = 500

    # ── Confidence-based analyst routing thresholds ────────────────────────────
    # Rationale: responsible AI guidelines require that predictions
    # below 60% confidence are treated as operationally unreliable and must
    # receive mandatory human review before influencing response decisions.
    #
    # AI_CONFIDENCE_CRITICAL_THRESHOLD (< value → critical priority)
    #   0.60: model is essentially choosing between three severity levels with
    #   less than 60% certainty — too uncertain for autonomous action.
    #
    # AI_CONFIDENCE_HIGH_PRIORITY_THRESHOLD (< value → high priority)
    #   0.80: moderate confidence; divergence or borderline quality triggers
    #   analyst flag even when confidence is in this band.
    #
    # AI_QUALITY_CRITICAL_THRESHOLD (< value → critical priority)
    #   0.30: image is unusable; any severity prediction is noise.
    AI_CONFIDENCE_CRITICAL_THRESHOLD: float = 0.60
    AI_CONFIDENCE_HIGH_PRIORITY_THRESHOLD: float = 0.80
    AI_QUALITY_CRITICAL_THRESHOLD: float = 0.30
    # Baseline divergence threshold used before any analyst feedback has
    # accumulated.  Once get_ai_accuracy() has enough data it writes a
    # calibrated value to Redis and the AI worker reads it from there instead.
    AI_DIVERGENCE_THRESHOLD_DEFAULT: float = 0.70
    # Minimum number of high-confidence (ai_confidence > 0.7) feedback entries
    # required before the auto-calibration loop is allowed to write a new
    # threshold to Redis.  Below this count the sample is statistically too
    # small and the existing (or default) threshold is preserved unchanged.
    AI_DIVERGENCE_MIN_SAMPLE: int = 30
    # AI worker logs a WARNING when it reads a threshold that has not been
    # refreshed within this many days — a sign that analyst throughput has
    # dropped and the calibration may have drifted.
    AI_DIVERGENCE_STALENESS_DAYS: int = 7

    # ── Duplicate detection ────────────────────────────────────────────────────
    # Candidate reports must fall within ±DUPLICATE_TIME_WINDOW_HOURS of the
    # incoming report's created_at to be considered potential duplicates.
    # Rationale: two reports of the same building separated by more than this
    # window represent distinct damage events (e.g. flood then earthquake),
    # not the same event reported twice.
    #
    # 72 h accommodates delayed offline submissions and slow cellular sync in
    # field conditions while preventing cross-event false positives.
    DUPLICATE_TIME_WINDOW_HOURS: int = 72

    # ── i18n / Translation ────────────────────────────────────────────────────
    # TRANSLATION_PROVIDER=libretranslate  — calls a self-hosted LibreTranslate
    #                                        container (default; no API key needed
    #                                        for self-hosted).
    # TRANSLATION_PROVIDER=argostranslate  — offline open-source fallback;
    #                                        requires ``pip install argostranslate``
    #                                        and pre-installed language packages.
    # TRANSLATION_PROVIDER=mock            — deterministic stub (tests / CI only).
    TRANSLATION_PROVIDER: str = "libretranslate"

    # Base URL of the LibreTranslate service.  The Docker Compose service name
    # ``libretranslate`` resolves within the compose network automatically.
    # Override to ``https://libretranslate.com`` to use the public hosted API
    # (requires LIBRETRANSLATE_API_KEY).
    LIBRETRANSLATE_URL: str = "http://libretranslate:5000"

    # API key for the LibreTranslate *public hosted* API at libretranslate.com.
    # Leave empty (the default) for self-hosted instances — no key is required.
    LIBRETRANSLATE_API_KEY: str = ""

    # Default / fallback language code when Accept-Language negotiation yields
    # no supported match.
    DEFAULT_LANGUAGE: str = "en"

    # ── Dashboard ─────────────────────────────────────────────────────────────
    DASHBOARD_BASE_URL: str = "https://crisismap.matata.org"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # .env is shared with other services; skip unknown vars
    )

    @field_validator("PRIVY_VERIFICATION_KEY")
    @classmethod
    def _unescape_pem_newlines(cls, value: str) -> str:
        """Accept the PEM on one line with literal ``\\n`` separators.

        Env files (Docker ``env_file``, most PaaS dashboards) cannot hold a
        multi-line value, so the key usually arrives as one escaped line.
        """
        return value.replace("\\n", "\n")

    # ── Derived helpers ───────────────────────────────────────────────────────
    @property
    def allowed_origins_list(self) -> list[str]:
        """Split the comma-separated ALLOWED_ORIGINS string into a list."""
        return [o.strip() for o in self.ALLOWED_ORIGINS.split(",") if o.strip()]

    @property
    def partner_api_keys(self) -> dict[str, str]:
        """Parse PARTNER_API_KEYS into ``{key: partner_name}``.

        Entries without a name or a key are ignored.
        """
        keys: dict[str, str] = {}
        for entry in self.PARTNER_API_KEYS.split(","):
            name, sep, key = entry.strip().partition(":")
            if sep and name.strip() and key.strip():
                keys[key.strip()] = name.strip()
        return keys


settings = Settings()  # type: ignore[call-arg]
