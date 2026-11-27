"""Хранилище файлов: S3-совместимый бакет (Railway Buckets / Cloudflare R2 / AWS S3) или локальная папка.

Локальный режим — только для разработки: файлы отдаёт сам сайт по /files/<key>.
"""

import mimetypes
import os
import shutil

from config import (BASE_URL, LOCAL_STORAGE_DIR, S3_BUCKET, S3_ENDPOINT, S3_KEY, S3_REGION, S3_SECRET, SECRET_KEY)

USE_S3 = bool(S3_BUCKET and S3_KEY and S3_SECRET)
_client = None


def client():
    global _client
    if _client is None:
        import boto3
        from botocore.config import Config
        _client = boto3.client("s3", endpoint_url=S3_ENDPOINT, aws_access_key_id=S3_KEY,
                               aws_secret_access_key=S3_SECRET, region_name=S3_REGION,
                               config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
    return _client


def _local_path(key):
    path = os.path.normpath(os.path.join(LOCAL_STORAGE_DIR, key))
    if not path.startswith(os.path.normpath(LOCAL_STORAGE_DIR) + os.sep):
        raise ValueError("bad key")
    return path


def put_file(local_path, key, content_type=None):
    content_type = content_type or mimetypes.guess_type(key)[0] or "application/octet-stream"
    if USE_S3:
        client().upload_file(local_path, S3_BUCKET, key, ExtraArgs={"ContentType": content_type})
    else:
        dst = _local_path(key)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(local_path, dst)
    return key


def get_file(key, local_path):
    os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
    if USE_S3:
        client().download_file(S3_BUCKET, key, local_path)
    else:
        shutil.copyfile(_local_path(key), local_path)
    return local_path


def delete(key):
    if not key:
        return
    if USE_S3:
        client().delete_object(Bucket=S3_BUCKET, Key=key)
    else:
        try:
            os.remove(_local_path(key))
        except FileNotFoundError:
            pass


def _sign_local(key, expires):
    import hashlib
    import hmac
    import time
    exp = int(time.time()) + expires
    sig = hmac.new(SECRET_KEY.encode(), f"{key}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return exp, sig


def verify_local(key, exp, sig) -> bool:
    import hashlib
    import hmac
    import time
    if int(exp) < time.time():
        return False
    good = hmac.new(SECRET_KEY.encode(), f"{key}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(good, sig)


def url(key, expires=6 * 3600, download_name=None):
    """Временная ссылка на файл (для плеера, скачивания и для Instagram — он сам скачивает видео по ссылке)."""
    if not key:
        return ""
    if USE_S3:
        params = {"Bucket": S3_BUCKET, "Key": key}
        if download_name:
            params["ResponseContentDisposition"] = f'attachment; filename="{download_name}"'
        return client().generate_presigned_url("get_object", Params=params, ExpiresIn=expires)
    exp, sig = _sign_local(key, expires)
    extra = f"&dl={download_name}" if download_name else ""
    return f"{BASE_URL}/files/{key}?exp={exp}&sig={sig}{extra}"


def upload_url(key, content_type, expires=3600):
    """Ссылка для загрузки файла прямо из браузера в бакет (минуя сервер). None — грузим через сайт."""
    if not USE_S3:
        return None
    return client().generate_presigned_url("put_object", Params={"Bucket": S3_BUCKET, "Key": key,
                                                                 "ContentType": content_type}, ExpiresIn=expires)


def exists(key) -> bool:
    if USE_S3:
        try:
            client().head_object(Bucket=S3_BUCKET, Key=key)
            return True
        except Exception:
            return False
    return os.path.exists(_local_path(key))


def local_dir():
    return LOCAL_STORAGE_DIR


def ensure_cors(origin):
    """Разрешаем браузеру загружать видео прямо в бакет с нашего домена. Ошибки не роняют сайт."""
    if not USE_S3:
        return
    import logging
    try:
        client().put_bucket_cors(Bucket=S3_BUCKET, CORSConfiguration={"CORSRules": [{
            "AllowedOrigins": [origin], "AllowedMethods": ["PUT", "GET", "HEAD"],
            "AllowedHeaders": ["*"], "ExposeHeaders": ["ETag"], "MaxAgeSeconds": 3600}]})
        logging.getLogger("storage").info("bucket CORS set for %s", origin)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("storage").warning("bucket CORS not set: %s", e)
