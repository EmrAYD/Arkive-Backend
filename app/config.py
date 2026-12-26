from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Ortam değişkenlerinden (.env) okunan ayarlar.

    s3_public_endpoint: telefonun depolamaya ulaştığı adres (emülatörde http://10.0.2.2:9000); boşsa s3_endpoint.
    llm_base_url: OpenAI uyumlu sohbet adresi; boşsa bulut özeti 503 döner.
    llm_concurrency: aynı anda gönderilen parça sayısı; llama-server'ın -np değeriyle aynı olmalı.
    llm_temperature / llm_top_p / llm_top_k / llm_presence_penalty: özet isteklerinin örnekleme ayarları; modelleri
    karşılaştırırken hepsinde aynı tutulmalı.
    llm_vision: model görsel okuyamıyorsa false yapın; yazısız PDF'ler o zaman 422 döner.
    plan_switch_enabled: deneme için ödemesiz plan değiştirme; gerçek ödeme gelince false yapın.
    audio_summary_enabled: ses dosyaları Whisper ile yazıya çevrilip özetlenir; requirements-speech.txt ve model gerekir.
    whisper_model: model adı, Hugging Face'teki adı ya da indirilmiş modelin klasörü; whisper_device: cpu ya da cuda.
    whisper_threads: işlemci iş parçacığı sayısı; 0 ise çekirdek sayısının yarısı (en çok 8).
    whisper_language: kayıtların dili (ör. tr); boşsa kayıttan anlaşılır.
    whisper_timeout_seconds: Whisper bu kadar süre hiç ilerlemezse iş durdurulur.
    audio_max_file_bytes / audio_max_minutes: özetlenen en büyük ses dosyası; daha uzun kaydın yalnızca başı özetlenir.
    search_max_file_bytes / search_max_chars: içerik aramasına alınan en büyük dosya ve en çok metin.
    visual_index_enabled: görsel arama için resimler, PDF sayfaları, belgelerdeki resimler ve video kareleri arka planda
    vektöre çevrilir; EmbeddingGemma 2 ve pgvector gerekir.
    visual_model: Hugging Face model adı ya da indirilmiş modelin klasörü; visual_device: cpu ya da cuda.
    visual_search_candidates: görsel aramada vektör dizininden okunan en yakın parça sayısı.
    visual_search_min_score: bundan düşük benzerlikteki parçalar sonuçlara alınmaz (0: sınır yok; ölçülmedi).
    visual_search_wait_seconds / visual_search_wait_files: aramada en çok bu kadar yeni dosya henüz taranmadıysa,
    taranmaları en çok bu kadar saniye beklenir (yükleyip hemen sorunca da bulunsun diye).
    visual_verify_enabled / visual_verify_count: görsel aramanın ilk adayları görsel okuyabilen modele (LLM_BASE_URL)
    gösterilip "bu görselde ... var mı?" diye sorulur; "yok" denenler çıkarılır.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str

    firebase_project_id: str = Field(min_length=1)

    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_endpoint: str = "http://localhost:9000"
    s3_public_endpoint: str = ""
    s3_bucket: str = "arkive-files"
    s3_region: str = "us-east-1"
    upload_url_expires_seconds: int = 900
    download_url_expires_seconds: int = 3600

    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: int = 300
    llm_concurrency: int = 1
    llm_temperature: float = 0.3
    llm_top_p: float = 0.8
    llm_top_k: int = 20
    llm_presence_penalty: float = 0.3
    llm_vision: bool = True
    summary_file_kinds: str = "text,pdf,docx,xlsx,pptx"
    vision_max_pages: int = 12
    vision_pages_per_request: int = 3
    vision_render_scale: float = 1.4
    summary_max_file_bytes: int = 25 * 1024 * 1024
    summary_max_chars: int = 200_000

    audio_summary_enabled: bool = True
    whisper_model: str = "large-v3-turbo"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    whisper_threads: int = 0
    whisper_beam_size: int = 5
    whisper_language: str = ""
    whisper_timeout_seconds: int = 600
    audio_max_file_bytes: int = 200 * 1024 * 1024
    audio_max_minutes: int = 120

    search_max_file_bytes: int = 50 * 1024 * 1024
    search_max_chars: int = 1_000_000
    search_index_batch: int = 20
    search_index_interval_seconds: int = 300

    visual_index_enabled: bool = False
    visual_model: str = "google/embeddinggemma-2"
    visual_device: str = "cpu"
    visual_batch_size: int = 8
    visual_index_batch: int = 5
    visual_index_interval_seconds: int = 120
    visual_max_file_bytes: int = 300 * 1024 * 1024
    visual_max_pages: int = 30
    visual_max_images: int = 40
    visual_image_max_side: int = 1024
    visual_video_interval_seconds: int = 5
    visual_video_max_frames: int = 60
    visual_search_candidates: int = 200
    visual_search_min_score: float = 0.0
    visual_search_wait_seconds: int = 30
    visual_search_wait_files: int = 5
    visual_verify_enabled: bool = True
    visual_verify_count: int = 8

    plan_switch_enabled: bool = True

    trash_purge_interval_seconds: int = 3600


settings = Settings()
