"""Gmail Summary Tool — ดึงเมลจาก Gmail + สรุปด้วย LLM"""

import asyncio
import base64
import re
from datetime import datetime
from email.utils import parseaddr
from html import unescape

from googleapiclient.discovery import build

from tools.base import BaseTool
from core.security import get_gmail_credentials
from core.config import GMAIL_MAX_RESULTS
from core import db
from core.llm import llm_router
from core.prompt_loader import load_prompt
from core.user_manager import get_user_by_id, get_preference
from core.logger import get_logger

log = get_logger(__name__)


def _extract_text(payload: dict) -> str:
    """ดึง text จาก email payload (recursive สำหรับ multipart)"""
    if payload.get("mimeType", "").startswith("text/plain"):
        data = payload.get("body", {}).get("data", "")
        if data:
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")

    if payload.get("mimeType", "").startswith("text/html"):
        data = payload.get("body", {}).get("data", "")
        if data:
            html = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
            text = re.sub(r"<[^>]+>", " ", html)
            return unescape(text).strip()

    for part in payload.get("parts", []):
        text = _extract_text(part)
        if text:
            return text

    return ""


class GmailSummaryTool(BaseTool):
    name = "gmail_summary"
    description = "สรุปอีเมลที่ยังไม่ได้อ่านจาก Gmail"
    commands = ["/gmail", "/email"]
    preferred_tier = "mid"

    # Mapping ของ time range shortcuts
    TIME_RANGES = {
        "today": ("1d", "วันนี้"),
        "1d": ("1d", "วันนี้"),
        "3d": ("3d", "3 วันล่าสุด"),
        "7d": ("7d", "7 วันล่าสุด"),
        "14d": ("14d", "14 วันล่าสุด"),
        "30d": ("30d", "30 วันล่าสุด"),
    }

    THAI_TIME_PATTERNS = (
        re.compile(r"(?:(?:ใน|ย้อนหลัง)\s*)?(\d{1,3})\s*วัน(?:ที่ผ่านมา|ล่าสุด)?"),
    )

    def _extract_time_range(self, text: str) -> tuple[str, str, str]:
        newer_than = "1d"
        time_label = "วันนี้"
        remaining = text

        for pattern in self.THAI_TIME_PATTERNS:
            match = pattern.search(remaining)
            if not match:
                continue
            days = match.group(1)
            newer_than = f"{days}d"
            time_label = "วันนี้" if days == "1" else f"{days} วันล่าสุด"
            remaining = (remaining[:match.start()] + " " + remaining[match.end():]).strip()
            return newer_than, time_label, remaining

        return newer_than, time_label, remaining

    def _build_gmail_query(self, force: bool, newer_than: str, search_query: str) -> str:
        parts = [f"newer_than:{newer_than}"]

        # Default summary keeps the inbox view focused on unread mail.
        # Explicit searches or force re-runs should search all matching mail,
        # otherwise users get false negatives for older/read receipts.
        if not force and not search_query:
            parts.insert(0, "is:unread")

        if search_query:
            parts.append(search_query)

        return " ".join(parts)

    def _parse_args(self, args: str) -> tuple[bool, str, str, str]:
        """
        Parse arguments → (force, gmail_newer_than, time_label, search_query)
        เช่น "force 7d"          → (True, "7d", "7 วันล่าสุด", "")
             "บัตรเครดิต 7d"     → (False, "7d", "7 วันล่าสุด", "บัตรเครดิต")
             "from:ktc.co.th"    → (False, "1d", "วันนี้", "from:ktc.co.th")
             ""                  → (False, "1d", "วันนี้", "")
        """
        original_args = args.strip() if args else ""
        normalized_args = re.sub(r"\bforce\b", " ", original_args, flags=re.IGNORECASE).strip()

        force = bool(re.search(r"\bforce\b", original_args, flags=re.IGNORECASE))

        newer_than, time_label, remaining_args = self._extract_time_range(normalized_args)

        tokens = remaining_args.split() if remaining_args else []
        tokens_lower = [t.lower() for t in tokens]

        search_tokens = []

        for token, token_low in zip(tokens, tokens_lower):
            if token_low in self.TIME_RANGES:
                newer_than, time_label = self.TIME_RANGES[token_low]
            elif re.match(r"^\d+d$", token_low):
                newer_than = token_low
                time_label = f"{token_low[:-1]} วันล่าสุด"
            else:
                search_tokens.append(token)

        search_query = " ".join(search_tokens)
        return force, newer_than, time_label, search_query

    async def execute(self, user_id: str, args: str = "", **kwargs) -> str:
        user_request = kwargs.get("user_request", "")
        force, newer_than, time_label, search_query = self._parse_args(args)

        # ใช้ LLM ตาม user preference (fallback เป็น default)
        user = get_user_by_id(user_id) or {}
        provider = get_preference(user, "default_llm")
        log.info(f"[gmail_summary] start user={user_id} provider={provider} force={force} newer_than={newer_than} search={search_query!r}")
        # สร้าง label สำหรับแสดงผล
        display_label = time_label
        if search_query:
            display_label = f"{time_label} ค้นหา: \"{search_query}\""

        # 1. ดึง Gmail credentials
        log.info(f"[gmail_summary] user={user_id} loading credentials...")
        creds = get_gmail_credentials(user_id)
        if not creds:
            log.warning(f"[gmail_summary] user={user_id} no credentials")
            from core.config import WEBHOOK_HOST
            if WEBHOOK_HOST:
                return "❌ ยังไม่ได้เชื่อมต่อ Gmail\nกรุณาพิมพ์ /authgmail เพื่อ authorize"
            return "❌ ยังไม่ได้เชื่อมต่อ Gmail\nกรุณารัน: python main.py --auth-gmail"
        log.info(f"[gmail_summary] user={user_id} credentials OK (valid={creds.valid}, expired={creds.expired})")

        try:
            loop = asyncio.get_running_loop()
            log.info(f"[gmail_summary] user={user_id} building service...")
            service = await loop.run_in_executor(
                None,
                lambda: build("gmail", "v1", credentials=creds),
            )
            log.info(f"[gmail_summary] user={user_id} service built")

            # 2. ดึงเมลตามช่วงเวลา + search query
            query = self._build_gmail_query(force, newer_than, search_query)
            log.info(f"Gmail query: {query}")

            # run_in_executor เพื่อไม่ block event loop (Gmail API เป็น sync)
            results = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: service.users().messages().list(
                        userId="me", q=query, maxResults=GMAIL_MAX_RESULTS
                    ).execute()
                ),
                timeout=30,
            )

            messages = results.get("messages", [])
            log.info(f"[gmail_summary] user={user_id} list() returned {len(messages)} messages")
            if not messages:
                return f"ไม่พบอีเมลที่ตรงกับ: {display_label}"

            # 3. ดึงรายละเอียดแต่ละฉบับ (ข้ามที่เคยสรุปแล้ว ยกเว้น force)
            emails_data = []
            skipped = 0
            for idx, msg_meta in enumerate(messages, 1):
                msg_id = msg_meta["id"]

                if not force and db.is_email_processed(user_id, msg_id):
                    skipped += 1
                    continue

                log.info(f"[gmail_summary] user={user_id} fetching msg {idx}/{len(messages)} id={msg_id}")
                msg = await asyncio.wait_for(
                    loop.run_in_executor(
                        None,
                        lambda mid=msg_id: service.users().messages().get(
                            userId="me", id=mid, format="full"
                        ).execute()
                    ),
                    timeout=20,
                )

                headers = {h["name"]: h["value"]
                           for h in msg.get("payload", {}).get("headers", [])}

                subject = headers.get("Subject", "(ไม่มีหัวข้อ)")
                sender_raw = headers.get("From", "(unknown)")
                _, sender_email = parseaddr(sender_raw)
                sender = sender_raw if sender_email else sender_raw

                body = _extract_text(msg.get("payload", {}))
                body = body[:2000]  # ตัดเนื้อหายาวเกินไป

                emails_data.append({
                    "id": msg_id,
                    "subject": subject,
                    "sender": sender,
                    "snippet": body[:500] if body else msg.get("snippet", ""),
                })

            if not emails_data:
                hint = f"ใน{display_label} สรุปไปหมดแล้ว ({skipped} ฉบับ)"
                hint += "\n\nลองใช้:\n"
                hint += "• /email force — สรุปใหม่ทั้งหมด\n"
                hint += "• /email 3d — ดูย้อนหลัง 3 วัน\n"
                hint += "• /email 7d — ดูย้อนหลัง 7 วัน\n"
                hint += "• /email บัตรเครดิต — ค้นหาเรื่องที่สนใจ"
                return hint

            # 4. ส่งให้ LLM สรุป
            emails_text = ""
            for i, em in enumerate(emails_data, 1):
                emails_text += f"\n--- Email #{i} ---\n"
                emails_text += f"From: {em['sender']}\n"
                emails_text += f"Subject: {em['subject']}\n"
                emails_text += f"Content: {em['snippet']}\n"

            now_str = datetime.now().strftime("%d %b %Y %H:%M")
            system = load_prompt("internal/gmail_summary_system.md", now_str=now_str)
            user_msg = f"สรุปอีเมล {len(emails_data)} ฉบับ ({display_label}):\n{emails_text}"
            if user_request:
                user_msg += f"\n\n--- คำขอของผู้ใช้ ---\n{user_request}\nให้ตอบตามคำขอของผู้ใช้โดยอิงจากข้อมูลอีเมลข้างต้น"
            log.info(f"[gmail_summary] user={user_id} calling LLM provider={provider} tier={self.preferred_tier} emails={len(emails_data)} prompt_chars={len(user_msg)}")
            resp = await asyncio.wait_for(
                llm_router.chat(
                    messages=[{"role": "user", "content": user_msg}],
                    provider=provider,
                    tier=self.preferred_tier,
                    system=system,
                    user_id=user_id,
                ),
                timeout=110,  # ต้อง > MATCHA_TIMEOUT และ < DISPATCH_TIMEOUT(120)
            )
            log.info(f"[gmail_summary] user={user_id} LLM done model={resp.get('model')} tokens={resp.get('token_used')}")

            # 5. บันทึกว่าสรุปแล้ว
            for em in emails_data:
                db.mark_email_processed(user_id, em["id"], em["subject"], em["sender"])

            # 6. Log usage
            db.log_tool_usage(
                user_id=user_id,
                tool_name=self.name,
                llm_model=resp["model"],
                token_used=resp["token_used"],
                status="success",
                **db.make_log_field("input", f"{len(emails_data)} emails ({display_label})", kind="gmail_batch_request"),
                **db.make_log_field("output", resp["content"], kind="gmail_summary_text"),
            )

            return f"📬 สรุปอีเมล {len(emails_data)} ฉบับ ({display_label}):\n\n{resp['content']}"

        except asyncio.TimeoutError as e:
            log.error(f"[gmail_summary] user={user_id} TIMEOUT in inner step: {e!r}", exc_info=True)
            db.log_tool_usage(
                user_id=user_id,
                tool_name=self.name,
                status="failed",
                **db.make_error_fields(f"inner timeout: {e!r}"),
            )
            return "⏱ ดึง/สรุปอีเมลใช้เวลานานเกินไป กรุณาลองใหม่ (ตรวจสอบ network / LLM provider)"
        except Exception as e:
            log.error(f"Email summary failed for {user_id}: {e}", exc_info=True)
            db.log_tool_usage(
                user_id=user_id,
                tool_name=self.name,
                status="failed",
                **db.make_error_fields(str(e)),
            )
            return f"เกิดข้อผิดพลาดในการดึงอีเมล: {e}"


