from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Ortam değişkenlerinden (.env) okunan ayarlar.

    s3_public_endpoint: telefonun depolamaya ulaştığı adres (emülatörde http://10.0.2.2:9000); boşsa s3_endpoint.
    llm_base_url: OpenAI uyumlu sohbet adresi; boşsa bulut özeti 503 döner.
    llm_concurrency: aynı anda gönderilen parça sayısı; llama-server'ın -np değeriyle aynı olmalı.
    llm_vision: model görsel okuyamıyorsa false yapın; yazısız PDF'ler o zaman 422 döner.
    plan_switch_enabled: deneme için ödemesiz plan değiştirme; gerçek ödeme gelince false yapın.
    search_max_file_bytes / search_max_chars: içerik aramasına alınan en büyük dosya ve en çok metin.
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
    llm_timeout_seconds: int = 120
    llm_concurrency: int = 4
    llm_vision: bool = True
    summary_file_kinds: str = "text,pdf,docx,xlsx,pptx"
    vision_max_pages: int = 12
    vision_pages_per_request: int = 3
    vision_render_scale: float = 1.4
    summary_max_file_bytes: int = 25 * 1024 * 1024
    summary_max_chars: int = 200_000

    search_max_file_bytes: int = 50 * 1024 * 1024
    search_max_chars: int = 1_000_000
    search_index_batch: int = 20
    search_index_interval_seconds: int = 300

    plan_switch_enabled: bool = True

    trash_purge_interval_seconds: int = 3600


settings = Settings()
