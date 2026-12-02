import io
import os
import re
import random
import shutil
import tempfile
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ui import Modal, TextInput, View, Button
from openpyxl import Workbook

from config_manager import config
from services.storage_service import (
    parse_smart_date, parse_smart_month,
    load_operation_status, save_operation_status,
    load_operation_daily_data, load_operation_monthly_data,
    build_daily_operation_excel, build_monthly_operation_excel, save_operation_session_data,
    chunk_lines_by_length, get_embed_length, add_chunked_fields,
    OPERATIONS_DIR, DATA_DIR
)

logger = logging.getLogger("Operations")

def clean_name(name: str) -> str:
    if not name:
        return "Unknown"
    return name.replace("\r", " ").replace("\n", " ").strip()

def format_duration(total_seconds: int) -> str:
    total_seconds = max(0, int(total_seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if hours > 0:
        parts.append(f"{hours} ชม.")
    if minutes > 0:
        parts.append(f"{minutes} นาที")
    if seconds > 0 or not parts:
        parts.append(f"{seconds} วินาที")
    return " ".join(parts)

def generate_otp() -> str:
    return f"{random.randint(0, 9999):04d}"

DEFAULT_AUTO_STOP_TIMES = ["03:00", "18:00"]

def extract_time_list(raw: Any) -> List[str]:
    """ดึงรายการเวลา HH:MM ออกมาจาก config ไม่ว่าจะอยู่ในรูป List, String ที่คั่นด้วย comma, slash, space หรือ pipe"""
    if not raw:
        return []
    text = str(raw)
    matches = re.findall(r"\b(\d{1,2}):(\d{2})\b", text)
    res = []
    for h_str, m_str in matches:
        try:
            h = int(h_str)
            m = int(m_str)
            if 0 <= h <= 23 and 0 <= m <= 59:
                formatted = f"{h:02d}:{m:02d}"
                if formatted not in res:
                    res.append(formatted)
        except Exception:
            pass
    return res

def get_next_auto_stop_ts(specific_time: Optional[str] = None) -> int:
    """คำนวณ Unix Timestamp ของรอบตัดเวลาถัดไปจริง ๆ
    - หากมีการระบุ specific_time (HH:MM) จะคำนวณเวลานั้น
    - หากไม่มี หรือเป็น None/Empty ให้คำนวณจากตารางเวลาใน config AUTO_STOP_TIMES (ค่าเริ่มต้น 03:00 และ 18:00)
    - คำนวณเวลารอบถัดไปที่กำลังจะมาถึงเร็วที่สุดตามเข็มนาฬิกา
    """
    now_dt = datetime.now(config.timezone)

    # 1. กรณีระบุ specific_time (เช่น /operation_start stop_time: 15:00)
    if specific_time:
        parsed_specific = extract_time_list(specific_time)
        if parsed_specific:
            sh, sm = map(int, parsed_specific[0].split(":"))
            stop_dt = now_dt.replace(hour=sh, minute=sm, second=0, microsecond=0)
            if stop_dt <= now_dt:
                stop_dt += timedelta(days=1)
            return int(stop_dt.timestamp())

    # 2. คำนวณจาก Config AUTO_STOP_TIMES (รองรับทั้ง ["03:00", "18:00"] และ "03:00 / 18:00")
    raw_times = config.get("AUTO_STOP_TIMES") or DEFAULT_AUTO_STOP_TIMES
    auto_stop_times = extract_time_list(raw_times) or DEFAULT_AUTO_STOP_TIMES

    cand = []
    for t in auto_stop_times:
        try:
            th, tm = map(int, t.split(":"))
            tdt = now_dt.replace(hour=th, minute=tm, second=0, microsecond=0)
            if tdt <= now_dt:
                tdt += timedelta(days=1)
            cand.append(tdt)
        except Exception:
            pass

    if cand:
        cand.sort()
        return int(cand[0].timestamp())

    # Fallback: 18:00 หรือ 03:00 ของวันพรุ่งนี้
    fallback_dt = now_dt.replace(hour=18, minute=0, second=0, microsecond=0)
    if fallback_dt <= now_dt:
        fallback_dt += timedelta(days=1)
    return int(fallback_dt.timestamp())

class OTPModal(Modal):
    def __init__(self, opener_id: int):
        super().__init__(title="OTP Verification")
        self.opener_id = opener_id
        self.otp_field = TextInput(
            label="รหัส OTP 4 หลัก",
            style=discord.TextStyle.short,
            placeholder="กรอกรหัส 4 หลัก เช่น 1234",
            min_length=4,
            max_length=4,
            required=True
        )
        self.add_item(self.otp_field)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.opener_id:
            return await interaction.response.send_message("หน้านี้ไม่ใช่ของคุณ", ephemeral=True)

        await interaction.response.defer(ephemeral=True, thinking=True)
        op_status = await load_operation_status()
        if not op_status.get("status_message_id"):
            return await interaction.followup.send("ขณะนี้ไม่มีรอบการทำงานที่เปิดอยู่", ephemeral=True)

        current_otp = op_status.get("otp")
        if not current_otp:
            return await interaction.followup.send("ไม่พบ OTP ในระบบ โปรดลองอีกครั้ง", ephemeral=True)

        expires_iso = op_status.get("otp_expires_at")
        if expires_iso:
            try:
                exp_dt = datetime.fromisoformat(expires_iso)
                if datetime.now(config.timezone) > exp_dt:
                    return await interaction.followup.send("OTP หมดอายุแล้ว โปรดรอ OTP รอบถัดไป", ephemeral=True)
            except Exception:
                pass

        if self.otp_field.value.strip() != current_otp:
            return await interaction.followup.send(f"รหัส OTP ไม่ถูกต้อง กรุณาดูในห้อง <#{config.get('OPERATION_OTP_CHANNEL')}>", ephemeral=True)

        user_id = str(interaction.user.id)
        verified = op_status.get("otp_verified_users", {}) or {}
        verified[user_id] = datetime.now(config.timezone).isoformat()
        op_status["otp_verified_users"] = verified

        # บันทึกเริ่มการทำงานทันที
        now_dt = datetime.now(config.timezone)
        pname = clean_name(interaction.user.display_name)
        start_str = now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")

        op_status[user_id] = {
            "player_name": pname,
            "start_time": start_str
        }
        await save_operation_status(op_status)

        # ส่ง Personal Log: Check-in
        cog = interaction.client.get_cog("OperationsCog")
        if cog and hasattr(cog, "send_personal_log"):
            await cog.send_personal_log(
                user_id=user_id,
                player_name=pname,
                start_time=now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                end_time="กำลังทำงาน",
                duration=0,
                source="user_checkin"
            )
        if cog and hasattr(cog, "update_status_message"):
            asyncio.create_task(cog.update_status_message())

        embed = discord.Embed(
            title="CHECK-IN SUCCESS",
            description=(
                f"**ผู้ใช้งาน:** {interaction.user.display_name} ({interaction.user.mention})\n"
                f"• สถานะ: `Online` (กำลังทำงาน)\n"
                f"• เวลาเริ่มงาน: `{now_dt.strftime('%H:%M:%S')}`\n"
                f"• วันที่: `{now_dt.strftime('%d/%m/%Y')}`\n\n"
                f"-# ยืนยัน OTP `{self.otp_field.value.strip()}` สำเร็จ เริ่มบันทึกเวลาทำงานแล้ว"
            ),
            color=discord.Color.from_rgb(88, 101, 242)
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

class DisabledOperationView(View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Check-in", style=discord.ButtonStyle.secondary, custom_id="operation_checkin_disabled", disabled=True, row=0)
    async def checkin_disabled(self, interaction: discord.Interaction, button: Button):
        await interaction.response.send_message("รอบการทำงานนี้ปิดแล้ว ไม่สามารถลงเวลาได้", ephemeral=True)

    @discord.ui.button(label="Check-out", style=discord.ButtonStyle.secondary, custom_id="operation_checkout_disabled", disabled=True, row=0)
    async def checkout_disabled(self, interaction: discord.Interaction, button: Button):
        await interaction.response.send_message("รอบการทำงานนี้ปิดแล้ว", ephemeral=True)

    @discord.ui.button(label="My Status", style=discord.ButtonStyle.secondary, custom_id="operation_status_disabled", disabled=True, row=0)
    async def status_disabled(self, interaction: discord.Interaction, button: Button):
        await interaction.response.send_message("รอบการทำงานนี้ปิดแล้ว", ephemeral=True)

class OperationView(View):
    def __init__(self):
        super().__init__(timeout=None)

    # ปุ่ม 1: ฟ้า (Primary) - Check-in
    @discord.ui.button(label="Check-in", style=discord.ButtonStyle.primary, custom_id="operation_checkin_button", row=0)
    async def checkin_button(self, interaction: discord.Interaction, button: Button):
        user = interaction.user
        user_id = str(user.id)
        op_status = await load_operation_status()
        active_mid = op_status.get("status_message_id")

        if not active_mid:
            try:
                await interaction.message.edit(view=DisabledOperationView())
            except Exception:
                pass
            return await interaction.response.send_message(
                "ขณะนี้ยังไม่มีรอบการทำงานที่เปิดอยู่ กรุณารอเปิดรอบใหม่ครับ",
                ephemeral=True
            )

        # ตรวจสอบว่าเป็นแผงก่อนหน้า (แผงเก่าที่ไม่ใช่รอบปัจจุบัน) หรือไม่
        if interaction.message and str(interaction.message.id) != str(active_mid):
            try:
                await interaction.message.edit(view=DisabledOperationView())
            except Exception:
                pass
            return await interaction.response.send_message(
                "แผงนี้เป็นแผงของรอบก่อนหน้าและปิดไปแล้วครับ กรุณาใช้งานผ่านแผงล่าสุดด้านล่าง",
                ephemeral=True
            )

        # ถ้าเริ่มงานอยู่แล้ว
        if user_id in op_status and isinstance(op_status[user_id], dict) and "start_time" in op_status[user_id]:
            start_str = op_status[user_id].get("start_time", "")
            return await interaction.response.send_message(
                f"คุณกำลัง Check-in ทำงานอยู่แล้ว (เริ่มตั้งแต่ `{start_str.split('.')[0]}`)\nหากต้องการเลิกงานให้กดปุ่ม **Check-out** ครับ",
                ephemeral=True
            )

        # ตรวจสอบการยืนยัน OTP
        verified_users = op_status.get("otp_verified_users", {}) or {}
        if user_id not in verified_users:
            return await interaction.response.send_modal(OTPModal(user.id))

        await interaction.response.defer(ephemeral=True, thinking=True)
        now_dt = datetime.now(config.timezone)
        pname = clean_name(user.display_name)
        start_time_str = now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")

        op_status[user_id] = {
            "player_name": pname,
            "start_time": start_time_str
        }
        await save_operation_status(op_status)

        cog = interaction.client.get_cog("OperationsCog")
        if cog and hasattr(cog, "send_personal_log"):
            await cog.send_personal_log(
                user_id=user_id,
                player_name=pname,
                start_time=now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                end_time="กำลังทำงาน",
                duration=0,
                source="user_checkin"
            )
        if cog and hasattr(cog, "update_status_message"):
            asyncio.create_task(cog.update_status_message())

        embed = discord.Embed(
            title="CHECK-IN SUCCESS",
            description=(
                f"**ผู้ใช้งาน:** {interaction.user.display_name} ({interaction.user.mention})\n"
                f"• สถานะ: `Online` (กำลังทำงาน)\n"
                f"• เวลาเริ่มงาน: `{now_dt.strftime('%H:%M:%S')}`\n"
                f"• วันที่: `{now_dt.strftime('%d/%m/%Y')}`\n\n"
                f"-# เริ่มบันทึกเวลาทำงานเรียบร้อยแล้ว ขอให้มีความสุขกับการทำงานครับ"
            ),
            color=discord.Color.from_rgb(88, 101, 242)
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ปุ่ม 2: เทา (Secondary) - Check-out
    @discord.ui.button(label="Check-out", style=discord.ButtonStyle.secondary, custom_id="operation_checkout_button", row=0)
    async def checkout_button(self, interaction: discord.Interaction, button: Button):
        user = interaction.user
        user_id = str(user.id)
        op_status = await load_operation_status()
        active_mid = op_status.get("status_message_id")

        if not active_mid:
            try:
                await interaction.message.edit(view=DisabledOperationView())
            except Exception:
                pass
            return await interaction.response.send_message(
                "ขณะนี้ไม่มีรอบการทำงานที่เปิดอยู่",
                ephemeral=True
            )

        # ตรวจสอบว่าเป็นแผงก่อนหน้า (แผงเก่าที่ไม่ใช่รอบปัจจุบัน) หรือไม่
        if interaction.message and str(interaction.message.id) != str(active_mid):
            try:
                await interaction.message.edit(view=DisabledOperationView())
            except Exception:
                pass
            return await interaction.response.send_message(
                "แผงนี้เป็นแผงของรอบก่อนหน้าและปิดไปแล้วครับ กรุณาใช้งานผ่านแผงล่าสุดด้านล่าง",
                ephemeral=True
            )

        if user_id not in op_status or not isinstance(op_status[user_id], dict) or "start_time" not in op_status[user_id]:
            return await interaction.response.send_message(
                "คุณยังไม่ได้กด Check-in เริ่มงานในรอบนี้ครับ",
                ephemeral=True
            )

        await interaction.response.defer(ephemeral=True, thinking=True)
        now_dt = datetime.now(config.timezone)
        start_time_str = op_status[user_id].get("start_time")
        try:
            start_dt = datetime.strptime(start_time_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=config.timezone)
        except Exception:
            start_dt = now_dt

        duration = int((now_dt - start_dt).total_seconds())
        pname = clean_name(op_status[user_id].get("player_name", user.display_name))
        end_time_str = now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")

        # บันทึกลงไฟล์รายวัน
        await save_operation_session_data(
            user_id=user_id,
            player_name=pname,
            start=start_time_str,
            end=end_time_str,
            duration=duration,
            source="user_checkout"
        )

        op_status.setdefault("recent_sessions", []).append({
            "discord_id": user_id,
            "player_name": pname,
            "start_time": start_time_str,
            "end_time": end_time_str,
            "duration_seconds": duration,
            "source": "user_checkout"
        })
        del op_status[user_id]
        await save_operation_status(op_status)

        cog = interaction.client.get_cog("OperationsCog")
        if cog and hasattr(cog, "send_personal_log"):
            clean_start = start_time_str.split(".")[0] if "." in start_time_str else start_time_str
            await cog.send_personal_log(
                user_id=user_id,
                player_name=pname,
                start_time=clean_start,
                end_time=now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                duration=duration,
                source="user_checkout"
            )
        if cog and hasattr(cog, "update_status_message"):
            asyncio.create_task(cog.update_status_message())

        clean_start_display = start_time_str.split(" ")[1].split(".")[0] if " " in start_time_str else start_time_str
        embed = discord.Embed(
            title="CHECK-OUT SUCCESS",
            description=(
                f"**ผู้ใช้งาน:** {interaction.user.display_name} ({interaction.user.mention})\n"
                f"• Check-in: `{clean_start_display}`\n"
                f"• Check-out: `{now_dt.strftime('%H:%M:%S')}`\n"
                f"• รวมเวลาทำงานรอบนี้: `{format_duration(duration)}`\n\n"
                f"-# ระบบบันทึกข้อมูลเรียบร้อยแล้ว ขอบคุณสำหรับการทำงานครับ"
            ),
            color=discord.Color.from_rgb(88, 101, 242)
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ปุ่ม 3: เทา (Secondary) - My Status
    @discord.ui.button(label="My Status", style=discord.ButtonStyle.secondary, custom_id="operation_status_button", row=0)
    async def status_button(self, interaction: discord.Interaction, button: Button):
        await interaction.response.defer(ephemeral=True)
        user = interaction.user
        user_id = str(user.id)
        op_status = await load_operation_status()
        now_dt = datetime.now(config.timezone)

        # คำนวณเวลารวมวันนี้จาก daily data
        daily_data = await load_operation_daily_data(now_dt)
        user_daily = daily_data.get(user_id, {})
        past_dur = sum(int(s.get("duration_seconds", 0)) for s in user_daily.get("sessions", []))

        is_online = user_id in op_status and isinstance(op_status[user_id], dict) and "start_time" in op_status[user_id]

        embed = discord.Embed(
            title="STATUS REPORT",
            color=discord.Color.from_rgb(88, 101, 242)
        )
        if is_online:
            start_str = op_status[user_id].get("start_time")
            try:
                st_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=config.timezone)
                curr_dur = int((now_dt - st_dt).total_seconds())
                start_ts = int(st_dt.timestamp())
            except Exception:
                curr_dur = 0
                start_ts = int(now_dt.timestamp())

            total_today = past_dur + curr_dur
            embed.add_field(name="สถานะปัจจุบัน", value="`Online` (กำลังทำงาน)", inline=True)
            embed.add_field(name="เริ่มงานเมื่อ", value=f"<t:{start_ts}:R>", inline=True)
            embed.add_field(name="รอบปัจจุบัน", value=f"`{format_duration(curr_dur)}`", inline=True)
            embed.add_field(name="เวลารวมวันนี้", value=f"`{format_duration(total_today)}`", inline=False)
        else:
            embed.add_field(name="สถานะปัจจุบัน", value="`Offline` (ไม่ได้ลงเวลา)", inline=True)
            embed.add_field(name="เวลารวมวันนี้", value=f"`{format_duration(past_dur)}`" if past_dur > 0 else "`ยังไม่มีประวัติวันนี้`", inline=True)

        embed.set_footer(text="What Universal • ข้อมูลเรียลไทม์")
        await interaction.followup.send(embed=embed, ephemeral=True)

class OperationsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._is_stopping = False
        self.otp_rotate_loop.start()
        self.check_auto_stop_loop.start()
        self.refresh_status_message_loop.start()

    def cog_unload(self):
        self.otp_rotate_loop.cancel()
        self.check_auto_stop_loop.cancel()
        self.refresh_status_message_loop.cancel()

    def is_assistant_or_above(self, interaction: discord.Interaction) -> bool:
        """ตรวจสอบสิทธิ์คำสั่ง Operations: ให้สิทธิ์ Owner, Admin, Server Administrator และ Role 1506299600829550653"""
        if config.is_owner(interaction.user.id) or config.is_admin(interaction.user.id):
            return True
        if isinstance(interaction.user, discord.Member):
            if interaction.user.guild_permissions.administrator:
                return True
            op_role_id = int(config.get("OPERATION_ROLE_ID") or config.get("ASSISTANT_ROLE_ID") or 1506299600829550653)
            if interaction.user.get_role(op_role_id):
                return True
        return False

    async def get_channel(self, channel_id_or_name: Any) -> Optional[discord.abc.GuildChannel]:
        """ดึงอ็อบเจ็กต์ช่องโดยค้นหาจาก Cache ก่อน หากไม่พบจะ Fetch ตรงจาก Discord API"""
        if not channel_id_or_name:
            return None

        # กรณีเป็น Channel ID (int หรือ string ตัวเลข)
        if isinstance(channel_id_or_name, int) or (isinstance(channel_id_or_name, str) and channel_id_or_name.isdigit()):
            cid = int(channel_id_or_name)
            ch = self.bot.get_channel(cid)
            if ch is not None:
                return ch
            try:
                ch = await self.bot.fetch_channel(cid)
                return ch
            except Exception as e:
                logger.warning(f"ไม่สามารถ fetch_channel({cid}) ได้: {e}")
                return None

        # กรณีเป็นชื่อห้อง (string)
        if isinstance(channel_id_or_name, str):
            for guild in self.bot.guilds:
                for c in guild.text_channels:
                    if c.name == channel_id_or_name:
                        return c
        return None

    async def send_assistant_log(self, title: str, description: str, color: discord.Color = discord.Color.blurple()):
        """ส่ง Log ไปยังห้อง OPERATION_LOG_ASSISTANT_CHANNEL_ID"""
        ch_id = config.get("OPERATION_LOG_ASSISTANT_CHANNEL_ID")
        if not ch_id:
            return
        ch = await self.get_channel(ch_id)
        if ch:
            emb = discord.Embed(
                title=title,
                description=description,
                color=color,
                timestamp=datetime.now(config.timezone)
            )
            try:
                await ch.send(embed=emb)
            except Exception as e:
                logger.error(f"ไม่สามารถส่ง Assistant Log: {e}")
        else:
            logger.warning(f"ไม่พบห้อง Assistant Log ID: {ch_id}")

    async def send_personal_log(
        self,
        user_id: str,
        player_name: str,
        start_time: str,
        end_time: str,
        duration: int,
        source: str
    ):
        """ส่ง Personal Log ไปยังห้อง OPERATION_PERSONAL_LOG_CHANNELS หรือ fallback ไปห้อง OPERATION_LOG_CHANNEL_ID"""
        try:
            c_blurple = discord.Color.from_rgb(88, 101, 242)
            c_slate = discord.Color.from_rgb(47, 49, 54)
            c_amber = discord.Color.from_rgb(245, 158, 11)

            now_ts = int(datetime.now().timestamp())

            if source == "user_checkin":
                embed = discord.Embed(
                    title="TIME LOG — CHECK-IN RECEIPT",
                    description=(
                        f"**User:** <@{user_id}>\n"
                        f"• Timestamp: <t:{now_ts}:F>\n"
                        f"• Status: `Online` (เริ่มบันทึกเวลา)\n\n"
                        f"-# บันทึกข้อมูลลงประวัติส่วนบุคคลเรียบร้อยแล้ว"
                    ),
                    color=c_blurple
                )
            else:
                source_tag = "Check-out"
                if source.startswith("force_stop_by:"):
                    admin_id = source.split(":")[1]
                    source_tag = f"Force Stop by <@{admin_id}>"
                elif source == "auto_stop":
                    source_tag = "Auto Stop (Time Reached)"

                embed = discord.Embed(
                    title="TIME LOG — CHECK-OUT RECEIPT",
                    description=(
                        f"**User:** <@{user_id}>\n"
                        f"• Check-in: `{start_time}`\n"
                        f"• Check-out: `{end_time}`\n"
                        f"• Duration: `{format_duration(duration) if duration > 0 else '-'}`\n\n"
                        f"-# สรุปยอดเวลาทำงานประจำรอบเรียบร้อยแล้ว"
                    ),
                    color=c_blurple
                )

            # ส่ง Personal Log ให้ผู้ใช้ (ใบเสร็จส่วนบุคคล Check-in / Check-out)
            ch_target = config.get("OPERATION_PERSONAL_LOG_CHANNELS") or config.get("OPERATION_LOG_CHANNEL_ID")
            ch = await self.get_channel(ch_target)
            if ch:
                await ch.send(embed=embed)
        except Exception as e:
            logger.error(f"เกิดข้อผิดพลาดในการส่ง Personal Log: {e}")

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        """รองรับปุ่มเดิม operation_stamp_button เพื่อความต่อเนื่อง 100%"""
        if interaction.type == discord.InteractionType.component:
            cid = interaction.data.get("custom_id")
            if cid == "operation_stamp_button":
                user_id = str(interaction.user.id)
                op_status = await load_operation_status()
                if not op_status.get("status_message_id"):
                    return await interaction.response.send_message("ขณะนี้ไม่มีรอบการทำงานที่เปิดอยู่", ephemeral=True)
                view = OperationView()
                if user_id in op_status and isinstance(op_status[user_id], dict) and "start_time" in op_status[user_id]:
                    await view.checkout_button.callback(view, interaction)
                else:
                    await view.checkin_button.callback(view, interaction)

    # --- Background Loops ---
    @tasks.loop(minutes=1)
    async def otp_rotate_loop(self):
        """หมุนเวียนรหัส OTP ทุกๆ X นาทีตามกำหนด"""
        try:
            op_status = await load_operation_status()
            if not op_status.get("status_message_id"):
                return

            now_dt = datetime.now(config.timezone)
            expires_iso = op_status.get("otp_expires_at")
            needs_new_otp = False

            if not expires_iso:
                needs_new_otp = True
            else:
                try:
                    exp_dt = datetime.fromisoformat(expires_iso)
                    if now_dt >= exp_dt:
                        needs_new_otp = True
                except Exception:
                    needs_new_otp = True

            if needs_new_otp:
                otp_min = int(config.get("OTP_EXPIRY_MINUTES", 20))
                new_otp = generate_otp()
                new_exp = now_dt + timedelta(minutes=otp_min)

                op_status["otp"] = new_otp
                op_status["otp_generated_at"] = now_dt.isoformat()
                op_status["otp_expires_at"] = new_exp.isoformat()

                # ส่งหรืออัปเดตข้อความในช่อง OTP
                otp_ch_id = config.get("OPERATION_OTP_CHANNEL")
                if otp_ch_id:
                    ch = await self.get_channel(otp_ch_id)
                    if ch:
                        embed = discord.Embed(
                            title="SECURITY PASSCODE (OTP)",
                            description=f"```\n{new_otp}\n```\n-# รหัส 4 หลักสำหรับ Check-in เริ่มต้นทำงาน",
                            color=discord.Color.from_rgb(88, 101, 242)
                        )
                        embed.add_field(name="Status", value="`Ready` (พร้อมใช้งาน)", inline=True)
                        embed.add_field(name="Auto-Refresh", value=f"<t:{int(new_exp.timestamp())}:R>", inline=True)
                        embed.set_footer(text="What Universal • OTP Security")

                        old_msg_id = op_status.get("otp_message_id")
                        sent_new = False
                        if old_msg_id:
                            try:
                                old_msg = await ch.fetch_message(int(old_msg_id))
                                await old_msg.edit(embed=embed)
                            except Exception:
                                sent_new = True
                        else:
                            sent_new = True

                        if sent_new:
                            try:
                                new_msg = await ch.send(embed=embed)
                                op_status["otp_message_id"] = new_msg.id
                            except Exception as e:
                                logger.error(f"ไม่สามารถส่งข้อความ OTP ใหม่: {e}")

                await save_operation_status(op_status)
        except Exception as e:
            logger.error(f"[OperationsCog] otp_rotate_loop error: {e}")

    async def update_status_message(self):
        """อัปเดต Embed สถานะกำลังพลที่ปฏิบัติการอยู่แบบ Realtime ทันที"""
        if getattr(self, "_is_stopping", False):
            return

        try:
            op_status = await load_operation_status()
            status_msg_id = op_status.get("status_message_id")
            status_ch_id = op_status.get("status_channel_id")

            if not status_msg_id or not status_ch_id:
                return

            ch = await self.get_channel(status_ch_id)
            if not ch:
                return

            try:
                msg = await ch.fetch_message(int(status_msg_id))
            except Exception:
                return

            role_mapping = config.role_mapping
            guild = ch.guild

            # จัดกลุ่ม active users
            unit_groups: Dict[str, List[str]] = {name: [] for name in role_mapping.values()}
            unit_groups["หน่วยอื่น ๆ / ไม่ระบุ"] = []

            now_dt = datetime.now(config.timezone)
            active_count = 0

            for k, v in op_status.items():
                if isinstance(k, str) and k.isdigit():
                    active_count += 1
                    pname = v.get("player_name", f"User {k}")
                    start_str = v.get("start_time", "")
                    duration_str = ""
                    st_dt = None
                    try:
                        st_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=config.timezone)
                        duration_str = format_duration(int((now_dt - st_dt).total_seconds()))
                    except Exception:
                        pass

                    # หาหน่วยจาก Role
                    member = guild.get_member(int(k))
                    matched_unit = "หน่วยอื่น ๆ / ไม่ระบุ"
                    nickname = member.display_name if member else pname
                    if member:
                        for rid, rname in role_mapping.items():
                            if member.get_role(rid):
                                matched_unit = rname
                                break

                    time_display = f"<t:{int(st_dt.timestamp())}:R>" if st_dt else f"`{duration_str}`"
                    unit_groups[matched_unit].append(f"• <@{k}> — {time_display}")

            # คำนวณเวลาตัดรอบ
            active_stop = op_status.get("temp_auto_stop") or op_status.get("stop_time")
            auto_stop_ts = get_next_auto_stop_ts(active_stop)
            auto_stop_val = f"<t:{auto_stop_ts}:t> (<t:{auto_stop_ts}:R>)"
            otp_ch_id = config.get("OPERATION_OTP_CHANNEL")
            otp_val = f"ดูรหัสรอบปัจจุบันได้ที่ห้อง <#{otp_ch_id}>" if otp_ch_id else "ดูรหัสที่ห้อง OTP"

            embed = discord.Embed(
                title="WHAT UNIVERSAL — TIME TRACKER",
                description="-# ระบบลงเวลาทำงานและตรวจสอบรายชื่อคนออนไลน์",
                color=discord.Color.from_rgb(88, 101, 242) if active_count > 0 else discord.Color.from_rgb(47, 49, 54),
                timestamp=now_dt
            )
            embed.add_field(name="สถานะระบบ", value="`Active` (เปิดรับลงเวลา)", inline=True)
            embed.add_field(name="ตัดรอบอัตโนมัติ", value=auto_stop_val, inline=True)
            embed.add_field(name="รหัส OTP", value=otp_val, inline=False)

            has_members = False
            for unit_name, members in unit_groups.items():
                if members:
                    has_members = True
                    add_chunked_fields(
                        embed=embed,
                        field_title=f"{unit_name} [{len(members)}]",
                        lines=members,
                        max_len=900,
                        inline=False
                    )

            if not has_members:
                embed.add_field(name="รายชื่อคนที่ Check-in อยู่", value="*— ไม่มีรายชื่อในขณะนี้ —*", inline=False)

            embed.set_footer(text="What Universal • อัปเดตข้อมูลอัตโนมัติ")
            await msg.edit(embed=embed)
        except Exception as e:
            logger.error(f"[OperationsCog] update_status_message error: {e}")

    @tasks.loop(seconds=5)
    async def refresh_status_message_loop(self):
        """อัปเดต Embed สถานะกำลังพลที่ปฏิบัติการอยู่แบบ Realtime ต่อเนื่อง"""
        await self.update_status_message()

    @tasks.loop(seconds=15)
    async def check_auto_stop_loop(self):
        """ตรวจสอบและหยุดรอบปฏิบัติการอัตโนมัติตามเวลาที่กำหนดไว้ (เช็คจาก Timestamp ป้องกันการพลาดนาที)"""
        try:
            op_status = await load_operation_status()
            has_active = bool(
                op_status.get("status_message_id")
                or op_status.get("start_time")
                or any(isinstance(k, str) and k.isdigit() for k in op_status.keys())
            )
            if not has_active:
                return

            now_local = datetime.now(config.timezone)
            now_ts = int(now_local.timestamp())

            auto_stop_ts = op_status.get("auto_stop_ts")
            if not auto_stop_ts:
                active_stop = op_status.get("temp_auto_stop") or op_status.get("stop_time")
                auto_stop_ts = get_next_auto_stop_ts(active_stop)

            # ตรวจสอบว่าถึงเวลาตัดรอบหรือยัง (เทียบ Unix timestamp โดยตรง แม่นยำระดับวินาที)
            if auto_stop_ts and now_ts >= auto_stop_ts:
                logger.info(f"[OperationsCog] Auto-stop triggered! now_ts={now_ts} >= auto_stop_ts={auto_stop_ts}")
                await self.execute_stop(interaction=None, source="auto_stop")
                return
        except Exception as e:
            logger.error(f"[OperationsCog] check_auto_stop_loop error: {e}", exc_info=True)

    @otp_rotate_loop.before_loop
    @refresh_status_message_loop.before_loop
    @check_auto_stop_loop.before_loop
    async def before_op_loops(self):
        await self.bot.wait_until_ready()

    # --- Operation Control Logic ---
    def build_closed_embed(
        self,
        now_dt: datetime,
        now_ts: int,
        total_users: int,
        total_dur: int,
        lines: List[str]
    ) -> discord.Embed:
        c_slate = discord.Color.from_rgb(47, 49, 54)
        emb = discord.Embed(
            title="WHAT UNIVERSAL — TIME TRACKER",
            description="-# ระบบลงเวลาทำงานและตรวจสอบรายชื่อคนออนไลน์",
            color=c_slate,
            timestamp=now_dt
        )
        emb.add_field(name="สถานะระบบ", value="`Closed` (ปิดรอบการทำงานแล้ว)", inline=True)
        emb.add_field(name="ตัดรอบเมื่อ", value=f"<t:{now_ts}:t>", inline=True)
        emb.add_field(name="รหัส OTP", value="*— ปิดรับรหัส OTP —*", inline=True)
        emb.add_field(
            name="ภาพรวมรอบการทำงาน",
            value=f"• ผู้ปฏิบัติงานทั้งหมด: `{total_users}` นาย\n• เวลารวมทั้งหมด: `{format_duration(total_dur)}`",
            inline=False
        )
        add_chunked_fields(
            embed=emb,
            field_title=f"สรุปเวลาทำงานรอบนี้ [{total_users} นาย]",
            lines=lines,
            max_len=900,
            empty_text="*— ไม่มีผู้ลงเวลาในรอบนี้ —*"
        )
        emb.set_footer(text="What Universal • ปิดรอบการทำงานเรียบร้อยแล้ว")
        return emb

    async def safely_edit_closed_panel(
        self,
        msg: discord.Message,
        emb: discord.Embed,
        now_dt: datetime,
        now_ts: int,
        total_users: int,
        total_dur: int
    ) -> bool:
        disabled_view = DisabledOperationView()
        try:
            await msg.edit(embed=emb, view=disabled_view)
            return True
        except discord.HTTPException as he:
            logger.warning(f"Primary embed edit failed for message {msg.id}: {he}, applying compact emergency fallback...")
            try:
                c_slate = discord.Color.from_rgb(47, 49, 54)
                emergency_emb = discord.Embed(
                    title="WHAT UNIVERSAL — TIME TRACKER",
                    description="-# ระบบลงเวลาทำงานและตรวจสอบรายชื่อคนออนไลน์",
                    color=c_slate,
                    timestamp=now_dt
                )
                emergency_emb.add_field(name="สถานะระบบ", value="`Closed` (ปิดรอบการทำงานแล้ว)", inline=True)
                emergency_emb.add_field(name="ตัดรอบเมื่อ", value=f"<t:{now_ts}:t>", inline=True)
                emergency_emb.add_field(
                    name="ภาพรวมรอบการทำงาน",
                    value=f"• ผู้ปฏิบัติงานทั้งหมด: `{total_users}` นาย\n• เวลารวมทั้งหมด: `{format_duration(total_dur)}`\n-# ข้อมูลทั้งหมดถูกบันทึกลงระบบรายงานประจำวันเรียบร้อยแล้ว",
                    inline=False
                )
                emergency_emb.set_footer(text="What Universal • ปิดรอบการทำงานเรียบร้อยแล้ว")
                await msg.edit(embed=emergency_emb, view=disabled_view)
                return True
            except Exception as e2:
                logger.error(f"Fallback embed edit failed for message {msg.id}: {e2}")
                return False
        except Exception as e:
            logger.error(f"Unexpected error editing message {msg.id}: {e}")
            return False

    async def execute_stop(
        self,
        interaction: Optional[discord.Interaction] = None,
        source: str = "manual",
        target_message_id: Optional[int] = None
    ):
        self._is_stopping = True
        try:
            op_status = await load_operation_status()
            has_active = bool(
                op_status.get("status_message_id")
                or op_status.get("start_time")
                or any(isinstance(k, str) and k.isdigit() for k in op_status.keys())
            )

            now_dt = datetime.now(config.timezone)
            now_ts = int(now_dt.timestamp())
            summary_records = []
            user_session_map = {}

            # 1. รวบรวม session ของคนที่ Check-out ไปก่อนหน้าในรอบนี้
            for sess in op_status.get("recent_sessions", []) or []:
                sess_uid = str(sess.get("discord_id", ""))
                if not sess_uid:
                    continue
                sess_dur = int(sess.get("duration_seconds", 0))
                sess_pname = sess.get("player_name", f"User {sess_uid}")
                if sess_uid in user_session_map:
                    user_session_map[sess_uid]["duration"] += sess_dur
                else:
                    user_session_map[sess_uid] = {"player_name": sess_pname, "duration": sess_dur}

            # 2. ปิด session ของผู้ใช้ที่ยังค้างอยู่ ณ ขณะสั่งหยุด
            for k, v in list(op_status.items()):
                if isinstance(k, str) and k.isdigit():
                    pname = v.get("player_name", f"User {k}")
                    start_str = v.get("start_time", "")
                    try:
                        st_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=config.timezone)
                        duration = int((now_dt - st_dt).total_seconds())
                    except Exception:
                        duration = 0

                    try:
                        await save_operation_session_data(
                            user_id=k,
                            player_name=pname,
                            start=start_str,
                            end=now_dt.strftime("%Y-%m-%d %H:%M:%S.%f"),
                            duration=duration,
                            source=source
                        )
                    except Exception as se:
                        logger.error(f"[OperationsCog] Failed to save session for {k}: {se}")

                    if k in user_session_map:
                        user_session_map[k]["duration"] += duration
                    else:
                        user_session_map[k] = {"player_name": pname, "duration": duration}

                    summary_records.append((k, pname, duration))

                    # ส่ง Personal Log สำหรับคนที่ถูกสั่งปิดรอบ
                    try:
                        clean_start = start_str.split(".")[0] if "." in start_str else start_str
                        await self.send_personal_log(
                            user_id=k,
                            player_name=pname,
                            start_time=clean_start,
                            end_time=now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                            duration=duration,
                            source=source
                        )
                    except Exception as pe:
                        logger.error(f"[OperationsCog] Failed to send personal log for {k}: {pe}")

            # 3. Fallback: หาก user_session_map ยังว่าง ให้ดึงประวัติของวันนี้มาแสดงผล ป้องกันชื่อหาย
            if not user_session_map:
                try:
                    daily_data = await load_operation_daily_data(now_dt)
                    for d_uid, d_val in (daily_data or {}).items():
                        tot_sec = sum(int(s.get("duration_seconds", 0)) for s in d_val.get("sessions", []))
                        if tot_sec > 0:
                            user_session_map[d_uid] = {
                                "player_name": d_val.get("player_name", f"User {d_uid}"),
                                "duration": tot_sec
                            }
                except Exception as de:
                    logger.warning(f"Fallback daily_data load failed: {de}")

            # เรียงลำดับผู้ปฏิบัติงานตามเวลาจากมากไปน้อย
            sorted_summary = sorted(user_session_map.items(), key=lambda x: x[1]["duration"], reverse=True)
            total_duration_all = sum(item[1]["duration"] for item in sorted_summary)
            total_users_count = len(sorted_summary)
            lines = [f"• <@{uid}> — `{format_duration(info['duration'])}`" for uid, info in sorted_summary]

            # สร้าง Embed สรุปผลที่ปลอดภัยจาก Discord Limits
            closed_embed = self.build_closed_embed(
                now_dt=now_dt,
                now_ts=now_ts,
                total_users=total_users_count,
                total_dur=total_duration_all,
                lines=lines
            )

            # ลบข้อความปุ่มและ OTP
            status_msg_id = target_message_id or op_status.get("status_message_id")
            button_msgs = op_status.get("button_messages", []) or []
            for bm in button_msgs:
                if status_msg_id and str(bm.get("message_id")) == str(status_msg_id):
                    continue
                try:
                    ch = await self.get_channel(bm["channel_id"])
                    if ch:
                        m = await ch.fetch_message(int(bm["message_id"]))
                        await m.delete()
                except Exception:
                    pass

            otp_msg_id = op_status.get("otp_message_id")
            otp_ch_id = config.get("OPERATION_OTP_CHANNEL")
            if otp_msg_id and otp_ch_id:
                try:
                    ch = await self.get_channel(otp_ch_id)
                    if ch:
                        m = await ch.fetch_message(int(otp_msg_id))
                        await m.delete()
                except Exception:
                    pass

            # เตรียมช่องที่เกี่ยวข้องสำหรับปิดแผงและกวาดแผงค้าง
            channels_to_sweep = []
            status_ch_id = op_status.get("status_channel_id")
            if status_ch_id:
                ch = await self.get_channel(status_ch_id)
                if ch and ch not in channels_to_sweep:
                    channels_to_sweep.append(ch)
            if interaction and interaction.channel and interaction.channel not in channels_to_sweep:
                channels_to_sweep.append(interaction.channel)

            closed_panels_count = 0

            # 1. หากมีการระบุ target_message_id ให้ปิดข้อความนั้นโดยตรง
            if target_message_id:
                for ch in channels_to_sweep:
                    try:
                        tm = await ch.fetch_message(target_message_id)
                        if tm:
                            ok = await self.safely_edit_closed_panel(
                                msg=tm,
                                emb=closed_embed,
                                now_dt=now_dt,
                                now_ts=now_ts,
                                total_users=total_users_count,
                                total_dur=total_duration_all
                            )
                            if ok:
                                closed_panels_count += 1
                    except Exception:
                        pass

            # 2. ปิดแผงหลักของรอบปัจจุบันถ้ามี
            if status_msg_id:
                for ch in channels_to_sweep:
                    try:
                        msg = await ch.fetch_message(int(status_msg_id))
                        if msg:
                            ok = await self.safely_edit_closed_panel(
                                msg=msg,
                                emb=closed_embed,
                                now_dt=now_dt,
                                now_ts=now_ts,
                                total_users=total_users_count,
                                total_dur=total_duration_all
                            )
                            if ok:
                                closed_panels_count += 1
                    except Exception:
                        pass

            # 3. กวาดหาแผงประวัติเก่า (แผงก่อนหน้า/แผงที่ค้าง) ในช่องทั้งหมด
            def _has_active_buttons(m: discord.Message) -> bool:
                return any(
                    not getattr(child, "disabled", False)
                    for row in m.components
                    for child in getattr(row, "children", [])
                )

            for ch in channels_to_sweep:
                try:
                    async for msg in ch.history(limit=50):
                        if msg.author.id == self.bot.user.id and msg.embeds:
                            first_emb = msg.embeds[0]
                            if first_emb.title and "WHAT UNIVERSAL — TIME TRACKER" in first_emb.title:
                                is_closed = any(f.name == "สถานะระบบ" and "Closed" in (f.value or "") for f in first_emb.fields)
                                if not is_closed or _has_active_buttons(msg):
                                    ok = await self.safely_edit_closed_panel(
                                        msg=msg,
                                        emb=closed_embed,
                                        now_dt=now_dt,
                                        now_ts=now_ts,
                                        total_users=total_users_count,
                                        total_dur=total_duration_all
                                    )
                                    if ok:
                                        closed_panels_count += 1
                except Exception as e:
                    logger.error(f"[OperationsCog] Error scanning history for previous panels: {e}")

            # เคลียร์สถานะการทำงานเสมอ
            await save_operation_status({})

            try:
                caller = interaction.user.display_name if interaction else "Auto Stop"
                caller_tag = f"<@{interaction.user.id}>" if interaction else "**Auto Stop**"
                await self.send_assistant_log(
                    "SESSION CLOSED",
                    f"ผู้สั่งการ: {caller_tag}\nเวลา: `{now_dt.strftime('%d/%m/%Y %H:%M:%S')}`\nจำนวนแผงที่ปิดและล็อค: `{closed_panels_count}` แผง\nกำลังพลรวม: `{total_users_count}` นาย",
                    color=discord.Color.from_rgb(47, 49, 54)
                )
            except Exception as e:
                logger.error(f"[OperationsCog] Failed to send assistant log: {e}")

            if interaction:
                if has_active or closed_panels_count > 0:
                    await interaction.followup.send(
                        f"ปิดรอบการทำงานและสรุปผลเรียบร้อยแล้ว (ปิดและล็อคปุ่มแผงทั้งหมด `{closed_panels_count}` แผง)",
                        ephemeral=True
                    )
                else:
                    await interaction.followup.send(
                        "ขณะนี้ไม่มีรอบการทำงานที่เปิดอยู่ และไม่พบแผงค้างที่ต้องปิดครับ",
                        ephemeral=True
                    )
        finally:
            self._is_stopping = False

    # --- Slash Commands ---
    @app_commands.command(name="operation_start", description="เริ่มรอบบันทึกเวลาใหม่ และสร้างปุ่มลงเวลา")
    @app_commands.describe(stop_time="เวลาปิดรอบอัตโนมัติเฉพาะรอบนี้ (HH:MM เช่น 18:00 หรือ 03:00) ถ้าไม่ใส่จะยึดตาม config")
    async def operation_start(self, interaction: discord.Interaction, stop_time: Optional[str] = None):
        if not self.is_assistant_or_above(interaction):
            return await interaction.response.send_message("คุณไม่มีสิทธิ์ใช้งานคำสั่งนี้", ephemeral=True)

        if stop_time:
            stop_time = stop_time.strip()
            if not re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", stop_time):
                return await interaction.response.send_message("รูปแบบเวลาไม่ถูกต้อง (ใช้ HH:MM เช่น 18:00 หรือ 03:00)", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        op_status = await load_operation_status()
        if op_status.get("status_message_id"):
            return await interaction.followup.send("มีรอบการทำงานเปิดอยู่แล้ว กรุณาใช้คำสั่ง /operation_stop ก่อนเปิดรอบใหม่", ephemeral=True)

        # สแกนและปิดแผงทำงานก่อนหน้าที่ค้างอยู่ในช่อง เพื่อไม่ให้มีปุ่มตกค้าง
        try:
            async for old_msg in interaction.channel.history(limit=35):
                if old_msg.author.id == self.bot.user.id and old_msg.embeds:
                    if "WHAT UNIVERSAL — TIME TRACKER" in (old_msg.embeds[0].title or ""):
                        has_active_btn = any(
                            not getattr(child, "disabled", False)
                            for row in old_msg.components
                            for child in getattr(row, "children", [])
                        )
                        if has_active_btn:
                            try:
                                await old_msg.edit(view=DisabledOperationView())
                            except Exception:
                                pass
        except Exception as sweep_err:
            logger.warning(f"Sweep previous panels error: {sweep_err}")

        now_dt = datetime.now(config.timezone)
        auto_stop_ts = get_next_auto_stop_ts(stop_time)
        auto_stop_val = f"<t:{auto_stop_ts}:t> (<t:{auto_stop_ts}:R>)"
        otp_ch_id = config.get("OPERATION_OTP_CHANNEL")
        otp_val = f"ดูรหัสรอบปัจจุบันได้ที่ห้อง <#{otp_ch_id}>" if otp_ch_id else "ดูรหัสที่ห้อง OTP"

        embed = discord.Embed(
            title="WHAT UNIVERSAL — TIME TRACKER",
            description="-# ระบบลงเวลาทำงานและตรวจสอบรายชื่อคนออนไลน์",
            color=discord.Color.from_rgb(88, 101, 242),
            timestamp=now_dt
        )
        embed.add_field(name="สถานะระบบ", value="`Active` (เปิดรับลงเวลา)", inline=True)
        embed.add_field(name="ตัดรอบอัตโนมัติ", value=auto_stop_val, inline=True)
        embed.add_field(name="รหัส OTP", value=otp_val, inline=False)
        embed.add_field(name="รายชื่อคนที่ Check-in อยู่", value="*— ไม่มีรายชื่อในขณะนี้ —*", inline=False)
        embed.set_footer(text="What Universal • อัปเดตข้อมูลอัตโนมัติ")

        # ส่งแผงบันทึกเวลาพร้อมปุ่มในข้อความเดียวกัน
        btn_view = OperationView()
        status_msg = await interaction.channel.send(embed=embed, view=btn_view)

        # สร้าง OTP แรก
        otp_min = int(config.get("OTP_EXPIRY_MINUTES", 20))
        first_otp = generate_otp()
        first_exp = now_dt + timedelta(minutes=otp_min)

        op_status = {
            "start_time": now_dt.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "stop_time": stop_time,
            "auto_stop_ts": auto_stop_ts,
            "status_message_id": status_msg.id,
            "status_channel_id": interaction.channel.id,
            "button_messages": [{"channel_id": status_msg.channel.id, "message_id": status_msg.id}],
            "recent_sessions": [],
            "otp_verified_users": {},
            "otp": first_otp,
            "otp_generated_at": now_dt.isoformat(),
            "otp_expires_at": first_exp.isoformat()
        }
        if stop_time:
            op_status["temp_auto_stop"] = stop_time

        # ส่ง OTP เข้าห้อง
        otp_ch_id = config.get("OPERATION_OTP_CHANNEL")
        otp_sent_ok = False
        if otp_ch_id:
            ch = await self.get_channel(otp_ch_id)
            if ch:
                try:
                    otp_embed = discord.Embed(
                        title="OTP PASSCODE — TIME TRACKER",
                        description=(
                            f"รหัสสำหรับใช้ Check-in ประจำรอบนี้:\n\n"
                            f"# `{first_otp}`\n\n"
                            f"• เปลี่ยนรหัสทุก: `{otp_min} นาที`\n"
                            f"• หมดอายุใน: <t:{int(first_exp.timestamp())}:R>\n\n"
                            f"-# กรุณานำรหัส 4 หลักไปกรอกในปุ่ม Check-in เพื่อเริ่มบันทึกเวลา"
                        ),
                        color=discord.Color.from_rgb(88, 101, 242),
                        timestamp=now_dt
                    )
                    otp_embed.set_footer(text="What Universal OTP Service")
                    otp_msg = await ch.send(embed=otp_embed)
                    op_status["otp_message_id"] = otp_msg.id
                    otp_sent_ok = True
                    logger.info(f"ส่งรหัส OTP ไปยังห้อง {ch.name} ({otp_ch_id}) สำเร็จ")
                except Exception as e:
                    logger.error(f"ไม่สามารถส่ง OTP ไปยังห้อง {otp_ch_id}: {e}")
            else:
                logger.error(f"ไม่พบบัญชีห้อง OTP ID: {otp_ch_id}")
        else:
            logger.warning("ยังไม่ได้ตั้งค่า OPERATION_OTP_CHANNEL ใน config.json")

        await save_operation_status(op_status)

        desc_log = f"ผู้เปิดรอบ: <@{interaction.user.id}>\nเวลาเริ่ม: `{now_dt.strftime('%H:%M:%S')}`"
        if stop_time:
            desc_log += f"\nเวลาปิดรอบที่ตั้งไว้: `{stop_time}` น."

        await self.send_assistant_log(
            "SESSION OPENED",
            desc_log,
            color=discord.Color.from_rgb(88, 101, 242)
        )

        status_reply = "เปิดรอบบันทึกเวลาสำเร็จแล้ว"
        if stop_time:
            status_reply += f"\nตั้งเวลาปิดรอบอัตโนมัติไว้ที่: `{stop_time}` น."
        if otp_ch_id and not otp_sent_ok:
            status_reply += f"\n**แจ้งเตือน**: ไม่สามารถส่ง OTP ไปยังห้อง <#{otp_ch_id}> ได้ (กรุณาตรวจดูสิทธิ์บอทในช่องดังกล่าว)"
        await interaction.followup.send(status_reply, ephemeral=True)

    @app_commands.command(name="operation_set_stop", description="ตั้งหรือเปลี่ยนเวลาปิดรอบอัตโนมัติ (เฉพาะรอบปัจจุบัน)")
    @app_commands.describe(time="เวลาที่ต้องการปิดรอบ (HH:MM เช่น 18:00 หรือ 03:00)")
    async def operation_set_stop(self, interaction: discord.Interaction, time: str):
        if not self.is_assistant_or_above(interaction):
            return await interaction.response.send_message("คุณไม่มีสิทธิ์ใช้งานคำสั่งนี้", ephemeral=True)

        time = time.strip()
        if not re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", time):
            return await interaction.response.send_message("รูปแบบเวลาไม่ถูกต้อง (ใช้ HH:MM เช่น 18:00 หรือ 03:00)", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        op_status = await load_operation_status()
        if not op_status.get("status_message_id"):
            return await interaction.followup.send("ขณะนี้ไม่มีรอบการปฏิบัติงานที่เปิดอยู่", ephemeral=True)

        auto_stop_ts = get_next_auto_stop_ts(time)
        op_status["temp_auto_stop"] = time
        op_status["stop_time"] = time
        op_status["auto_stop_ts"] = auto_stop_ts
        await save_operation_status(op_status)
        await self.update_status_message()

        await self.send_assistant_log(
            "ตั้งเวลาปิดรอบอัตโนมัติ",
            f"ผู้ตั้ง: <@{interaction.user.id}>\nเวลาปิด: `{time}` น.",
            color=discord.Color.blue()
        )
        await interaction.followup.send(f"กำหนดเวลาปิดรอบอัตโนมัติเป็นเวลา `{time}` น. เรียบร้อยแล้ว", ephemeral=True)

    @app_commands.command(name="operation_stop", description="ยุติรอบปฏิบัติการของทุกคน สรุปผล และปิดแผงทำงานทั้งหมด")
    @app_commands.describe(panel="ลิงก์ข้อความหรือ Message ID ของแผงที่ต้องการปิด (เว้นว่างไว้เพื่อปิดรอบปัจจุบันและกวาดปิดแผงค้างทั้งหมด)")
    async def operation_stop(self, interaction: discord.Interaction, panel: Optional[str] = None):
        if not self.is_assistant_or_above(interaction):
            return await interaction.response.send_message("คุณไม่มีสิทธิ์ใช้งานคำสั่งนี้", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        target_mid = None
        if panel:
            clean_p = panel.strip()
            if "/" in clean_p:
                parts = [p for p in clean_p.split("/") if p.isdigit()]
                if parts:
                    try:
                        target_mid = int(parts[-1])
                    except Exception:
                        pass
            elif clean_p.isdigit():
                try:
                    target_mid = int(clean_p)
                except Exception:
                    pass

        try:
            await self.execute_stop(interaction=interaction, source="assistant_stop", target_message_id=target_mid)
        except Exception as e:
            logger.error(f"[OperationsCog] operation_stop error: {e}", exc_info=True)
            await interaction.followup.send(f"เกิดข้อผิดพลาดในการปิดรอบ: {e}", ephemeral=True)

    @app_commands.command(name="force_stop", description="หยุดเวลาของผู้ใช้ที่ระบุเป็นรายบุคคล")
    @app_commands.describe(member="แท็กผู้ใช้ที่ต้องการให้ออกเวร")
    async def force_stop(self, interaction: discord.Interaction, member: discord.Member):
        if not self.is_assistant_or_above(interaction):
            return await interaction.response.send_message("คุณไม่มีสิทธิ์ใช้งานคำสั่งนี้", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        op_status = await load_operation_status()
        uid = str(member.id)

        if uid not in op_status or "start_time" not in op_status[uid]:
            return await interaction.followup.send(f"**{member.display_name}** ไม่ได้ลงเวลาอยู่ในขณะนี้", ephemeral=True)

        now_dt = datetime.now(config.timezone)
        start_str = op_status[uid].get("start_time")
        try:
            st_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=config.timezone)
            duration = int((now_dt - st_dt).total_seconds())
        except Exception:
            duration = 0

        pname = clean_name(op_status[uid].get("player_name", member.display_name))
        await save_operation_session_data(
            user_id=uid,
            player_name=pname,
            start=start_str,
            end=now_dt.strftime("%Y-%m-%d %H:%M:%S.%f"),
            duration=duration,
            source=f"force_stop_by:{interaction.user.id}"
        )

        del op_status[uid]
        await save_operation_status(op_status)
        await self.update_status_message()

        # ส่ง Personal Log สำหรับ Force Stop
        clean_start = start_str.split(".")[0] if "." in start_str else start_str
        await self.send_personal_log(
            user_id=uid,
            player_name=pname,
            start_time=clean_start,
            end_time=now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            duration=duration,
            source=f"force_stop_by:{interaction.user.id}"
        )

        await self.send_assistant_log(
            "FORCE STOP ISSUED",
            f"ผู้สั่ง: <@{interaction.user.id}>\nผู้ถูกสั่ง: <@{member.id}>\nรวมเวลา: `{format_duration(duration)}`",
            color=discord.Color.from_rgb(245, 158, 11)
        )
        await interaction.followup.send(f"บันทึกให้ **{member.display_name}** Check-out เรียบร้อยแล้ว (รวมเวลา: `{format_duration(duration)}`)", ephemeral=True)

    def _build_unit_map(self, guild: Optional[discord.Guild], user_ids) -> Dict[str, str]:
        role_mapping = config.role_mapping
        unit_map: Dict[str, str] = {}
        if not guild:
            return unit_map
        for uid in user_ids:
            try:
                member = guild.get_member(int(uid))
            except ValueError:
                member = None
            if member:
                for rid, rname in role_mapping.items():
                    if member.get_role(rid):
                        unit_map[str(uid)] = rname
                        break
        return unit_map

    def _build_report_embed(self, title: str, total_users: int, total_time_sec: int, summary_rows: list[dict], is_monthly: bool, min_hours: float = 0.0) -> discord.Embed:
        embed = discord.Embed(title=title, color=discord.Color.blue())
        embed.add_field(name="จำนวนกำลังพล", value=f"{total_users} นาย", inline=True)
        embed.add_field(name="เวลารวมทั้งหมด", value=format_duration(total_time_sec), inline=True)
        if min_hours > 0:
            embed.add_field(name="เงื่อนไขกรอง", value=f">= {min_hours} ชม.", inline=True)

        lines = []
        for idx, r in enumerate(summary_rows, start=1):
            hrs = round(r["total_seconds"] / 3600.0, 2)
            extra = f" | {r['days_worked']} วัน" if is_monthly else ""
            lines.append(
                f"{idx}. <@{r['user_id']}> (`{r['player_name']}`) — **{format_duration(r['total_seconds'])}** ({hrs:.2f} ชม.{extra} | {r['sessions_count']} รอบ)"
            )
        add_chunked_fields(embed, "สรุปยอดรายบุคคล (เรียงตามเวลา)", lines, max_len=900, max_fields=15)
        return embed

    @app_commands.command(name="operation_get_daily_data", description="ดึงรายงานการทำงานรายวัน (สรุปรายคน) และส่งออกเป็น Excel")
    @app_commands.describe(date="วันที่ (DD/MM/YYYY)", min_hours="กรองผู้ที่ทำงานรวม >= ชั่วโมงนี้ (เช่น 1)")
    async def operation_get_daily_data(self, interaction: discord.Interaction, date: str, min_hours: float = 0.0):
        if not self.is_assistant_or_above(interaction):
            return await interaction.response.send_message("คุณไม่มีสิทธิ์ใช้งานคำสั่งนี้", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        parsed_d = parse_smart_date(date.strip(), config.timezone)
        if not parsed_d:
            return await interaction.followup.send("รูปแบบวันที่ไม่ถูกต้อง กรุณากรอก เช่น `วันนี้`, `28/10/2569` หรือ `28/10/2026`", ephemeral=True)
        query_date = datetime.combine(parsed_d, datetime.min.time())

        daily_data = await load_operation_daily_data(query_date)
        if not daily_data:
            return await interaction.followup.send(f"ไม่พบข้อมูลการทำงานสำหรับวันที่ `{date}`", ephemeral=True)

        unit_map = self._build_unit_map(interaction.guild, daily_data.keys())
        excel_buf, total_users, total_time_sec, summary_rows = await asyncio.to_thread(
            build_daily_operation_excel, daily_data, min_hours, unit_map
        )

        embed = self._build_report_embed(
            f"รายงานการทำงานประจำวันที่ {parsed_d.strftime('%d/%m/%Y')} (พ.ศ. {parsed_d.year + 543})",
            total_users, total_time_sec, summary_rows, is_monthly=False, min_hours=min_hours
        )
        file = discord.File(excel_buf, filename=f"operation_summary_{query_date.strftime('%Y%m%d')}.xlsx")
        await interaction.followup.send(embed=embed, file=file, ephemeral=True)

    @app_commands.command(name="operation_get_monthly_data", description="ดึงรายงานการทำงานรายเดือน (สรุปรายคน) และส่งออกเป็น Excel")
    @app_commands.describe(month="เดือน/ปี เช่น เดือนนี้, เดือนที่แล้ว, 11/2569, 11/2026 (เว้นว่าง = เดือนปัจจุบัน)", min_hours="กรองผู้ที่ทำงานรวม >= ชั่วโมงนี้ (เช่น 10)")
    async def operation_get_monthly_data(self, interaction: discord.Interaction, month: str = "เดือนนี้", min_hours: float = 0.0):
        if not self.is_assistant_or_above(interaction):
            return await interaction.response.send_message("คุณไม่มีสิทธิ์ใช้งานคำสั่งนี้", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        parsed_ym = parse_smart_month(month, config.timezone)
        if not parsed_ym:
            return await interaction.followup.send("รูปแบบเดือน/ปีไม่ถูกต้อง กรุณากรอก เช่น `เดือนนี้`, `เดือนที่แล้ว`, `11/2569` หรือ `11/2026`", ephemeral=True)

        year, m = parsed_ym
        monthly_data = await load_operation_monthly_data(year, m)
        if not monthly_data:
            return await interaction.followup.send(f"ไม่พบข้อมูลการทำงานสำหรับเดือน `{m:02d}/{year}`", ephemeral=True)

        unit_map = self._build_unit_map(interaction.guild, monthly_data.keys())
        excel_buf, total_users, total_time_sec, summary_rows = await asyncio.to_thread(
            build_monthly_operation_excel, year, m, monthly_data, min_hours, unit_map
        )

        embed = self._build_report_embed(
            f"รายงานการทำงานประจำเดือน {m:02d}/{year} (พ.ศ. {year + 543})",
            total_users, total_time_sec, summary_rows, is_monthly=True, min_hours=min_hours
        )
        file = discord.File(excel_buf, filename=f"operation_monthly_summary_{year:04d}{m:02d}.xlsx")
        await interaction.followup.send(embed=embed, file=file, ephemeral=True)

    @app_commands.command(name="operation_backup", description="สำรองข้อมูลโฟลเดอร์ data เป็นไฟล์ ZIP")
    async def operation_backup(self, interaction: discord.Interaction):
        if not config.is_owner(interaction.user.id):
            return await interaction.response.send_message("คุณไม่มีสิทธิ์ใช้งานคำสั่งนี้ (สงวนสิทธิ์เฉพาะเจ้าของบอทเท่านั้น)", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        try:
            tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
            tmp_path = tmp.name
            tmp.close()

            zip_base = tmp_path[:-4]
            await asyncio.to_thread(shutil.make_archive, zip_base, 'zip', DATA_DIR)

            with open(tmp_path, "rb") as f:
                file = discord.File(f, filename=f"universal_data_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip")
                await interaction.followup.send("สำรองข้อมูลโฟลเดอร์ data สำเร็จ:", file=file, ephemeral=True)

            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception as e:
            await interaction.followup.send(f"สำรองข้อมูลล้มเหลว: {e}", ephemeral=True)

async def setup(bot: commands.Bot):
    cog = OperationsCog(bot)
    await bot.add_cog(cog)
    bot.add_view(OperationView())
    bot.add_view(DisabledOperationView())
