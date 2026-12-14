# Orange Carrier Telegram Bot (বাংলা গাইড)

এই বটটি Orange Carrier (`www.orangecarrier.com`) থেকে আসা কল রেকর্ড (CDR) এবং `/live/calls`-এর সম্পূর্ণ কলের ভয়েস রেকর্ডিং সংগ্রহ করে অফলাইন **`faster-whisper`** দিয়ে লাইভ ইংরেজি টেক্সটে রূপান্তর/অনুবাদ করে সরাসরি আপনার Telegram গ্রুপে (`CHAT_ID`) পাঠায় (পাশাপাশি কোনো OTP কোড থাকলে তাও আলাদাভাবে বের করে দেয়)।

কোনো আলাদা কাস্টম IVR সার্ভার বা কিপ্যাড (DTMF) চাপার প্রয়োজন নেই—Orange Carrier-এর নিজস্ব IVR কল থেকেই সম্পূর্ণ রেকর্ডিং নেওয়া হয়।

---

## ১. পুরো সিস্টেম কীভাবে কাজ করে

1. **CDR পোলিং (`poll_loop`)**: প্রতি `POLL_INTERVAL_SECONDS` পরপর UTC `গতকাল–আজ` (অথবা `.env`-এ দেওয়া `CDR_START_DATE` ও `CDR_END_DATE`) রেঞ্জের ডেটা `/CDR/getTermination` থেকে সংগ্রহ করে নতুন রেকর্ড গ্রুপে পাঠায়।
2. **লাইভ কল অডিও → ভয়েস-টু-টেক্সট অনুবাদ ও OTP এক্সট্রাকশন (`live_calls_loop`)**:
   - `/live/calls`-এর Socket.IO স্ট্রিমে যুক্ত থেকে আসা-যাওয়া সব লাইভ কল ট্র্যাক করে।
   - নতুন কল রিসিভ হওয়া মাত্রই Telegram গ্রুপে বার্তা পাঠায়: `Incoming call received on <number>. Recording voice to translate...`
   - কল শেষ হওয়া মাত্র `/live/calls/sound-file?did=...&uuid=...` থেকে পূর্ণ WAV রেকর্ডিং ডাউনলোড করে।
   - সম্পূর্ণ ফ্রি ও অফলাইন লোকাল **`faster-whisper`** (`CPU/int8`, `task="translate"`, ডিফল্ট `base` মডেল) দিয়ে কলের কথা ইংরেজি টেক্সটে রূপান্তর/অনুবাদ করে, কোনো ৪–৮ ডিজিটের OTP থাকলে তা শনাক্ত করে এবং অডিও ফাইলসহ `Number`, `OTP` (থাকলে) এবং পূর্ণ **`Text`** সরাসরি `CHAT_ID` গ্রুপে পাঠায়।
   - কখনো প্রথমবার Whisper মডেল লোড বা প্রসেস করতে ২৫ সেকেন্ডের বেশি লাগলে, বা ট্রান্সক্রিপ্ট ক্যাপশনের সীমা (১০২৪ অক্ষর) ছাড়িয়ে গেলে, বট অডিও পাঠানোর পরপরই ওই অডিওর রিপ্লাই হিসেবে পূর্ণ অনুবাদকৃত টেক্সট পাঠিয়ে দেয়।
3. **ডুপ্লিকেট প্রতিরোধ (`seen_records.json`)**:
   - প্রতিটি CDR সারি ও কল UUID কেবল Telegram API থেকে `"ok": true` পাওয়ার পরই অ্যাটমিকভাবে `seen_records.json`-এ সংরক্ষণ করা হয়।

---

## ২. Telegram কমান্ডসমূহ

### `/start`
- **কাজ**: বট চালু আছে কি না তা যাচাই করা।
- **আচরণ**: বটের প্রাইভেট ইনবক্সে `/start` দিলে ইনবক্সে রিপ্লাই যাওয়ার পাশাপাশি সাথে সাথেই কনফিগার করা `CHAT_ID` গ্রুপেও স্ট্যাটাস মেসেজ (`Orange Carrier notification bot is running.`) যায়। গ্রুপের ভেতর `/start` দিলে ডুপ্লিকেট না হয়ে একবারই গ্রুপে রিপ্লাই আসে।

---

## ৩. সেটআপ ও চালু করার নিয়ম (Windows PowerShell)

১. প্রজেক্ট ফোল্ডারে যান এবং ভার্চুয়াল এনভায়রনমেন্ট তৈরি করুন:

```powershell
cd orange-carrier-telegram-bot
python -m venv .venv
```

২. প্রয়োজনীয় প্যাকেজ ইনস্টল করুন:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

৩. `.env.example` কপি করে `.env` তৈরি করুন এবং মানগুলো বসান:

- **আবশ্যিক ভেরিয়েবল**:
  - `BOT_TOKEN`: `@BotFather` থেকে পাওয়া আপনার Telegram বট টোকেন
  - `CHAT_ID`: টার্গেট Telegram গ্রুপ বা চ্যাট ID (যেমন `-1001234567890`)
  - `ORANGE_COOKIE`: ব্রাউজার থেকে নেওয়া `www.orangecarrier.com`-এর সেশন কুকি হেডার (যেমন `orange-carrier-session=...`)
- **ঐচ্ছিক ভেরিয়েবল**:
  - `CDR_URL`: ডিফল্ট `https://www.orangecarrier.com/CDR/getTermination`
  - `POLL_INTERVAL_SECONDS`: পোলিং ইন্টারভ্যাল সেকেন্ডে (ডিফল্ট `30`)
  - `CDR_START_DATE` / `CDR_END_DATE`: নির্দিষ্ট তারিখ (`YYYY-MM-DD`) দিতে চাইলে; ফাঁকা থাকলে প্রতি পোলে UTC `গতকাল..আজ` ব্যবহার হয়
  - `LIVE_CALLS_ENABLED`: ডিফল্ট `true` (`/live/calls` অডিও + ভয়েস-টু-টেক্সট চালু রাখে; বন্ধ করতে `false`)
  - `WHISPER_MODEL`: ডিফল্ট `base` (`tiny`, `base`, `small` ইত্যাদি ব্যবহার করা যায়)

৪. সিনট্যাক্স যাচাই ও বট চালু করুন:

```powershell
.\.venv\Scripts\python.exe -m py_compile bot.py
.\.venv\Scripts\python.exe -u bot.py
```

---

## ৪. সমস্যা সমাধান (Troubleshooting)

- **সেশন এক্সপায়ার্ড (`HTTP 401/403/302`)**: Orange Carrier সেশন কুকি সাধারণত প্রায় ২ ঘণ্টা পর মেয়াদোত্তীর্ণ হয়। এমন হলে ব্রাউজারে আবার লগইন করে নতুন `ORANGE_COOKIE` `.env`-এ আপডেট করে বট রিস্টার্ট করুন।
- **আগের কোনো IVR+ ফ্লো প্যানেলে চালু থাকলে**: Orange Carrier প্যানেলের [`https://www.orangecarrier.com/services/ivr-plus`](https://www.orangecarrier.com/services/ivr-plus) পেজে গিয়ে অপ্রয়োজনীয় IVR+ ফ্লো মুছে দিন বা নম্বরগুলো থেকে আন-অ্যাসাইন করুন, যাতে প্যানেল নিজে থেকে কোনো DTMF চাপতে গিয়ে কল কেটে না দেয়।
