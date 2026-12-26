"""Ses dosyasını Whisper ile yazıya çeviren ayrı süreç. app/speech.py başlatır; sunucu kodunu içe aktarmaz.

Ayrı süreç olmasının nedenleri:
- Windows'ta Whisper'ın kütüphanesi (ctranslate2) ile görsel aramanın kütüphanesi (torch) aynı OpenMP DLL'ini getirir;
  ikisi aynı süreçte yüklenirse süreç kapanabilir.
- Whisper'ın belleği (en çok yaklaşık 2,6 GB) iş bitince hemen geri verilir.
- İptal edilen iş süreç kapatılarak anında durur.

Ayarlar ilk argümanda JSON olarak, ses dosyası standart girdiden gelir. Çıktı satır satır JSON'dur:
    {"type": "start", "duration": 312.4}
    {"type": "segment", "start": 0.0, "end": 4.2, "text": "..."}
    {"type": "done", "language": "tr", "truncated": false, "seconds": 312.4, "speech_seconds": 280.1}
    {"type": "error", "code": "missing_package" | "missing_model" | "unreadable" | "failed", "detail": "..."}
"""
import io
import json
import sys
from fractions import Fraction

SAMPLE_RATE = 16_000

CHUNK_SECONDS = 600
"""Kayıt bu uzunlukta parçalarla işlenir; uzun kayıtta bellek kayıt boyuyla büyümez."""

CUT_WINDOW_SECONDS = 30
"""Parça, sonundaki bu kadar saniyenin en sessiz yerinden kesilir; kelime ortadan bölünmesin."""

FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,mp3,ogg,wav,w64,flac,aac,amr,amrnb,amrwb,asf,matroska,webm,aiff,caf,au,ac3,eac3"
"""Açılmasına izin verilen biçimler. Çalma listeleri (m3u8 vb.) başka dosya ve adresleri açabildiği için yoktur."""


LEVELING = (("highpass", "f=80"), ("dynaudnorm", "f=300:g=15:m=30:p=0.9"), ("aformat", "sample_fmts=s16"))
"""Ses seviyesini dengeleyen ffmpeg süzgeçleri: uğultu kesilir, kısık yerler en çok 30 kat yükseltilir.

Uzaktan alınmış ders ve toplantı kayıtlarında kısık konuşma sessizlik sanılıp atlanıyordu.
"""


class Unreadable(Exception):
    """Ses dosyası açılamadı ya da içinde ses yok."""


def emit(**message) -> None:
    print(json.dumps(message), flush=True)


class Leveler:
    """16 kHz tek kanallı s16 karelerinin ses seviyesini dengeler; süzgeç kurulamazsa kareleri olduğu gibi verir."""

    def __init__(self):
        import av
        import av.filter

        self._samples = 0
        self._finished = (av.error.BlockingIOError, av.error.EOFError)
        try:
            graph = av.filter.Graph()
            nodes = [graph.add_abuffer(sample_rate=SAMPLE_RATE, format="s16", layout="mono", time_base=Fraction(1, SAMPLE_RATE))]
            nodes += [graph.add(name, options) for name, options in LEVELING]
            nodes.append(graph.add("abuffersink"))
            graph.link_nodes(*nodes).configure()
            self._graph = graph
        except (av.error.FFmpegError, ValueError) as e:
            print(f"ses dengeleme kapalı: {e}", file=sys.stderr)
            self._graph = None

    def push(self, frame):
        """[frame] None ise bekleyen son kareler verilir."""
        if self._graph is None:
            if frame is not None:
                yield frame
            return
        if frame is not None:
            frame.pts = self._samples
            frame.time_base = Fraction(1, SAMPLE_RATE)
            self._samples += frame.samples
        self._graph.push(frame)
        while True:
            try:
                yield self._graph.pull()
            except self._finished:
                return


def decode(source, limit: int):
    """Sesi 16 kHz tek kanallı, seviyesi dengelenmiş float32 parçalar halinde verir; [limit] örnekten sonra durur."""
    import av
    import numpy as np

    def to_float(frames):
        for frame in frames:
            for leveled in leveler.push(frame):
                yield leveled.to_ndarray().reshape(-1).astype(np.float32) / 32768.0

    leveler = Leveler()
    produced = 0
    try:
        with av.open(source, mode="r", options={"format_whitelist": FORMATS}) as container:
            if not container.streams.audio:
                raise Unreadable("ses kanalı yok")
            stream = container.streams.audio[0]
            seconds = container.duration / av.time_base if container.duration else None
            emit(type="start", duration=seconds)
            resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
            for packet in container.demux(stream):
                try:
                    frames = packet.decode()
                except av.error.InvalidDataError:
                    continue  # bozuk kare atlanır, kayıt sürer
                for frame in frames:
                    frame.pts = None
                    for part in to_float(resampler.resample(frame)):
                        produced += len(part)
                        yield part
                        if produced > limit:
                            return
            for part in to_float([*resampler.resample(None), None]):
                produced += len(part)
                yield part
    except av.error.FFmpegError as e:
        if produced == 0:
            raise Unreadable(type(e).__name__) from e
        # Yarıda kesilmiş kayıtta (ör. aktarımı yarım kalmış dosya) o ana kadar okunan kısım kullanılır.
    if produced == 0:
        raise Unreadable("ses okunamadı")


def quietest_cut(audio) -> int:
    """Parçanın kesileceği yer: son [CUT_WINDOW_SECONDS] saniyenin en sessiz yarım saniyesinin ortası."""
    import numpy as np

    step = SAMPLE_RATE // 10
    begin = max(len(audio) - CUT_WINDOW_SECONDS * SAMPLE_RATE, 0)
    count = (len(audio) - begin) // step
    if count < 5:
        return len(audio)
    energy = (audio[begin : begin + count * step].reshape(count, step) ** 2).mean(axis=1)
    window = np.convolve(energy, np.ones(5), mode="valid")
    return begin + int(window.argmin()) * step + (5 * step) // 2


def chunks(parts, limit: int):
    """Sesi (başlangıç saniyesi, örnekler, sonra kesildi mi) üçlülerine böler."""
    import numpy as np

    size = CHUNK_SECONDS * SAMPLE_RATE
    held: list = []
    count = offset = 0

    def joined():
        return np.concatenate(held) if len(held) != 1 else held[0]

    for part in parts:
        held.append(part)
        count += len(part)
        while count >= size and offset + count <= limit:
            audio = joined()
            cut = quietest_cut(audio[:size])
            yield offset / SAMPLE_RATE, audio[:cut], False
            offset += cut
            held = [audio[cut:]]
            count = len(held[0])
    if count:
        left = limit - offset
        yield offset / SAMPLE_RATE, joined()[:left], count > left


def run(options: dict, source) -> None:
    try:
        import av  # noqa: F401
        import faster_whisper
    except ImportError as e:
        emit(type="error", code="missing_package", detail=str(e))
        return
    limit = int(options["max_seconds"]) * SAMPLE_RATE
    parts = chunks(decode(source, limit), limit)
    try:
        first = next(parts)  # dosya okunamıyorsa model hiç yüklenmesin
    except Unreadable as e:
        emit(type="error", code="unreadable", detail=str(e))
        return
    try:
        model = faster_whisper.WhisperModel(
            options["model"],
            device=options["device"],
            compute_type=options["compute_type"],
            cpu_threads=int(options["threads"]),
            local_files_only=True,
        )
    except Exception as e:  # noqa: BLE001
        emit(type="error", code="missing_model", detail=f"{type(e).__name__}: {e}"[:500])
        return

    language = options.get("language") or None
    truncated = False
    seconds = speech_seconds = 0.0
    chunk = first
    while chunk is not None:
        offset, audio, truncated = chunk
        segments, info = model.transcribe(
            audio,
            language=language,
            # Dil, konuşma olan ilk bölümlerden anlaşılır; ilk saniyeler müzik ya da sessizlik olabilir.
            language_detection_segments=4,
            beam_size=int(options["beam_size"]),
            # Sessiz yerler atlanır: Whisper sessizlikte olmayan cümleler yazabilir.
            vad_filter=True,
            # Önceki metin sonraki bölüme verilmez; bir yerde başlayan yineleme kayda yayılmasın.
            condition_on_previous_text=False,
        )
        for segment in segments:
            text = segment.text.strip()
            if text:
                language = language or info.language
                emit(type="segment", start=round(offset + segment.start, 2), end=round(offset + segment.end, 2), text=text)
        seconds = offset + len(audio) / SAMPLE_RATE
        speech_seconds += info.duration_after_vad
        emit(type="progress", end=round(seconds, 2))
        chunk = next(parts, None)
    emit(
        type="done",
        language=language,
        truncated=truncated,
        seconds=round(seconds, 1),
        speech_seconds=round(speech_seconds, 1),
    )


def main() -> None:
    options = json.loads(sys.argv[1])
    source = io.BytesIO(sys.stdin.buffer.read())
    try:
        run(options, source)
    except Exception as e:  # noqa: BLE001
        emit(type="error", code="failed", detail=f"{type(e).__name__}: {e}"[:500])


if __name__ == "__main__":
    main()
