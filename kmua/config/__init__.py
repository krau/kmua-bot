import json
from pathlib import Path
from typing import Any, TypeVar

import pydantic
from dynaconf import Dynaconf

from kmua.consts import token_units_to_credits


class ProviderConfig(pydantic.BaseModel):
    """Named AI provider: base URL + API key pair."""

    url: str = "https://api.openai.com/v1"
    key: str = ""
    type: str = "chat_completions"
    """API compatibility type. Supported values:
    - "chat_completions": OpenAI Chat Completions API (default, broadly compatible)
    - "responses": OpenAI Responses API (newer OpenAI-native API)
    """
    api_type: str = "openai"
    """Underlying API family used for embedding / decision requests (and URL routing).

    Supported values:
    - "openai": OpenAI-compatible API (default; embed via ``/embeddings``)
    - "ollama": Ollama native API (embeddings via ``/api/embed``; chat via
      the OpenAI-compatible ``/v1/chat/completions`` endpoint).
    - "systemone": TypeSafe System One (``/v1/systemone``) decision protocol.
    - "gemini_decision" (alias "gemini"): Google Gemini Decisions API
      (``/v1beta/decisions``).

    For "ollama", ``url`` should be the Ollama server root (e.g.
    ``http://localhost:11434``); a trailing ``/v1`` is stripped and re-added
    where the OpenAI-compatible path is required. No API key is required
    (``key`` is optional and sent as a bearer token when set).
    """
    decision_protocol: str | None = None
    """Optional explicit decision protocol override for this provider.

    Use this when a single provider serves both OpenAI-compatible chat models
    and a decision model endpoint (for example, Gemini with ``url`` ending in
    ``/v1beta/openai`` or a gateway serving ``/v1/systemone``). Built-in values:
    ``"systemone"``, ``"gemini_decision"`` (plus any custom protocol registered
    via :func:`kmua.plugins.agent.decision.register_decision_protocol`).
    """
    proxy: str | None = None
    """Optional HTTP proxy for requests to this provider.

    Accepts any httpx proxy URL: ``http://``, ``https://`` or ``socks5://``.
    Example: ``http://127.0.0.1:7890`` or ``socks5://user:pass@127.0.0.1:1080``.
    When unset, :attr:`_AppConfig.agent_proxy` is used as a fallback.
    """


class SearchProviderConfig(pydantic.BaseModel):
    """Endpoint settings for one web search backend."""

    key: str = ""
    url: str | None = None
    """Optional base URL override (mirror or self-hosted endpoint)."""
    proxy: str | None = None
    """Optional proxy; falls back to ``agent_proxy`` when unset."""
    include_answer: bool = True
    """Ask for a query-level synthesized answer. Used by Tavily."""


class SearchConfig(pydantic.BaseModel):
    """Priority-ordered web search backends.

    ``providers`` is a fallback order: each backend is tried until one returns
    results. A backend listed without its API key is skipped.
    """

    providers: list[str] = ["duckduckgo"]
    # Whether an empty result set should fall through to the next backend.
    fallback_on_empty: bool = True
    timeout: int = pydantic.Field(default=20, ge=1)
    tavily: SearchProviderConfig = pydantic.Field(default_factory=SearchProviderConfig)
    brave: SearchProviderConfig = pydantic.Field(default_factory=SearchProviderConfig)
    deepseek: SearchProviderConfig = pydantic.Field(
        default_factory=SearchProviderConfig
    )
    duckduckgo: SearchProviderConfig = pydantic.Field(
        default_factory=SearchProviderConfig
    )


class _AppConfig(pydantic.BaseModel):
    # base config
    token: str
    owners: list[int]
    db_url: str = "sqlite+aiosqlite:///./data/kmua.db"
    # APScheduler job store database URL (sync)
    # If not set, uses db_url with async driver replaced by sync driver
    # Allows separating job storage from main database
    jobstore_db_url: str | None = None
    pg_pgroonga: bool = False
    session_name: str = "kmua"
    api_id: int = 1025907
    api_hash: str = "452b0359b988148995f22ff0f4229750"
    use_ipv6: bool = False
    log_retention_days: int = 30
    log_level: str = "INFO"
    lang: str = "zh-CN"
    fans_channel: str | int | None = None  # username or chat_id
    nickname: str = "kmua"

    # health check server for container monitoring
    #
    # Deprecated: these fields are kept as aliases for the `webapp_*` settings
    # below. The HTTP server is now provided by `kmua.webapp` (FastAPI), which
    # serves /health and /ready with identical semantics. When `webapp_host` /
    # `webapp_port` are left at their defaults, these values are used instead.
    health_check_enabled: bool = False

    # Telegram Mini App management panel.
    #
    # The panel and the health check endpoints share a single FastAPI app on a
    # single port. When `webapp` is false only /health and /ready are served, so
    # container health checks keep working with the panel disabled.
    webapp: bool = False
    webapp_host: str = "0.0.0.0"
    webapp_port: int = 8180
    # Public HTTPS base URL of the panel. Required when `webapp` is enabled:
    # Telegram refuses to open Mini Apps over plain HTTP.
    webapp_url: str = ""
    # Mini App short name registered via BotFather (/newapp). Used to build the
    # direct link that carries group context: t.me/<bot>/<short_name>?startapp=...
    webapp_short_name: str = "panel"
    # Set the chat menu button to open the panel.
    webapp_menu_button: bool = True
    # HS256 secret for session tokens. Derived from the bot token when empty.
    webapp_jwt_secret: str = ""
    webapp_jwt_ttl: int = 21600  # 6 hours
    # Max age of Telegram initData, in seconds. Guards against replay.
    webapp_initdata_ttl: int = 300
    # CORS origins. Empty means same-origin only; only set this for local dev.
    webapp_allow_origins: list[str] = []
    # Addresses whose X-Forwarded-For header is trusted, for rate limiting and logs.
    # Defaults to loopback, which is right when the reverse proxy runs on the same
    # host. Widen it only for the proxy's actual address: trusting "*" while the
    # port is reachable directly lets any client forge its way past the limiter.
    webapp_trusted_proxies: list[str] = ["127.0.0.1", "::1"]
    # Static asset directory. Defaults to kmua/webapp/dist when empty.
    webapp_static_dir: str = ""
    # Master switch for editing user records from the developer panel.
    webapp_admin_edit_user: bool = True

    # event loop lag monitor: detects when the single asyncio event loop is
    # blocked (the root cause of "bot freezes, no logs, no response"). When the
    # measured scheduling lag exceeds the threshold, a warning is logged together
    # with stack traces of the currently running tasks so the culprit await/call
    # can be identified.
    loop_monitor_enabled: bool = True
    loop_monitor_interval: float = 1.0  # how often to sample lag (seconds)
    loop_monitor_threshold: float = 1.0  # warn when lag exceeds this (seconds)
    # While the loop stays frozen longer than this, faulthandler writes native
    # all-thread stacks to stderr every N seconds. 0 disables.
    loop_monitor_native_dump_timeout: float = 10.0

    # Telegram session health monitor: periodically probes the main session
    # with a lightweight API call; if it fails repeatedly (zombie session),
    # force-restarts the session to restore connectivity. This works around
    # a recovery gap in kurigram where a silently-dropped TCP connection
    # leaves the session stuck without auto-reconnect.
    session_health_enabled: bool = True
    session_health_interval: float = 60.0  # seconds between checks
    session_health_timeout: float = 15.0  # probe invoke timeout
    session_health_threshold: int = 3  # consecutive failures before restart
    session_health_cooldown: float = 60.0  # min seconds between restarts
    # Hard cap for a forced session.restart(); a hung restart (kurigram can
    # block inside stop() on its single crypto thread) must not block the
    # monitor forever.
    session_health_restart_timeout: float = 90.0
    # If no update arrives within this many seconds, the recv path is
    # considered dead (half-open TCP) and a restart is forced.
    session_health_stale: float = 300.0
    # Hard bound (seconds) for one job on a session's crypto executor
    # (pack/unpack/encrypt/decrypt). kurigram awaits those with no timeout:
    # when the queue backs up, a handler stuck on one of them freezes the
    # dispatcher and the session goes deaf while the process stays alive.
    # Timeouts surface as TimeoutError (an OSError subclass), which triggers
    # kurigram's own recovery (ping failure -> session restart).
    session_crypto_timeout: float = 15.0

    # external services
    redis: bool = False
    redis_endpoint: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0
    redis_password: str = ""

    # btts https://github.com/krau/btts
    btts: bool = False
    btts_api_url: str | None = None
    btts_api_key: str | None = None
    btts_indexed_cachettl: int = 600

    # cache
    cachettl_agent_history: int = 86400 * 3
    cachettl_chatfull: int = 86400 * 3
    cachettl_artwork_pic_file_id: int = 86400 * 7
    cachettl_sticker_fileid: int = 86400 * 7
    cachettl_history_message: int = 86400 * 3
    cachettl_message_object: int = 7200
    cache_message_object_per_chat_limit: int = 50
    cachettl_sync_members: int = 86400

    # manyacg https://github.com/krau/manyacg
    manyacg_api_url: str = "https://api.manyacg.top/v1"
    manyacg_api_key: str | None = None
    manyacg_channel: str = "MoreACG"
    manyacg_bot: str = "kirakabot"
    manyacg_setu_cd: int = 1
    manyacg_randavatar_cd: int = 5
    manyacg_hybrid_search: bool = True

    # aniobjcut https://github.com/ManyACG/anime-object-cut
    aniobjcut: bool = False
    aniobjcut_api_url: str = "http://localhost:39728"
    aniobjcut_api_key: str | None = None

    # infographic-api https://github.com/krau/infographic-api
    infographic: bool = False
    infographic_api_url: str = "http://localhost:3000"
    infographic_api_key: str | None = None

    # bot avatar change
    avatar_change_enabled: bool = False
    avatar_change_interval: int = 24  # hours

    # agent
    agent: bool = False
    agent_group_context_nearby_message_count: int = 0
    agent_follow_up: bool = True
    # 决策模型配置 (支持 /v1/systemone 协议、Gemini Decisions API 以及自定义注册协议)。
    # 值为 "provider/model" 或 "<protocol>:<provider>/<model>" 形式的 spec:
    #   agent_decision_model = "typesafe/jev-latest"
    #   agent_decision_model = "gemini/gemini-decision-2"
    # 留空则不使用全局决策模型; follow-up 接话判断会自动回退到 agent_model_small。
    agent_decision_model: str | None = None
    # follow-up 接话判断专用决策模型覆盖; 留空时继承 agent_decision_model。
    agent_followup_decision_model: str | None = None
    # follow-up 决策模型相关性概率阈值 (0-1): noul 概率达到该值才判定为延续话题。
    agent_followup_decision_threshold: float = pydantic.Field(
        default=0.5, ge=0.0, le=1.0
    )
    # 决策模型单次调用总超时 (秒, 含重试); None 时沿用 agent_small_model_timeout, 0 = 不限时。
    agent_decision_timeout: float | None = pydantic.Field(default=None, ge=0.0)
    # 决策模型遇到可重试错误 (网络异常/408/429/5xx) 时的最大重试次数。
    agent_decision_max_retries: int = pydantic.Field(default=1, ge=0, le=5)
    # 决策模型调用失败或超时时是否回退到 small_model 继续完成 follow-up 相关性判断。
    agent_decision_fallback_to_small: bool = False
    # 群聊昵称提及消歧: 仅在配置了决策模型且为纯昵称子串命中(非 @ / Reply / 私聊)时生效;
    # 未配置决策模型或调用异常时自动回退为直接唤醒。
    agent_decision_wake_disambiguation: bool = True
    agent_decision_wake_threshold: float = pydantic.Field(default=0.5, ge=0.0, le=1.0)
    # 群记忆与用户画像提取前置门控: 过滤纯水群/无长期价值批次; 未配置决策模型或失败时直接放行。
    agent_decision_memory_gate: bool = True
    agent_decision_memory_threshold: float = pydantic.Field(default=0.5, ge=0.0, le=1.0)
    # 群记忆冷却期内由决策模型高置信度破冰放行的概率阈值; 0 表示关闭冷却期破冰。
    agent_decision_memory_cooldown_bypass_threshold: float = pydantic.Field(
        default=0.8, ge=0.0, le=1.0
    )
    # 双向对话好感度决策模型结算: 启用且配置了决策模型时，单次并行评估态度分、实质互动、
    # 操纵刷好感与画像价值，将好感度与 memory_agent 解耦; 未配置或失败时回退到 memory_agent。
    agent_decision_affection: bool = True
    # 单个用户每日通过聊天获得的正向永久好感增量上限 (按阻尼后实际增幅计); 0 = 不限制。
    # 礼物等非对话来源不受该上限限制。
    agent_affection_daily_positive_cap: int = pydantic.Field(default=80, ge=0)
    # 频道自动评论前置筛选与策略建议: 过滤广告/水贴并生成评论角度与投票建议;
    # 未配置决策模型、调用失败或文本模型遇到纯媒体贴时自动放行给 comment_agent。
    agent_decision_channel_comment_gate: bool = True
    agent_decision_channel_comment_threshold: float = pydantic.Field(
        default=0.5, ge=0.0, le=1.0
    )
    agent_decision_channel_poll_threshold: float = pydantic.Field(
        default=0.65, ge=0.0, le=1.0
    )
    agent_cross_group_memory: bool = False
    agent_group_memory: bool = True
    # Personal long-term episodic/semantic vector memory (`user_memory_items`).
    # Reuses group memory's embedding & extraction models when not overridden.
    agent_user_long_memory: bool = True
    # Group long-term memory settings (stored in kmua's main DB `group_memories` table).
    # Models reuse `agent_providers` ("provider/model" spec) and fall back to
    # `agent_model_small` / `agent_model` and `agent_sticker_embed_model`.
    agent_group_memory_model: str | None = None
    agent_group_memory_embed_model: str | None = None
    agent_group_memory_embed_dimensions: int = 1024
    agent_group_memory_decay_enabled: bool = True
    agent_group_memory_decay_rate: float = 1.5
    agent_group_memory_decay_weight: float = pydantic.Field(
        default=0.25, ge=0.0, le=1.0
    )
    agent_group_memory_reinforcement_factor: float = 0.3
    agent_group_memory_custom_fact_extraction_prompt: str | None = None
    # 群记忆常规冷却时长 (秒); 冷却期内若配置了决策模型且超过破冰阈值仍可提前提取。
    agent_group_memory_cooldown_seconds: int = pydantic.Field(default=1800, ge=0)
    # 单个群每小时最多执行主模型群记忆提取的次数上限 (含冷却期破冰), 防止大群刷爆成本。
    agent_group_memory_max_updates_per_hour: int = pydantic.Field(
        default=3, ge=1, le=20
    )
    # 低活跃群静默兜底: 缓冲消息达到该数量且静默指定秒数后触发一次提取检查; 0 关闭。
    agent_group_memory_idle_min_messages: int = pydantic.Field(default=25, ge=0)
    agent_group_memory_idle_seconds: int = pydantic.Field(default=1800, ge=60)
    # Named providers: keys are provider names, values are {url, api_key}.
    # The "default" provider is used when a model spec has no explicit provider prefix.
    # Example:
    #   [agent_providers.openai]
    #   url = "https://api.openai.com/v1"
    #   api_key = "sk-..."
    #   [agent_providers.local]
    #   url = "http://localhost:11434"
    #   api_key = "ollama"
    #   api_type = "ollama"   # native Ollama API for embeddings
    agent_providers: dict[str, ProviderConfig] = {"default": ProviderConfig()}
    # Global proxy for all agent model requests (fallback for providers without
    # an explicit ``proxy``). Accepts the same URL forms as
    # ``ProviderConfig.proxy``. Example: ``http://127.0.0.1:7890``.
    agent_proxy: str | None = None
    # Dedicated egress proxy for fetching external / user-supplied URLs
    # (read, write, tg media URLs, RSS feeds, and external link parsers) so
    # requests do not expose the server's real IP. Supports http://, https://,
    # socks5://, socks5h:// (e.g. ``socks5h://127.0.0.1:40000``).
    outbound_proxy: str | None = None
    # When True, refuse fetching arbitrary user-supplied URLs (read/write/tg
    # HTTP fetches, Crawl4AI, RSS) unless an outbound proxy is configured.
    outbound_proxy_required: bool = False
    # Model specs use the format "provider/model_name" or just "model_name"
    # (bare name uses the "default" provider).
    agent_model: str | None = "default/gpt-4.1"
    agent_model_multimodal: str | None = None  # falls back to agent_model if unset
    agent_model_small: str | None = None  # falls back to agent_model if unset
    agent_struct_model: str | None = None
    # Per-model pydantic-ai ModelSettings overrides: temperature, top_p,
    # max_tokens, thinking (minimal/low/medium/high/xhigh), openai_reasoning_effort,
    # extra_body for provider-native params, ... Empty dict = model defaults.
    # Keys are forwarded verbatim as ModelSettings; unknown keys are ignored.
    agent_model_options: dict[str, Any] = {}
    agent_model_multimodal_options: dict[str, Any] = {}
    agent_model_small_options: dict[str, Any] = {}
    agent_struct_model_options: dict[str, Any] = {}
    # Conversation compaction: in-place handoff summary on the conversation's
    # own model and prompt prefix once estimated tokens exceed window * ratio.
    # Setting window <= 0 disables compaction.
    agent_context_window_tokens: int = 128_000
    agent_context_compress_ratio: float = 0.8
    agent_compaction_summarize: bool = True
    # Fixed single-part clamp threshold (tokens) for runaway responses or huge
    # tool-call args. Decoupled from `agent_context_window_tokens` so large
    # windows do not let giant single parts linger in history; large payloads
    # should be passed by path/handle and read selectively with tools.
    agent_clamp_max_part_tokens: int = pydantic.Field(default=16_000, ge=1)
    # Post-exhaustion warm compaction: when a run exhausts today's quota and
    # history is at least this many estimated tokens, summarize it in the
    # background while the provider prompt cache is still warm so the next
    # day's turn does not pay 100% uncached input for yesterday's full context.
    # 0 disables warm post-exhaustion compaction.
    agent_exhausted_warm_compact_min_tokens: int = pydantic.Field(
        default=24_000, ge=0
    )
    # Cold-cache pruning: after this many idle seconds (provider prompt cache
    # assumed cold), prune histories larger than `agent_cold_history_max_tokens`
    # locally (zero LLM calls) instead of re-sending huge uncached context.
    # Setting either value to 0 disables cold-history pruning.
    # When `agent_cache_ttl_adaptive` is True, this acts as the cold-start
    # fallback while the heuristic estimator learns each model's actual KV TTL.
    agent_cold_history_idle_seconds: int = pydantic.Field(default=7200, ge=0)
    agent_cold_history_max_tokens: int = pydantic.Field(default=16_000, ge=0)
    # Adaptive prompt-cache TTL heuristics: infer per-model KV cache retention
    # from historical & live cache_read_tokens ratios across idle intervals so
    # cold-history pruning and proactive keep-alive adapt to each provider.
    agent_cache_ttl_adaptive: bool = True
    agent_cold_history_idle_min_seconds: int = pydantic.Field(default=300, ge=30)
    agent_cold_history_idle_max_seconds: int = pydantic.Field(default=14400, ge=60)
    # Instruction for the in-place summary call (runs on the conversation's
    # own model and system prompt; only this wording is customizable).
    agent_compaction_summary_instruction: str = (
        "Summarize the conversation above into a structured handoff summary "
        "for continuing the conversation later.\n"
        "IMPORTANT: If the conversation ends with an unanswered question or a "
        "request awaiting the user's response, you MUST preserve that exact "
        "question/request.\n"
        "Use this format (omit sections that are not applicable):\n"
        "## Goal\n"
        "[What the user wants; list multiple if the conversation covers "
        "different topics]\n"
        "## Constraints & Preferences\n"
        "- [Constraints or preferences the user stated]\n"
        "## Progress\n"
        "### Done\n"
        "- [x] [Completed items]\n"
        "### In Progress\n"
        "- [ ] [Current work]\n"
        "### Blocked\n"
        "- [Issues preventing progress]\n"
        "## Key Decisions\n"
        "- **[Decision]**: [Brief rationale]\n"
        "## Next Steps\n"
        "1. [Ordered next actions]\n"
        "## Critical Context\n"
        "- [Important data, pending questions, references; keep who said "
        "what, with sender names and ids exactly as labeled - never merge "
        "two speakers' words]\n"
        "## Additional Notes\n"
        "[Anything else important, including how the user addresses you]\n"
        "Output ONLY the structured summary; NEVER continue the "
        "conversation, NEVER respond to questions in it. Keep sections "
        "concise. Preserve exact names, ids, dates, links, preferences, and "
        "distinctive phrasing. Write in the same language as the "
        "conversation."
    )
    agent_multimodal: bool = True
    # Whether the struct model (channel comments, memory extraction) accepts
    # multimodal input. Comment posts with media the model cannot take are
    # silently skipped instead of being commented without the media.
    agent_struct_model_multimodal: bool = False
    # Stream model requests/responses internally. Received text is not edited
    # into a Telegram message; completed text blocks are sent normally.
    agent_streaming: bool = True
    # Whether agent replies are sent as Bot API rich messages (headings,
    # tables, formulas, task lists, details, inline media) instead of plain
    # text with entities. Falls back to entities when a rich send fails.
    agent_rich_output: bool = True
    # Multimodal handling mode: "route" switches the run (and, once media is
    # in history, every later run) to the multimodal model; "transcribe"
    # has the multimodal model describe the current message's media as text
    # and keeps the main model for the actual run - history stores only the
    # transcription, so later requests stay on the main model.
    agent_multimodal_mode: str = "route"
    # Instructions for the transcription run in transcribe mode.
    agent_multimodal_transcribe_prompt: str = (
        "用户发送了多媒体内容(图片/音频/视频/文档)。请仔细查看并转述其中"
        "包含的所有关键信息, 供另一个无法查看媒体的模型理解。只输出转述"
        "内容本身, 不要额外寒暄或解释。"
    )
    agent_multimodal_inputs: list[str] = [
        "photo",
        # "video",
        # "application/pdf",
    ]
    # Max multimodal items (images/video/binary) across user_prompt + history sent to model.
    # Oldest history items are stripped first when the total exceeds this limit.
    # 0 = no limit. 大部分'原生多模态'的模型无此限制
    agent_multimodal_max_items: int = 0
    # 每次 user prompt 中最多发送的多模态内容, 0 = no limit
    agent_multimodal_input_count: int = 2
    agent_extra_tools: list[str] = ["websearch", "webfetch"]
    # Web search backends, tried in this priority order until one returns
    # results. Built-in names: "tavily", "brave", "deepseek", "duckduckgo".
    # Per-backend key/url/proxy live under [agent_search.<name>].
    agent_search: SearchConfig = pydantic.Field(default_factory=SearchConfig)
    # crawl4ai API server for JS-rendered pages (e.g. docker run crawl4ai)
    # if not set, js=True requests will return an error
    agent_crawl_api_url: str | None = None
    # Optional proxy URL passed to crawl4ai's browser_config.proxy_config.
    # Leave unset for crawl4ai >= 0.9 (which rejects per-request proxy_config
    # and configures its egress proxy server-side via CRAWL4AI_UPSTREAM_PROXY).
    agent_crawl_api_proxy: str | None = None
    # crawl4ai >= 0.9 serves an authenticated API: the server must run with
    # CRAWL4AI_API_TOKEN and this must carry the same value. Without a token the
    # server binds its own container loopback, and a published port then accepts
    # and resets every request.
    agent_crawl_api_token: str | None = None
    agent_crawl_api_timeout: int = 60
    agent_model_timeout: int = 120  # Main model timeout (0 = no timeout)
    agent_small_model_timeout: int = 10  # Small model timeout for quick tasks
    agent_download_timeout: int = 30  # Download media timeout (0 = no timeout)
    # Overall wall-clock timeout for a single agent run (the whole iter loop,
    # including all tool calls and streaming). Prevents a stuck model/tool call
    # from blocking a dispatcher worker indefinitely. 0 = no timeout.
    agent_run_timeout: int = 600
    # Timeout for a single webfetch (_fetch_http via crawl4ai). 0 = no timeout.
    agent_webfetch_timeout: int = 45
    # Image generation/editing: "provider/model" spec.
    # Generation client is disabled when unset.
    agent_image_gen_model: str | None = None
    # Edit client falls back to gen model/provider when unset.
    agent_image_edit_model: str | None = None
    # Sticker semantic memory
    agent_sticker_memory: bool = False
    agent_sticker_memory_sample_rate: float = 0.5
    # 入库冷启动: 采样率随聊天已存贴纸数在此目标以下线性放大到 1.0, 加快冷启动群的库填充
    # None 或 <=0 关闭该行为 (恒用 agent_sticker_memory_sample_rate, 且不设工具显示的库存门槛)
    agent_sticker_warmup_count: int | None = 30
    agent_sticker_db_path: str = "data/sticker_vec.db"
    agent_sticker_ttl: int = 86400 * 7
    agent_sticker_min_keep_count: int = 100  # 少于此数量时不逐出过期贴纸
    # Embedding model spec: "provider/model". Falls back to agent_model provider.
    agent_sticker_embed_model: str = "default/text-embedding-3-small"
    agent_sticker_embed_dimensions: int = 1024
    # Description model spec. Falls back to agent_model when unset.
    agent_sticker_description_model: str | None = None
    agent_sticker_description_prompt: str = (
        "Describe what emotion, mood, or meaning this sticker conveys in 1-2 sentences. "
        "Focus on how it would typically be used in a conversation — "
        "e.g. expressing joy, sarcasm, agreement, frustration, or affection. "
        "Be concise and specific."
    )
    # Periodic sticker / reaction: force-inject the tool hint every N conversations.
    # 0 = disabled.
    agent_periodic_sticker_interval: int = 0
    agent_periodic_reaction_interval: int = 0
    # Code self-awareness: allow agent to read its own codebase to understand other features
    agent_code_awareness: bool = True
    # Custom file patterns to exclude from code repository (in addition to default security exclusions)
    # Example: ["*.md", "docs/**/*", "tests/**/*"]
    agent_code_exclude_patterns: list[str] = []

    # Agent workspace: sandboxed files the agent can write and send as documents
    agent_workspace_enabled: bool = True
    # Local session files (shell sandbox dirs, workspace databases) not
    # touched for this many days are removed by the daily cleanup job; 0
    # disables the sweep. Persisted files (Telegram-backed) are exempt.
    agent_workspace_retention_days: int = 30

    # Agent shell: run commands in a landlock sandbox (landrun).
    # The shell works in a per-session real directory; files are moved in and
    # out via work:// references by trusted bot code. Disabled by default.
    agent_shell_enabled: bool = False
    agent_shell_timeout: int = 30
    agent_shell_concurrency: int = 2
    # Chats where the shell tool is available; empty = not available anywhere.
    # Private chats use their positive user id, groups their negative id, so
    # one list covers both. Still gated by agent_shell_enabled and the global
    # agent whitelist.
    agent_shell_allowed_chats: list[int] = []
    # Outbound TCP ports allowed from the sandbox; empty = no network.
    agent_shell_network_ports: list[int] = [80, 443]
    # Mount the bot's own virtualenv read-only into the sandbox and prepend
    # its bin/ to PATH, so scripts can import the exact dependencies the bot
    # runs on. Always read-only; sensitive environment variables are stripped
    # from sandbox processes regardless of this switch.
    agent_shell_venv_access: bool = True
    # Max bytes one download reference may fetch: Telegram media
    # (chat://media, t.me links) and direct https file links alike.
    # work:// targets are additionally capped by the 5 MB workspace limit.
    agent_download_max_bytes: int = 20_000_000
    agent_landrun_path: str = "/usr/local/bin/landrun"
    # Filesystem the sandbox may reach beyond its own session directory (always
    # read-write + executable) and the codebase/venv mounts. Named after the
    # landrun flags: read+exec, read-only, read-write.
    agent_shell_read_only_exec_paths: list[str] = ["/usr"]
    agent_shell_read_only_paths: list[str] = ["/lib", "/lib64", "/bin", "/etc"]
    agent_shell_read_write_paths: list[str] = ["/dev"]
    # PATH inside the sandbox; the bot venv's bin/ is prepended when enabled.
    agent_shell_path: str = "/usr/local/bin:/usr/bin:/bin"
    # Resource caps enforced with bash ulimit inside the sandbox: landlock
    # covers the filesystem and the network, not resources. 0 skips the cap,
    # leaving the bot process's own limit in force.
    agent_shell_cpu_seconds: int = pydantic.Field(default=30, ge=0)
    agent_shell_memory_mb: int = pydantic.Field(default=256, ge=0)
    agent_shell_max_processes: int = pydantic.Field(default=16, ge=0)
    agent_shell_max_file_size_mb: int = pydantic.Field(default=10, ge=0)
    agent_shell_max_open_files: int = pydantic.Field(default=256, ge=0)
    # Command output longer than this many characters is truncated before it
    # reaches the model. 0 keeps everything.
    agent_shell_output_max_chars: int = pydantic.Field(default=64 * 1024, ge=0)
    # Max work:// files one shell call may stage into the sandbox. 0 = no cap.
    agent_shell_max_stage_files: int = pydantic.Field(default=10, ge=0)
    # Environment variable name fragments unset from the sandbox's environment
    # before the command runs. Narrowing this leaks host secrets into the
    # sandbox; widen it to cover vars the bot inherits from other tooling.
    agent_shell_env_sanitize_markers: list[str] = [
        "KMUA_",
        "_TOKEN",
        "_KEY",
        "_SECRET",
        "_PASSWORD",
    ]
    # Global shared shell state: every session's sandbox commands run with
    # HOME pointing at one shared directory, so CLI logins (gh, git, ...)
    # persist across sessions instead of dying with a session's sandbox.
    # This is the switch for the whole class of shared-state CLIs; disabling
    # it restores a per-session HOME.
    agent_shell_shared_state_enabled: bool = True
    # Directory backing that shared HOME. Deliberately outside the session
    # sweep, so it must be deleted by hand to revoke every CLI login at once.
    agent_shell_shared_state_path: str = "data/workspaces-shell-shared"

    # Master switch for channel comments (the per-chat ai_comment setting
    # still applies on top).
    agent_channel_comment_enabled: bool = True
    # Private chats: the user must have joined this channel before the agent
    # responds. Accepts "@username", a bare username or a numeric chat id;
    # None disables the gate.
    agent_private_chat_required_channel: str | None = None
    # experimental, maybe removed in the future
    agent_whitelist_mode: bool = False
    agent_whitelist: list[int] = []
    agent_channel_comment_prompt: str = "评论这条频道的帖子"

    # Mask credentials (API keys, tokens, private keys) out of tool returns
    # and agent replies before they reach the model or the chat. User input
    # is deliberately left untouched.
    agent_secret_masking: bool = True
    # Tool returns over this many characters are reduced before they persist
    # in history (re-sent on every later model request otherwise). 0 disables.
    agent_tool_output_limit: int = 10_000
    # Character budget for the reduced tool return (head+tail clamp), used as
    # the fallback when spill mode cannot write.
    agent_tool_output_max_chars: int = 4_000
    # Spill mode (default): the full payload is persisted to a local store and
    # the model gets a read_tool_result handle to page/search the original
    # losslessly; truncation only kicks in if the store write fails. False =
    # pure truncation, no read-back.
    agent_tool_output_spill: bool = True
    # Per-run usage ceilings for the main agent (pydantic-ai UsageLimits).
    # 0 (the default) disables an individual limit; set a value only when a
    # runaway task must be hard-cut. Note that the request limit binds before
    # the tool-call budget does.
    agent_usage_request_limit: int | None = None
    agent_usage_tool_calls_limit: int = 0
    agent_usage_total_tokens_limit: int = 0
    # 每个用户每天的免费 agent 额度基准, 单位是 credits (额度代币), 跨群共享, 按 UTC 日重置。
    # 设为 0 表示个人不限额。启用 `agent_quota_dynamic_user_enabled` 时以此值作为常客(1.0x)基准,
    # 按永久好感度分档缩放 (0.25x / 0.5x / 1.0x / 1.5x / 2.0x)。
    agent_quota_free_daily_credits: int = 300
    agent_quota_dynamic_user_enabled: bool = True
    # 每个群每天的免费 agent 额度默认开关/静态值, 单位是 credits, 按 UTC 日重置, 群内共享:
    # 群策略里自己设了正数时优先按群策略; 0 = 全局不分配默认群额度。
    # 启用 `agent_quota_dynamic_chat_enabled` 且本值 > 0 时, 未单独配置群策略的群按近 N 天
    # 真实活跃非 bot 成员数动态计算, 并屏蔽人数过少的套壳小群。
    agent_quota_chat_free_daily_credits: int = 600
    agent_quota_dynamic_chat_enabled: bool = True
    agent_quota_chat_active_days: int = pydantic.Field(default=14, ge=1, le=90)
    agent_quota_chat_min_active_members: int = pydantic.Field(default=5, ge=0)
    agent_quota_chat_active_scale: float = pydantic.Field(default=120.0, ge=0.0)
    agent_quota_chat_min_credits: int = pydantic.Field(default=200, ge=0)
    agent_quota_chat_max_credits: int = pydantic.Field(default=2500, ge=0)
    # 群公共池防抽干保护:
    # - 群池预留给无个人主体的系统/群级任务(群记忆、频道评论、匿名管理、RSS)的比例与上限;
    #   具名成员个人超额兜底不能穿透这条保底线。0 = 不预留。
    agent_quota_chat_system_reserve_ratio: float = pydantic.Field(
        default=0.2, ge=0.0, le=1.0
    )
    agent_quota_chat_system_reserve_max: int = pydantic.Field(default=200, ge=0)
    # - 单个具名成员每天最多可从同一群免费池借用的比例(同时不超过其个人日免费上限)。0 = 不额外限制。
    agent_quota_chat_per_user_borrow_ratio: float = pydantic.Field(
        default=0.25, ge=0.0, le=1.0
    )
    # 缓存读 token 折算成 credits 的比例。10 = 命中缓存的输入按 10% 计费; 100 = 不打折。
    # 缓存写 token 仍包含在普通 input_tokens 中按 100% 计费, 等后续按 provider 价格细分。
    agent_quota_cache_read_billing_percent: int = pydantic.Field(
        default=10, ge=0, le=100
    )
    # Record every agent run and its steps (model requests and responses, tool
    # calls and results) and expose them read-only in the panel. Off means no
    # session is created and no row is written; the switch is read per run.
    agent_trace_enabled: bool = True
    # Days a recorded run is kept; the daily cleanup job deletes older ones.
    # 0 or less keeps everything.
    agent_trace_retention_days: int = 30
    # Days an inactive user personal portrait is kept before the daily cleanup
    # job evicts it. Active users renew automatically on read; 0 or less keeps forever.
    agent_user_memory_retention_days: int = 180
    # Hard cap on one stored string (a message text, a tool result, the final
    # output). Longer values are cut and the event is marked as truncated.
    agent_trace_max_field_chars: int = 64_000
    ############################################################################
    agent_prompt: str = """"""
    agent_group_prompt: str = """"""
    ############################################################################
    agent_memory_prompt: str = """"""
    agent_affection_prompts: dict[str, str] = {}
    ############################################################################
    # internal | debug | some other configs
    workdir: Path = Path(__file__).resolve().parent.parent.parent / "data"
    debug: bool = False
    automigrate: bool = True
    cachedir: Path = workdir / "cache"
    avatar_cache_dir: Path = cachedir / "avatar"
    avatar_expire: int = 60 * 60 * 24  # 1 day
    # Cap concurrent avatar network refreshes (get_chat + download_media), so a
    # burst of cache misses (quote/waifu hot paths) cannot flood the Telegram
    # session with parallel file downloads.
    avatar_refresh_concurrency: int = 3
    # Hard timeout for one avatar refresh. Failures are remembered for
    # avatar_refresh_retry_after seconds so hot paths fall back to the cached/
    # default avatar instead of retrying a dead session on every call.
    avatar_refresh_timeout: float = 30.0
    avatar_refresh_retry_after: float = 10 * 60

    # coin cost
    cost_user_change_waifu_base: int = 16
    # cost = base * (count ** pow) + count * random.choice([0,16,32,...,144])
    cost_user_change_waifu_pow: int = 2

    cost_throw_bottle_base: int = 9
    cost_throw_bottle_pow: int = 1
    cost_pick_bottle_base: int = 3
    cost_pick_bottle_pow: int = 1

    coin_add_chance_on_message: float = 0.02
    # 群消息发言掉币防刷保护（仅限制掉币，不影响正常聊天）
    coin_message_min_text_length: int = pydantic.Field(default=4, ge=0)
    coin_message_cooldown: int = pydantic.Field(default=60, ge=0)
    coin_message_daily_limit: int = pydantic.Field(default=8, ge=0)
    # 全渠道非日常活跃硬币产出 UTC 每日总上限（0 = 不限制）
    coin_activity_daily_cap: int = pydantic.Field(default=1000, ge=0)
    # 群组触发硬币掉落所需的最少真实人类成员数（防止 1~4 人私密刷币群；0 = 不限制）
    coin_group_min_members: int = pydantic.Field(default=5, ge=0)
    coin_add_chance_for_quote_user: float = 0.7
    coin_add_chance_for_user_make_quote: float = 0.5
    # /q 语录防刷币保护（仅限制掉币奖励，不影响正常生成语录）
    # 文本消息至少包含多少个可见字符（且含至少一个字母/汉字）才可触发掉币；0 = 不限制
    coin_quote_min_text_length: int = pydantic.Field(default=4, ge=0)
    # 同一条消息链接掉币判定冷却（秒），防止 /d 删除后重复 /q 刷币；0 = 不限制
    coin_quote_msg_cooldown: int = pydantic.Field(default=86400, ge=0)
    # 同一引用者两次可掉币 /q 的最小间隔（秒）；0 = 不限制
    coin_quote_user_cooldown: int = pydantic.Field(default=180, ge=0)
    # 同一被引用者两次可掉币 /q 的最小间隔（秒）；0 = 不限制
    coin_quote_author_cooldown: int = pydantic.Field(default=180, ge=0)
    # 同一对用户（双向）两次可掉币 /q 的最小间隔（秒）；0 = 不限制
    coin_quote_pair_cooldown: int = pydantic.Field(default=600, ge=0)
    # 单个用户每 UTC 日通过 /q（引用或被引用各自独立计数）最多触发掉币次数；0 = 不限制
    coin_quote_daily_limit: int = pydantic.Field(default=10, ge=0)
    # Allow gifts like Amber Time Dew / Stardust Tuberose to grant AI credits (weekly capped).
    gift_credit_exchange_enabled: bool = True
    # Daily cap on raw permanent affection gained via gifts (UTC day; 0 = unlimited).
    # Prevents coin-rich users from buying unlimited permanent affection / AI quota tiers.
    gift_daily_affection_cap: int = pydantic.Field(default=25, ge=0)
    # Daily caps on gift transfers (sent/received per user per UTC day; 0 = unlimited)
    # and Mirror Butterfly first-transfer coin bonus payouts per user per UTC day.
    gift_transfer_daily_limit: int = pydantic.Field(default=5, ge=0)
    gift_transfer_bonus_daily_limit: int = pydantic.Field(default=2, ge=0)
    coin_add_on_randquote_max_pb: float = 0.4  # 防止某些群组设置过高的主动引用概率
    coin_add_chance_on_randquote: float = 0.5
    coin_add_chance_on_slash: float = 0.05
    coin_add_chance_on_be_slash: float = 0.05
    # /slash 交互防刷币保护（仅限制掉币，不影响正常互动回复）
    coin_slash_user_cooldown: int = pydantic.Field(default=180, ge=0)
    coin_slash_target_cooldown: int = pydantic.Field(default=180, ge=0)
    coin_slash_pair_cooldown: int = pydantic.Field(default=600, ge=0)
    coin_slash_daily_limit: int = pydantic.Field(default=5, ge=0)
    # 日常奖励间隔 (秒)
    coin_daily_add_interval: int = 86400
    # 每次日常活跃补贴数量 (足够覆盖常规换老婆/漂流瓶限流, 同时抑制长期通胀)
    coin_daily_add_count: int = 24 * 16
    # 被动产出软上限: 超过后日常补贴与普通发言掉币不再继续叠加, 主动互动/社交奖励不受此限制
    coin_passive_soft_cap: int = 20_000
    # 主动玩法小额奖励
    coin_add_on_daily_waifu: int = 48
    coin_add_on_bottle_reply: int = 32
    coin_bottle_reply_daily_limit: int = 5
    coin_bottle_reply_min_text_length: int = pydantic.Field(default=4, ge=0)
    # 语录猜作者小游戏 (/qquiz) 奖励与每日领奖次数上限
    coin_qquiz_reward: int = pydantic.Field(default=70, ge=0)
    coin_qquiz_daily_limit: int = pydantic.Field(default=5, ge=0)
    # 温室寻花小游戏 (/garden, 仅私聊) 每日领奖局数上限
    coin_garden_daily_limit: int = pydantic.Field(default=3, ge=0)
    # 少数派二选一小游戏 (/votegame, 仅群聊) 奖励与投票参数
    coin_vote_reward: int = pydantic.Field(default=100, ge=0)
    coin_vote_daily_limit: int = pydantic.Field(default=3, ge=0)
    coin_vote_chat_reward_daily_limit: int = pydantic.Field(default=6, ge=0)
    coin_vote_user_start_daily_limit: int = pydantic.Field(default=5, ge=0)
    coin_vote_max_active_per_chat: int = pydantic.Field(default=3, ge=1, le=10)
    coin_vote_min_voters: int = pydantic.Field(default=4, ge=2)
    coin_vote_min_member_age_hours: int = pydantic.Field(default=24, ge=0)
    coin_vote_duration_seconds: int = pydantic.Field(default=3600, ge=30, le=86400)

    # RSS subscription push.
    #
    # Whitelist mode is ON by default: polling arbitrary URLs on a chat's behalf is an
    # outbound-request grant, so a chat needs an explicit `rss_allowed` policy row
    # (set by an owner in the panel) before it can subscribe. Turning this off lets
    # every chat subscribe.
    rss_enabled: bool = True
    rss_whitelist_mode: bool = True
    # Minutes between polls of every active feed.
    rss_interval: int = pydantic.Field(default=30, ge=1, le=1440)
    # Minimum minutes between agent broadcasts to one chat (per-chat switch:
    # ChatConfig.rss_agent_broadcast).
    rss_agent_broadcast_interval: int = pydantic.Field(default=30, ge=1, le=1440)
    # FxEmbed-compatible API base for native Twitter/X parsing
    # (default: public FxTwitter instance; self-hosted workers can replace it).
    fxembed_api_url: str = "https://api.fxtwitter.com"

    # Agent scheduled tasks & reminders (Gemini Scheduled Actions style).
    agent_schedules_enabled: bool = True
    agent_schedule_allow_groups: bool = False
    agent_schedule_allow_group_messages: bool = False
    agent_schedule_max_per_user: int = pydantic.Field(default=10, ge=0)
    agent_schedule_max_per_chat: int = pydantic.Field(default=15, ge=0)
    agent_schedule_min_interval_minutes: int = pydantic.Field(default=30, ge=0)
    agent_schedule_concurrency: int = pydantic.Field(default=3, ge=1)
    agent_schedule_timeout: float = pydantic.Field(default=120.0, gt=0)
    agent_schedule_misfire_grace_minutes: int = pydantic.Field(default=15, ge=0)
    agent_schedule_max_failures: int = pydantic.Field(default=3, ge=1)
    agent_schedule_default_timezone: str = "Asia/Shanghai"

    # Proactive check-in after user goes quiet (also keeps KV prompt cache warm).
    agent_proactive_enabled: bool = True
    agent_proactive_allow_groups: bool = False
    # Idle seconds before triggering a proactive check-in (fallback when
    # adaptive cache-TTL estimation is disabled or still warming up).
    agent_proactive_idle_seconds: int = pydantic.Field(default=240, ge=30, le=3600)
    # Bounds and random jitter for heuristic proactive keep-alive interval.
    # Kept within a natural conversational window so long-TTL caches never
    # delay a proactive check-in awkwardly far past the user's last turn.
    agent_proactive_idle_min_seconds: int = pydantic.Field(default=120, ge=30, le=3600)
    agent_proactive_idle_max_seconds: int = pydantic.Field(default=360, ge=60, le=3600)
    agent_proactive_idle_jitter_ratio: float = pydantic.Field(
        default=0.15, ge=0.0, le=0.5
    )
    # Max consecutive proactive check-ins while the user stays silent (0 disables).
    agent_proactive_max_consecutive: int = pydantic.Field(default=1, ge=0, le=5)
    # Silently skip proactive check-ins when remaining credits are below this floor.
    agent_proactive_min_remaining_credits: int = pydantic.Field(default=30, ge=0)
    agent_proactive_timeout: float = pydantic.Field(default=60.0, gt=0)

    # Personal companion proactive DMs for high-affection active users.
    agent_companion_enabled: bool = False
    # Dry-run evaluates candidates and decision gates (with logs) without sending DMs.
    agent_companion_dry_run: bool = False
    # Non-empty whitelist restricts companion DMs to these user IDs (for staged rollout).
    agent_companion_whitelist: list[int] = pydantic.Field(default_factory=list)
    # Allow whitelisted users to bypass affection / recent-activity / prior-DM gates.
    agent_companion_whitelist_bypass_thresholds: bool = True
    agent_companion_min_affection: int = pydantic.Field(default=1000, ge=0)
    agent_companion_active_window_days: int = pydantic.Field(default=3, ge=1, le=90)
    agent_companion_min_recent_turns: int = pydantic.Field(default=1, ge=1, le=100)
    # Track A: observe eligible users' regular group chat messages for helpful/caring DMs.
    agent_companion_group_observe: bool = True
    agent_companion_group_debounce_min_seconds: int = pydantic.Field(
        default=300, ge=10, le=3600
    )
    agent_companion_group_debounce_max_seconds: int = pydantic.Field(
        default=900, ge=10, le=7200
    )
    # Track B: periodic sweep interval for greetings, affection, and memory follow-ups.
    agent_companion_sweep_interval_minutes: int = pydantic.Field(
        default=45, ge=5, le=1440
    )
    agent_companion_default_max_per_day: int = pydantic.Field(default=3, ge=1, le=10)
    agent_companion_max_per_day_cap: int = pydantic.Field(default=5, ge=1, le=12)
    agent_companion_default_min_interval_hours: float = pydantic.Field(
        default=3.0, ge=0.25, le=168.0
    )
    agent_companion_recent_chat_cooldown_hours: float = pydantic.Field(
        default=2.0, ge=0.0, le=72.0
    )
    # Global daily cap across all users (0 = unlimited). Companion DMs never deduct
    # user free quota; this bounds overall operator cost.
    agent_companion_global_daily_limit: int = pydantic.Field(default=30, ge=0, le=1000)
    agent_companion_decision_threshold: float = pydantic.Field(
        default=0.55, ge=0.0, le=1.0
    )
    agent_companion_group_decision_threshold: float = pydantic.Field(
        default=0.65, ge=0.0, le=1.0
    )
    agent_companion_max_intrusion_risk: float = pydantic.Field(
        default=0.35, ge=0.0, le=1.0
    )
    agent_companion_timeout: float = pydantic.Field(default=90.0, gt=0)
    agent_companion_default_active_start_hour: int = pydantic.Field(
        default=9, ge=0, le=23
    )
    agent_companion_default_active_end_hour: int = pydantic.Field(
        default=23, ge=0, le=23
    )


class _InternalConfig(pydantic.BaseModel):
    db_is_sqlite: bool = False
    db_is_postgres: bool = False
    db_is_mysql: bool = False


_T = TypeVar("_T", bound=pydantic.BaseModel)


def _get_typed_config[T: pydantic.BaseModel](
    config_class: type[T], settings_obj: Any = None
) -> T:
    if settings_obj is None:
        settings_obj = _settings

    config_dict = {}
    for field in config_class.__annotations__:
        if hasattr(settings_obj, field):
            config_dict[field] = getattr(settings_obj, field)
    return config_class(**config_dict)


def _resolve_settings_files() -> list[str]:
    """Return the settings files to load, as absolute paths, in load order.

    Dynaconf resolves relative names with `inspect.stack()`, which walks the whole
    interpreter stack building a frame info per frame (source files included) for
    each candidate name. On a cold container that costs seconds of source reads,
    and the result is a directory guess this project already knows: the package
    root (`/kmua` in the image, the checkout when running from source) and the
    working directory, each optionally with a `config/` subdirectory.
    """
    roots = [Path(__file__).resolve().parent.parent.parent, Path.cwd()]
    resolved: list[str] = []
    for name in ("settings.toml", "settings.dev.toml"):
        for root in roots:
            candidates = (root / name, root / "config" / name)
            found = next((path for path in candidates if path.is_file()), None)
            if found is not None:
                resolved.append(str(found))
                break
    return resolved


_settings = Dynaconf(
    envvar_prefix="KMUA",
    settings_files=_resolve_settings_files(),
    environments=False,
)

_LEGACY_HEALTH_ALIASES = {
    "webapp_host": "health_check_host",
    "webapp_port": "health_check_port",
}
"""Deprecated `health_check_*` keys mapped to the `webapp_*` keys replacing them."""

_legacy_health_keys_used: list[str] = []

_LEGACY_QUOTA_ALIASES = {
    "agent_quota_free_daily_credits": "agent_quota_free_daily_tokens",
    "agent_quota_chat_free_daily_credits": "agent_quota_chat_free_daily_tokens",
}
"""Token-denominated quota settings accepted while installations migrate to credits."""

_legacy_quota_keys_used: list[str] = []

_LEGACY_DECISION_ALIASES = {
    "agent_followup_decision_model": "agent_followup_jev_model",
    "agent_followup_decision_threshold": "agent_followup_jev_threshold",
}
"""Prototype `agent_followup_jev_*` keys accepted while installations migrate."""

_legacy_decision_keys_used: list[str] = []


def _apply_legacy_health_aliases(
    config: _AppConfig, settings_obj: Any = None
) -> list[str]:
    """Let deprecated `health_check_*` settings feed the new `webapp_*` fields.

    A deprecated key only wins when the user has not set the replacement key, so
    an explicit `webapp_port` always takes precedence. Returns the deprecated
    keys that were actually applied, so the caller can warn about them once.
    """
    if settings_obj is None:
        settings_obj = _settings

    applied: list[str] = []
    for new_field, legacy_field in _LEGACY_HEALTH_ALIASES.items():
        if settings_obj.exists(new_field):
            continue
        if not settings_obj.exists(legacy_field):
            continue
        setattr(config, new_field, getattr(config, legacy_field))
        applied.append(legacy_field)
    return applied


def _apply_legacy_quota_aliases(
    config: _AppConfig, settings_obj: Any = None
) -> list[str]:
    """Map legacy token-named quota settings onto their credits-named replacements.

    Legacy settings name model tokens, so they are compacted into credits. An
    explicit new setting always wins.
    """
    if settings_obj is None:
        settings_obj = _settings

    applied: list[str] = []
    for new_field, legacy_field in _LEGACY_QUOTA_ALIASES.items():
        if settings_obj.exists(new_field):
            continue
        if not settings_obj.exists(legacy_field):
            continue
        legacy_value = int(getattr(settings_obj, legacy_field) or 0)
        setattr(config, new_field, token_units_to_credits(legacy_value))
        applied.append(legacy_field)
    return applied


def _apply_legacy_decision_aliases(
    config: _AppConfig, settings_obj: Any = None
) -> list[str]:
    """Map legacy `agent_followup_jev_*` keys onto the new decision fields.

    Explicit new settings always take precedence: `agent_followup_jev_model`
    only applies when neither `agent_followup_decision_model` nor
    `agent_decision_model` is configured.
    """
    if settings_obj is None:
        settings_obj = _settings

    applied: list[str] = []
    if (
        not settings_obj.exists("agent_followup_decision_model")
        and not settings_obj.exists("agent_decision_model")
        and settings_obj.exists("agent_followup_jev_model")
    ):
        legacy_model = getattr(settings_obj, "agent_followup_jev_model")
        if legacy_model:
            config.agent_followup_decision_model = str(legacy_model)
            applied.append("agent_followup_jev_model")

    if not settings_obj.exists(
        "agent_followup_decision_threshold"
    ) and settings_obj.exists("agent_followup_jev_threshold"):
        legacy_threshold = float(getattr(settings_obj, "agent_followup_jev_threshold"))
        if not (0.0 <= legacy_threshold <= 1.0):
            raise ValueError(
                f"agent_followup_jev_threshold must be between 0.0 and 1.0, "
                f"got {legacy_threshold}"
            )
        config.agent_followup_decision_threshold = legacy_threshold
        applied.append("agent_followup_jev_threshold")

    return applied


app_config = _get_typed_config(_AppConfig)
_legacy_health_keys_used = _apply_legacy_health_aliases(app_config)
_legacy_quota_keys_used = _apply_legacy_quota_aliases(app_config)
_legacy_decision_keys_used = _apply_legacy_decision_aliases(app_config)


def _get_runtime_config() -> _InternalConfig:
    cfg = _InternalConfig()
    match app_config.db_url:
        case url if url.startswith("sqlite"):
            cfg.db_is_sqlite = True
        case url if url.startswith("postgresql"):
            cfg.db_is_postgres = True
        case url if url.startswith("mysql"):
            cfg.db_is_mysql = True
        case _:
            raise ValueError(f"Unsupported database URL: {app_config.db_url}")
    return cfg


runtime_config = _get_runtime_config()


def reload_config() -> tuple[bool, str, list[str]]:
    """Reload configuration from settings files.

    Returns:
        (success, message, changed_fields) tuple.
    """
    try:
        _settings.reload()
        new_config = _get_typed_config(_AppConfig)
        _apply_legacy_health_aliases(new_config)
        _apply_legacy_quota_aliases(new_config)
        _apply_legacy_decision_aliases(new_config)

        # Validate critical fields haven't changed
        critical_fields = [
            "token",
            "db_url",
            "api_id",
            "api_hash",
            "session_name",
            # Rebinding the HTTP listener needs a restart.
            "webapp_host",
            "webapp_port",
        ]
        for field in critical_fields:
            if getattr(new_config, field) != getattr(app_config, field):
                return False, f"Cannot reload: {field} changed (requires restart)", []

        # Diff and update app_config in-place to preserve references
        changed: list[str] = []
        for field in _AppConfig.model_fields:
            old_val = getattr(app_config, field)
            new_val = getattr(new_config, field)
            if old_val != new_val:
                changed.append(field)
            setattr(app_config, field, new_val)

        return True, "Configuration reloaded successfully", changed
    except Exception as e:
        return False, f"Reload failed: {e}", []


__all__ = ["app_config", "reload_config"]
