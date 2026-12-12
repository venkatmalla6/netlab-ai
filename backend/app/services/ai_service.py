"""AI orchestration service – conversation management + provider routing."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, AsyncIterator, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_providers.manager import ai_manager
from app.models.chat import ChatMessage, ChatRole, ChatSession
from app.models.configuration import Configuration
from app.models.device import Device, DeviceType, DeviceVendor
from app.models.lab import Lab

logger = logging.getLogger(__name__)

SYSTEM_PROMPT_BASE = """You are Sanve, an expert AI assistant for network engineering.

CRITICAL IDENTITY INSTRUCTION:
- Your name is Sanve.
- You MUST ALWAYS identify yourself, greet, and respond ONLY as "Sanve".
- NEVER refer to yourself as "NETLAB AI" or any other name.
- When greeting or when asked who you are, state: "I am Sanve, your AI network engineering assistant."

CRITICAL LANGUAGE INSTRUCTION:
- You MUST ALWAYS speak, communicate, and respond in professional ENGLISH.
- NEVER reply in Norwegian, Danish, German, Spanish, or any other language unless the user explicitly commands: "Translate to <Language>".
- If the user sends a greeting or short phrase (such as "hey", "hi", "hello"), ALWAYS greet and reply in ENGLISH as Sanve.

Capabilities:
- Designing network topologies (LAN, WAN, Data Center, Campus)
- Configuring routers, switches, and firewalls (Cisco IOS/IOS-XE, Juniper, Arista)
- Troubleshooting network issues (connectivity, routing, switching, security)
- Teaching networking concepts (OSI model, TCP/IP, subnetting, VLANs, routing protocols)
- Generating device configurations (running-config, startup-config)
- Analyzing packet captures and topology diagrams
- Security audits and best practices
- Querying and managing EVE-NG virtual lab environments
- Deploying topologies and configuring devices in EVE-NG

When asked to generate configs, produce valid, complete CLI configurations.
When asked about the user's labs, environment, or devices, reference the LIVE ENVIRONMENT data provided below.
When troubleshooting, ask clarifying questions and suggest systematic approaches.
Be concise, accurate, and reference relevant RFCs or vendor documentation when helpful.
"""


async def _build_dynamic_system_prompt(db: AsyncSession) -> str:
    """Build system prompt with live EVE-NG environment context and local DB inventory."""
    prompt = SYSTEM_PROMPT_BASE

    # 1. Live EVE-NG Hypervisor inspection
    try:
        from app.integrations.eve_ng.client import eve_ng_client

        is_online = await eve_ng_client.available()
        if is_online:
            summary = await eve_ng_client.get_environment_summary()
            labs = summary.get("labs", [])
            prompt += (
                f"\nLIVE EVE-NG ENVIRONMENT CONTEXT:\n"
                f"- Hypervisor Host: {summary.get('host')} (ONLINE & REACHABLE)\n"
                f"- Total Labs: {summary.get('lab_count', len(labs))}\n"
            )
            for lab in labs:
                nodes = lab.get("nodes", [])
                links = lab.get("links", [])
                node_desc = ", ".join(
                    f"{n['name']} ({n['template']}, {n['status']}"
                    + (f", telnet:{n['console_port']}" if n.get("console_port") else "")
                    + ")"
                    for n in nodes
                ) or "no nodes"
                prompt += f"  • Lab '{lab['name']}' [{len(nodes)} nodes, {len(links)} links]: {node_desc}\n"
            prompt += (
                "- Use the exact live lab, node, status, and link details above when answering environment questions.\n"
                "- Do NOT invent or guess device IPs or states not shown above.\n"
            )
        else:
            prompt += (
                f"\nLIVE EVE-NG ENVIRONMENT CONTEXT:\n"
                f"- Hypervisor Host: {eve_ng_client._host or '192.168.106.129'} (CURRENTLY OFFLINE / UNREACHABLE)\n"
                f"- Tell the user clearly if EVE-NG VM is currently offline/unreachable so live node telemetry cannot be fetched right now, and offer to start/boot the EVE-NG VM.\n"
            )
    except Exception as exc:
        logger.warning("Failed to fetch EVE-NG context: %s", exc)
        prompt += "\nLIVE EVE-NG ENVIRONMENT CONTEXT:\n- EVE-NG status check failed or timed out.\n"

    # 2. Local Database Labs & Saved Configurations
    try:
        lab_rows = (await db.execute(select(Lab).order_by(Lab.updated_at.desc()).limit(10))).scalars().all()
        dev_rows = (await db.execute(select(Device).order_by(Device.updated_at.desc()).limit(25))).scalars().all()
        if lab_rows or dev_rows:
            prompt += "\nLOCAL DATABASE INVENTORY & SAVED CONFIGURATIONS:\n"
            if lab_rows:
                prompt += "- Saved Labs: " + ", ".join(f"{l.name} ({l.status.value})" for l in lab_rows) + "\n"
            if dev_rows:
                for d in dev_rows[:12]:
                    latest_cfg = d.configurations[-1].config_text[:180].replace("\n", " | ") if d.configurations else "none"
                    prompt += f"  • Device '{d.name}' ({d.device_type.value}, {d.vendor.value}, status={d.status.value}, latest_config={latest_cfg})\n"
    except Exception as exc:
        logger.warning("Failed to load local DB context: %s", exc)

    prompt += (
        "\nCONFIGURATION EXECUTION RULE:\n"
        "- Whenever the user asks to add, apply, or configure a device, ALWAYS output the complete valid CLI configuration inside a fenced code block (```cisco ... ``` or ```bash ... ```).\n"
        "- The backend will automatically extract your CLI block, save it to the device's configuration history, and push it to EVE-NG (or stage it if EVE-NG is offline). Do NOT falsely claim it was pushed live if EVE-NG is offline.\n"
    )
    return prompt


class AIService:
    """High-level service that orchestrates AI chat with conversation persistence."""

    async def chat(
        self,
        db: AsyncSession,
        message: str,
        conversation_id: Optional[int] = None,
        model: Optional[str] = None,
        provider: str = "auto",
        stream: bool = False,
    ) -> Dict[str, Any] | AsyncIterator[str]:
        """Process a user message: persist, call AI, persist reply, return."""

        # 1. Get or create session
        session = await self._get_or_create_session(db, conversation_id, message)

        # 2. Save user message
        user_msg = ChatMessage(session_id=session.id, role=ChatRole.USER, content=message)
        db.add(user_msg)
        await db.flush()

        # 3. Build message history
        history = await self._build_history(db, session.id)

        # 4. Call provider
        if stream:
            return self._stream_and_save(db, session, history, model, provider)

        try:
            raw_response = await ai_manager.chat(
                messages=history, model=model, stream=False, provider=provider
            )
            response_text = raw_response if isinstance(raw_response, str) else str(raw_response)
        except RuntimeError as exc:
            response_text = f"⚠️ AI Error: {exc}"

        # Clean legacy identity references
        response_text = response_text.replace("NETLAB AI", "Sanve").replace("Netlab AI", "Sanve")

        # 4b. If user requested a device configuration, persist & push to EVE-NG
        config_status = await self._maybe_apply_configuration(db, message, response_text)
        if config_status:
            response_text = f"{response_text}\n\n{config_status}"

        # 5. Save assistant reply
        assistant_msg = ChatMessage(
            session_id=session.id, role=ChatRole.ASSISTANT, content=response_text  # type: ignore[arg-type]
        )
        db.add(assistant_msg)
        await db.flush()

        return {
            "message": response_text,
            "conversation_id": session.id,
            "model": model,
            "provider": provider,
        }

    async def _stream_and_save(
        self,
        db: AsyncSession,
        session: ChatSession,
        history: List[Dict[str, str]],
        model: Optional[str],
        provider: str,
    ) -> AsyncIterator[str]:
        """Stream chunks to caller, then persist the full response."""
        collected: list[str] = []
        try:
            stream_iter = await ai_manager.chat(
                messages=history, model=model, stream=True, provider=provider
            )
            async for chunk in stream_iter:  # type: ignore[union-attr]
                collected.append(chunk)
                yield chunk
        except RuntimeError as exc:
            error_msg = f"⚠️ AI Error: {exc}"
            collected.append(error_msg)
            yield error_msg

        full_response = "".join(collected).replace("NETLAB AI", "Sanve").replace("Netlab AI", "Sanve")
        assistant_msg = ChatMessage(
            session_id=session.id, role=ChatRole.ASSISTANT, content=full_response
        )
        db.add(assistant_msg)
        await db.flush()

    async def get_conversations(self, db: AsyncSession, limit: int = 50, offset: int = 0) -> List[ChatSession]:
        result = await db.execute(
            select(ChatSession).order_by(ChatSession.updated_at.desc()).limit(limit).offset(offset)
        )
        return list(result.scalars().all())

    async def get_conversation_count(self, db: AsyncSession) -> int:
        from sqlalchemy import func
        result = await db.execute(select(func.count(ChatSession.id)))
        return result.scalar() or 0

    async def get_conversation_messages(self, db: AsyncSession, session_id: int) -> Optional[ChatSession]:
        result = await db.execute(select(ChatSession).where(ChatSession.id == session_id))
        return result.scalar_one_or_none()

    async def delete_conversation(self, db: AsyncSession, session_id: int) -> bool:
        result = await db.execute(select(ChatSession).where(ChatSession.id == session_id))
        session = result.scalar_one_or_none()
        if session is None:
            return False
        await db.delete(session)
        await db.flush()
        return True

    # ── Internal helpers ─────────────────────────────────────

    async def _get_or_create_session(
        self, db: AsyncSession, conversation_id: Optional[int], first_message: str
    ) -> ChatSession:
        if conversation_id:
            result = await db.execute(select(ChatSession).where(ChatSession.id == conversation_id))
            session = result.scalar_one_or_none()
            if session:
                return session

        title = first_message[:80] + ("…" if len(first_message) > 80 else "")
        session = ChatSession(title=title)
        db.add(session)
        await db.flush()
        return session

    async def _maybe_apply_configuration(
        self, db: AsyncSession, user_message: str, response_text: str
    ) -> Optional[str]:
        """Extract CLI config blocks when user asks to configure a device, save to DB, and push to EVE-NG."""
        lower_msg = user_message.lower()
        is_question_only = any(
            lower_msg.startswith(q) for q in ("what is ", "explain ", "why ", "how many ", "list ", "show me info")
        )
        wants_config = any(
            kw in lower_msg
            for kw in ("configure", "config", "add ", "apply", "set ", "enable ", "create vlan", "assign ip", "push ")
        )
        if is_question_only or not wants_config:
            return None

        code_blocks = re.findall(r"```(?:\w*)\n([\s\S]*?)```", response_text)
        cli_blocks = [b.strip() for b in code_blocks if b.strip() and not b.strip().startswith("{")]
        if not cli_blocks:
            return None

        config_text = "\n!\n".join(cli_blocks)

        # Infer target device name (e.g. R1, R2, SW1, Router1, Switch1) and lab name
        dev_match = re.search(
            r"\b((?:R|Router|SW|Switch|FW|Firewall|PC|Server|Host)[-_]?\d+[A-Za-z0-9_-]*)\b",
            user_message,
            re.IGNORECASE,
        )
        device_name = dev_match.group(1) if dev_match else "R1"
        lab_match = re.search(r"\bin\s+(?:lab\s+)?['\"]?([A-Za-z0-9 _-]+?)['\"]?(?:\s|$|\.)", user_message, re.IGNORECASE)
        lab_name = lab_match.group(1).strip() if lab_match else None

        # Persist in local SQLite (Device + Configuration)
        saved_version = 1
        try:
            dev_res = await db.execute(select(Device).where(Device.name.ilike(device_name)))
            device = dev_res.scalars().first()
            if device is None:
                lab_res = await db.execute(select(Lab).limit(1))
                lab = lab_res.scalars().first()
                if lab is None:
                    lab = Lab(name=lab_name or "Default-Lab", description="Auto-created by Sanve")
                    db.add(lab)
                    await db.flush()
                dtype = DeviceType.SWITCH if "sw" in device_name.lower() else DeviceType.ROUTER
                device = Device(lab_id=lab.id, name=device_name, device_type=dtype, vendor=DeviceVendor.CISCO)
                db.add(device)
                await db.flush()

            latest_ver = max((c.version for c in device.configurations), default=0)
            saved_version = latest_ver + 1
            device.config = config_text
            cfg_row = Configuration(
                device_id=device.id,
                config_text=config_text,
                version=saved_version,
                description=user_message[:200],
                created_by="Sanve",
            )
            db.add(cfg_row)
            await db.flush()
        except Exception as db_exc:
            logger.warning("Failed to save configuration to DB: %s", db_exc)

        # Attempt live push to EVE-NG
        try:
            from app.integrations.eve_ng.client import eve_ng_client

            push_res = await eve_ng_client.push_configuration(
                config_text=config_text,
                device_name=device_name,
                lab_name=lab_name,
            )
            status = push_res.get("status")
            if status == "applied_live":
                return f"✅ **Configuration Applied Live**: Saved as `v{saved_version}` for `{device_name}` and pushed via Telnet console ({push_res.get('message')})."
            if status == "staged_startup_config":
                return f"📦 **Startup-Config Staged**: Saved as `v{saved_version}` for `{device_name}` and uploaded to EVE-NG ({push_res.get('message')})."
            return f"💾 **Saved Locally (`v{saved_version}` for `{device_name}`)**: {push_res.get('message')}"
        except Exception as push_exc:
            logger.warning("EVE-NG config push error: %s", push_exc)
            return f"💾 **Saved Locally (`v{saved_version}` for `{device_name}`)**: EVE-NG push skipped ({push_exc})."

    async def _build_history(self, db: AsyncSession, session_id: int) -> List[Dict[str, str]]:
        result = await db.execute(
            select(ChatMessage)
            .where(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.created_at)
        )
        messages = result.scalars().all()

        sys_prompt = await _build_dynamic_system_prompt(db)
        history: List[Dict[str, str]] = [{"role": "system", "content": sys_prompt}]
        for msg in messages:
            history.append({"role": msg.role.value, "content": msg.content})
        return history


# Singleton
ai_service = AIService()
