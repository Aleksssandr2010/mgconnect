"""Safe image normalisation for avatars and banners: real format check, size limits, metadata stripped."""
import io

from PIL import Image, ImageOps, UnidentifiedImageError

from .util import ApiError

Image.MAX_IMAGE_PIXELS = 40_000_000
MAX_SOURCE = 2 * 1024 * 1024
ALLOWED = {"JPEG", "PNG", "WEBP", "GIF"}


def _open(data: bytes) -> Image.Image:
    if len(data) > MAX_SOURCE:
        raise ApiError(413, "image_too_large", "Изображение больше 2 МБ")
    try:
        img = Image.open(io.BytesIO(data))
        img.verify()
        img = Image.open(io.BytesIO(data))
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError):
        raise ApiError(400, "bad_image", "Файл не является корректным изображением")
    if img.format not in ALLOWED:
        raise ApiError(400, "bad_image", "Поддерживаются JPEG, PNG, WEBP и GIF")
    if img.width < 32 or img.height < 32:
        raise ApiError(400, "bad_image", "Изображение слишком маленькое")
    return img


def _crop(img: Image.Image, w: int, h: int) -> Image.Image:
    return ImageOps.fit(img, (w, h), Image.LANCZOS)


def normalize_avatar(data: bytes, allow_animated: bool) -> tuple[bytes, str]:
    img = _open(data)
    if allow_animated and img.format == "GIF" and getattr(img, "n_frames", 1) > 1:
        if img.n_frames > 300:
            raise ApiError(400, "bad_image", "Слишком много кадров в GIF")
        frames, durations = [], []
        try:
            for i in range(img.n_frames):
                img.seek(i)
                frames.append(_crop(img.convert("RGBA"), 256, 256))
                d = int(img.info.get("duration") or 0)
                durations.append(d if d >= 20 else 100)  # like browsers: shorter delays are shown for 100 ms
        except (OSError, EOFError):
            raise ApiError(400, "bad_image", "Повреждённый GIF")
        out = io.BytesIO()
        frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=durations, loop=0, disposal=2)
        return out.getvalue(), "image/gif"
    try:
        img = ImageOps.exif_transpose(img)
        img = _crop(img.convert("RGB"), 512, 512)
    except OSError:
        raise ApiError(400, "bad_image", "Повреждённое изображение")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=86, optimize=True)  # re-encoding drops EXIF/GPS metadata
    return out.getvalue(), "image/jpeg"


def normalize_banner(data: bytes) -> bytes:
    img = _open(data)
    try:
        img = ImageOps.exif_transpose(img)
        img = _crop(img.convert("RGB"), 1500, 500)
    except OSError:
        raise ApiError(400, "bad_image", "Повреждённое изображение")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=84, optimize=True)
    return out.getvalue()


def first_frame_jpeg(gif: bytes) -> bytes:
    img = Image.open(io.BytesIO(gif))
    img.seek(0)
    out = io.BytesIO()
    bg = Image.new("RGB", img.size, (255, 255, 255))
    frame = img.convert("RGBA")
    bg.paste(frame, mask=frame.split()[3])
    bg.save(out, "JPEG", quality=86)
    return out.getvalue()
