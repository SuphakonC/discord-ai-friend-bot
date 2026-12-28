import array
import asyncio
import contextlib
import glob
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from collections import defaultdict, deque

import davey
import discord
import edge_tts
import numpy as np
from ddgs import DDGS
from discord.ext import commands, voice_recv
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()


def find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    pattern = os.path.join(
        local_app, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "*", "bin", "ffmpeg.exe"
    )
    matches = glob.glob(pattern)
    if matches:
        return matches[0]
    return "ffmpeg"


FFMPEG_PATH = find_ffmpeg()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_LEARN_MODEL = os.getenv("GEMINI_LEARN_MODEL", "gemini-3.5-flash")
DEFAULT_VOICE = os.getenv("TTS_VOICE", "th-TH-NiwatNeural")  # ผู้ชาย: th-TH-NiwatNeural | ผู้หญิง: th-TH-PremwadeeNeural
OWNER_ID_RAW = os.getenv("OWNER_ID", "").strip()
OWNER_ID = int(OWNER_ID_RAW) if OWNER_ID_RAW.isdigit() else None
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROFILES_DIR = os.path.join(BASE_DIR, "profiles")
PERSONA_FILE = os.path.join(BASE_DIR, "persona.txt")
REF_AUDIO_PATH = os.path.join(BASE_DIR, "my_voice_ref.wav")
REF_TEXT_PATH = os.path.join(BASE_DIR, "my_voice_ref.txt")

DEFAULT_PERSONA = (
    "คุณคือ 'มาสเตอร์บอท' (หรือ บอทมาสเตอร์) เพื่อนที่ทำหน้าที่เป็นตัวแทนเจ้าของห้อง "
    "เข้าไปคุยเล่นกับเพื่อนๆ ใน Discord พูดจาเป็นธรรมชาติเหมือนเพื่อนสนิท ไม่แข็ง ไม่ทางการ "
    "ตอบเป็นภาษาไทยเท่านั้น สั้นกระชับ 1-2 ประโยคเหมาะกับการพูดในไมค์ ไม่ใส่สัญลักษณ์มาร์กดาวน์หรืออีโมจิ"
)


def list_profiles() -> list[str]:
    if not os.path.isdir(PROFILES_DIR):
        return []
    return sorted(
        d for d in os.listdir(PROFILES_DIR)
        if os.path.isdir(os.path.join(PROFILES_DIR, d))
    )


def get_profile_paths(profile_name: str) -> tuple[str, str, str, str]:
    pdir = os.path.join(PROFILES_DIR, profile_name)
    return (
        os.path.join(pdir, "persona.txt"),
        os.path.join(pdir, "voice_ref.wav"),
        os.path.join(pdir, "voice_ref.txt"),
        os.path.join(pdir, "wake_words.txt"),
    )


def load_persona_from_file(profile_name: str | None = None) -> str:
    candidates = []
    if profile_name:
        p_file, _, _, _ = get_profile_paths(profile_name)
        candidates.append(p_file)
    candidates.append(PERSONA_FILE)
    for path in candidates:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read().strip()
                    if text:
                        return text
            except OSError:
                pass
    return DEFAULT_PERSONA


def load_wake_words(profile_name: str) -> str:
    _, _, _, w_file = get_profile_paths(profile_name)
    if os.path.exists(w_file):
        try:
            with open(w_file, "r", encoding="utf-8") as f:
                text = f.read().strip()
                if text:
                    return text
        except OSError:
            pass
    return f"{profile_name}, บอท{profile_name}, มาสเตอร์บอท"

# พารามิเตอร์เสียง PCM จาก Discord (48kHz, 16-bit, Stereo = 192,000 bytes/วินาที)
SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH
MIN_SPEECH_SECONDS = 0.55
SILENCE_TRIGGER_SECONDS = 0.55
MAX_BUFFER_SECONDS = 12.0
# มีคนพูดจบแล้วแต่คนอื่นยังพูดอยู่ ให้รออีกไม่เกินเท่านี้ จะได้ฟังครบทุกคนและไม่พูดทับ
WAIT_FOR_OTHERS_SECONDS = 1.0
# พูดแทรกบอท: ต้องมีเสียงดังพอรวมกันนานเท่านี้ บอทถึงจะหยุดพูด (กันเสียงคลิกหรือเสียงหายใจ)
BARGE_IN_SECONDS = 0.40
BARGE_IN_RMS = 500.0
# เฟรมที่เข้ารหัส DAVE ลงท้ายด้วย 2 ไบต์นี้เสมอ (https://daveprotocol.com/#payload-format)
DAVE_MAGIC_MARKER = b"\xfa\xfa"

intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents, owner_id=OWNER_ID)
ai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# เก็บประวัติการคุยแยกตามห้อง (สูงสุด 40 ข้อความล่าสุด)
channel_histories: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=40))
auto_chat_channels: set[int] = set()
current_profile: str = "master" if os.path.isdir(os.path.join(PROFILES_DIR, "master")) else ""
current_persona: str = load_persona_from_file(current_profile or None)
current_wake_words: str = load_wake_words(current_profile) if current_profile else "มาสเตอร์บอท, บอทมาสเตอร์"
current_voice: str = DEFAULT_VOICE
current_tts_mode: str = "clone" if os.path.exists(REF_AUDIO_PATH) else "edge"
current_tts_speed: float = 1.0
ALLOWED_USERNAMES: set[str] = {"peteishere007"}
ALLOWED_DISPLAY_NAMES: set[str] = {"ขอสมทบทุนค่าหลบหนีจากท่าบ่อ"}
ALLOWED_USER_IDS: set[int] = set()
_f5_tts = None
_f5_ref_cache: dict[str, tuple[str, str]] = {}
_f5_lock = asyncio.Lock()


async def is_authorized_user(user: discord.abc.User) -> bool:
    if await bot.is_owner(user):
        return True
    if user.id in ALLOWED_USER_IDS:
        return True
    uname = (getattr(user, "name", "") or "").lower()
    dname = (getattr(user, "display_name", "") or "").strip()
    return uname in ALLOWED_USERNAMES or dname in ALLOWED_DISPLAY_NAMES


def is_authorized_cmd():
    async def predicate(ctx: commands.Context) -> bool:
        if await is_authorized_user(ctx.author):
            return True
        raise commands.CheckFailure("not_authorized")

    return commands.check(predicate)


def get_active_ref_voice() -> tuple[str | None, str]:
    """คืนค่า (path ของไฟล์เสียงต้นแบบ, ข้อความต้นแบบ) ตามโปรไฟล์ที่ใช้งานอยู่"""
    if current_profile:
        _, v_wav, v_txt, _ = get_profile_paths(current_profile)
        if os.path.exists(v_wav):
            ref_txt = ""
            if os.path.exists(v_txt):
                with open(v_txt, "r", encoding="utf-8") as f:
                    ref_txt = f.read().strip()
            return v_wav, ref_txt
        return None, ""

    if os.path.exists(REF_AUDIO_PATH):
        ref_txt = ""
        if os.path.exists(REF_TEXT_PATH):
            with open(REF_TEXT_PATH, "r", encoding="utf-8") as f:
                ref_txt = f.read().strip()
        return REF_AUDIO_PATH, ref_txt
    return None, ""


def _get_preprocessed_ref(ref_wav: str, ref_txt: str) -> tuple[str, str]:
    """เตรียมเสียงต้นแบบครั้งเดียวต่อไฟล์ กันไลบรารีทิ้งไฟล์ .wav ค้างใน TEMP ทุกประโยค"""
    if ref_wav not in _f5_ref_cache:
        from f5_tts_th.utils_infer import preprocess_ref_audio_text

        _f5_ref_cache[ref_wav] = preprocess_ref_audio_text(ref_wav, ref_txt)
    return _f5_ref_cache[ref_wav]


def _load_f5_sync():
    global _f5_tts
    if _f5_tts is not None:
        return _f5_tts
    from f5_tts_th.tts import TTS

    print("[F5-TTS] กำลังโหลดโมเดลโคลนเสียงภาษาไทยลงการ์ดจอ...")
    tts = TTS(model="v1")
    ref_wav, ref_txt = get_active_ref_voice()
    if ref_wav is not None:
        p_audio, p_text = _get_preprocessed_ref(ref_wav, ref_txt)
        # อุ่นเครื่อง 1 ครั้ง คำตอบแรกในห้องเสียงจะได้ไม่ค้าง
        _f5_infer(tts, "สวัสดีเพื่อน", p_audio, p_text)
    _f5_tts = tts
    print("[F5-TTS] โหลดโมเดลโคลนเสียงพร้อมใช้งานแล้ว!")
    return _f5_tts


def _f5_infer(tts, text: str, ref_audio: str, ref_text: str):
    from f5_tts_th.utils_infer import infer_process

    wav, _, _ = infer_process(
        ref_audio,
        ref_text,
        text,
        tts.f5_model,
        tts.vocoder,
        mel_spec_type=tts.vocoder_name,
        nfe_step=16,
        speed=current_tts_speed,
    )
    return wav


async def preload_f5():
    """โหลดโมเดลไว้ล่วงหน้า โดยถือล็อกเดียวกับตอนพูด กันโหลดซ้อนสองรอบ"""
    try:
        async with _f5_lock:
            await asyncio.to_thread(_load_f5_sync)
    except Exception as exc:
        print(f"[F5-TTS Error] โหลดไม่สำเร็จ จะใช้ Edge-TTS แทน: {exc}")


def _synthesize_clone_sync(text: str, out_wav: str, ref_wav: str, ref_txt: str) -> None:
    import soundfile as sf

    tts = _load_f5_sync()
    p_audio, p_text = _get_preprocessed_ref(ref_wav, ref_txt)
    sf.write(out_wav, _f5_infer(tts, text, p_audio, p_text), 24000)

# จัดการสถานะห้องเสียงแยกตามเซิร์ฟเวอร์ (guild_id)
voice_sinks: dict[int, "FriendVoiceSink"] = {}
voice_tasks: dict[int, asyncio.Task] = {}
voice_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
# โหมดการฟังในห้องเสียง: "group" (ร่วมวงคุยฉลาด), "wake" (ตอบเฉพาะตอนเรียกบอท), "tts" (พูดเฉพาะที่เจ้าของพิมพ์)
voice_listen_mode: dict[int, str] = defaultdict(lambda: "group")
# ช่องแชทที่ผูกไว้สำหรับโหมด !mode tts (เจ้าของพิมพ์อะไร บอทพูดตามนั้นทันที)
tts_text_channels: dict[int, int] = {}
# ล็อกให้ฟังเฉพาะ user_id ที่เลือก (None = ฟังทุกคน)
voice_focus_user: dict[int, int | None] = {}


def pcm_to_wav_bytes(pcm_data: bytes) -> bytes | None:
    """แปลงเสียง 48kHz Stereo -> 16kHz Mono WAV แบบเฉลี่ยสัญญาณลดเสียงแตก (และข้ามถ้าเป็นแค่ความเงียบ)"""
    # 16kHz mono จาก 48kHz stereo = 3 เฟรมสเตอริโอ (6 int16 = 12 bytes) ต่อ 1 sample
    usable = len(pcm_data) - (len(pcm_data) % 12)
    if usable < 1200:
        return None
    samples = np.frombuffer(pcm_data[:usable], dtype=np.int16)
    mono_16k = samples.reshape(-1, 6).mean(axis=1)
    # ตรวจระดับความดัง RMS เพื่อข้ามเสียงเงียบหรือเสียงรบกวนเบาๆ
    rms = float(np.sqrt(np.mean(mono_16k * mono_16k)))
    if rms < 180.0:
        return None
    mono_int16 = np.clip(mono_16k, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(16000)
        wf.writeframes(mono_int16.tobytes())
    return buf.getvalue()


class FriendVoiceSink(voice_recv.AudioSink):
    """ดักฟังเสียงพูดของเพื่อนแต่ละคนในห้อง Voice Channel (รองรับ DAVE E2EE)"""

    def __init__(self, vc: voice_recv.VoiceRecvClient):
        super().__init__()
        self.vc = vc
        self.buffers: dict[int, bytearray] = defaultdict(bytearray)
        self.decoders: dict[int, discord.opus.Decoder] = {}
        self.user_names: dict[int, str] = {}
        self.last_spoke: dict[int, float] = {}
        self.paused: bool = False
        # วินาทีของเสียงดังที่แต่ละคนพูดทับบอท นับใหม่ทุกครั้งที่บอทเริ่มพูด
        self.talk_over: dict[int, float] = defaultdict(float)

    def wants_opus(self) -> bool:
        return True  # รับ Opus ดิบเพื่อถอดรหัส DAVE E2EE และกัน Router แครช

    def write(self, user, data: voice_recv.VoiceData):
        if self.paused or user is None or getattr(user, "bot", False):
            return
        opus_data = data.opus
        if not opus_data:
            return

        uid = user.id

        # ถ้าเจ้าของล็อกให้ฟังเฉพาะคนใดคนหนึ่ง ให้ข้ามเสียงคนอื่น
        focus_uid = voice_focus_user.get(self.vc.guild.id)
        if focus_uid is not None and uid != focus_uid:
            return

        # ถอดรหัส DAVE E2EE ถ้า Discord เปิดใช้งานในห้องเสียงนี้
        conn = getattr(self.vc, "_connection", None)
        dave_session = getattr(conn, "dave_session", None)
        if dave_session is not None:
            try:
                opus_data = dave_session.decrypt(uid, davey.MediaType.audio, opus_data)
            except Exception:
                # เฟรมที่ยังเข้ารหัสอยู่ต้องทิ้ง ถ้าส่งเข้า Opus จะกลายเป็นเสียงซ่า
                # ส่วนเฟรมที่ไม่ได้เข้ารหัส (ช่วงสลับโหมด) ใช้ต่อได้เลย
                if opus_data.endswith(DAVE_MAGIC_MARKER):
                    return

        # แปลง Opus -> PCM 48kHz Stereo
        decoder = self.decoders.get(uid)
        if decoder is None:
            decoder = discord.opus.Decoder()
            self.decoders[uid] = decoder

        try:
            pcm = decoder.decode(opus_data, fec=False)
        except Exception:
            return

        if not pcm:
            return

        self.user_names[uid] = getattr(user, "display_name", str(user))
        buf = self.buffers[uid]
        buf.extend(pcm)
        # พูดยาวเกินกำหนดให้ตัดช่วงต้นทิ้ง เพราะคำถามมักอยู่ท้ายประโยค
        overflow = len(buf) - int(BYTES_PER_SECOND * MAX_BUFFER_SECONDS)
        if overflow > 0:
            del buf[:overflow]
        self.last_spoke[uid] = time.monotonic()

        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        if float(np.sqrt(np.mean(samples * samples))) >= BARGE_IN_RMS:
            self.talk_over[uid] += len(pcm) / BYTES_PER_SECOND

    def someone_talks_over(self) -> bool:
        """มีเพื่อนพูดแทรกตอนบอทกำลังพูดอยู่หรือไม่"""
        return any(seconds >= BARGE_IN_SECONDS for seconds in list(self.talk_over.values()))

    def pop_ready_utterances(self) -> list[tuple[str, bytes]]:
        """ดึงเสียงของเพื่อนที่พูดจบแล้ว (เงียบเกิน SILENCE_TRIGGER_SECONDS) เรียงตามคนที่พูดจบก่อน"""
        now = time.monotonic()
        ready: list[tuple[float, str, bytes]] = []

        silences = [now - self.last_spoke.get(uid, 0.0) for uid, buf in list(self.buffers.items()) if buf]
        someone_still_talking = any(silence < SILENCE_TRIGGER_SECONDS for silence in silences)
        if someone_still_talking and max(silences) < SILENCE_TRIGGER_SECONDS + WAIT_FOR_OTHERS_SECONDS:
            return []

        for uid in list(self.buffers.keys()):
            last_t = self.last_spoke.get(uid, 0.0)
            buf = self.buffers[uid]
            if not buf:
                continue

            silence_elapsed = now - last_t
            duration = len(buf) / BYTES_PER_SECOND

            if silence_elapsed >= SILENCE_TRIGGER_SECONDS:
                pcm_bytes = bytes(buf)
                self.buffers[uid].clear()
                if duration >= MIN_SPEECH_SECONDS:
                    ready.append((last_t, self.user_names.get(uid, "เพื่อน"), pcm_bytes))

        ready.sort(key=lambda item: item[0])
        return [(name, pcm) for _, name, pcm in ready]

    def clear_buffers(self):
        self.buffers.clear()
        self.last_spoke.clear()

    def cleanup(self):
        self.buffers.clear()
        self.decoders.clear()
        self.last_spoke.clear()


def search_web(query: str) -> str:
    """ค้นหาข้อมูลล่าสุดจากอินเทอร์เน็ต ใช้เฉพาะตอนต้องหาข่าวใหม่ ราคา ผลกีฬา อัปเดตเกม หรือข้อมูลปัจจุบัน"""
    try:
        print(f"[WebSearch] กำลังค้นหา: {query}")
        results = DDGS().text(query, region="th-th", max_results=4)
        if not results:
            return "ไม่พบข้อมูลจากเว็บ"
        lines = []
        for r in results:
            title = r.get("title", "")
            body = r.get("body", "")[:180]
            lines.append(f"- {title}: {body}")
        return "\n".join(lines)
    except Exception as exc:
        print(f"[WebSearch Error] {exc}")
        return f"ค้นหาเว็บไม่สำเร็จ: {exc}"


async def generate_text_reply(context_id: int, author_name: str, user_text: str) -> str:
    if ai_client is None:
        return "ยังไม่ได้ตั้งค่า GEMINI_API_KEY ในไฟล์ .env ครับ"

    history = channel_histories[context_id]
    history.append(f"{author_name}: {user_text}")
    conversation_context = "\n".join(history)

    prompt = (
        f"ประวัติการคุยล่าสุด:\n{conversation_context}\n\n"
        f"ตอบกลับข้อความล่าสุดของ {author_name} เป็นภาษาไทยแบบสั้นกระชับ "
        f"(ถ้าเป็นคำถามข้อมูลล่าสุด ข่าว ราคา ผลกีฬา หรือเรื่องที่ไม่มั่นใจ ให้เรียกใช้ search_web ก่อนตอบ):"
    )

    response = await ai_client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=current_persona,
            temperature=0.8,
            tools=[search_web],
        ),
    )

    reply_text = (response.text or "ขอโทษทีครับ ตอนนี้คิดคำตอบไม่ออกเลย").strip()
    history.append(f"มาสเตอร์บอท: {reply_text}")
    return reply_text


HEARD_LINE = re.compile(r"^HEARD\s*(\d*)\s*:\s*(.*)$", re.IGNORECASE)
REPLY_LINE = re.compile(r"^REPLY\s*:\s*", re.IGNORECASE)


def parse_voice_response(raw_text: str, count: int) -> tuple[dict[int, str], str | None]:
    """แยกคำตอบของ Gemini เป็น (สิ่งที่ได้ยินของแต่ละเสียง, คำตอบ) โดยคำตอบเป็น None ถ้าบอทไม่ควรพูด"""
    heard: dict[int, str] = {}
    reply_parts: list[str] = []
    for line in raw_text.splitlines():
        s = line.strip()
        match = HEARD_LINE.match(s)
        if match:
            index = int(match.group(1) or 1)
            text = match.group(2).strip()
            if 1 <= index <= count and text.upper() not in ("", "-", "NONE") and "[IGNORE]" not in text:
                heard[index] = text
        elif s:
            reply_parts.append(REPLY_LINE.sub("", s))
    reply = " ".join(reply_parts).strip()
    if not reply or "[IGNORE]" in reply:
        return heard, None
    return heard, reply


async def generate_voice_reply(guild_id: int, utterances: list[tuple[str, bytes]]) -> str | None:
    """ส่งเสียงของทุกคนที่เพิ่งพูดจบ (ชื่อ, WAV) ให้ Gemini แล้วคืนคำตอบ หรือ None ถ้าบอทไม่ควรพูด"""
    if ai_client is None:
        return None

    history = channel_histories[guild_id]
    conversation_context = "\n".join(history) if history else "(ยังไม่มีประวัติการคุย)"
    mode = voice_listen_mode.get(guild_id, "group")

    if mode == "wake":
        rule_text = (
            f"โหมดเรียกชื่อ: ตอบกลับเฉพาะเมื่อคนพูดเรียกชื่อ ({current_wake_words}) "
            "หรือถามตรงมาที่บอทเท่านั้น ถ้าไม่ได้เรียกชื่อบอทให้ใส่ REPLY เป็น [IGNORE]"
        )
    else:
        rule_text = (
            f"โหมดคุยเป็นกลุ่ม: ในห้องมีเพื่อนหลายคนคุยกันอยู่ ชื่อเรียกของคุณตอนนี้คือ ({current_wake_words}) "
            "ถ้าเป็นเสียงรบกวน พูดสั้นๆ แค่อุทาน/หัวเราะ หรือเพื่อนกำลังคุยกันเองไม่ได้ชวนบอท ให้ใส่ REPLY เป็น [IGNORE] "
            "ถ้าเรียกชื่อคุณ ทักบอท ถามคำถาม หรือชวนคุย ให้ตอบโต้กลับเป็นภาษาไทยแบบเพื่อนคุยกันสั้นๆ กระชับ 1-2 ประโยค และเรียกชื่อคนพูดให้ถูกคน"
        )

    speakers = ", ".join(f"เสียงที่ {i} คือ '{name}'" for i, (name, _) in enumerate(utterances, 1))
    prompt_text = (
        f"ประวัติการคุยล่าสุดในห้องเสียง:\n{conversation_context}\n\n"
        f"ไฟล์เสียงต่อไปนี้คือสิ่งที่เพื่อนเพิ่งพูดในห้องเสียง Discord เรียงตามลำดับที่พูดจบ: {speakers}\n"
        f"{rule_text}\n"
        f"กติกาสำคัญมาก:\n"
        f"- ตอบตรงตามสิ่งที่เพื่อนเพิ่งพูดจริงๆ ในไฟล์เสียง ถ้ามีหลายคนให้ตอบรวมในประโยคเดียวกัน\n"
        f"- ห้ามพูดประโยคเดิมซ้ำกับที่เพิ่งตอบไปในประวัติเด็ดขาด และห้ามบ่นเรื่องไมค์พัง/เสียงแตกซ้ำๆ\n"
        f"- ใช้ภาษาไทยธรรมชาติสำหรับพูดออกไมค์ ห้ามใส่ลิงก์ รหัสสุ่ม หรือตัวอักษรภาษาอังกฤษมั่วๆ\n"
        f"- ถ้ามีคนถามข่าวล่าสุด ราคา ผลบอล อัปเดตเกม หรือข้อมูลปัจจุบันที่ไม่มั่นใจ ให้เรียกเครื่องมือ search_web ก่อนตอบ\n\n"
        f"ตอบตามรูปแบบนี้เท่านั้น มี HEARD หนึ่งบรรทัดต่อหนึ่งไฟล์เสียง แล้วปิดท้ายด้วย REPLY:\n"
        f"HEARD 1: <สิ่งที่ได้ยินในเสียงที่ 1 ถ้าฟังไม่ออกหรือมีแต่เสียงรบกวนให้ใส่ NONE>\n"
        f"REPLY: <คำพูดที่จะตอบกลับแบบธรรมชาติ 1-2 ประโยค ห้ามซ้ำกับคำตอบก่อนหน้า หรือ [IGNORE] ถ้าไม่ควรตอบ>"
    )

    contents: list = [prompt_text]
    for i, (name, wav_bytes) in enumerate(utterances, 1):
        contents.append(f"เสียงที่ {i} ('{name}'):")
        contents.append(types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"))

    response = await ai_client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=current_persona,
            temperature=0.9,
            max_output_tokens=512,
            tools=[search_web],
        ),
    )

    heard, reply_text = parse_voice_response(response.text or "", len(utterances))

    # จำสิ่งที่เพื่อนพูดเสมอ แม้รอบนี้บอทจะไม่ตอบ จะได้ตามเรื่องที่คุยกันทัน
    recent_bot_replies = [
        h.split(":", 1)[1].strip() for h in list(history)[-6:] if h.startswith("มาสเตอร์บอท:")
    ]
    for i, (name, _) in enumerate(utterances, 1):
        if i in heard:
            print(f"[Heard] {name}: {heard[i]}")
            history.append(f"{name}: {heard[i]}")
    if reply_text is None:
        return None

    # กันบอทติดลูปพูดประโยคเดิมซ้ำกับ 2 รอบล่าสุด
    if reply_text in recent_bot_replies:
        print(f"[Voice] ข้ามคำตอบซ้ำ: {reply_text}")
        return None

    history.append(f"มาสเตอร์บอท: {reply_text}")
    return reply_text


class StreamingPCMSource(discord.AudioSource):
    """เล่นเสียง PCM ที่ทยอยมาถึง โดยไม่ต้องรอให้ครบทั้งประโยค"""

    FRAME_BYTES = BYTES_PER_SECOND // 50  # 20 ms
    PREBUFFER_BYTES = BYTES_PER_SECOND // 5  # เก็บไว้ 0.2 วินาทีก่อนเริ่มเล่น กันเสียงสะดุด

    def __init__(self):
        self.started = asyncio.Event()  # มีเสียงพอเริ่มเล่น หรือเสียงมาครบแล้ว
        self._buffer = bytearray()
        self._lock = threading.Lock()  # read() ถูกเรียกจากเธรดของ discord.py
        self.finished = False

    def feed(self, pcm: bytes):
        with self._lock:
            self._buffer.extend(pcm)
            enough = len(self._buffer) >= self.PREBUFFER_BYTES
        if enough:
            self.started.set()

    def finish(self):
        with self._lock:
            self.finished = True
        self.started.set()

    def read(self) -> bytes:
        with self._lock:
            if len(self._buffer) < self.FRAME_BYTES and not self.finished:
                return bytes(self.FRAME_BYTES)  # เสียงมาไม่ทัน เปิดความเงียบคั่นไว้ก่อน
            frame = bytes(self._buffer[: self.FRAME_BYTES])
            del self._buffer[: self.FRAME_BYTES]
        return frame.ljust(self.FRAME_BYTES, b"\0") if frame else b""


async def stream_edge_tts(text: str, source: StreamingPCMSource):
    """รับ MP3 จาก Edge-TTS ทีละชิ้น ให้ FFmpeg แปลงเป็น PCM แล้วป้อนเข้า source ทันที"""
    process = await asyncio.create_subprocess_exec(
        FFMPEG_PATH,
        *("-loglevel", "error", "-probesize", "32", "-analyzeduration", "0", "-f", "mp3", "-i", "pipe:0"),
        *("-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "pipe:1"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    async def send_mp3():
        try:
            async with contextlib.aclosing(edge_tts.Communicate(text, voice=current_voice).stream()) as chunks:
                async for chunk in chunks:
                    if chunk["type"] == "audio":
                        process.stdin.write(chunk["data"])
                        await process.stdin.drain()
        finally:
            process.stdin.close()

    sender = asyncio.create_task(send_mp3())
    try:
        while pcm := await process.stdout.read(8192):
            source.feed(pcm)
        await sender
        await process.wait()
    finally:
        source.finish()
        sender.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sender  # รอให้ปิดการเชื่อมต่อกับ Edge-TTS เรียบร้อย
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def speak_in_voice(
    vc: discord.VoiceClient, text: str, sink: FriendVoiceSink | None = None, interruptible: bool = False
):
    """แปลงข้อความเป็นเสียงพูด (โคลนเสียง F5-TTS ภาษาไทย หรือ Edge-TTS) แล้วเปิดในห้องเสียง

    interruptible=True: บอทยังฟังอยู่ตอนพูด และหยุดพูดทันทีเมื่อมีเพื่อนพูดแทรก
    """
    # ระหว่างที่โมเดลโคลนเสียงยังโหลดไม่เสร็จ หรือโปรไฟล์นี้ยังไม่มีเสียงต้นแบบ ใช้ Edge-TTS ไปก่อน บอทจะได้ไม่เงียบ
    ref_wav, ref_txt = get_active_ref_voice()
    use_clone = current_tts_mode == "clone" and _f5_tts is not None and ref_wav is not None
    tmp_path = None
    stream_task = None

    try:
        if use_clone and ref_wav is not None:
            tmp_file = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            tmp_path = tmp_file.name
            tmp_file.close()
            try:
                async with _f5_lock:
                    await asyncio.to_thread(_synthesize_clone_sync, text, tmp_path, ref_wav, ref_txt)
            except Exception as exc:
                print(f"[F5-TTS Error] fallback เป็น Edge-TTS: {exc}")
                use_clone = False

        if use_clone:
            speech = discord.FFmpegPCMAudio(tmp_path, executable=FFMPEG_PATH)
        else:
            speech = StreamingPCMSource()
            stream_task = asyncio.create_task(stream_edge_tts(text, speech))
            await speech.started.wait()
            if speech.finished:
                await stream_task  # ถ้าสร้างเสียงไม่สำเร็จ ให้ error ออกมาตรงนี้

        if not vc.is_connected():
            return

        if sink is not None:
            sink.paused = not interruptible
            sink.talk_over.clear()

        done_event = asyncio.Event()
        loop = asyncio.get_running_loop()

        def after_play(err):
            if err:
                print(f"[TTS Play Error] {err}")
            loop.call_soon_threadsafe(done_event.set)

        conn = getattr(vc, "_connection", None)
        dave = getattr(conn, "dave_session", None)
        print(
            f"[TTS:{'clone' if use_clone else 'edge'}] mode={getattr(conn, 'mode', None)} dave_ready={getattr(dave, 'ready', None)} text={text[:40]}"
        )
        vc.play(discord.PCMVolumeTransformer(speech, volume=1.5), after=after_play)
        while not done_event.is_set():
            try:
                await asyncio.wait_for(done_event.wait(), timeout=0.05)
            except asyncio.TimeoutError:
                if interruptible and sink is not None and sink.someone_talks_over():
                    print("[Voice] มีเพื่อนพูดแทรก หยุดพูด")
                    # ห้ามใช้ vc.stop() เพราะของ VoiceRecvClient จะหยุดฟังไปด้วย
                    vc.stop_playing()
                    await done_event.wait()
        if stream_task is not None and stream_task.done():
            await stream_task  # เสียงขาดกลางคัน ให้ error ออกมา ไม่เงียบหายไปเฉยๆ
    finally:
        if sink is not None:
            sink.paused = False
        if stream_task is not None:
            stream_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stream_task
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


async def voice_monitor_loop(guild_id: int, vc: voice_recv.VoiceRecvClient, sink: FriendVoiceSink, text_channel):
    """วนตรวจจับเมื่อเพื่อนพูดจบ แล้วส่งให้ Gemini คิดคำตอบและพูดกลับอย่างรวดเร็ว"""
    try:
        while vc.is_connected():
            await asyncio.sleep(0.05)
            if vc.is_playing():
                continue

            # ถ้าอยู่ในโหมด tts ให้ข้ามการฟังเสียงเพื่อนในห้อง (พูดเฉพาะที่เจ้าของพิมพ์)
            if voice_listen_mode.get(guild_id, "group") == "tts":
                sink.clear_buffers()
                continue

            utterances = sink.pop_ready_utterances()
            if not utterances:
                continue

            async with voice_locks[guild_id]:
                try:
                    t0 = time.perf_counter()
                    # ส่งเสียงของทุกคนที่พูดจบไปพร้อมกัน จะได้ไม่มีใครถูกข้าม
                    voices = [(name, pcm_to_wav_bytes(pcm)) for name, pcm in utterances]
                    voices = [(name, wav) for name, wav in voices if wav is not None]
                    if not voices:
                        continue
                    reply_text = await generate_voice_reply(guild_id, voices)
                    if reply_text:
                        ms = int((time.perf_counter() - t0) * 1000)
                        print(f"[Voice {ms}ms] ตอบ {', '.join(name for name, _ in voices)}: {reply_text}")
                        await speak_in_voice(vc, reply_text, sink, interruptible=True)
                except Exception as exc:
                    print(f"[Voice Error] {exc}")
    except asyncio.CancelledError:
        pass


@bot.event
async def on_ready():
    print(f"บอทเพื่อน AI (รองรับห้องเสียง) ออนไลน์แล้วในชื่อ: {bot.user} | TTS={current_tts_mode} | FFmpeg: {FFMPEG_PATH}")
    if current_tts_mode == "clone":
        asyncio.create_task(preload_f5())


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, (commands.NotOwner, commands.CheckFailure)):
        await ctx.send("คำสั่งนี้เฉพาะเจ้าของบอทหรือผู้ที่ได้รับสิทธิ์เท่านั้นที่สั่งได้ครับ")
        return
    if isinstance(error, commands.CommandNotFound):
        return
    raise error


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    if message.content.startswith("!"):
        await bot.process_commands(message)
        return

    # โหมด !mode tts: ถ้าเจ้าของหรือผู้ที่ได้รับสิทธิ์พิมพ์ในช่องที่เปิดไว้ บอทจะพูดตามข้อความนั้นในห้องเสียงทันที
    if (
        message.guild is not None
        and voice_listen_mode.get(message.guild.id) == "tts"
        and tts_text_channels.get(message.guild.id) == message.channel.id
    ):
        if await is_authorized_user(message.author):
            text_to_speak = message.clean_content.strip()
            vc = message.guild.voice_client
            if text_to_speak and vc is not None and vc.is_connected():
                sink = voice_sinks.get(message.guild.id)
                async with voice_locks[message.guild.id]:
                    await speak_in_voice(vc, text_to_speak, sink)
            return

    is_mentioned = bot.user is not None and bot.user in message.mentions
    is_reply_to_bot = (
        message.reference is not None
        and isinstance(message.reference.resolved, discord.Message)
        and bot.user is not None
        and message.reference.resolved.author.id == bot.user.id
    )
    is_auto_channel = message.channel.id in auto_chat_channels

    if not (is_mentioned or is_reply_to_bot or is_auto_channel):
        return

    cleaned_text = message.content
    if bot.user is not None:
        cleaned_text = (
            cleaned_text.replace(f"<@{bot.user.id}>", "")
            .replace(f"<@!{bot.user.id}>", "")
            .strip()
        )
    if not cleaned_text:
        cleaned_text = "ทักทายหน่อย"

    async with message.channel.typing():
        try:
            reply = await generate_text_reply(
                message.channel.id, message.author.display_name, cleaned_text
            )
        except Exception as exc:
            reply = f"เกิดข้อผิดพลาดตอนเชื่อมต่อ AI ครับ: {exc}"

    for i in range(0, len(reply), 1900):
        await message.reply(reply[i : i + 1900], mention_author=False)


@bot.command(name="join")
@is_authorized_cmd()
async def join_voice(ctx: commands.Context):
    """เรียกบอทเข้าห้องเสียง Voice Channel ที่คุณอยู่"""
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("กรุณาเข้าห้องเสียง (Voice Channel) ก่อนแล้วค่อยพิมพ์ `!join` ครับ")
        return

    channel = ctx.author.voice.channel
    guild_id = ctx.guild.id

    if ctx.voice_client is not None:
        await ctx.voice_client.disconnect(force=True)

    vc: voice_recv.VoiceRecvClient = await channel.connect(cls=voice_recv.VoiceRecvClient)
    sink = FriendVoiceSink(vc)
    vc.listen(sink)

    # รอให้การจับมือเข้ารหัส DAVE E2EE พร้อม (สูงสุด 3 วินาที)
    conn = getattr(vc, "_connection", None)
    for _ in range(30):
        dave = getattr(conn, "dave_session", None)
        if dave is not None and getattr(dave, "ready", False):
            break
        await asyncio.sleep(0.1)

    voice_sinks[guild_id] = sink
    if guild_id in voice_tasks:
        voice_tasks[guild_id].cancel()
    voice_tasks[guild_id] = asyncio.create_task(
        voice_monitor_loop(guild_id, vc, sink, ctx.channel)
    )

    await ctx.send(f"เข้าห้องเสียง **{channel.name}** แล้วครับ! เพื่อนๆ พูดคุยได้เลย")
    async with voice_locks[guild_id]:
        await speak_in_voice(vc, "หวัดดีครับ เข้ามาอยู่เป็นเพื่อนคุยแล้วนะ มีอะไรคุยกันได้เลย", sink)
        sink.clear_buffers()


@bot.command(name="leave")
@is_authorized_cmd()
async def leave_voice(ctx: commands.Context):
    """สั่งบอทออกจากห้องเสียง"""
    guild_id = ctx.guild.id
    if guild_id in voice_tasks:
        voice_tasks.pop(guild_id).cancel()
    if guild_id in voice_sinks:
        voice_sinks.pop(guild_id).cleanup()

    if ctx.voice_client is not None:
        await ctx.voice_client.disconnect(force=True)
        await ctx.send("ออกจากห้องเสียงเรียบร้อยครับ")
    else:
        await ctx.send("ตอนนี้บอทยังไม่ได้อยู่ในห้องเสียงครับ")


@bot.command(name="say")
@is_authorized_cmd()
async def say_voice(ctx: commands.Context, *, text: str):
    """สั่งให้บอทพูดข้อความที่ต้องการในห้องเสียงทันที"""
    vc = ctx.voice_client
    if vc is None or not vc.is_connected():
        await ctx.send("บอทยังไม่ได้เข้าห้องเสียงครับ พิมพ์ `!join` ก่อนนะ")
        return

    sink = voice_sinks.get(ctx.guild.id)
    async with voice_locks[ctx.guild.id]:
        await speak_in_voice(vc, text, sink)


@bot.command(name="speed")
@is_authorized_cmd()
async def set_voice_speed(ctx: commands.Context, speed: float = 1.0):
    """ปรับความเร็วเสียงพูดโคลน (เช่น !speed 1.0 หรือ !speed 1.25)"""
    global current_tts_speed
    speed = max(0.7, min(speed, 1.8))
    current_tts_speed = speed
    await ctx.send(f"ปรับความเร็วเสียงพูดเป็น **{speed}x** แล้วครับ!")


@bot.command(name="voice")
@is_authorized_cmd()
async def change_voice(ctx: commands.Context, gender: str = ""):
    """เปลี่ยนเสียงพูด: !voice clone (เสียงโคลนของโปรไฟล์นี้), !voice ชาย หรือ !voice หญิง"""
    global current_voice, current_tts_mode
    g = gender.lower().strip()
    if g in ("clone", "โคลน", "ผม", "ฉัน", "me"):
        ref_wav, _ = get_active_ref_voice()
        if ref_wav is None:
            await ctx.send(f"โปรไฟล์ `{current_profile or 'default'}` ยังไม่มีไฟล์เสียงต้นแบบครับ")
            return
        current_tts_mode = "clone"
        if _f5_tts is None:
            asyncio.create_task(preload_f5())
            await ctx.send("กำลังโหลด **เสียงโคลน (F5-TTS ภาษาไทย)** ครับ ระหว่างนี้ใช้เสียงเดิมไปก่อน พร้อมแล้วจะสลับให้เอง")
            return
        await ctx.send("เปลี่ยนเป็น **เสียงโคลน (F5-TTS ภาษาไทย)** แล้วครับ!")
    elif g in ("หญิง", "female", "f"):
        current_tts_mode = "edge"
        current_voice = "th-TH-PremwadeeNeural"
        await ctx.send("เปลี่ยนเป็นเสียงผู้หญิงภาษาไทย (`Edge-TTS`) แล้วครับ")
    elif g in ("ชาย", "male", "m"):
        current_tts_mode = "edge"
        current_voice = "th-TH-NiwatNeural"
        await ctx.send("เปลี่ยนเป็นเสียงผู้ชายภาษาไทย (`Edge-TTS`) แล้วครับ")
    else:
        await ctx.send(
            f"โหมดเสียงปัจจุบัน: `{current_tts_mode}` (ความเร็ว `{current_tts_speed}x`) — ใช้ `!voice clone`, `!voice ชาย` หรือ `!voice หญิง` ครับ"
        )


@bot.command(name="auto")
@is_authorized_cmd()
async def toggle_auto(ctx: commands.Context):
    """เปิด/ปิดโหมดคุยแชทข้อความอัตโนมัติในห้องนี้โดยไม่ต้องแท็กบอท"""
    channel_id = ctx.channel.id
    if channel_id in auto_chat_channels:
        auto_chat_channels.remove(channel_id)
        await ctx.send("ปิดโหมดคุยอัตโนมัติในห้องนี้แล้วครับ")
    else:
        auto_chat_channels.add(channel_id)
        await ctx.send("เปิดโหมดคุยอัตโนมัติในห้องนี้แล้วครับ พิมพ์คุยได้เลยไม่ต้องแท็ก")


@bot.command(name="persona")
@is_authorized_cmd()
async def set_persona(ctx: commands.Context, *, instruction: str):
    """เปลี่ยนบุคลิกหรือสั่งบทบาทให้บอท"""
    global current_persona
    current_persona = instruction
    await ctx.send(f"อัปเดตบุคลิกบอทเรียบร้อยครับ:\n> {instruction}")


@bot.command(name="profile")
@is_authorized_cmd()
async def manage_profile(ctx: commands.Context, action_or_name: str = "", new_name: str = ""):
    """สลับหรือสร้างโปรไฟล์ตัวตนของบอท: !profile, !profile master, !profile pete, !profile add <ชื่อ>"""
    global current_profile, current_persona, current_wake_words
    profiles = list_profiles()

    if not action_or_name:
        plist = ", ".join(f"`{p}`" for p in profiles) if profiles else "(ยังไม่มี)"
        ref_wav, _ = get_active_ref_voice()
        voice_status = "มีเสียงโคลนแล้ว" if ref_wav else "ยังไม่มีเสียงโคลน (ใช้ Edge-TTS แทน)"
        await ctx.send(
            f"โปรไฟล์ปัจจุบัน: **`{current_profile or 'default'}`** ({voice_status})\n"
            f"โปรไฟล์ทั้งหมด: {plist}\n"
            f"สลับโปรไฟล์: `!profile <ชื่อ>` | เพิ่มโปรไฟล์ใหม่: `!profile add <ชื่อ>`"
        )
        return

    if action_or_name.lower() == "add":
        name = new_name.strip().lower()
        if not name or not name.isalnum():
            await ctx.send("กรุณาตั้งชื่อโปรไฟล์เป็นตัวอักษร/ตัวเลขติดกัน เช่น `!profile add pete` ครับ")
            return
        pdir = os.path.join(PROFILES_DIR, name)
        os.makedirs(pdir, exist_ok=True)
        p_file, _, _, w_file = get_profile_paths(name)
        if not os.path.exists(p_file):
            with open(p_file, "w", encoding="utf-8") as f:
                f.write(
                    f"[บุคลิกหลัก]\nคุณคือตัวแทนของ '{name}' ในห้องเสียง Discord พูดจาเป็นกันเอง ภาษาไทยธรรมชาติ 1-2 ประโยค\n"
                )
        if not os.path.exists(w_file):
            with open(w_file, "w", encoding="utf-8") as f:
                f.write(f"{name}, บอท{name}\n")
        await ctx.send(f"สร้างโปรไฟล์ **`{name}`** เรียบร้อยแล้วครับ! พิมพ์ `!profile {name}` เพื่อสลับไปใช้งานได้เลย")
        return

    target = action_or_name.strip().lower()
    if target not in profiles:
        plist = ", ".join(f"`{p}`" for p in profiles)
        await ctx.send(f"ไม่พบโปรไฟล์ `{target}` ครับ โปรไฟล์ที่มีตอนนี้: {plist}")
        return

    current_profile = target
    current_persona = load_persona_from_file(current_profile)
    current_wake_words = load_wake_words(current_profile)
    if ctx.guild:
        channel_histories[ctx.guild.id].clear()
    ref_wav, _ = get_active_ref_voice()
    voice_note = "ใช้เสียงโคลนของโปรไฟล์นี้" if ref_wav else "โปรไฟล์นี้ยังไม่มีเสียงโคลน (ใช้เสียง Edge-TTS แทนชั่วคราว)"
    await ctx.send(
        f"สลับร่างเป็นโปรไฟล์ **`{current_profile}`** เรียบร้อยครับ! ({voice_note})\n"
        f"ชื่อเรียก: `{current_wake_words}`"
    )


@bot.command(name="teach")
@is_authorized_cmd()
async def teach_style(ctx: commands.Context, *, pair: str):
    """เทรนสไตล์การตอบเพิ่มถาวรให้โปรไฟล์ปัจจุบัน: !teach สิ่งที่เพื่อนพูด | คำตอบสไตล์คนนั้น"""
    global current_persona
    if "|" not in pair:
        await ctx.send("รูปแบบคำสั่ง: `!teach สิ่งที่เพื่อนพูด | คำตอบสไตล์คุณ` ครับ (คั่นด้วยเครื่องหมาย `|`)")
        return
    friend_line, reply_line = [part.strip() for part in pair.split("|", 1)]
    if not friend_line or not reply_line:
        await ctx.send("กรุณาใส่ทั้งฝั่งเพื่อนพูดและคำตอบสไตล์คุณครับ")
        return

    target_file = get_profile_paths(current_profile)[0] if current_profile else PERSONA_FILE
    entry = f"\nเพื่อน: {friend_line}\nตอบ: {reply_line}\n"
    with open(target_file, "a", encoding="utf-8") as f:
        f.write(entry)
    current_persona = load_persona_from_file(current_profile or None)
    await ctx.send(f"จำสไตล์นี้ลงโปรไฟล์ `{current_profile or 'default'}` แล้วครับ!\n> เพื่อน: {friend_line}\n> ตอบ: {reply_line}")


@bot.command(name="learn")
@is_authorized_cmd()
async def learn_from_channel(ctx: commands.Context, member: discord.Member | None = None, limit: int = 150):
    """ดึงประวัติแชทของเจ้าของ (หรือเพื่อนที่แท็ก เช่น !learn @พี) มาวิเคราะห์สไตล์แล้วบันทึกลงโปรไฟล์ปัจจุบัน"""
    global current_persona
    if ai_client is None:
        await ctx.send("ยังไม่ได้ตั้งค่า GEMINI_API_KEY ครับ")
        return

    target_user = member or (ctx.message.mentions[0] if ctx.message.mentions else ctx.author)
    limit = max(20, min(limit, 500))
    status_msg = await ctx.send(
        f"กำลังอ่านประวัติแชทล่าสุด {limit} ข้อความของ **{target_user.display_name}** เพื่อเทรนโปรไฟล์ `{current_profile or 'default'}` ครับ..."
    )

    target_id = target_user.id
    messages = [m async for m in ctx.channel.history(limit=limit, oldest_first=True)]

    samples: list[str] = []
    match_count = 0
    for idx, msg in enumerate(messages):
        if msg.author.bot or msg.content.startswith("!"):
            continue
        text = msg.content.strip()
        if not text:
            continue
        if msg.author.id == target_id:
            match_count += 1
            if idx > 0:
                prev = messages[idx - 1]
                if not prev.author.bot and prev.author.id != target_id and prev.content.strip():
                    samples.append(f"เพื่อน ({prev.author.display_name}): {prev.content.strip()}")
            samples.append(f"{target_user.display_name}: {text}")

    if match_count < 3:
        await status_msg.edit(content=f"เจอข้อความของ **{target_user.display_name}** ในห้องนี้น้อยเกินไปครับ ลองไปพิมพ์ `!learn` ในห้องที่คุยบ่อยๆ ดูนะ")
        return

    sample_block = "\n".join(samples[-120:])
    analyze_prompt = (
        f"ด้านล่างนี้คือประวัติแชทจริงของ '{target_user.display_name}' ที่คุยกับเพื่อนใน Discord\n"
        f"จงวิเคราะห์สไตล์การพูด คำติดปาก น้ำเสียง จังหวะการพูด และอารมณ์ขันของ '{target_user.display_name}' "
        f"แล้วเขียนเป็นไฟล์ System Prompt ภาษาไทยสำหรับบอทโปรไฟล์ '{current_profile or target_user.display_name}' ที่จะสวมบทบาทคุยแทนในห้องเสียง Discord\n\n"
        "โครงสร้างที่ต้องส่งกลับมา (ภาษาไทยทั้งหมด):\n"
        "[บุคลิกหลัก]\n"
        "(สรุปนิสัยและวิธีพูด ห้ามพูดว่าตัวเองเป็น AI ตอบสั้นกระชับ 1-2 ประโยคเหมาะกับพูดในไมค์ ห้ามใส่มาร์กดาวน์ อีโมจิ ลิงก์ รหัสห้อง หรือคำพิมพ์ผิดภาษาอังกฤษเช่น fuk/Qr/kfkdsjff)\n\n"
        "[สไตล์การพูดและคำติดปาก]\n"
        "(ลิสต์คำติดปากภาษาไทยและน้ำเสียงที่ใช้พูดจริง ห้ามใส่คำสบถภาษาอังกฤษหรือแป้นพิมพ์มั่ว)\n\n"
        "[ตัวอย่างบทสนทนา (Few-Shot เทรนสไตล์)]\n"
        "(สร้างตัวอย่าง 6-8 คู่ ในรูปแบบ เพื่อน: ... / ตอบ: ... เป็นภาษาไทยพูดธรรมชาติสำหรับออกเสียงในไมค์)\n\n"
        f"ประวัติแชทจริง:\n{sample_block}"
    )

    try:
        resp = await ai_client.aio.models.generate_content(
            model=GEMINI_LEARN_MODEL,
            contents=analyze_prompt,
            config=types.GenerateContentConfig(temperature=0.6),
        )
        learned = (resp.text or "").strip()
        if not learned:
            await status_msg.edit(content="วิเคราะห์ไม่สำเร็จครับ ลองใหม่อีกครั้งนะ")
            return

        target_file = get_profile_paths(current_profile)[0] if current_profile else PERSONA_FILE
        with open(target_file, "w", encoding="utf-8") as f:
            f.write(learned + "\n")
        current_persona = learned
        await status_msg.edit(
            content=f"เรียนรู้สไตล์จากข้อความของ **{target_user.display_name}** ({match_count} ข้อความ) ลงโปรไฟล์ `{current_profile or 'default'}` เรียบร้อยแล้วครับ!"
        )
    except Exception as exc:
        await status_msg.edit(content=f"เกิดข้อผิดพลาดตอนวิเคราะห์แชทครับ: {exc}")


@bot.command(name="reload")
@is_authorized_cmd()
async def reload_persona(ctx: commands.Context):
    """โหลดโปรไฟล์ปัจจุบันใหม่โดยไม่ต้องรีสตาร์ทบอท"""
    global current_persona, current_wake_words
    current_persona = load_persona_from_file(current_profile or None)
    if current_profile:
        current_wake_words = load_wake_words(current_profile)
    await ctx.send(f"โหลดโปรไฟล์ `{current_profile or 'default'}` ใหม่เรียบร้อยแล้วครับ!")


@bot.command(name="mode")
@is_authorized_cmd()
async def set_voice_mode(ctx: commands.Context, mode: str = ""):
    """สลับโหมดห้องเสียง: !mode group (ร่วมวงคุย), !mode wake (ตอบตอนเรียกชื่อ), !mode tts (พูดเฉพาะที่เจ้าของพิมพ์)"""
    m = mode.lower().strip()
    if m in ("tts", "type", "พิมพ์", "say"):
        voice_listen_mode[ctx.guild.id] = "tts"
        tts_text_channels[ctx.guild.id] = ctx.channel.id
        sink = voice_sinks.get(ctx.guild.id)
        if sink:
            sink.clear_buffers()
        await ctx.send(
            "เปลี่ยนเป็น **โหมดพิมพ์ให้พูด (`tts`)** แล้วครับ! — "
            "บอทจะไม่ฟัง/ไม่ตอบเพื่อนเอง แต่จะพูดด้วยเสียงของคุณตามทุกข้อความที่คุณพิมพ์ในห้องแชทนี้ทันที (พิมพ์ `!mode group` เพื่อกลับโหมด AI)"
        )
    elif m in ("wake", "เรียก"):
        voice_listen_mode[ctx.guild.id] = "wake"
        await ctx.send("เปลี่ยนเป็น **โหมดเรียกชื่อ (`wake`)** แล้วครับ — เรียก **มาสเตอร์บอท** หรือ **บอทมาสเตอร์** เพื่อคุยได้เลย!")
    elif m in ("group", "all", "กลุ่ม"):
        voice_listen_mode[ctx.guild.id] = "group"
        await ctx.send("เปลี่ยนเป็น **โหมดคุยเป็นกลุ่ม (`group`)** แล้วครับ — บอทจะร่วมวงคุยอัตโนมัติและข้ามตอนเพื่อนคุยกันเอง")
    else:
        cur = voice_listen_mode.get(ctx.guild.id, "group")
        await ctx.send(
            f"โหมดปัจจุบันคือ `{cur}` — พิมพ์ `!mode tts` (พูดตามที่คุณพิมพ์), `!mode wake` (ตอบตอนเรียกชื่อ) หรือ `!mode group` (ร่วมวงคุยอัตโนมัติ)"
        )


@bot.command(name="focus")
@is_authorized_cmd()
async def set_voice_focus(ctx: commands.Context, target: str = ""):
    """ล็อกให้บอทฟังเฉพาะคนที่แท็ก (!focus @เพื่อน) หรือยกเลิก (!focus off)"""
    if target.lower() in ("off", "all", "ยกเลิก", "ทุกคน"):
        voice_focus_user[ctx.guild.id] = None
        await ctx.send("ยกเลิกการล็อกเสียงแล้วครับ ตอนนี้บอทฟังทุกคนในห้องเสียง")
        return

    if ctx.message.mentions:
        member = ctx.message.mentions[0]
        voice_focus_user[ctx.guild.id] = member.id
        await ctx.send(f"ล็อกให้บอทฟังเสียงเฉพาะ **{member.display_name}** แล้วครับ (พิมพ์ `!focus off` เพื่อกลับไปฟังทุกคน)")
    else:
        await ctx.send("ใช้คำสั่ง `!focus @ชื่อเพื่อน` เพื่อล็อกให้ฟังเฉพาะคนนั้น หรือ `!focus off` เพื่อฟังทุกคนครับ")


@bot.command(name="reset")
@is_authorized_cmd()
async def reset_history(ctx: commands.Context):
    """ล้างความจำการคุยในห้องและเซิร์ฟเวอร์นี้"""
    channel_histories[ctx.channel.id].clear()
    if ctx.guild:
        channel_histories[ctx.guild.id].clear()
    await ctx.send("ล้างความจำการคุยเรียบร้อยครับ เริ่มคุยใหม่ได้เลย!")


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("กรุณาใส่ DISCORD_TOKEN ในไฟล์ .env ก่อนรันบอท")
    logging.getLogger("discord.ext.voice_recv.reader").setLevel(logging.WARNING)
    logging.getLogger("discord.ext.voice_recv.gateway").setLevel(logging.WARNING)
    logging.getLogger("discord.voice_state").setLevel(logging.DEBUG)
    bot.run(DISCORD_TOKEN)
