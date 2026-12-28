# Discord Voice AI Friend Bot (คุยเสียงภาษาไทย)

บอทเพื่อน AI ที่เข้าห้องเสียง (Voice Channel) ใน Discord เพื่อฟังเสียงเพื่อน คิดคำตอบด้วย Gemini 3.5 Flash Lite (ฟรีเริ่มต้นจาก Google AI Studio) และพูดตอบเป็นเสียงภาษาไทยธรรมชาติด้วย Edge-TTS (ฟรี)

## สิ่งที่ต้องมีก่อนรัน
1. **Python 3.10+** และ **FFmpeg** (สำหรับเล่นเสียงใน Discord)
2. **Discord Bot Token** จาก [Discord Developer Portal](https://discord.com/developers/applications)
   - เปิด **Message Content Intent** ในหน้า Bot
   - เชิญบอทเข้าเซิร์ฟเวอร์พร้อมสิทธิ์ `Connect`, `Speak`, `Send Messages`, `Read Message History`
3. **Gemini API Key (ฟรี)** จาก [Google AI Studio](https://aistudio.google.com/apikey)

## วิธีติดตั้งและรัน
```powershell
pip install -r requirements.txt
Copy-Item .env.example .env
# เปิดไฟล์ .env แล้วใส่ DISCORD_TOKEN และ GEMINI_API_KEY
py bot.py
```

## คำสั่งใน Discord
- `!join` — เรียกบอทเข้าห้องเสียงที่คุณอยู่และเริ่มฟัง-คุยทันที
- `!leave` — สั่งบอทออกจากห้องเสียง
- `!say <ข้อความ>` — สั่งให้บอทพูดข้อความนั้นในห้องเสียงทันที
- `!voice ชาย` หรือ `!voice หญิง` — เปลี่ยนเสียงพูดภาษาไทย
- `!persona <คำสั่งบุคลิก>` — ตั้งบุคลิกให้เหมือนคุณ (เช่น `!persona เป็นตัวแทนฉัน คุยกันเอง กวนนิดๆ บอกเพื่อนว่าฉันไปอาบน้ำแป๊บเดียว`)
- `!auto` — เปิด/ปิดโหมดคุยอัตโนมัติในห้องแชทข้อความ
- `!reset` — ล้างความจำการคุย
