# Arkive Backend

[Arkive](https://github.com/EmrAYD/Arkive) Android uygulamasının sunucusu. Dosya ve klasörleri yönetir, belgelerin ve
görsellerin içinde arama yapar, belge ve ses kayıtlarını yapay zekayla özetler.

Yapay zeka modellerinin hepsi sunucunun çalıştığı bilgisayardadır; dosyalar dışarıdaki bir yapay zeka servisine
gönderilmez.

## Ne yapar

- **Dosya depolama:** klasörler, favoriler, çöp kutusu, kota ve planlar. Dosyalar S3 uyumlu depoya imzalı adresle
  doğrudan yüklenir, sunucunun içinden geçmez.
- **Arama:** dosya adında ve belgenin içinde; Türkçe harfler ve büyük/küçük harf fark etmez.
- **Belge özeti:** PDF, Word, Excel, PowerPoint ve metin dosyaları. Taranmış PDF'ler sayfa resminden okunur.
- **Ses özeti:** ders, toplantı ve sesli mesaj kayıtları yazıya çevrilip özetlenir.
- **Görsel arama:** "köpek olan fotoğraflar" gibi aramalar; fotoğraflarda, PDF sayfalarında, belgelerdeki resimlerde
  ve video karelerinde.
- **Asistan uçları:** uygulamadaki sohbet asistanının dosya sorguları.

## Mimari

```mermaid
flowchart LR
    App["Android uygulaması"] -->|"REST + Firebase token"| API["FastAPI"]
    App -->|"imzalı adresle yükleme ve indirme"| S3["RustFS (S3 uyumlu)"]
    API --> DB["PostgreSQL + pgvector"]
    API --> S3
    API --> LLM["llama-server: Gemma 4 26B A4B"]
    API --> W["Whisper large-v3-turbo"]
    API --> E["EmbeddingGemma 2"]
```

| Katman | Teknoloji |
|---|---|
| API | Python 3.14, FastAPI, Uvicorn |
| Veritabanı | PostgreSQL 18, SQLAlchemy 2, Alembic |
| İçerik araması | PostgreSQL tam metin araması |
| Görsel arama | EmbeddingGemma 2, pgvector |
| Dosya deposu | RustFS |
| Kimlik doğrulama | Firebase Authentication |
| Belge özeti ve görsel doğrulama | llama.cpp ile Gemma 4 26B A4B |
| Sesi yazıya çevirme | faster-whisper ile Whisper large-v3-turbo |

## Kurulum

Komutlar Windows PowerShell içindir. Linux ve macOS'ta `.venv\Scripts\python` yerine `.venv/bin/python`, `copy` yerine
`cp` yazın.

### Gereksinimler

- Python 3.14
- PostgreSQL 18 ve [pgvector](https://github.com/pgvector/pgvector) eklentisi (0.8 ya da üstü)
- [RustFS](https://github.com/rustfs/rustfs) ya da S3 uyumlu başka bir depo
- Bir Firebase projesi (uygulamanın kullandığı proje)

pgvector, PostgreSQL'in Windows kurulumuyla gelmez; derleme adımları
[ayrıntılı belgede](docs/ayrintilar.md#kurulum-1).

### 1. Veritabanını açın

```sql
CREATE DATABASE arkive;
```

### 2. Dosya deposunu başlatın

```powershell
$env:RUSTFS_ACCESS_KEY = "ERISIM_ANAHTARINIZ"
$env:RUSTFS_SECRET_KEY = "GIZLI_ANAHTARINIZ"
rustfs.exe server --address "0.0.0.0:9000" --console-enable true --console-address "127.0.0.1:9001" "D:\rustfs\data"
```

`http://localhost:9001` adresindeki konsolda `arkive-files` adında bir kova (bucket) oluşturun.

### 3. Backend'i kurun

```powershell
git clone https://github.com/EmrAYD/Arkive-Backend.git
cd Arkive-Backend
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env
```

`.env` dosyasını açıp [aşağıdaki ayarları](#ayarlar-env) doldurun.

### 4. Tabloları kurup çalıştırın

```powershell
.venv\Scripts\python -m alembic upgrade head
.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 5. Denetleyin

- `http://localhost:8000/health` → `{"status":"ok"}`
- `http://localhost:8000/docs` → bütün uçların etkileşimli belgesi
- `.venv\Scripts\python -m scripts.storage_check` → dosya deposuna yükleyip indirmeyi dener

## Ayarlar (.env)

En az şunlar doldurulmalıdır:

| Ayar | Açıklama |
|---|---|
| `DATABASE_URL` | `postgresql+psycopg://KULLANICI:PAROLA@localhost:5432/arkive` |
| `FIREBASE_PROJECT_ID` | Firebase proje kimliği (proje numarası değil) |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | RustFS'i başlatırken verdiğiniz anahtarlar |
| `S3_PUBLIC_ENDPOINT` | Telefonun depoya ulaştığı adres. Emülatör: `http://10.0.2.2:9000`, telefon: `http://BILGISAYAR_IP:9000` |

`.env` gizli bilgi içerir ve depoya eklenmez. Bütün ayarlar ve varsayılanları:
[ayrıntılı belge](docs/ayrintilar.md#ayarlar-env).

## Yapay zeka özellikleri

Üçü de isteğe bağlıdır; kurulmayan özellik kapalı kalır, sunucunun geri kalanı çalışır.

### Belge özeti

OpenAI uyumlu bir model sunucusu gerekir. Projede llama.cpp'nin `llama-server` programı ve Gemma 4 26B A4B kullanılır.
Model yaklaşık 18 GB iner; 6 GB'lık ekran kartı ve 32 GB RAM ile çalışır.

```
LLM_BASE_URL=http://127.0.0.1:8080/v1
LLM_MODEL=gemma-4-26b-a4b
```

Modeli başlatma komutu ve seçenekleri: [Modeli başlatma](docs/ayrintilar.md#modeli-başlatma).

### Ses özetleme

```powershell
.venv\Scripts\python -m pip install -r requirements-speech.txt
.venv\Scripts\python -m scripts.whisper_check
```

İkinci komut Whisper modelini indirir (yaklaşık 1,6 GB) ve denetler. Çıkan metni özetlemek için belge özetindeki model
sunucusu da açık olmalıdır.

### Görsel arama

```powershell
.venv\Scripts\python -m pip install -U -r requirements-visual.txt
```

Sonra `.env` dosyasında `VISUAL_INDEX_ENABLED=true` yapıp sunucuyu yeniden başlatın. EmbeddingGemma 2 ilk açılışta iner
(yaklaşık 1,5 GB). Bulunan görseller, model sunucusu açıksa Gemma 4'e gösterilip doğrulanır.

## API

Bütün uçlar `Authorization: Bearer <Firebase ID token>` başlığı ister; yalnızca `/health` herkese açıktır.

| Uçlar | Ne için |
|---|---|
| `/me` | Profil, plan, kullanılan alan, çöp kutusu süresi |
| `/folders` | Klasör oluşturma, düzenleme, taşıma, silme |
| `/files` | Yükleme, indirme, düzenleme, taşıma, silme |
| `/files/{id}/summary` | Özet çıkarma, okuma, durdurma, silme |
| `/summaries` | Kullanıcının bütün özetleri |
| `/search` | Adda ve içerikte arama |
| `/assistant/files`, `/assistant/visual` | Asistanın dosya sorgusu ve görsel arama |
| `/trash` | Çöp kutusu, geri yükleme, kalıcı silme |

Uçların tam listesi: [API uçları](docs/ayrintilar.md#api-uçları).

## Testler

```powershell
.venv\Scripts\python -m pytest
```

Testler PostgreSQL, dosya deposu, model ya da internet istemez. PostgreSQL'e özgü testler yalnızca `TEST_DATABASE_URL`
verilince çalışır ve o veritabanındaki her şeyi siler; boş bir test veritabanı kullanın.

## Proje yapısı

```
├── app/
│   ├── main.py              Uygulamanın girişi ve arka plan işleri
│   ├── routers/             API uçları
│   ├── models.py            Veritabanı tabloları
│   ├── summarize.py         Belge okuma ve özetleme
│   ├── speech.py            Ses kaydını yazıya çevirme
│   ├── text_index.py        Metin araması
│   ├── visual_index.py      Görselleri vektöre çevirme
│   ├── visual_search.py     Görsel arama ve doğrulama
│   └── assistant.py         Asistanın dosya sorguları
├── alembic/                 Veritabanı sürümleri
├── docs/ayrintilar.md       Ayrıntılı belge
├── scripts/                 Kurulum denetimleri
└── tests/                   Testler
```

## Ayrıntılı belge

Ayarların tamamı, model seçenekleri, aramanın çalışma biçimi, veritabanı tabloları ve sorun giderme:
**[docs/ayrintilar.md](docs/ayrintilar.md)**

## Proje hakkında

Arkive, Düzce Üniversitesi'nde BM401 dersi kapsamında hazırlanan bitirme projesidir.

- **Hazırlayanlar:** Mehmet Emre Aydoğdu, Eylül İpek Aydın
