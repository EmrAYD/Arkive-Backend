# Arkive Backend: ayrıntılı belge

Kısa tanıtım ve kurulum için [README](../README.md).

Arkive Android uygulamasının sunucusu. Kullanıcıların klasörlerini, dosyalarını, çöp kutusunu, planlarını ve yapay zeka
özetlerini yönetir; dosyaların içinde arama yapar.

| Katman | Kullanılan |
|---|---|
| API | Python 3.14, FastAPI, Uvicorn |
| Veritabanı | PostgreSQL 18, SQLAlchemy 2, Alembic |
| İçerik araması | PostgreSQL tam metin araması (`tsvector` + GIN dizini) |
| Görsel arama | EmbeddingGemma 2 (backend içinde, işlemcide) + pgvector (`vector(768)` + HNSW dizini) |
| Dosya depolama | RustFS (S3 uyumlu) |
| Kimlik doğrulama | Firebase Authentication (ID token) |
| Bulut özetleme | Kendi bilgisayarımızda çalışan model: llama.cpp `llama-server` + Gemma 4 26B A4B |
| Ses özetleme | Whisper large-v3-turbo (`faster-whisper`, işlemcide) sesi yazıya çevirir, metni özet modeli özetler |

Dosyalar backend'den geçmez: uygulama dosyayı imzalı adresle doğrudan RustFS'e yükler ve oradan indirir. Backend yalnızca
kuralları denetler ve kayıtları tutar.

## İçindekiler

- [Gereksinimler](#gereksinimler)
- [Kurulum](#kurulum)
- [Ayarlar (.env)](#ayarlar-env)
- [Uygulamadan bağlanma](#uygulamadan-bağlanma)
- [Bulut yapay zeka özeti](#bulut-yapay-zeka-özeti)
- [Ses özetleme](#ses-özetleme)
- [Planlar ve sınırlar](#planlar-ve-sınırlar)
- [Dosya yükleme](#dosya-yükleme)
- [Klasörler](#klasörler)
- [Çöp kutusu](#çöp-kutusu)
- [Arama](#arama)
- [Görsel arama](#görsel-arama)
- [Asistan (sohbet)](#asistan-sohbet)
- [API uçları](#api-uçları)
- [Veritabanı](#veritabanı)
- [Testler](#testler)
- [Sorun giderme](#sorun-giderme)

## Gereksinimler

| Ne | Sürüm | Not |
|---|---|---|
| Python | 3.14 | python.org'dan kurulurken "Add python.exe to PATH" işaretlenmeli |
| PostgreSQL | 18 | Windows kurulumu pgAdmin'i ve migration 0023'ün açtığı `pg_trgm` eklentisini de getirir |
| pgvector | 0.8 ve sonrası | PostgreSQL eklentisi; migration 0025 açar. Windows kurulumuyla gelmez, ayrıca kurulur ([Görsel arama](#görsel-arama)) |
| RustFS | güncel sürüm | GitHub'daki `rustfs-windows-x86_64-<sürüm>.zip` içindeki `rustfs.exe` |
| llama.cpp | Nisan 2026 ve sonrası | Yalnızca bulut özeti için; Windows CUDA sürümündeki `llama-server.exe` (Gemma 4 desteği 2 Nisan 2026'da eklendi) |
| Firebase projesi | | Uygulamanın kullandığı proje; backend'e yalnızca proje kimliği gerekir |

Komutlar Windows PowerShell içindir ve deponun ana klasöründe çalıştırılır. Sanal ortamı "activate" etmeye gerek yoktur;
komutlar doğrudan `.venv\Scripts\python` ile çalışır. Linux ya da macOS'ta `.venv\Scripts\python` yerine
`.venv/bin/python`, `copy` yerine `cp` yazın.

## Kurulum

### 1. Veritabanı

pgAdmin'de **Databases → sağ tık → Create → Database...** ile `arkive` adında boş bir veritabanı açın
(ya da `psql -U postgres` içinde `CREATE DATABASE arkive;`). Tabloları 4. adımdaki Alembic komutu kurar.

### 2. Dosya depolama (RustFS)

```powershell
New-Item -ItemType Directory -Force -Path D:\rustfs\data
$env:RUSTFS_ACCESS_KEY = "arkive-erisim-anahtari"
$env:RUSTFS_SECRET_KEY = "uzun-ve-gizli-bir-parola"
C:\rustfs\bin\rustfs.exe server --address "0.0.0.0:9000" --console-enable true --console-address "127.0.0.1:9001" "D:\rustfs\data"
```

- Pencere açık kaldıkça RustFS çalışır; `Ctrl+C` durdurur.
- Anahtarları vermezseniz RustFS herkesin bildiği `rustfsadmin` kimliğiyle açılır; kullanmayın.
- `0.0.0.0:9000`, emülatörün ve aynı Wi-Fi'deki telefonun RustFS'e ulaşabilmesi içindir.
- Konsolu (`http://localhost:9001`) açıp aynı anahtarlarla girin ve **`arkive-files` adında bir kova (bucket)
  oluşturun**. Backend kovayı kendisi açmaz.

### 3. Backend

```powershell
cd Arkive-Backend
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env
```

`.env` dosyasını açıp en az şunları doldurun (hepsi için [Ayarlar](#ayarlar-env)):

```
DATABASE_URL=postgresql+psycopg://postgres:SIFRENIZ@localhost:5432/arkive
FIREBASE_PROJECT_ID=arkive-12345
S3_ACCESS_KEY=arkive-erisim-anahtari
S3_SECRET_KEY=uzun-ve-gizli-bir-parola
```

### 4. Tablolar ve çalıştırma

```powershell
.venv\Scripts\python -m alembic upgrade head
.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

`alembic upgrade head` her yeni migration'dan sonra yeniden çalıştırılır; tabloları silmeden günceller.

### 5. Kontrol

- `http://localhost:8000/health` → `{"status":"ok"}`
- `http://localhost:8000/docs` → bütün uçların etkileşimli belgesi
- `.venv\Scripts\python -m scripts.storage_check` → RustFS'e bağlanır, deneme dosyası yükleyip indirir ve siler

## Ayarlar (.env)

Ayarlar ana klasördeki `.env` dosyasından okunur (`app/config.py`). Yalnızca ilk ikisi zorunludur.

**Temel**

| Ayar | Varsayılan | Açıklama |
|---|---|---|
| `DATABASE_URL` | zorunlu | `postgresql+psycopg://KULLANICI:PAROLA@localhost:5432/arkive` |
| `FIREBASE_PROJECT_ID` | zorunlu | Firebase konsolu → Proje ayarları → **Proje kimliği** (ör. `arkive-12345`). Proje numarası değil |

**Dosya depolama**

| Ayar | Varsayılan | Açıklama |
|---|---|---|
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | boş | RustFS'i başlatırken verilen anahtarlar. Boşsa dosya uçları 503 döner |
| `S3_BUCKET` | `arkive-files` | Dosyaların konduğu kova |
| `S3_ENDPOINT` | `http://localhost:9000` | Backend'in RustFS'e bağlandığı adres |
| `S3_PUBLIC_ENDPOINT` | `S3_ENDPOINT` | Telefonun RustFS'e bağlandığı adres; imzalı adresler bununla üretilir. Emülatör: `http://10.0.2.2:9000`, telefon: `http://192.168.1.20:9000` gibi |
| `S3_REGION` | `us-east-1` | RustFS için değiştirmeye gerek yok |
| `UPLOAD_URL_EXPIRES_SECONDS` | `900` | Yükleme adresinin geçerlilik süresi |
| `DOWNLOAD_URL_EXPIRES_SECONDS` | `3600` | İndirme ve ön izleme adresinin geçerlilik süresi |

**Bulut özeti**

| Ayar | Varsayılan | Açıklama |
|---|---|---|
| `LLM_BASE_URL` | boş | OpenAI uyumlu adres, ör. `http://127.0.0.1:8080/v1`. Boşsa özet ucu 503 döner |
| `LLM_MODEL` | boş | `llama-server`'daki `--alias` değeri |
| `LLM_API_KEY` | boş | Gerekmiyorsa boş |
| `LLM_TIMEOUT_SECONDS` | `300` | Model yanıtında iki parça arasında beklenen en uzun süre |
| `LLM_CONCURRENCY` | `1` | Aynı anda gönderilen istek; `llama-server`'ın `-np` değeriyle aynı olmalı |
| `LLM_TEMPERATURE` | `0.3` | Örnekleme sıcaklığı; düşük değer belgeye daha sadık özet yazdırır |
| `LLM_TOP_P` / `LLM_TOP_K` | `0.8` / `20` | Örnekleme sınırları |
| `LLM_PRESENCE_PENALTY` | `0.3` | Tekrarı azaltır |
| `LLM_VISION` | `true` | Model görsel okuyamıyorsa `false`; o zaman yazısız PDF'ler 422 döner |
| `SUMMARY_FILE_KINDS` | `text,pdf,docx,xlsx,pptx` | Özetlenen türler; birini kapatmak için listeden çıkarın. `docx` eski .doc'u, `xlsx` eski .xls'i, `pptx` eski .ppt'yi de kapsar |
| `SUMMARY_MAX_FILE_BYTES` | 25 MB | Bundan büyük dosya özetlenmez (413) |
| `SUMMARY_MAX_CHARS` | `200000` | Fazlası kesilir, özetin sonuna not düşülür |
| `AUDIO_SUMMARY_ENABLED` | `true` | Ses dosyaları Whisper ile yazıya çevrilip özetlenir ([Ses özetleme](#ses-özetleme)); `SUMMARY_FILE_KINDS`'tan bağımsızdır |
| `WHISPER_MODEL` | `large-v3-turbo` | Model adı, Hugging Face'teki adı ya da indirilmiş modelin klasörü |
| `WHISPER_DEVICE` / `WHISPER_COMPUTE_TYPE` | `cpu` / `int8` | Ekran kartı özet modeline bırakılsın diye işlemci |
| `WHISPER_THREADS` | `0` | İşlemci iş parçacığı sayısı; 0 ise çekirdek sayısının yarısı (en çok 8) |
| `WHISPER_BEAM_SIZE` | `5` | Küçültmek hızlandırır, doğruluğu biraz düşürür |
| `WHISPER_LANGUAGE` | boş | Kayıtların dili (ör. `tr`); boşsa kayıttan anlaşılır |
| `WHISPER_TIMEOUT_SECONDS` | `600` | Whisper bu kadar süre hiç ilerlemezse iş durdurulur |
| `AUDIO_MAX_FILE_BYTES` | 200 MB | Bundan büyük ses dosyası özetlenmez (413) |
| `AUDIO_MAX_MINUTES` | `120` | Daha uzun kaydın yalnızca başı özetlenir, özetin sonuna not düşülür |
| `VISION_MAX_PAGES` | `12` | Görsel olarak okunan en çok PDF sayfası |
| `VISION_PAGES_PER_REQUEST` | `3` | Bir istekte modele giden sayfa resmi |
| `VISION_RENDER_SCALE` | `1.4` | Sayfa resimlerinin büyütme oranı |

**Arama, plan ve çöp kutusu**

| Ayar | Varsayılan | Açıklama |
|---|---|---|
| `SEARCH_MAX_FILE_BYTES` | 50 MB | Bundan büyük dosyanın içi aranmaz |
| `SEARCH_MAX_CHARS` | `1000000` | Bir dosyadan aramaya alınan en çok karakter |
| `SEARCH_INDEX_BATCH` | `20` | Arka planda bir seferde okunan dosya |
| `SEARCH_INDEX_INTERVAL_SECONDS` | `300` | Okunacak dosya kalmayınca yeniden bakma aralığı |
| `PLAN_SWITCH_ENABLED` | `true` | Ödemesiz plan değiştirme (`POST /me/plan`); gerçek ödeme gelince `false` |
| `TRASH_PURGE_INTERVAL_SECONDS` | `3600` | Süresi dolan çöp öğelerinin silinme aralığı |

**Görsel arama** ([Görsel arama](#görsel-arama))

| Ayar | Varsayılan | Açıklama |
|---|---|---|
| `VISUAL_INDEX_ENABLED` | `false` | `true` ise görseller arka planda vektöre çevrilir; `requirements-visual.txt` kurulu olmalı |
| `VISUAL_MODEL` | `google/embeddinggemma-2` | Hugging Face model adı ya da indirilmiş modelin klasörü |
| `VISUAL_DEVICE` | `cpu` | `cuda` ekran kartını kullanır (CUDA'lı torch gerekir); kart özet modeline bırakılsın diye işlemci. İşlemcide model float32 yüklenir: model dosyası bfloat16'dır ve bfloat16'yı donanımda desteklemeyen işlemcilerde görsel başına onlarca saniye sürer |
| `VISUAL_BATCH_SIZE` | `8` | Modele bir seferde verilen resim |
| `VISUAL_INDEX_BATCH` | `5` | Arka planda bir turda işlenen dosya |
| `VISUAL_INDEX_INTERVAL_SECONDS` | `120` | İşlenecek dosya kalmayınca yeniden bakma aralığı (yeni yükleme döngüyü beklemeden uyandırır) |
| `VISUAL_MAX_FILE_BYTES` | 300 MB | Bundan büyük dosyanın görsellerine bakılmaz |
| `VISUAL_MAX_PAGES` | `30` | Bir PDF'ten vektöre çevrilen en çok sayfa |
| `VISUAL_MAX_IMAGES` | `40` | Bir belgeden vektöre çevrilen en çok resim |
| `VISUAL_IMAGE_MAX_SIDE` | `1024` | Resimler modele verilmeden önce uzun kenarı bu kadar piksele küçültülür |
| `VISUAL_VIDEO_INTERVAL_SECONDS` | `5` | Videodan kaç saniyede bir kare alınacağı |
| `VISUAL_VIDEO_MAX_FRAMES` | `60` | Bir videodan en çok kare; uzun videolarda aralık buna göre büyür |
| `VISUAL_SEARCH_WAIT_SECONDS` | `30` | Görsel aramada yeni yüklenmiş dosya henüz taranmadıysa taranması en çok bu kadar beklenir (0: beklenmez) |
| `VISUAL_SEARCH_WAIT_FILES` | `5` | Bundan çok dosya taranmayı bekliyorsa (ilk tarama sürüyor) aramada beklenmez |

## Uygulamadan bağlanma

| Nereden | API | RustFS (`S3_PUBLIC_ENDPOINT`) |
|---|---|---|
| Emülatör | `http://10.0.2.2:8000` | `http://10.0.2.2:9000` |
| Aynı Wi-Fi'deki telefon | `http://<bilgisayarın IP'si>:8000` | `http://<bilgisayarın IP'si>:9000` |

- Bilgisayarın IP'si `ipconfig` çıktısındaki "IPv4 Address" satırıdır.
- Telefondan bağlanırken Uvicorn `--host 0.0.0.0`, RustFS `--address 0.0.0.0:9000` ile çalışmalı; Windows Güvenlik
  Duvarı 8000 ve 9000 portlarına izin vermeli.
- Geliştirmede HTTP kullanıldığı için debug derlemesinde `android:usesCleartextTraffic="true"` (ya da network security
  config) gerekir.
- Her istekte `Authorization: Bearer <Firebase ID token>` başlığı gönderilir (`/health` hariç). Backend token'ı
  Google'ın açık anahtarlarıyla doğrular; servis hesabı anahtarı gerekmez.
- Uygulama dilini `Accept-Language` başlığıyla bildirir; hata mesajları Türkçe ya da İngilizce döner.

## Bulut yapay zeka özeti

Özetler kendi bilgisayarımızda çalışan modelle yazılır; dosyalar dışarıdaki bir servise gönderilmez. Backend, OpenAI
uyumlu `/chat/completions` ucu sunan her sunucuyla çalışır.

### Model

Gemma 4 26B A4B (Google, Apache 2.0): 25,2 milyar parametreli bir uzmanlar karışımı (MoE) modeli; her kelimede yalnızca
~3,8 milyarı çalışır. Görselleri de okur, 140'tan fazla dili destekler. Ekran kartına tamamı sığmasa da uzman ağırlıkları
RAM'de tutulunca 6 GB'lık kartta çalışır. Neden bu modelin seçildiği proje raporundaki model karşılaştırmasındadır.

### Modeli başlatma

Model backend'den ayrı, masaüstündeki bir `.bat` dosyasıyla başlatılır (ilk çalıştırmada model ve görselleri okuyan kısmı
Hugging Face'ten iner, yaklaşık 18 GB; sonraki açılışlarda bilgisayardaki kopya kullanılır):

```bat
@echo off
cd /d C:\llama

.\llama-server -hf unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL --alias gemma-4-26b-a4b -c 16384 -np 1 -ngl 99 --cpu-moe -fa on -ctk q8_0 -ctv q8_0 --reasoning off -t 6 --load-mode none --host 127.0.0.1 --port 8080
pause
```

| Seçenek | Neden |
|---|---|
| `--host 127.0.0.1` | Model yalnızca bu bilgisayardaki backend'e açık; telefondan ya da ağdan erişilemez |
| `-ngl 99 --cpu-moe` | Dikkat katmanları ekran kartında (~3 GB), uzman ağırlıkları RAM'de; 6 GB'lık karta sığmanın yolu |
| `-c 16384 -np 1` | Tek istek, 16 bin token bağlam; `.env`'deki `LLM_CONCURRENCY=1` ile aynı |
| `-fa on -ctk q8_0 -ctv q8_0` | Bağlam belleğini küçültür |
| `--reasoning off` | Düşünme modu kapalı (backend de her istekte kapatır) |
| `--load-mode none` | Modeli başta RAM'e okur (bellek eşlemesi yok); uzmanlar RAM'den okunduğu için daha hızlı. Eski sürümlerde `--no-mmap` adıyla geçer |
| `-t 6` | i7-13620H'nin 6 performans çekirdeği |

Bu ayarlar RTX 3050 6 GB + 32 GB RAM'li bilgisayar için seçildi; model RAM'de ~17 GB yer tutar, Android Studio ve
emülatör aynı anda açıkken bellek sıkışabilir.

| Ne zaman | Ne yapılır |
|---|---|
| Ekran kartında yer kalıyor (Görev Yöneticisi > Performans > GPU) | `--cpu-moe` yerine `--n-cpu-moe 20`: ilk 20 katmanın uzmanları RAM'de kalır, kalanı karta geçer, model hızlanır. Sayı küçüldükçe karta daha çok yük biner |
| Görsel kısım ekran kartına sığmıyor | Komuta `--no-mmproj-offload` ekleyin (görseller işlemcide okunur, daha yavaş) |
| Bellek yetmiyor | `-c 8192` |

`.env`:

```
LLM_BASE_URL=http://127.0.0.1:8080/v1
LLM_MODEL=gemma-4-26b-a4b
LLM_CONCURRENCY=1
LLM_TIMEOUT_SECONDS=300
LLM_VISION=true
```

Daha önce başka modelle yazılmış özetler değişmez; yeni özetler Gemma 4 ile yazılır.

### Nasıl çalışır

1. Dosya RustFS'ten okunur, parolalıysa uygulamanın gönderdiği parolayla bellekte çözülür (parola saklanmaz).
2. Dosyanın metni çıkarılır:

   | Tür | Uzantılar | Kütüphane | Okunanlar |
   |---|---|---|---|
   | Metin | `.txt`, `.md`, `.csv`, `.json`, `.html` ve benzerleri | | Dosyanın kendisi (UTF-8, değilse Windows-1254) |
   | PDF | `.pdf` | `pymupdf` | Sayfaların metni; taranmış ya da görselli sayfalar resim olarak |
   | Word | `.docx`, `.doc`, `.dot` | `python-docx`, `app/legacy_doc.py` | Paragraflar ve tablolar (görseller okunmaz) |
   | Excel | `.xlsx`, `.xlsm`, `.xltx`, `.xltm` | `openpyxl` | Her sayfa `# Sayfa adı` başlığıyla, her satır hücreleri ` \| ` ile ayrılmış; formüllerin son hesaplanan sonucu, tarihler `2026-11-28` biçiminde |
   | Eski Excel | `.xls`, `.xlt` (Excel 95-2003) | `xlrd` | `.xlsx` ile aynı biçimde |
   | PowerPoint | `.pptx`, `.pptm`, `.ppsx`, `.potx` ve makrolu halleri | `python-pptx` | Slayt sırasıyla metin kutuları, tablolar, grafik başlıkları ve konuşmacı notları |
   | Eski PowerPoint | `.ppt`, `.pps`, `.pot` (PowerPoint 97-2003) | `app/legacy_ppt.py` | Slayt sırasıyla metin kutuları ve konuşmacı notları |

   - Dosyanın türü içerikten anlaşılır: `.xlsx` adlı eski bir dosya ya da `.xls` adlı yeni bir dosya da okunur. Bankaların
     ve resmi sitelerin "Excel'e aktar" dediği, aslında HTML ya da XML tablo olan `.xls` dosyaları tablo olarak okunur.
   - Uzantı türden önce gelir: Excel türüyle gelen bir `.csv` düz metin sayılır.
   - Parolalı Word, Excel ve PowerPoint dosyaları (yeni ve eski biçim) `msoffcrypto-tool` ile çözülür. Excel'in parola
     sormadan açtığı korumalı kitaplar ("VelvetSweatshop") parola istenmeden açılır.
   - PowerPoint 95 ve öncesi okunmaz.
3. **Taranmış PDF** (sayfa başına 20'den az kelime) ve en çok `VISION_MAX_PAGES` sayfalık **görsel ağırlıklı PDF**
   (en az 4 görsel ve iki sayfada birden fazla görsel): sayfalar resme çevrilip metinle birlikte modele verilir; böylece
   grafikler, tablolar ve taranmış sayfalar da özete girer. Taranmış PDF'in yalnızca ilk `VISION_MAX_PAGES` sayfası
   okunur. Eşikler uygulamadaki `AiPolicy` ile aynıdır.
4. Uzun metin 12 bin karakterlik parçalara bölünür; her parçada neler anlatıldığı paralel olarak kısa notlara çıkarılır,
   sonra bu notlardan belgenin tamamını anlatan **tek paragraf** yazılır ("Bu belge … içeriyor").
5. Özet istenen dilde (`tr` ya da `en`) yazılır ve `ai_results` tablosuna kaydedilir; ayrı bir dosya oluşturulmaz.

### Kurallar

- **Aynı içerik bir kez özetlenir.** Özet, dosyanın içeriğine (`files.content_hash`, SHA-256) bağlıdır. Aynı
  kullanıcının aynı içerikli başka bir dosyası (yeniden yüklenmiş ya da kopyalanmış) yüklenir yüklenmez
  `has_summary: true` olur ve kayıtlı özet döner.
- Özetler kullanıcıya özeldir. Dosya çöpteyken özet kalır; dosya kalıcı silinince aynı içerikli başka bir dosya varsa
  özet ona geçer, yoksa silinir.
- Bulut özeti **Plus**'a özeldir. Ücretsiz planda özet telefonda üretilir ve `PUT /files/{id}/summary` ile kaydedilir
  (en çok 3 özet).
- Özetleme uygulamadan bağımsız sürer: uygulama kapanırsa iş sunucuda devam eder, yeniden açılınca `join_only` ile
  aynı işe bağlanılır. `POST /files/{id}/summary/cancel` durdurur. Sunucu yeniden başlarsa yarım kalan özetler
  "başarısız" sayılır ve yeniden istenebilir.
- Hata kodları: 415 desteklenmeyen tür, 413 çok büyük, 422 metin çıkarılamadı ya da dosya bozuk, 423 parola gerekli
  veya yanlış, 402 Plus gerekli ya da ücretsiz hak doldu, 503 model ayarlanmamış, 502 model yanıt vermedi.

## Ses özetleme

Ders, toplantı kaydı ve sesli mesaj gibi ses dosyaları iki adımda özetlenir: Whisper konuşmayı yazıya çevirir, özet
modeli (Gemma 4 26B A4B) bu metni özetler. İkisi de bu bilgisayarda çalışır; ses hiçbir yere gönderilmez.

### Whisper'ı kurma

```powershell
.venv\Scripts\python -m pip install -r requirements-speech.txt
.venv\Scripts\python -m scripts.whisper_check
```

İkinci komut modeli bir kez indirir (yaklaşık 1,6 GB, Hugging Face önbelleğine) ve açılıp açılmadığına bakar. Bir ses
dosyası verilirse onu yazıya çevirip süreyi de yazar: `python -m scripts.whisper_check C:\ses\ders.m4a`. `.env`'e bir şey
eklemek gerekmez. Kurulum yapılmazsa backend yine çalışır; ses özeti 503 döner.

### Ses nasıl özetlenir

1. Uygulama öteki dosyalarla aynı ucu çağırır: `POST /files/{id}/summary`.
2. Backend Whisper'ı ayrı bir süreçte başlatır (`app/speech_worker.py`) ve sesi ona verir. Ayrı süreç olmasının nedeni:
   `ctranslate2` ile görsel aramanın kullandığı `torch` Windows'ta aynı OpenMP kütüphanesini getirir ve aynı süreçte
   çakışabilir. Whisper'ın kullandığı bellek (en çok yaklaşık 2,6 GB) iş bitince geri verilir; iptal edilen iş hemen durur.
3. Ses seviyesi dengelenir: uzaktan alınmış ders kaydında kısık kalan konuşma yükseltilir, yoksa sessizlik sanılıp
   atlanır. Kayıt 10 dakikalık parçalarla işlenir; parçalar en sessiz yerden kesilir. Sessiz bölümler atlanır (Silero VAD),
   çünkü Whisper sessizlikte olmayan cümleler yazabilir. Dil kayıttan anlaşılır.
4. Metin `file_texts` tablosuna yazılır: dosya, içinde söylenen kelimelerle de aranabilir ve özet yeniden istenirse
   Whisper bir daha çalışmaz.
5. Metin, uzun belgeler gibi parça parça özetlenir; özet "Bu ses kaydı …" diye başlar.

Desteklenen biçimler: MP3, M4A, AAC, WAV, OGG, OPUS (WhatsApp sesli mesajları), FLAC, AMR, WMA, AIFF. Aynı anda tek kayıt
çevrilir. Konuşma yoksa ya da dosya bozuksa 422 döner.

## Planlar ve sınırlar

| | Free | Plus |
|---|---|---|
| Toplam depolama | 100 MB | 20 GB |
| Dosya başına | 10 MB | 2 GB |
| Yapay zeka özeti | En çok 3, yalnızca telefonda | Sınırsız, telefonda ve bulutta |

- Toplam depolama `subscription_plans.storage_limit`'ten, dosya başına sınır ve özet hakları `app/plans.py`'dan gelir.
- Kullanıcının geçerli (durumu `active`, süresi dolmamış) aboneliği varsa o planın sınırı, yoksa Free'nin sınırı
  kullanılır. Herkes için Free abonelik satırı açmak gerekmez.
- Ödeme henüz yoktur. Deneme için plan `POST /me/plan` ile ödemesiz değiştirilir (Plus'a geçişte 30 günlük abonelik
  açılır); `PLAN_SWITCH_ENABLED=false` bu ucu kapatır.

## Dosya yükleme

Yükleme üç adımdır: `POST /files/init` → uygulama dosyayı imzalı adrese `PUT` eder → `POST /files/{id}/complete`.

- Sınırlar `init` anında denetlenir: dosya başına boyut ve toplam kota. Bitmemiş yüklemeler de kotaya sayılır;
  aşılırsa 413.
- İmzalı adres türü ve boyutu da kapsar; başka türde ya da boyutta yükleme reddedilir.
- `complete` uygulamaya güvenmez: nesneyi RustFS'te kendisi denetler; boyut tutmazsa nesneyi siler ve kaydı `failed`
  yapar. Kullanım sayacı yalnızca burada ve bir kez artar.
- Nesnenin RustFS'teki adı `<user_id>/<file_id>`'dir; görünen ad yalnızca veritabanındadır, yeniden adlandırma
  RustFS'e dokunmaz.

## Klasörler

- Klasörler yalnızca ana sayfadadır (`location=home`) ve iç içe olabilir. Başkasının klasörü için 404 döner.
- Aynı yerde aynı ad kullanılamaz, büyük/küçük harf fark etmez (409). Ad 1-255 karakterdir, `/` ve `\` içeremez (422).
- Klasöre renk, tek bir emoji ve favori işareti verilebilir. Taşınan klasör içindekilerle birlikte taşınır; kendi
  içine taşınamaz (400).

## Çöp kutusu

- Silinen dosya ve klasörler önce çöp kutusuna gider (`deleted_at`). Klasörle birlikte silinenler aynı zaman damgasını
  alır ve birlikte geri yüklenir.
- Çöptekiler kalıcı silinene kadar kotada sayılır. Saklama süresi kullanıcı başınadır: varsayılan 30 gün, 1-365
  arası (`PATCH /me`).
- Süresi dolanlar saatte bir arka planda ve `GET /trash` çağrılırken kalıcı silinir; RustFS'teki nesneleri ve kullanım
  sayacı da temizlenir.
- Geri yüklenen öğenin klasörü artık yoksa öğe en üste döner; aynı adda klasör varsa adına "(geri yüklendi)" eklenir.

## Arama

- Yüklenen dosyanın metni arka planda çıkarılır ve `file_texts` tablosuna yazılır. Daha önce yüklenmiş dosyalar en
  yenisinden başlayarak sırayla okunur.
- İçi aranan türler: düz metin ve kod dosyaları, PDF, Word (`.docx`, `.doc`), Excel (`.xlsx`, `.xlsm`, `.xltx`,
  `.xltm`, eski `.xls`, `.xlt`), PowerPoint (`.pptx`, `.ppsx`, `.potx` ve makrolu halleri, eski `.ppt`, `.pps`, `.pot`),
  OpenDocument (`.odt`, `.ods`, `.odp`), RTF, HTML ve EPUB. Parolalı ve taranmış dosyaların yalnızca adı aranır.
  Özetlenmiş ses dosyalarında söylenen kelimeler de aranır.
- Excel ve PowerPoint dosyaları özetteki okuyucularla okunur ([Nasıl çalışır](#nasıl-çalışır)). Excel'de sayfa adları,
  hücre yazıları, sayılar ve tarihler (`2026-11-28`) aranır; formüllerin son hesaplanan sonucu alınır. PowerPoint'te
  slayt yazıları, tablolar ve konuşmacı notları aranır.
- Büyük/küçük harf ve Türkçe harfler fark etmez (`kucuk` → "Küçük"). En az 2 harf gerekir; birden çok kelime yazılırsa
  hepsi geçmelidir.
- İçerikte **kelimenin başından** eşleşir: `rapor` → "Raporları", `2026` → "2026-11-28"; ama `apor` "rapor"u bulmaz.
  Harf ve rakam dışındaki işaretler kelimeleri ayırır (`FT-48213` iki kelimedir: `ft` ve `48213`). Dosya ve klasör
  adlarında ise kelimenin herhangi bir yerinden eşleşir.
- Sıralama: önce adı eşleşen klasörler, sonra adı eşleşen dosyalar (ikisinde de adı aranan kelimeyle başlayanlar
  önde, sonra ada göre), en sonda yalnızca içeriği eşleşen dosyalar (en yeni dosya önce).

### Tam metin araması (full text search)

İçerik araması PostgreSQL'in tam metin aramasını kullanır (migration 0024).

- **Neden hızlı:** Önceki yöntem metnin içinde `LIKE '%kelime%'` arıyordu; trigram dizini adayları daraltsa da her
  aday dosyanın bütün metni (1 milyon karaktere kadar) yeniden okunup denetleniyordu. Tam metin aramasında her dosyanın
  kelimeleri dizinlenirken bir kez çıkarılır ve **GIN dizinine** konur. GIN bir "ters dizin"dir; kitabın sonundaki
  dizin gibi her kelime için o kelimenin geçtiği dosyaların listesini tutar. Arama metinleri okumaz, dizinde kelimeye
  bakar; birden çok kelimede listelerin kesişimi alınır.
- **`file_texts.words`:** dosyanın sadeleştirilmiş kelimeleri (küçük harf, `ç→c`, `ğ→g`, `ı→i`...), her biri bir kez.
  Backend yazar (`app/text_index.py`, `words_of`); aranan kelimeler de aynı kuralla sadeleştirildiği için ikisi her
  zaman uyar.
- **`file_texts.search_vector`:** PostgreSQL'in bu listeden kendisinin ürettiği `tsvector` sütunu:
  `GENERATED ALWAYS AS (to_tsvector('simple', words)) STORED`. `words` değişince kendiliğinden güncellenir;
  `ix_file_texts_search` GIN dizini bunun üzerindedir. PostgreSQL 18'de üretilen sütunlar varsayılan olarak `VIRTUAL`
  olduğu ve bunlar dizinlenemediği için `STORED` açıkça yazılır. Bu sütun yalnızca PostgreSQL'de vardır; modelde
  (`app/models.py`) yer almaz, `alembic check` onu ve dizinini atlar.
- **Sorgu:** `search_vector @@ to_tsquery('simple', 'rapor:* & 2026:*')`. `:*` kelimenin başıyla eşleşme, `&` "hepsi
  geçmeli" demektir.
- **Neden `simple`:** Kelimeler köke indirilmez ve "ve", "ile" gibi kelimeler atılmaz. Türkçe harfleri kendi
  sadeleştirmemiz çevirdiği ve kelime başı eşleşmesi `rapor` → "raporları"yı zaten bulduğu için PostgreSQL'in `turkish`
  kök bulucusu kullanılmaz.
- **Sınırlar:** PostgreSQL'de bir `tsvector` 1 MB'tan, içindeki her kelime 2 KB'tan küçük olmalıdır. Bu yüzden kelime
  listesi en çok 400 KB tutulur (`WORDS_MAX_BYTES`) ve 100 karakterden uzun "kelimeler" (base64, karma değerleri)
  alınmaz. Sınıra ulaşan çok büyük bir dosyada listeye sığmayan kelimeler aranmaz.
- **Sonuçtaki parça:** Önce dizinden eşleşen dosyalar bulunur (en çok `limit` tane); kelimenin metinde geçtiği yer
  yalnızca bu dosyalarda, `file_texts.content`'in kendisinde aranır. Metin sadeleştirilmediği için kelime bir düzenli
  ifadeye çevrilir: her harf, sadeleşince o harfe dönen bütün harflerle eşleşir (`isik` → `[iIİı…][sSşŞ…][iIİı…][kK…]`,
  `text_index.pattern`). Sadeleştirme harf başına olduğundan bulunan yer metindeki gerçek yerdir; parça
  `regexp_instr` ve `substr` ile veritabanında kesilir, dosyanın bütün metni backend'e gelmez. Metnin sadeleştirilmiş
  bir kopyası saklanmaz (migration 0028 `folded` sütununu kaldırdı).

**Güncellemeden sonra** `.venv\Scripts\python -m alembic upgrade head` yeterlidir:

- Eski trigram dizini kaldırılır; `words`, `search_vector` sütunları ve GIN dizini eklenir.
- Daha önce dizinlenmiş dosyaların kelime listesi backend açılınca arka planda kayıtlı metinden doldurulur (dosyalar
  yeniden indirilmez). Liste dolana kadar o dosyalar içerik aramasında çıkmaz; bu birkaç saniye sürer.
- Excel ve PowerPoint dosyaları ile daha önce "desteklenmiyor" diye kaydedilen dosyalar yeni okuyucularla baştan
  okunur.
- `pg_trgm` eklentisi artık aramada kullanılmaz. Migration 0023 açtığı için kurulu kalır; zararı yoktur.
- Migration 0028 metnin sadeleştirilmiş kopyasını (`file_texts.folded`) siler; çıkarılan metin artık bir kez tutulur.
  PostgreSQL silinen sütunun yerini satırlar yeniden yazıldıkça boşaltır; hemen boşaltmak için pgAdmin'de
  `VACUUM FULL file_texts;` çalıştırılabilir (tablo bu sırada kısa süre kilitlenir).

## Görsel arama

"Köpek olan dosyaları getir" gibi aramalar için dosyalardaki görseller vektöre çevrilip `file_vectors` tablosuna yazılır.
Model (EmbeddingGemma 2, Google, Apache 2.0) metni ve görseli aynı uzaya çevirir: "köpek" sorgusunun vektörü köpek
görünen parçaların vektörlerine yakın düşer. Model backend'in içinde, bu bilgisayarda çalışır; dosyalar dışarı gönderilmez.
Vektörleri asistanın görsel araması kullanır ([Arama ve doğrulama](#arama-ve-doğrulama)).

| Tür | Vektöre çevrilenler | `kind` / `position` |
|---|---|---|
| Resim (aşağıdaki türler) | Resmin kendisi (döndürme bilgisine göre çevrilmiş, saydam yerler beyaz) | `image` / boş |
| Hareketli resim (GIF, APNG, WebP, AVIF) | Video gibi 5 saniyede bir kare; kısa olanlardan ortadaki kare | `frame` / saniye |
| Çok sayfalı TIFF (taranmış belge, faks) | Her sayfa (en çok 30); araya konmuş küçük önizlemeler atlanır | `page` / sayfa no |
| PDF | Sayfanın en az %5'ini resim kaplayan sayfalar (fotoğraflı ya da taranmış); yalnızca yazı olan sayfalar atlanır | `page` / sayfa no |
| Word, PowerPoint, Excel (eski `.doc`, `.ppt`, `.xls` dahil), OpenDocument, EPUB | Belgedeki resimler ve çizimler; simgeler (64 pikselden küçük) ve önizleme resmi atlanır, aynı resim bir kez | `embedded` / sıra |
| Video (`.mp4`, `.mov`, `.mkv`, `.webm`, `.avi`, `.3gp` ve benzerleri) | 5 saniyede bir kare (en çok 60; uzun videolarda aralık büyür) | `frame` / saniye |

Okunan resim türleri:

| Tür | Uzantılar | Okuyan |
|---|---|---|
| Yaygın | `.jpg` `.jpeg` `.jfif` `.jpe` `.png` `.apng` `.gif` `.webp` `.bmp` `.dib` `.tif` `.tiff` `.avif` | Pillow |
| Telefon fotoğrafı | `.heic` `.heif` | pillow-heif |
| JPEG XL | `.jxl` | pillow-jxl-plugin |
| Vektör çizim | `.svg` `.svgz` | resvg-py; uzun kenarı 1024 piksel olacak biçimde çizilir |
| Windows çizimi | `.emf` `.wmf` | Pillow, **yalnızca Windows'ta** (başka sistemde `unsupported`) |
| Ham fotoğraf (RAW) | `.dng` `.cr2` `.cr3` `.nef` `.arw` `.orf` `.rw2` `.raf` `.pef` `.srw` `.x3f` ve diğer makine türleri | rawpy (LibRaw): içindeki büyük önizleme, yoksa yarım çözünürlükte işlenmiş hali |
| Diğer | `.jp2` `.j2k` `.ico` `.cur` `.icns` `.tga` `.pcx` `.ppm` `.pgm` `.pbm` `.pnm` `.psd` `.dds` `.qoi` `.xbm` `.xpm` `.sgi` `.ras` | Pillow (`.psd`'de katmanların birleşik hali) |

- Dosya adı tanınmazsa MIME türüne bakılır (`image/...` resim; `image/x-adobe-dng`, `image/x-canon-cr2` gibi türler
  ham fotoğraf).
- Belgelerdeki SVG, EMF ve WMF çizimleri de okunur. Office belgeye konan SVG'nin yanında PNG kopyasını da sakladığı
  için `.docx` / `.pptx` / `.xlsx` içindeki SVG'ler atlanır (PNG'si okunur).
- Eski Office dosyalarında (`.doc`, `.ppt`, `.xls`) JPEG, PNG, TIFF, BMP resimler ile EMF ve WMF çizimleri okunur;
  yalnızca Macintosh PICT çizimleri atlanır. Biçime dosya adından değil içerikten bakılır: `.doc` adlı bir `.docx` da
  okunur.
- SVG'nin dışarıdaki dosyalara bağlantıları çizilmeden önce boşaltılır (yalnızca SVG'nin içine gömülü resimler
  çizilir); sunucunun diskinden bir şey okunmaz.
- Birden çok resim taşıyan JPEG'lerde (derinlik ya da HDR haritalı telefon fotoğrafları) ve HEIC'lerde yalnızca asıl
  resim alınır. Hareketli JPEG XL'de yalnızca ilk kare okunur.
- Okunmayanlar: EPS / AI (Ghostscript ya da Illustrator gerekir), GIMP `.xcf`, Krita, CorelDRAW gibi uygulama
  dosyaları.
- Migration 0026, daha önce "desteklenmiyor" (`unsupported`) diye kaydedilen dosyaların durum satırlarını siler; eski
  Office dosyaları böylece yeniden işlenir. Hala desteklenmeyen dosyalar, içleri açılmadan yeniden `unsupported` olur.
- Migration 0027, yeni türler için `unsupported`, `failed` ve `empty` durum satırlarını, GIF, WebP, TIFF, ham
  fotoğraf ve belge dosyalarının da bütün satırlarını siler; bu dosyalar arka planda yeniden işlenir. JPEG, PNG ve PDF
  gibi değişmeyen dosyaların vektörleri olduğu gibi kalır.
- Vektöre çevrilecek bir şey yoksa ya da dosya okunamazsa dosya için vektörü boş tek bir satır yazılır (`empty`,
  `encrypted`, `unsupported`, `too_large`, `failed`); dosya yeniden denenmez. Model yüklenemezse hiçbir şey yazılmaz,
  dosyalar sonraki turda yeniden denenir.
- Dosyalar en yenisinden başlayarak, her turda `VISUAL_INDEX_BATCH` tane işlenir; çöpteki dosyalara bakılmaz. Dosya
  kalıcı silinince vektörleri de silinir.
- Yükleme bitince (`POST /files/{id}/complete`) tarama döngüsü `VISUAL_INDEX_INTERVAL_SECONDS` beklemeden uyandırılır;
  yeni dosya birkaç saniye içinde taranır (resim hemen, çok sayfalı PDF ve video daha uzun). Döngü o sırada başka bir
  dosyayı işliyorsa o tur bitince yeni dosyaya geçer.

### Kurulum

**1. pgvector eklentisi (bir kez).** PostgreSQL'in Windows kurulumuyla gelmez. Visual Studio'nun C++ derleme araçları
kuruluyken **x64 Native Tools Command Prompt for VS**'yi yönetici olarak açın:

```bat
set "PGROOT=C:\Program Files\PostgreSQL\18"
cd %TEMP%
git clone --branch v0.8.7 https://github.com/pgvector/pgvector.git
cd pgvector
nmake /F Makefile.win
nmake /F Makefile.win install
```

Sonra migration'ı çalıştırın; eklentiyi açar, tabloyu ve dizini kurar (eklenti kurulu değilse migration 0025 durur):

```powershell
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m alembic upgrade head
```

**2. Model paketleri (görsel aramayı açacaksanız).** PyTorch ve torchvision (işlemci sürümü), transformers ve
sentence-transformers:

```powershell
.venv\Scripts\python -m pip install -U -r requirements-visual.txt
```

**3. Açma.** `.env`'de `VISUAL_INDEX_ENABLED=true` yapıp backend'i yeniden başlatın. İlk turda model Hugging Face'ten
iner (yaklaşık 1,5 GB, `%USERPROFILE%\.cache\huggingface` altına); sonra internet gerekmez. İnternetsiz çalıştırmak için
modeli bir kez indirip `VISUAL_MODEL`'e klasörünü yazın.

- Model işlemcide çalışır; resim başına kabaca 0,3-0,5 sn sürer (kesin süre işlemciye bağlı, ölçülmedi). Ekran kartı
  özet modeline kalır. Model RAM'de yaklaşık 3 GB yer tutar (özet modeliyle birlikte ~20 GB).
- Görsel arama kapalıyken (`false`) tablo boş kalır, model paketleri gerekmez.

### Arama ve doğrulama

Asistan "köpek olan fotoğraflar" gibi bir soruda `GET /assistant/visual?q=köpek&kind=image` ucunu çağırır:

1. Sorgu aynı modelle (EmbeddingGemma 2, sorgu istemiyle) vektöre çevrilir.
2. pgvector'ın HNSW dizininden en yakın `VISUAL_SEARCH_CANDIDATES` (200) parça okunur; her dosyanın en benzer parçası
   alınır. Asistanın süzgeçleri (tür, tarih, özet, favori) burada da uygulanır; çöpteki dosyalar sayılmaz.
3. **Doğrulama:** ilk `VISUAL_VERIFY_COUNT` (8) adayın görseli (resim, PDF sayfası, belgedeki resim ya da video karesi,
   indekslemedeki gibi yeniden çıkarılır) görsel okuyabilen modele (`LLM_BASE_URL`, Gemma 4 26B + mmproj) gösterilip
   "Bu görselde “köpek” görünüyor mu, ya da görsel “köpek” ile ilgili mi? Yalnızca EVET ya da HAYIR yaz." diye sorulur.
   HAYIR denenler çıkarılır; cevap alınamayanlar (model kapalı, dosya okunamadı) doğrulanmamış olarak kalır.
   Modele sorulmayan adaylar (9. sıradan sonrakiler) gösterilmez.
4. Cevapta her dosyanın eşleşen parçası (`kind`, `position`: sayfa no, belgedeki sıra ya da video saniyesi), benzerliği
   (`score`) ve modelin onayı (`verified`) gelir. `pending`, süzgeçlere uyan ama görselleri henüz taranmamış dosya
   sayısıdır; uygulama bunu not olarak gösterir.

Yükleyip hemen sorulunca da bulunsun diye: süzgeçlere uyan dosyalardan son 10 dakikada yüklenmiş olanlar henüz
taranmadıysa (ve bekleyen dosya `VISUAL_SEARCH_WAIT_FILES` tanesini geçmiyorsa) arama tarama döngüsünü uyandırır ve
taranmalarını en çok `VISUAL_SEARCH_WAIT_SECONDS` bekler; sorgu vektörü ondan sonra hesaplanır. Daha eski taranmamış
dosyalar (ör. depolamaya ulaşılamadığı için sonraki turu bekleyenler) aramayı bekletmez.

- Doğrulama aday başına birkaç saniye sürer (model özet işindeyse sırasını bekler); uygulama bu ucu uzun zaman aşımlı
  istemciyle çağırır. Model, backend açılırken arka planda yüklenir; yüklenmeden gelen ilk arama onu bekler. Kapatmak için `VISUAL_VERIFY_ENABLED=false` ya da istekte `verify=false`; o zaman en benzer ilk
  `limit` dosya döner.
- `VISUAL_SEARCH_MIN_SCORE` (varsayılan 0) bundan düşük benzerlikteki parçaları atar. EmbeddingGemma 2'nin metin-görsel
  benzerlik ölçeği bu projede ölçülmedi; sınır koymadan önce kendi dosyalarınızda `score` değerlerine bakın.
- Görsel arama kapalıysa (`VISUAL_INDEX_ENABLED=false`) ya da model yüklenemezse uç 503 döner; uygulama o zaman yalnızca
  ad ve yazı sonuçlarını gösterir.

## Asistan (sohbet)

Uygulamanın ana ekranındaki sağ alt düğme sohbet ekranını açar. "Son yüklediğim 5 dosya", "PDF'leri göster",
"resimleri göster", "özet çıkarılmış belgeler", "bu hafta yüklenenler", "en büyük 3 dosya", "kaç PDF'im var" gibi
sorular sorulur.

- Soruyu **uygulama** çözümler (kurallı, Türkçe ve İngilizce); backend'e yalnızca yapılandırılmış bir sorgu gelir:
  `GET /assistant/files`. Soru dil modeliyle değil kurallarla anlaşılır; Gemma 4 yalnızca görsel aramada adayları
  doğrular. Hiçbir şey dışarı gönderilmez.
- Süzgeçler birlikte kullanılabilir: tür (`kind`, birden çok verilebilir), özeti olan ya da olmayan (`has_summary`),
  favori (`favorite`), yükleme tarihi aralığı (`since` dahil, `until` hariç), adında ya da içinde geçen kelimeler (`q`).
- Türler uygulamadaki sınıflandırmayla aynıdır: `image`, `video`, `audio`, `pdf`, `text`, `word`, `excel`,
  `presentation`, `document`, `archive`, `other`. `document` bütün belge türlerini (PDF, metin, Word, Excel, sunum,
  RTF / OpenDocument / EPUB) kapsar. Önce MIME türüne bakılır; MIME türü boşsa ya da `application/octet-stream` ise
  uzantıya.
- "Özeti olan" dosya, kendisinin ya da aynı içerikli bir kopyasının tamamlanmış özeti olan dosyadır (dosya listesindeki
  `has_summary` ile aynı).
- `q` kelimeleri dosya adında herhangi bir yerde ya da çıkarılmış metinde kelime başında geçmelidir (aramadaki
  kurallarla aynı, [Arama](#arama)).
- Sıralama: `newest` (varsayılan), `oldest`, `largest`, `smallest`, `name`. Cevapta eşleşen dosyaların sayısı
  (`total`), toplam boyutu (`total_size`, bayt) ve ilk `limit` tanesi (1-100, varsayılan 10) klasör yoluyla birlikte
  gelir. Çöpteki ve yüklemesi bitmemiş dosyalar sayılmaz.
- Soruda bir konu varsa ("köpek olan fotoğraflar", "plaj", "bütçeyle ilgili belgeler") uygulama ad ve yazı aramasıyla
  birlikte görsel aramayı da (`GET /assistant/visual`) çağırır ve sonuçları birleştirir: önce adı ya da yazısıyla
  bulunanlar, sonra yalnızca görselinde bulunanlar (eşleşen sayfa ya da video saniyesiyle). "Adında rapor geçen",
  "içinde fatura yazan" gibi yazıya dair sorularda ve tırnak içindeki kelimelerde görsel arama yapılmaz
  ([Arama ve doğrulama](#arama-ve-doğrulama)).

## API uçları

`/health` dışındaki bütün uçlar Firebase token'ı ister. Ayrıntılı alanlar ve denemek için: `http://localhost:8000/docs`.

**Kullanıcı**

| Uç | Ne yapar |
|---|---|
| `GET /me` | Profil, plan, depolama sınırı ve kullanımı (bayt), dosya başına sınır, özet sayısı ve hakkı. İlk çağrıda kullanıcı kaydı açılır |
| `PATCH /me` | `{"trash_retention_days": 1..365}` |
| `POST /me/plan` | Deneme için plan değiştirir: `{"plan": "Plus"}` |

**Klasörler**

| Uç | Ne yapar |
|---|---|
| `POST /folders` | `{"name", "parent_id"?, "color"?, "emoji"?, "favorite"?}`; `parent_id` boşsa en üstte |
| `GET /folders?location=home` | Ana sayfanın en üstteki klasörleri |
| `GET /folders?parent_id=<id>` | Bir klasörün alt klasörleri (tek seviye) |
| `GET /folders?favorite=true` | Bütün favori klasörler |
| `GET /folders/{id}` | Tek klasör |
| `PATCH /folders/{id}` | `{"name"?, "color"?, "emoji"?, "favorite"?, "parent_id"?}`. `null` rengi ya da emojiyi siler; `parent_id` taşır (`null` = en üst) |
| `DELETE /folders/{id}` | Klasörü içindekilerle çöp kutusuna taşır |

**Dosyalar**

| Uç | Ne yapar |
|---|---|
| `POST /files/init` | `{"name", "size", "mime_type"?, "folder_id"?}` → `upload_url`, `upload_headers` |
| `POST /files/{id}/complete` | Yüklemeyi doğrular ve bitirir; tekrar çağrılması zararsızdır |
| `GET /files?folder_id=` | Bir klasördeki dosyalar (`folder_id` yoksa klasörsüzler) |
| `GET /files?favorite=true` | Bütün favori dosyalar |
| `GET /files/{id}` | Tek dosya (çöpteki dosya için de çalışır) |
| `GET /files/{id}/download` | İmzalı indirme ve ön izleme adresi |
| `PATCH /files/{id}` | `{"name"?, "favorite"?, "folder_id"?}`; `folder_id` taşır (`null` = en üst) |
| `DELETE /files/{id}` | Dosyayı çöp kutusuna taşır; bitmemiş yüklemeyi doğrudan siler |

**Özetler**

| Uç | Ne yapar |
|---|---|
| `GET /files/{id}/summary` | Kayıtlı özet `{summary, truncated, created_at}`; yoksa 404 |
| `POST /files/{id}/summary` | Bulutta özetler. Gövde isteğe bağlı: `{"password"?, "language"?: "tr"/"en", "join_only"?}` |
| `PUT /files/{id}/summary` | Telefonda üretilen özeti kaydeder: `{"summary"}` (en çok 5 bin karakter) |
| `DELETE /files/{id}/summary` | Özeti siler; dosya yeniden özetlenebilir, ücretsiz hak geri gelir |
| `POST /files/{id}/summary/cancel` | Süren bulut özetini durdurur |
| `GET /summaries` | "AI Sonuçlarım": bütün özetler, en yenisi önce |

**Arama ve çöp kutusu**

| Uç | Ne yapar |
|---|---|
| `GET /search?q=&mode=all\|name\|content` | Adlarda, içerikte (tam metin araması, kelime başından) ya da ikisinde arar; vurgulanacak aralıkları ve içerikten bir parça döner |
| `GET /assistant/files?kind=&has_summary=&favorite=&since=&until=&q=&sort=&limit=` | Asistanın dosya sorgusu: `{total, total_size, files[{file, path}]}` ([Asistan](#asistan-sohbet)) |
| `GET /assistant/visual?q=&kind=&has_summary=&favorite=&since=&until=&limit=&verify=` | Görsel arama: `{files[{file, path, match{kind, position, score, verified}}], checked, rejected, pending}`; görsel arama kapalıysa 503 ([Arama ve doğrulama](#arama-ve-doğrulama)) |
| `GET /trash` | Çöp kutusu: `{retention_days, files[], folders[]}`, her öğede kalan gün |
| `GET /trash/folders/{id}` | Çöpteki bir klasörün içi |
| `POST /trash/restore` | `{"file_ids"?, "folder_ids"?}` geri yükler |
| `POST /trash/delete` | Seçilenleri kalıcı siler |
| `DELETE /trash` | Çöp kutusunu boşaltır |

## Veritabanı

Şema Alembic migration'larıyla kurulur (`alembic/versions/`, 0001-0028). ER diyagramındaki 8 tablo ve arama tabloları:

| Tablo | Ne tutar | Migration |
|---|---|---|
| `users` | Firebase kullanıcısı (`firebase_uid`, e-posta), kullanım, çöp saklama süresi. Parola Firebase'dedir | 0001, 0010, 0011 |
| `folders` | Klasörler; `parent_id` ile iç içe, renk, emoji, favori | 0002, 0003, 0010, 0012 |
| `files` | Dosya kayıtları; `storage_key` RustFS'teki nesne, `content_hash` içerik özeti | 0004, 0010, 0013 |
| `subscription_plans` | Free (100 MB) ve Plus (20 GB) | 0005, 0019 |
| `user_subscriptions` | Kullanıcı ↔ plan | 0006 |
| `payments` | Ödemeler (henüz kullanılmıyor) | 0007 |
| `ai_results` | Özetler: `status`, `result` (özet paragrafı), `content_hash`, `file_id` | 0008, 0016-0018, 0020-0022 |
| `shares` | Dosya paylaşımları (henüz uç yok) | 0009 |
| `file_texts` | Aramada kullanılan çıkarılmış metin ve sadeleştirilmiş kelime listesi; PostgreSQL'de listeden üretilen `search_vector` (GIN dizinli) | 0023, 0024, 0028 |
| `file_vectors` | Görsel arama: dosya parçalarının (resim, PDF sayfası, belgedeki resim, video karesi) `vector(768)` vektörleri, HNSW dizinli; dosya başına durum satırı | 0025, 0026, 0027 |

- Kullanıcı silinirse klasörleri, dosyaları, abonelikleri ve paylaşımları da silinir; klasör silinirse içindekiler,
  dosya silinirse özetleri ve paylaşımları silinir. RustFS'teki nesneleri veritabanı değil backend siler.
- Aboneliği olan plan ve ödemesi olan abonelik silinemez.

**Şemayı değiştirmek:** `app/models.py`'da modeli değiştirin →
`.venv\Scripts\python -m alembic revision -m "açıklama"` ile migration dosyası açıp yazın →
`.venv\Scripts\python -m alembic upgrade head`. `alembic check` modellerle migration'ların uyumlu olup olmadığını söyler.

## Testler

```powershell
.venv\Scripts\python -m pytest
```

Testler PostgreSQL, RustFS, model ya da internet gerektirmez: bellekteki SQLite, sahte depolama ve sahte model
kullanılır; Firebase doğrulaması test anahtarıyla imzalanmış gerçek token'larla denenir. SQLite'ta tam metin araması
yoktur; testlerde aynı kelime başı eşleşmesi `LIKE` ile taklit edilir.

PostgreSQL'e özgü kısım (migration'lar, `tsvector` sütunu, GIN dizini, pgvector sütunu, HNSW dizini ve sorgu planları)
`tests/test_search_postgres.py` ve `tests/test_visual_postgres.py` ile gerçek bir veritabanında denenir (pgvector kurulu
olmalı). Görsel dizinleyici testleri gerçek model yerine sahte model kullanır. Bunun için **boş** bir test veritabanı açın (ör. pgAdmin'de `arkive_test`) ve
adresini verin. Bu veritabanındaki her şey silinir; `arkive` veritabanını vermeyin:

```powershell
$env:TEST_DATABASE_URL = "postgresql+psycopg://postgres:SIFRE@localhost:5432/arkive_test"
.venv\Scripts\python -m pytest
```

`TEST_DATABASE_URL` verilmezse bu testler atlanır ("skipped").

## Sorun giderme

| Belirti | Neden |
|---|---|
| Başlarken `database_url` / `firebase_project_id` "Field required" | `.env` yok ya da komut deponun ana klasörü dışında çalıştırılıyor |
| Her istek 401 | `FIREBASE_PROJECT_ID` proje numarası yazılmış; proje kimliği olmalı |
| "Dosya depolama şu anda kullanılamıyor" (503) | RustFS çalışmıyor ya da `S3_*` anahtarları yanlış; `scripts.storage_check` ile deneyin |
| Emülatör çalışıyor, telefon yükleyemiyor | `S3_PUBLIC_ENDPOINT` bilgisayarın IP'si değil, RustFS `0.0.0.0`'a açık değil ya da güvenlik duvarı kapalı |
| Özet 503 | `LLM_BASE_URL` / `LLM_MODEL` boş |
| Ses özeti "bu sunucuda kurulu değil" (503) | `requirements-speech.txt` kurulmamış ya da model indirilmemiş; `scripts.whisper_check` ile denetleyin |
| Ses özeti çok yavaş | İşlemci başka işle dolu olabilir; `WHISPER_THREADS=6` ya da `WHISPER_BEAM_SIZE=1` ile deneyin, daha hızlı ve daha az doğru model için `WHISPER_MODEL=small` |
| Özet 502 | `llama-server` kapalı, adres ya da `--alias` farklı, ya da model yanıtı `LLM_TIMEOUT_SECONDS`'ı aştı |
| Migration 0025'te `extension "vector" is not available` | pgvector kurulmamış ([Görsel arama > Kurulum](#kurulum-1)) |
| Günlükte "Görsel model yüklenemedi" | `requirements-visual.txt` kurulmamış ya da model indirilemedi; dosyalar bekler, düzelince işlenir |
| `.emf` / `.wmf` dosyaları `unsupported` oluyor, belgelerdeki çizimler atlanıyor | Backend Windows dışında (ör. Docker'da) çalışıyor; bu çizimleri yalnızca Windows çizebilir |
| `.jxl` ya da ham fotoğraflar `failed`, `.svg` dosyaları `unsupported` oluyor | `requirements.txt` yeniden kurulmamış (`pillow-jxl-plugin`, `rawpy`, `resvg-py` eksik); kuruluysa dosya bozuktur |
| `llama-server` başlarken "unknown model architecture: gemma4" | llama.cpp sürümü Gemma 4'ten eski; yeni sürümü indirin |
| `llama-server` başlarken bellek hatası (CUDA out of memory) | Başka program ekran kartını kullanıyor; komuta `--no-mmproj-offload` ekleyin ya da `-c 8192` ile deneyin |
| Migration 0023'te `pg_trgm` hatası | Bağlanılan kullanıcının veritabanında `CREATE` yetkisi yok; veritabanının sahibiyle ya da `postgres` ile çalıştırın |
