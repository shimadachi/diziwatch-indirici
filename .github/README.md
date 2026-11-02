<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/banner.svg">
    <source media="(prefers-color-scheme: light)" srcset="../assets/banner-light.svg">
    <img src="../assets/banner.svg" alt="diziwatch-indirici" width="100%">
  </picture>
</p>

<p align="center">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-7AA2F7?style=flat-square">
  <img alt="Platform: Windows | Linux" src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux-BB9AF7?style=flat-square">
  <img alt="Lisans: MIT" src="https://img.shields.io/badge/lisans-MIT-FF9E64?style=flat-square">
</p>

**diziwatch-indirici**, [diziwatch.app](https://diziwatch.app) kataloğunda dizi
arayıp bölümleri seçmenizi ve hepsini tek kuyrukta indirmenizi sağlayan bir
masaüstü uygulamasıdır. Windows ve Linux'ta çalışır; indirme
işini [yt-dlp](https://github.com/yt-dlp/yt-dlp) yapar.

> Bu proje diziwatch.app ile bağlantılı değildir.

<table>
  <tr>
    <td width="50%"><img src="../assets/screenshots/kesfet.webp" alt="Keşfet ve yeni bölümler"></td>
    <td width="50%"><img src="../assets/screenshots/arama.webp" alt="Adachi to Shimamura araması"></td>
  </tr>
  <tr>
    <td width="50%"><img src="../assets/screenshots/tum-diziler.webp" alt="Tüm diziler kataloğu"></td>
    <td width="50%"><img src="../assets/screenshots/dizi.webp" alt="Adachi to Shimamura dizi sayfası"></td>
  </tr>
  <tr>
    <td width="50%"><img src="../assets/screenshots/indirilenler.webp" alt="İndirilenler sayfası"></td>
    <td width="50%"><img src="../assets/screenshots/izle.webp" alt="Oynatıcıda bir bölüm"></td>
  </tr>
</table>

## Özellikler

- **Keşfet** — tek bir arama kutusu, afişlerle dolu bir sonuç ızgarası ve her
  dizi için kendi afişinden bulanıklaştırılmış bir arka planın üstünde yılı,
  açıklaması ve bölümleri. İndirme düğmesinin rengi dizinin afişinden gelir.
- **İzle** — uygulamanın içinde bir oynatıcı. Her bölümün yanında bir oynat
  düğmesi var: indirilmiş bölümler ("İndirildi") diskten, diğerleri
  indirilmeden oynar. İndirilenler'de biten bölümler tıklayınca, `Enter`'la ya
  da çift tıklayınca oynar. Oynatıcı tüm pencereyi kaplar, oynarken
  düğmelerini gizler ve bölüm bitince sıradakini önerir.
- **Tek tıkla indirme** — bölümler seçili gelir (birden çok sezon varsa sezon
  sezon); "N bölümü indir" hepsini sıraya koyup başlatır. İndirme sürerken
  eklenenler, sıradakiler bitince kendiliğinden başlar.
- **Düzenli dosyalar** — Jellyfin ve Plex gibi istemcilerin indexlemesine uygun olarak her dizi kendi klasörüne iner:
  `İndirme klasörü/Adachi to Shimamura/Adachi to Shimamura - S01E04 - High School Girls on Holiday.mkv` 


## İndir (Windows)

Çoğu kullanıcı için en kolay yol hazır `.exe` dosyasıdır; Python ya da başka
bir şey kurmanız gerekmez.

1. [Son sürümü indirin](https://github.com/shimadachi/diziwatch-indirici/releases/latest/download/diziwatch-indirici.exe)
   ya da [Sürümler](https://github.com/shimadachi/diziwatch-indirici/releases/latest)
   sayfasından `diziwatch-indirici.exe` dosyasını alın.
2. Dosyaya çift tıklayın. Kurulum yoktur; uygulama doğrudan açılır.

- Windows 10 (1903 ve üstü) ve Windows 11'de çalışır.
- ffmpeg içindedir; ayrıca kurmanız gerekmez.
- Dosya imzalı olmadığı için Windows SmartScreen ilk açılışta uyarabilir:
  **Ek bilgi** → **Yine de çalıştır**'a basın.
- İsterseniz dosyanın doğruluğunu sürümdeki `.sha256` dosyasıyla
  karşılaştırabilirsiniz:
  `Get-FileHash diziwatch-indirici.exe` (PowerShell).

`.exe`, deponun GitHub Actions'taki **Build** iş akışıyla derlenir: testler
çalışır, `.exe` Windows'ta oluşturulup bir kez açılarak denenir ve SHA-256
özetiyle birlikte sürüm olarak yayımlanır.

## Kaynaktan çalıştırma (Linux ve geliştiriciler)

Gerekenler:

- Python 3.11 veya üstü
- [uv](https://docs.astral.sh/uv/)
- İsteğe bağlı ama önerilir: [ffmpeg](https://ffmpeg.org/) — varsa görüntü ve
  ses en iyi kalitede birleştirilip `.mkv` olarak kaydedilir; yoksa kaynağın
  hazır tek dosyası (genellikle `.mp4`) indirilir.

```bash
git clone <depo-adresi> diziwatch-indirici
cd diziwatch-indirici
uv sync
uv run diziwatch-indirici
```

Komutu her yerden çalıştırmak için araç olarak da kurabilirsiniz:

```bash
uv tool install .
diziwatch-indirici
```

## Hızlı başlangıç

1. Dizinin adını (ya da dizi sayfasının bağlantısını) yazıp `Enter`'a basın.
2. Afişlerden birine tıklayın; tüm bölümler seçili gelir. Satırlara tıklayarak
   ya da `Space` ile seçimi değiştirin.
3. **N bölümü indir**'e basın (`Ctrl+D`). İlerlemeyi sol alttan ya da
   **İndirilenler**'den izleyin.

## Klavye kısayolları

| Tuş | İşlev |
|---|---|
| `Ctrl+1` … `Ctrl+5` | Keşfet / Tüm diziler / Favoriler / İndirilenler / Ayarlar |
| `Ctrl+B` (dizi sayfasında) | Diziyi Favoriler'e ekle / çıkar |
| `Ctrl+F` / `Ctrl+L` | Arama kutusuna git |
| `Enter` | Ara (kutuda) · diziyi aç (ızgarada) |
| `Esc` / `Alt+←` | Diziden sonuçlara dön |
| `Space` / `Enter` | Bölümü seç / bırak |
| `Ctrl+A` (bölüm listesinde) | Görünen sezonun tümünü seç / temizle |
| `Ctrl+D` | Seçili bölümleri indir |
| `P` (bölüm listesinde) | Seçili bölümü oynat |
| `F5` / `Shift+F5` | İndirmeyi başlat / durdur |
| `Ctrl+Q` | Çıkış |

Oynatıcıda:

| Tuş | İşlev |
|---|---|
| `Boşluk` / `K` | Oynat / duraklat (görüntüye tıklamak da olur) |
| `←` `→` / `J` `L` | 10 saniye geri / ileri |
| `↑` `↓` / `M` | Ses / sessiz |
| `F` / çift tıklama | Tam ekran |
| `C` | Altyazı aç / kapat |
| `A` | Sonraki ses dili |
| `N` | Sonraki bölüm |
| `Esc` | Önce tam ekrandan, sonra oynatıcıdan çık |

## Dosyalar nerede?

| | Linux | Windows |
|---|---|---|
| Ayarlar | `~/.config/diziwatch-indirici/config.json` | `%LOCALAPPDATA%\diziwatch-indirici\config.json` |
| Kayıtlı kuyruk | `~/.config/diziwatch-indirici/queue.json` | `%LOCALAPPDATA%\diziwatch-indirici\queue.json` |
| Varsayılan indirme klasörü | `$XDG_DOWNLOAD_DIR/Series`, yoksa `~/Downloads/Series` | `%USERPROFILE%\Downloads\Series` |

İndirme klasörü **Ayarlar** sekmesinden değiştirilebilir.


## Geliştirme

```bash
uv sync
uv run pytest
```

Testler dosya adlandırmayı, ayarların ve kuyruğun kaydedilip geri
yüklenmesini, indirme yöneticisini, pytest-qt ile masaüstü arayüzünü ve
oynatıcıyı kapsar. Arayüz testleri ekransız
(`QT_QPA_PLATFORM=offscreen`) çalışır.

## Yasal uyarı

Eriştiğiniz ve indirdiğiniz içerikten siz sorumlusunuz. Yalnızca indirme
hakkınız olan içerikleri indirin; kaynak sitenin kullanım koşullarına ve
yürürlükteki yasalara uyun.

## Lisans

[MIT](../LICENSE)
