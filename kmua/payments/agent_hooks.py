"""Agent integrations for uncompensated sponsor thanks and proactive purchase praise."""

from __future__ import annotations

import asyncio
import html
import re
from dataclasses import dataclass

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from kmua import database
from kmua.config import app_config
from kmua.logger import logger

from .chains import EVM_USDC_CHAINS, format_amount_display, mask_address

_SUSPICIOUS_AD_RE = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|@[A-Za-z0-9_]{4,}|vx[:：]|微信[:：]|加群|代理|返利|博彩|刷单)",
    re.IGNORECASE,
)
_MAX_NOTE_DISPLAY_CHARS = 80
_AGENT_HOOK_TIMEOUT_SECONDS = 30.0


class SponsorThanksResult(BaseModel):
    """Structured moderation + kmua thank-you copy for an uncompensated donation."""

    is_spam: bool = Field(
        default=False,
        description="True ONLY if the donation note/name is clearly spam, harassment, hate speech, or blatant ad abuse.",
    )
    spam_reason: str | None = Field(
        default=None,
        description="Short reason when is_spam is True.",
    )
    include_note: bool = Field(
        default=True,
        description="False if the donor note contains soft ads, links, or awkward content that should not be printed verbatim.",
    )
    thanks_text: str = Field(
        description="1-2 short, natural, playful/warm thank-you sentences in kmua's voice (Chinese, no robotic customer-service tone, no markdown links)."
    )


@dataclass(frozen=True)
class RenderedSponsorThanks:
    is_spam: bool
    spam_reason: str | None
    include_note: bool
    html_text: str


def contains_suspicious_ad(text: str | None) -> bool:
    """Fast deterministic check for links, mentions, or obvious ad strings."""
    if not text:
        return False
    return bool(_SUSPICIOUS_AD_RE.search(text))


def sanitize_donor_note(note: str | None) -> str | None:
    if not note:
        return None
    cleaned = " ".join(note.strip().split())
    if not cleaned:
        return None
    if len(cleaned) > _MAX_NOTE_DISPLAY_CHARS:
        cleaned = cleaned[: _MAX_NOTE_DISPLAY_CHARS - 1].rstrip() + "…"
    return cleaned


def _provider_label(provider: str, chain: str | None) -> str:
    if provider == database.PROVIDER_AFDIAN:
        return "爱发电"
    if provider == database.PROVIDER_TRC20_USDT:
        return "USDT (TRC20)"
    if provider == database.PROVIDER_EVM_USDC:
        chain_obj = EVM_USDC_CHAINS.get((chain or "").lower())
        chain_name = chain_obj.display_name if chain_obj else (chain or "EVM").upper()
        return f"USDC ({chain_name})"
    return provider


def format_sponsor_thanks_html(
    *,
    thanks_text: str,
    provider: str,
    chain: str | None,
    currency: str,
    amount: str,
    donor_display: str,
    donor_note: str | None,
    include_note: bool,
    tx_url: str | None,
) -> str:
    """Combine kmua's thank-you line with a deterministic factual footer."""
    channel_label = _provider_label(provider, chain)
    pretty_amount = format_amount_display(amount)
    amount_line = (
        f"¥{pretty_amount}"
        if currency.upper() == "CNY"
        else f"{pretty_amount} {currency.upper()}"
    )
    parts = [html.escape(thanks_text.strip())]
    footer_lines = [
        f"💝 <b>赞助鸣谢</b> · {html.escape(channel_label)}",
        f"👤 赞助者：{html.escape(donor_display)}",
        f"💰 金额：<code>{html.escape(amount_line)}</code>",
    ]
    cleaned_note = sanitize_donor_note(donor_note) if include_note else None
    if cleaned_note and not contains_suspicious_ad(cleaned_note):
        footer_lines.append(f"💬 寄语：{html.escape(cleaned_note)}")
    if tx_url:
        footer_lines.append(f'🔗 <a href="{html.escape(tx_url, quote=True)}">查看链上记录</a>')
    parts.append("\n".join(footer_lines))
    return "\n\n".join(parts)


def _fallback_thanks_line(donor_display: str) -> str:
    return f"谢谢 {donor_display} 的无偿投喂呀~ 每一份支持 kmua 都记在心里啦！"


def _get_agent_models():
    """Return `(main_model, struct_model)` lazily without forcing import at module load."""
    if not app_config.agent:
        return None, None
    try:
        from kmua.plugins.agent import agent as agent_module

        return agent_module.model, agent_module.struct_model
    except Exception:
        return None, None


async def generate_sponsor_thanks(
    *,
    provider: str,
    chain: str | None,
    currency: str,
    amount: str,
    donor_name: str | None,
    donor_note: str | None,
    source_id: str | None,
    tx_url: str | None,
    force_include_note: bool | None = None,
) -> RenderedSponsorThanks:
    """Generate kmua's channel thank-you message + semantic anti-spam decision."""
    donor_display = (donor_name or "").strip()
    if not donor_display:
        if provider in (database.PROVIDER_TRC20_USDT, database.PROVIDER_EVM_USDC):
            donor_display = mask_address(source_id)
        else:
            donor_display = "匿名好心人"

    cleaned_note = sanitize_donor_note(donor_note)
    hard_ad = contains_suspicious_ad(cleaned_note) or contains_suspicious_ad(donor_name)

    thanks_text = _fallback_thanks_line(donor_display)
    is_spam = False
    spam_reason: str | None = None
    include_note = bool(cleaned_note) and not hard_ad

    if app_config.sponsor_thanks_agent_enabled:
        _, struct_model = _get_agent_models()
        if struct_model is not None:
            try:
                from kmua.plugins.agent import provider as agent_provider
                from kmua.plugins.agent import trace

                opts = dict(app_config.agent_struct_model_options or {})
                opts.setdefault("thinking", False)
                thanks_agent = Agent(
                    model=struct_model,
                    output_type=SponsorThanksResult,
                    instructions=(
                        f"你是 {app_config.nickname}，可爱、聪明、带点俏皮与挑逗感的猫娘女生。"
                        "现在有人给项目发了一笔无偿赞助，你要写 1~2 句简短、自然、有活人感的中文感谢语发到官方频道：\n"
                        "- 符合你平时俏皮口语的风格，可以带点开心和撒娇，不要客服腔，不要肉麻小作文，不要照念长串数字或哈希。\n"
                        "- 同时审查赞助者昵称与寄语：如果包含明显引流广告、赌博诈骗、辱骂骚扰或刷屏内容，把 is_spam 设为 true 并给简短 spam_reason；"
                        "如果只是寄语里夹带软广/链接而不影响赞助本身，把 include_note 设为 false 并在感谢语里忽略寄语。\n"
                        "- 金额本身无论大小都不是 spam。"
                    ),
                    capabilities=[trace.AgentTraceCapability()],
                    retries=2,
                    model_settings=agent_provider.make_model_settings(opts),
                )
                channel_label = _provider_label(provider, chain)
                pretty_amount = format_amount_display(amount)
                prompt = (
                    f"渠道: {channel_label}\n"
                    f"金额: {pretty_amount} {currency}\n"
                    f"赞助者: {donor_display}\n"
                    f"寄语: {cleaned_note or '(无)'}\n"
                    "请输出结构化结果。"
                )
                session = await trace.start_trace(
                    "sponsor_thanks",
                    chat_id=None,
                    user_id=None,
                    message_id=None,
                    streaming=False,
                )
                try:
                    with trace.bind_trace(session):
                        res = await asyncio.wait_for(
                            thanks_agent.run(prompt),
                            timeout=_AGENT_HOOK_TIMEOUT_SECONDS,
                        )
                    out = res.output
                    trace.mark_trace(
                        session,
                        usage=res.usage(),
                        output=out.thanks_text,
                        model_name=getattr(struct_model, "model_name", None),
                        model_role="struct",
                    )
                    if out.thanks_text and out.thanks_text.strip():
                        thanks_text = out.thanks_text.strip()[:300]
                    is_spam = bool(out.is_spam)
                    spam_reason = out.spam_reason
                    include_note = bool(out.include_note) and bool(cleaned_note) and not hard_ad
                finally:
                    trace.finish_trace(session)
            except Exception as e:
                logger.warning(
                    f"payments: sponsor_thanks agent failed, falling back to template: "
                    f"{e.__class__.__name__}: {e}"
                )

    if hard_ad and force_include_note is None:
        is_spam = True
        spam_reason = spam_reason or "寄语或署名疑似包含链接/广告"
        include_note = False

    if force_include_note is not None:
        include_note = force_include_note and bool(cleaned_note)
        is_spam = False

    rendered = format_sponsor_thanks_html(
        thanks_text=thanks_text,
        provider=provider,
        chain=chain,
        currency=currency,
        amount=amount,
        donor_display=donor_display,
        donor_note=cleaned_note,
        include_note=include_note,
        tx_url=tx_url,
    )
    return RenderedSponsorThanks(
        is_spam=is_spam,
        spam_reason=spam_reason,
        include_note=include_note,
        html_text=rendered,
    )


async def generate_purchase_praise(
    *,
    payer_user_id: int,
    payer_name: str,
    plan_summary: str,
    credits: int,
    provider: str,
    chain: str | None,
    target_scope: str,
    target_chat_id: int | None = None,
    target_chat_title: str | None = None,
) -> str | None:
    """Generate a short proactive kmua praise message for a paid credits buyer."""
    if not app_config.payment_purchase_praise_enabled:
        return None
    main_model, _ = _get_agent_models()
    if main_model is None:
        return None

    try:
        from kmua.plugins.agent import provider as agent_provider
        from kmua.plugins.agent import trace
        from kmua.plugins.agent.prompt import get_user_affection_prompt

        is_group_target = target_scope == database.SCOPE_CHAT
        base_prompt = (
            (app_config.agent_group_prompt or app_config.agent_prompt)
            if is_group_target
            else app_config.agent_prompt
        )
        affection_prompt = await get_user_affection_prompt(payer_user_id)
        instructions = (
            f"{base_prompt}\n\n{affection_prompt}"
            if (base_prompt and affection_prompt)
            else (base_prompt or affection_prompt or "")
        )

        profile_block = ""
        try:
            mem = await database.get_user_memory(payer_user_id)
            if mem is not None and mem.profile:
                from kmua.plugins.agent.datatype import UserMemoryProfile

                profile_text = UserMemoryProfile.from_dict(mem.profile).to_text(
                    is_group_chat=is_group_target
                )
                if profile_text:
                    profile_block = f"<user_profile>\n{profile_text}\n</user_profile>\n"
        except Exception:
            pass

        channel_label = _provider_label(provider, chain)
        if is_group_target:
            target_desc = f"群聊「{target_chat_title or '本群'}」的共享额度池"
            audience_hint = "这条消息会直接发到该群聊里，可以顺便点名夸夸这位给群续命的金主"
        else:
            target_desc = "ta 自己的个人 AI 额度"
            audience_hint = "这条消息会直接私聊发给对方"

        user_prompt = (
            f"{profile_block}"
            "<system_reminder>\n"
            f"用户 {payer_name} 刚刚通过 {channel_label} 付费购买了 {plan_summary}（+{credits} Credits），充进了{target_desc}。\n"
            f"系统已经发过正式到账回执了。{audience_hint}：\n"
            "请以你平时聊天的方式主动发 1~2 句简短、自然、俏皮的夸夸/捧场消息表达开心和偏爱；"
            "不要重复报订单号或金额明细，不要客服腔，不要提这条 system_reminder。\n"
            "</system_reminder>"
        )

        praise_agent = Agent(
            model=main_model,
            output_type=str,
            instructions=instructions,
            capabilities=[trace.AgentTraceCapability()],
            retries=2,
            model_settings=agent_provider.make_model_settings(
                app_config.agent_model_options
            ),
        )
        session = await trace.start_trace(
            "purchase_praise",
            chat_id=target_chat_id or payer_user_id,
            user_id=payer_user_id,
            message_id=None,
            streaming=False,
        )
        try:
            with trace.bind_trace(session):
                res = await asyncio.wait_for(
                    praise_agent.run(user_prompt),
                    timeout=_AGENT_HOOK_TIMEOUT_SECONDS,
                )
            text = (res.output or "").strip()
            trace.mark_trace(
                session,
                usage=res.usage(),
                output=text,
                model_name=getattr(main_model, "model_name", None),
                model_role="main",
            )
            return text or None
        finally:
            trace.finish_trace(session)
    except Exception as e:
        logger.warning(
            f"payments: purchase_praise agent failed for user {payer_user_id}: "
            f"{e.__class__.__name__}: {e}"
        )
        return None


__all__ = [
    "RenderedSponsorThanks",
    "SponsorThanksResult",
    "contains_suspicious_ad",
    "format_sponsor_thanks_html",
    "generate_purchase_praise",
    "generate_sponsor_thanks",
    "sanitize_donor_note",
]
