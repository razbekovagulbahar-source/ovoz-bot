# Ovoz Bot — bepul matn → ovoz Telegram boti

`@qiyas_ovoz_bot` va shunga o'xshash botlar uchun tayyor kod.
Matn yuborasiz — bot uni o'zbek tilida ovozga aylantirib qaytaradi.

- **Bepul**: Microsoft Edge TTS, API kalit yoki to'lov kerak emas.
- **O'zbek ovozlari**: `uz-UZ-SardorNeural` (erkak), `uz-UZ-MadinaNeural` (ayol).
- **Serverda ishlaydi**: bot webhook rejimida, 24/7 (kompyuteringiz o'chiq bo'lsa ham).

---

## 1. Token olish

1. Telegramda [@BotFather](https://t.me/BotFather) ga o'ting.
2. `/mybots` → botni tanlang → **API Token**, yoki yangi bot uchun `/newbot`.
3. Tokenni nusxalang (`123456789:AA...`).

## 2. Serverni tanlash

| Xizmat | Bepul tarif | Qiyinchilik |
|---|---|---|
| **Render** | bor (15 daqiqa harakatsizlikdan keyin uxlaydi) | eng oson |
| **Railway** | $5 kredit / oy (domen yaratish shart) | oson |
| **Fly.io / Koyeb** | cheklangan bepul | o'rtacha |
| **VPS** | yo'q | qo'lda |

## 3. Render'ga qo'yish (tavsiya)

1. Loyihani GitHub'ga yuklang (`.env` faylni **hech qachon** yuklamang).
2. Render → **New → Web Service** → reponi tanlang → Runtime: **Docker**.
3. **Environment** bo'limiga qo'shing:
   - `BOT_TOKEN` = tokeningiz
4. Deploy. Render o'z domenini beradi (`RENDER_EXTERNAL_URL`) — bot webhookni o'zi o'rnatadi.
5. Brauzerda `https://<nom>.onrender.com` ni oching — `{"ok":true,"bot":"@qiyas_ovoz_bot","mode":"webhook"}`
   ko'rinsa, bot ishlayapti. Endi Telegramda botga matn yozib ko'ring.

> Render'ning bepul tarifi 15 daqiqa harakatsizlikdan keyin uxlaydi. Saytga kirish botni
> qayta uyg'otadi. Doim uyg'oq turishi kerak bo'lsa — pullik tarif yoki boshqa xizmat.

## 4. Railway'ga qo'yish

1. railway.app → **New Project → Deploy from GitHub repo** (Dockerfile o'zi topiladi).
2. **Variables** → `BOT_TOKEN`.
3. **Settings → Networking → Generate Domain** — webhook uchun shart.
4. Deploy.

## 5. VPS / Docker

```bash
docker build -t ovoz-bot .
docker run -d --name ovoz-bot \
  -e BOT_TOKEN=... \
  -e WEBHOOK_URL=https://domeningiz.uz \
  -p 8080:8080 --restart unless-stopped ovoz-bot
```

Oldida HTTPS (Nginx + Let's Encrypt, Caddy) bo'lishi shart — Telegram faqat HTTPS manzilga
update yuboradi.

---

## Sozlamalar (muhit o'zgaruvchilari)

| Nomi | Majburiy | Izoh |
|---|---|---|
| `BOT_TOKEN` | ✅ | @BotFather bergan token |
| `WEBHOOK_URL` | ⚠️ | Tashqi HTTPS manzil. Render/Railway'da avtomatik topiladi |
| `PORT` | — | Standart `8080`, hosting o'zi beradi |
| `HOST` | — | Standart `0.0.0.0` |
| `WEBHOOK_SECRET` | — | Ixtiyoriy maxfiy kalit (`secret_token`) |
| `WEBHOOK_PATH` | — | Standart `/webhook` |

Tokenni chatga, kodga yoki GitHub'ga yozmang — faqat hosting panelidagi
**Variables / Secrets** bo'limiga kiriting.

## Buyruqlar

| Buyruq | Vazifasi |
|---|---|
| `/start` | Boshlash va qisqa yo'riqnoma |
| `/ovoz` | Ovozni tanlash (erkak / ayol) |
| `/yordam` | To'liq yordam |

Matn chegarasi: **3000 belgi**. Undan uzun matnni bo'lib yuboring.

---

## "Bot javob bermaydi" bo'lsa

1. **Loglarni ko'ring.** `Webhook o'rnatildi: https://...` va `Server 0.0.0.0:PORT da tinglayapti`
   yozuvlari bo'lishi kerak.
2. **Manzil topilmadi** degan xato — `WEBHOOK_URL` yo'q. Render'da avtomatik bo'ladi;
   Railway'da *Generate Domain* qiling.
3. **`401 Unauthorized`** — `BOT_TOKEN` noto'g'ri yoki eski (revoke qilingan). Yangilang.
4. **`404 Not Found`** brauzerda — servis hali deploy bo'lmagan yoki noto'g'ri port.
5. **`409 Conflict`** — bir vaqtda **ikki nusxa** ishlayapti (masalan eski deploy + yangi).
   Ortiqchasini to'xtating. Polling umuman o'chirilgan, shuning uchun boshqa sabab yo'q.
6. **Ovoz o'rniga xato matni** — Microsoft TTS xizmatiga ulanish uzildi; qayta yuboring.

## Fayllar

```
bot.py            — botning to'liq kodi (faqat webhook rejimi)
requirements.txt  — kerakli paketlar
.env.example      — sozlamalar namunasi
Dockerfile        — serverga qo'yish uchun
.dockerignore     — maxfiy fayllar obrazga tushmasin
render.yaml       — Render uchun tayyor sozlama
railway.json      — Railway uchun tayyor sozlama
Procfile          — buildpack ishlatadigan hostlar uchun
tmp_audio/        — vaqtinchalik ovoz fayllari (avtomatik tozalanadi)
```
