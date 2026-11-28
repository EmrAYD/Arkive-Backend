# Arkive Backend

Arkive Android uygulamasının sunucusu. Kullanıcıların klasörlerini, dosyalarını, çöp kutusunu, planlarını ve yapay zeka
özetlerini yönetir; dosyaların içinde arama yapar.

| Katman | Kullanılan |
|---|---|
| API | Python 3.14, FastAPI, Uvicorn |
| Veritabanı | PostgreSQL 18, SQLAlchemy 2, Alembic |
| Dosya depolama | RustFS (S3 uyumlu) |
| Kimlik doğrulama | Firebase Authentication (ID token) |
| Bulut özetleme | Kendi bilgisayarımızda çalışan model: llama.cpp `llama-server` + Qwen3.5-9B |

Dosyalar backend'den geçmez: uygulama dosyayı imzalı adresle doğrudan RustFS'e yükler ve oradan indirir. Backend yalnızca
kuralları denetler ve kayıtları tutar.

## İçindekiler

- [Gereksinimler](#gereksinimler)
- [Kurulum](#kurulum)
- [Ayarlar (.env)](#ayarlar-env)
- [Uygulamadan bağlanma](#uygulamadan-bağlanma)
- [Bulut yapay zeka özeti](#bulut-yapay-zeka-özeti)
- [Planlar ve sınırlar](#planlar-ve-sınırlar)
- [Dosya yükleme](#dosya-yükleme)
- [Klasörler](#klasörler)
- [Çöp kutusu](#çöp-kutusu)
- [Arama](#arama)
- [API uçları](#api-uçları)
- [Veritabanı](#veritabanı)
- [Testler](#testler)
- [Sorun giderme](#sorun-giderme)

## Gereksinimler

| Ne | Sürüm | Not |
|---|---|---|
| Python | 3.14 | python.org'dan kurulurken "Add python.exe to PATH" işaretlenmeli |
| PostgreSQL | 18 | Windows kurulumu pgAdmin'i ve aramanın kullandığı `pg_trgm` eklentisini de getirir |
| RustFS | güncel sürüm | GitHub'daki `rustfs-windows-x86_64-<sürüm>.zip` içindeki `rustfs.exe` |
| llama.cpp | güncel sürüm | Yalnızca bulut özeti için; `llama-server.exe` |
| Firebase projesi | | Uygulamanın kullandığı proje; backend'e yalnızca proje kimliği gerekir |

Komutlar Windows PowerShell içindir ve `backend` klasöründe çalıştırılır. Sanal ortamı "activate" etmeye gerek yoktur;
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
cd backend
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

Ayarlar `backend\.env` dosyasından okunur (`app/config.py`). Yalnızca ilk ikisi zorunludur.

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
| `LLM_TIMEOUT_SECONDS` | `120` | Tek model çağrısının en uzun süresi |
| `LLM_CONCURRENCY` | `4` | Aynı anda gönderilen istek; `llama-server`'ın `-np` değeriyle aynı olmalı |
| `LLM_VISION` | `true` | Model görsel okuyamıyorsa `false`; o zaman yazısız PDF'ler 422 döner |
| `SUMMARY_FILE_KINDS` | `text,pdf,docx,xlsx,pptx` | Özetlenen türler; birini kapatmak için listeden çıkarın |
| `SUMMARY_MAX_FILE_BYTES` | 25 MB | Bundan büyük dosya özetlenmez (413) |
| `SUMMARY_MAX_CHARS` | `200000` | Fazlası kesilir, özetin sonuna not düşülür |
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

### Modeli başlatma

`C:\llama` klasöründeki `llama-server.exe` ile (ilk çalıştırmada model Hugging Face'ten iner):

```bat
@echo off
cd /d C:\llama
.\llama-server -hf unsloth/Qwen3.5-9B-GGUF:UD-Q4_K_XL --alias qwen3.5-9b -c 16384 -np 2 -fa on -ctk q8_0 -ctv q8_0 --reasoning off -t 6 --no-mmproj-offload -fitt 256 --host 127.0.0.1 --port 8080
pause
```

Bu ayarlar RTX 3050 6 GB + 32 GB RAM'li bilgisayar için seçildi: görsel okuyan kısım (mmproj) işlemcide çalışır, ekran
kartında yer kalmazsa katmanlar otomatik olarak işlemciye kayar. `--host 127.0.0.1` modeli yalnızca aynı bilgisayardaki
backend'e açar.

`.env`:

```
LLM_BASE_URL=http://127.0.0.1:8080/v1
LLM_MODEL=qwen3.5-9b
LLM_CONCURRENCY=2
LLM_VISION=true
```

### Nasıl çalışır

1. Dosya RustFS'ten okunur, parolalıysa uygulamanın gönderdiği parolayla bellekte çözülür (parola saklanmaz).
2. Dosyanın metni çıkarılır:

   | Tür | Uzantılar | Kütüphane | Okunanlar |
   |---|---|---|---|
   | Metin | `.txt`, `.md`, `.csv`, `.json`, `.html` ve benzerleri | | Dosyanın kendisi (UTF-8, değilse Windows-1254) |
   | PDF | `.pdf` | `pymupdf` | Sayfaların metni; taranmış ya da görselli sayfalar resim olarak |
   | Word | `.docx`, `.doc`, `.dot` | `python-docx`, `app/legacy_doc.py` | Paragraflar ve tablolar (görseller okunmaz) |
   | Excel | `.xlsx`, `.xlsm`, `.xltx`, `.xltm` | `openpyxl` | Her sayfa `# Sayfa adı` başlığıyla, her satır hücreleri ` \| ` ile ayrılmış; formüllerin son hesaplanan sonucu, tarihler `2026-11-28` biçiminde |
   | PowerPoint | `.pptx`, `.pptm`, `.ppsx`, `.potx` ve makrolu halleri | `python-pptx` | Slayt sırasıyla metin kutuları, tablolar, grafik başlıkları ve konuşmacı notları |

   Eski `.xls` ve `.ppt` desteklenmez. Parolalı Word, Excel ve PowerPoint dosyaları `msoffcrypto-tool` ile çözülür.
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
- İçi aranan türler: düz metin ve kod dosyaları, PDF, Word (`.docx`, `.doc`), Excel (`.xlsx`), PowerPoint (`.pptx`),
  OpenDocument (`.odt`, `.ods`, `.odp`), RTF, HTML ve EPUB. Parolalı ve taranmış dosyaların yalnızca adı aranır.
- Büyük/küçük harf ve Türkçe harfler fark etmez (`kucuk` → "Küçük"). En az 2 harf gerekir; birden çok kelime yazılırsa
  hepsi geçmelidir.
- PostgreSQL'de `pg_trgm` eklentisiyle hızlanır (migration 0023 açar). Bu eklenti "güvenilir" sayıldığından
  veritabanında `CREATE` yetkisi olan kullanıcı açabilir; süper kullanıcı gerekmez.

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
| `GET /search?q=&mode=all\|name\|content` | Adlarda, içerikte ya da ikisinde arar; vurgulanacak aralıkları ve içerikten bir parça döner |
| `GET /trash` | Çöp kutusu: `{retention_days, files[], folders[]}`, her öğede kalan gün |
| `GET /trash/folders/{id}` | Çöpteki bir klasörün içi |
| `POST /trash/restore` | `{"file_ids"?, "folder_ids"?}` geri yükler |
| `POST /trash/delete` | Seçilenleri kalıcı siler |
| `DELETE /trash` | Çöp kutusunu boşaltır |

## Veritabanı

Şema Alembic migration'larıyla kurulur (`alembic/versions/`, 0001-0023). ER diyagramındaki 8 tablo ve arama tablosu:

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
| `file_texts` | Aramada kullanılan çıkarılmış metin ve sadeleştirilmiş hali (trigram dizinli) | 0023 |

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
kullanılır; Firebase doğrulaması test anahtarıyla imzalanmış gerçek token'larla denenir.

## Sorun giderme

| Belirti | Neden |
|---|---|
| Başlarken `database_url` / `firebase_project_id` "Field required" | `.env` yok ya da `backend` klasörü dışında çalıştırılıyor |
| Her istek 401 | `FIREBASE_PROJECT_ID` proje numarası yazılmış; proje kimliği olmalı |
| "Dosya depolama şu anda kullanılamıyor" (503) | RustFS çalışmıyor ya da `S3_*` anahtarları yanlış; `scripts.storage_check` ile deneyin |
| Emülatör çalışıyor, telefon yükleyemiyor | `S3_PUBLIC_ENDPOINT` bilgisayarın IP'si değil, RustFS `0.0.0.0`'a açık değil ya da güvenlik duvarı kapalı |
| Özet 503 | `LLM_BASE_URL` / `LLM_MODEL` boş |
| Özet 502 | `llama-server` kapalı, adres ya da `--alias` farklı, ya da model yanıtı `LLM_TIMEOUT_SECONDS`'ı aştı |
| Migration 0023'te `pg_trgm` hatası | Bağlanılan kullanıcının veritabanında `CREATE` yetkisi yok; veritabanının sahibiyle ya da `postgres` ile çalıştırın |
